"""Fail-open gate expressions over one stage's decision answers.

A gate is evaluated with three values. A ``match`` is TRUE when an accepted primary
answer is one of its values, FALSE when an accepted primary answer is another value,
and UNKNOWN otherwise (fallback, low confidence, refusal or failure). ``all_of`` is
FALSE when any part is FALSE and ``any_of`` is FALSE only when every part is FALSE.
A stage skips only when its whole gate is definitely FALSE, so an uncertain answer
never removes work that would otherwise run.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeAlias, cast

from maivn._internal.decisions.models import DecisionRequest

if TYPE_CHECKING:
    from maivn._internal.decisions.flow_models import DecisionQuestion
    from maivn._internal.decisions.models import DecisionResult

GateKind: TypeAlias = Literal['match', 'all_of', 'any_of']
GateValues: TypeAlias = str | Collection[str]

_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,127}\Z')
_MAPPING_MESSAGE = 'Required decisions must name existing questions and string values'
_VALUES_MESSAGE = 'A gate value must be a string or a collection of strings'


def _values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Mapping) or not isinstance(value, Iterable):
        raise TypeError(_VALUES_MESSAGE)
    items = tuple(cast('Iterable[object]', value))
    if any(type(item) is not str for item in items):
        raise TypeError(_VALUES_MESSAGE)
    return tuple(sorted(set(cast('tuple[str, ...]', items))))


@dataclass(frozen=True, slots=True, repr=False)
class DecisionGate:
    """An immutable gate expression built with ``match``, ``all_of`` and ``any_of``."""

    kind: GateKind
    question: str | None = None
    values: tuple[str, ...] = ()
    gates: tuple[DecisionGate, ...] = ()

    def __post_init__(self) -> None:
        """Validate the node shape and normalise values to a sorted unique tuple."""
        if self.kind == 'match':
            if type(self.question) is not str or _NAME.fullmatch(self.question) is None:
                message = 'Gate questions must be valid question names'
                raise ValueError(message)
            values = _values(self.values)
            if not values:
                message = f'Gate on question {self.question!r} needs at least one value'
                raise ValueError(message)
            if self.gates:
                message = 'A match gate cannot contain other gates'
                raise ValueError(message)
            object.__setattr__(self, 'values', values)
        elif self.kind in ('all_of', 'any_of'):
            gates = tuple(cast('Iterable[object]', self.gates))
            if not gates:
                message = f'{self.kind}() needs at least one gate'
                raise ValueError(message)
            if any(not isinstance(gate, DecisionGate) for gate in gates):
                message = (
                    f'{self.kind}() accepts only gate expressions from match, all_of or any_of'
                )
                raise TypeError(message)
            if self.question is not None or self.values:
                message = f'{self.kind}() cannot name a question or values'
                raise ValueError(message)
            object.__setattr__(self, 'gates', gates)
        else:
            message = 'Gate kind must be match, all_of or any_of'
            raise ValueError(message)

    @property
    def questions(self) -> frozenset[str]:
        """Return every question name this expression reads."""
        return frozenset(question for question, _ in _atoms(self))

    def __repr__(self) -> str:
        """Render the expression as the calls that build it."""
        if self.kind == 'match':
            values = self.values[0] if len(self.values) == 1 else self.values
            return f'match({self.question!r}, {values!r})'
        return f'{self.kind}({", ".join(repr(gate) for gate in self.gates)})'


DecisionRequirement: TypeAlias = Mapping[str, GateValues] | DecisionGate
"""What ``require=`` accepts: a mapping (implicit AND) or one gate expression."""


def match(question: str, values: GateValues) -> DecisionGate:
    """Require one question's accepted primary answer to be ``values`` (or one of them)."""
    return DecisionGate('match', question, _values(values))


def all_of(*gates: DecisionGate) -> DecisionGate:
    """Skip when any part is definitely false."""
    return DecisionGate('all_of', gates=gates)


def any_of(*gates: DecisionGate) -> DecisionGate:
    """Skip only when every part is definitely false."""
    return DecisionGate('any_of', gates=gates)


def _atoms(gate: DecisionGate) -> Iterable[tuple[str, tuple[str, ...]]]:
    if gate.kind == 'match':
        yield cast('str', gate.question), gate.values
        return
    for child in gate.gates:
        yield from _atoms(child)


def _mapping_gate(require: Mapping[object, object]) -> DecisionGate | None:
    parts: list[DecisionGate] = []
    for question, value in require.items():
        if type(question) is not str:
            raise ValueError(_MAPPING_MESSAGE)
        try:
            values = _values(value)
        except TypeError:
            raise ValueError(_MAPPING_MESSAGE) from None
        parts.append(DecisionGate('match', question, values))
    return DecisionGate('all_of', gates=tuple(parts)) if parts else None


def coerce_gate(require: object, questions: Mapping[str, DecisionQuestion]) -> DecisionGate | None:
    """Normalise ``require`` and validate it against one stage's declared questions."""
    if require is None:
        return None
    if isinstance(require, DecisionGate):
        gate: DecisionGate | None = require
    elif isinstance(require, Mapping):
        gate = _mapping_gate(cast('Mapping[object, object]', require))
    else:
        # Key/value pairs were accepted before gate expressions existed; keep them working.
        try:
            pairs = dict(cast('Iterable[tuple[object, object]]', require))
        except (TypeError, ValueError):
            message = 'Decision require must be a mapping or a gate expression'
            raise TypeError(message) from None
        gate = _mapping_gate(pairs)
    if gate is None:
        return None
    for question, values in _atoms(gate):
        if question not in questions:
            if not isinstance(require, DecisionGate):
                raise ValueError(_MAPPING_MESSAGE)
            message = f'Gate names question {question!r}, which this stage does not declare'
            raise ValueError(message)
        declared = questions[question]
        if isinstance(declared, DecisionRequest):
            check_choices(question, values, declared)
    return gate


def check_choices(question: str, values: tuple[str, ...], request: DecisionRequest) -> None:
    """Reject gate values that are not declared choices of the produced request."""
    choices = {choice.key for choice in request.choices}
    undeclared = [value for value in values if value not in choices]
    if undeclared:
        message = (
            f'Required decision value is not a declared choice: {undeclared[0]!r} '
            f'for question {question!r}'
        )
        raise ValueError(message)


def gate_values(gate: DecisionGate | None) -> Mapping[str, tuple[str, ...]]:
    """Return every value each question's gates mention, for factory validation."""
    collected: dict[str, set[str]] = {}
    if gate is not None:
        for question, values in _atoms(gate):
            collected.setdefault(question, set()).update(values)
    return MappingProxyType(
        {question: tuple(sorted(values)) for question, values in collected.items()}
    )


def _truth(gate: DecisionGate, answers: Mapping[str, DecisionResult]) -> bool | None:
    if gate.kind == 'match':
        answer = answers[cast('str', gate.question)]
        if answer.source != 'primary' or answer.primary.status != 'accepted':
            return None
        return answer.value in gate.values
    parts = [_truth(child, answers) for child in gate.gates]
    if gate.kind == 'all_of':
        if any(part is False for part in parts):
            return False
        return True if all(part is True for part in parts) else None
    if any(part is True for part in parts):
        return True
    return False if all(part is False for part in parts) else None


def blocking_gate(
    gate: DecisionGate | None, answers: Mapping[str, DecisionResult]
) -> DecisionGate | None:
    """Return the narrowest definitely-false part of a false gate, or None to proceed."""
    if gate is None or _truth(gate, answers) is not False:
        return None
    while gate.kind == 'all_of':
        gate = next(child for child in gate.gates if _truth(child, answers) is False)
    return gate


def detach_requirement(require: object) -> Mapping[object, object]:
    """Copy a mapping requirement so later caller mutation cannot change a declaration."""
    pairs: Mapping[object, object] = (
        cast('Mapping[object, object]', require)
        if isinstance(require, Mapping)
        else dict(cast('Iterable[tuple[object, object]]', require))
    )
    detached: dict[object, object] = {}
    for question, value in pairs.items():
        collection = isinstance(value, Iterable) and not isinstance(value, (str, Mapping))
        detached[question] = tuple(cast('Iterable[object]', value)) if collection else value
    return MappingProxyType(detached)
