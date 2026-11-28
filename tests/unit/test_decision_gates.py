# ruff: noqa: SLF001 - DecisionClient._from_backend is the in-memory test seam.
# ruff: noqa: D102, D103, D107 - behavioural tests named for what they prove.
"""OR, any-of and nested decision gates with fail-open three-valued evaluation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel

from maivn import Agent, Swarm
from maivn._internal.decisions.flow import DecisionInvocationBuilder
from maivn.decisions import (
    DecisionAnswer,
    DecisionChoice,
    DecisionClient,
    DecisionConfig,
    DecisionGate,
    DecisionPrediction,
    DecisionRequest,
    DecisionResults,
    DecisionStep,
    DecisionStreamEvent,
    all_of,
    any_of,
    decision_flow,
    depends_on_decision,
    match,
)
from tests.unit.test_decision_builders import Scope

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from maivn.decisions import DecisionContext

# Verdict per question: (value, confidence) answers through the primary route; 'error' raises.
Verdicts = dict[str, tuple[str, float] | str]

_CHOICES = {
    'kind': ('bug', 'feature', 'question'),
    'severity': ('low', 'high', 'critical'),
    'vip': ('yes', 'no'),
    'public': ('yes', 'no'),
}


def request(name: str) -> DecisionRequest:
    return DecisionRequest(
        name=name,
        state=f'Synthetic public {name}',
        instructions='Choose',
        choices=tuple(DecisionChoice(key=key, description=key) for key in _CHOICES[name]),
        privacy='public',
    )


class Provider:
    """Answer each question by name without network traffic."""

    def __init__(self, verdicts: Mapping[str, tuple[str, float] | str]) -> None:
        self.verdicts = dict(verdicts)
        self.calls = 0

    async def predict(self, question: DecisionRequest) -> DecisionPrediction:
        self.calls += 1
        verdict = self.verdicts[question.name]
        if isinstance(verdict, str):
            raise TypeError(verdict)  # Any provider failure routes to the fallback.
        value, confidence = verdict
        return DecisionPrediction(
            value=value, confidence=confidence, provider='fake', model='fake-model'
        )


async def fallback(question: DecisionRequest) -> DecisionAnswer:
    """Return a deliberately non-matching baseline: fallbacks must never skip."""
    return DecisionAnswer(value=question.choices[-1].key, provider='baseline')


def client(provider: Provider) -> DecisionClient:
    return DecisionClient._from_backend(provider, fallback=fallback, config=DecisionConfig())  # pyright: ignore[reportPrivateUsage] - authentic backend fixture.


def plan_for(
    verdicts: Verdicts, require: object
) -> tuple[DecisionInvocationBuilder, Scope, Provider]:
    provider = Provider(verdicts)
    scope = Scope()
    plan = DecisionInvocationBuilder(scope, client(provider)).decide(
        'gate',
        questions={name: request(name) for name in verdicts},
        require=require,  # pyright: ignore[reportArgumentType] - invalid shapes are tested too.
    )
    return plan, scope, provider


class Answer(BaseModel):
    """Structured output fixture for the builder matrix."""

    answer: str


def _bad(value: object) -> Any:
    return value


TRUE = ('yes', 0.95)
FALSE = ('no', 0.95)
LOW = ('yes', 0.1)


# ---------------------------------------------------------------- expression values


def test_expressions_are_immutable_comparable_and_normalised() -> None:
    assert match('severity', {'high', 'critical'}) == match('severity', ['critical', 'high'])
    assert match('severity', 'high') == match('severity', ('high',))
    assert match('severity', {'high', 'critical'}).values == ('critical', 'high')
    assert hash(any_of(match('vip', 'yes'))) == hash(any_of(match('vip', 'yes')))
    nested = all_of(match('kind', 'bug'), any_of(match('vip', 'yes'), match('public', 'yes')))
    assert nested.kind == 'all_of'
    assert nested.gates[1].kind == 'any_of'
    assert nested.questions == frozenset({'kind', 'vip', 'public'})
    assert "match('kind', 'bug')" in repr(nested)
    with pytest.raises(AttributeError):
        setattr(nested, 'kind', 'any_of')  # noqa: B010 - intentionally test frozen assignment.


@pytest.mark.parametrize(
    ('build', 'error', 'message'),
    [
        (any_of, ValueError, 'at least one gate'),
        (all_of, ValueError, 'at least one gate'),
        (lambda: any_of(_bad({'vip': 'yes'})), TypeError, 'gate expressions'),
        (lambda: match('vip', set[str]()), ValueError, 'at least one value'),
        (lambda: match('vip', _bad(3)), TypeError, 'string or a collection of strings'),
        (lambda: match('vip', _bad(['yes', 3])), TypeError, 'string or a collection of strings'),
        (lambda: match('vip', {'yes': 'no'}), TypeError, 'string or a collection of strings'),
        (lambda: match(_bad(3), 'yes'), ValueError, 'question'),
        (lambda: match('invalid name', 'yes'), ValueError, 'question'),
        (lambda: DecisionGate(_bad('xor')), ValueError, 'match, all_of or any_of'),
        (
            lambda: DecisionGate('match', 'vip', ('yes',), (match('vip', 'yes'),)),
            ValueError,
            'cannot contain other gates',
        ),
        (
            lambda: DecisionGate('any_of', 'vip', gates=(match('vip', 'yes'),)),
            ValueError,
            'cannot name a question',
        ),
    ],
)
def test_malformed_expressions_fail_at_construction(
    build: Callable[[], object], error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        build()


# ---------------------------------------------------------------- evaluation


@pytest.mark.parametrize(
    ('verdicts', 'require', 'status'),
    [
        # Any-of values for one question, in a plain mapping.
        ({'severity': ('critical', 0.95)}, {'severity': {'high', 'critical'}}, 'completed'),
        ({'severity': ('low', 0.95)}, {'severity': {'high', 'critical'}}, 'skipped'),
        ({'severity': ('low', 0.1)}, {'severity': ['high', 'critical']}, 'completed'),
        # Mixed scalar and collection mapping values remain an implicit AND.
        (
            {'severity': ('high', 0.95), 'vip': FALSE},
            {'severity': ('high',), 'vip': 'yes'},
            'skipped',
        ),
        # OR across questions.
        (
            {'vip': FALSE, 'public': TRUE},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        (
            {'vip': FALSE, 'public': FALSE},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'skipped',
        ),
        # Three-valued logic: UNKNOWN never authorises a skip on its own.
        (
            {'vip': FALSE, 'public': LOW},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        (
            {'vip': FALSE, 'public': 'error'},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        (
            {'vip': TRUE, 'public': LOW},
            all_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        (
            {'vip': FALSE, 'public': LOW},
            all_of(match('vip', 'yes'), match('public', 'yes')),
            'skipped',
        ),
        (
            {'vip': TRUE, 'public': FALSE},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        (
            {'vip': LOW, 'public': LOW},
            any_of(match('vip', 'yes'), match('public', 'yes')),
            'completed',
        ),
        # A single expression without a combinator.
        ({'vip': FALSE}, match('vip', 'yes'), 'skipped'),
        ({'vip': FALSE}, match('vip', {'yes', 'no'}), 'completed'),
    ],
)
def test_gate_truth_table(verdicts: Verdicts, require: object, status: str) -> None:
    plan, scope, _ = plan_for(verdicts, require)
    outcome = plan.invoke('original')
    assert outcome.status == status
    assert bool(scope.calls) == (status == 'completed')
    assert (outcome.skipped_by == 'gate') == (status == 'skipped')
    assert (outcome.skipped_gate is not None) == (status == 'skipped')


_NESTED = all_of(
    match('kind', 'bug'),
    any_of(match('severity', {'high', 'critical'}), match('vip', 'yes')),
)


@pytest.mark.parametrize(
    ('verdicts', 'status', 'blocking'),
    [
        ({'kind': ('bug', 0.9), 'severity': ('low', 0.9), 'vip': TRUE}, 'completed', None),
        ({'kind': ('bug', 0.9), 'severity': ('critical', 0.9), 'vip': FALSE}, 'completed', None),
        (
            {'kind': ('bug', 0.9), 'severity': ('low', 0.9), 'vip': FALSE},
            'skipped',
            _NESTED.gates[1],
        ),
        (
            {'kind': ('feature', 0.9), 'severity': ('high', 0.9), 'vip': TRUE},
            'skipped',
            _NESTED.gates[0],
        ),
        ({'kind': ('feature', 0.1), 'severity': ('low', 0.9), 'vip': LOW}, 'completed', None),
        (
            {'kind': ('feature', 0.1), 'severity': ('low', 0.9), 'vip': FALSE},
            'skipped',
            _NESTED.gates[1],
        ),
    ],
)
def test_nested_gate_reports_the_blocking_branch(
    verdicts: Verdicts, status: str, blocking: DecisionGate | None
) -> None:
    plan, _, provider = plan_for(verdicts, _NESTED)
    outcome = plan.invoke('original')
    assert outcome.status == status
    assert outcome.skipped_gate == blocking
    assert provider.calls == len(verdicts)


def test_mapping_gate_reports_the_first_failing_question() -> None:
    plan, _, _ = plan_for({'vip': TRUE, 'public': FALSE}, {'vip': 'yes', 'public': 'yes'})
    outcome = plan.invoke('original')
    assert outcome.skipped_by == 'gate'
    assert outcome.skipped_gate == match('public', 'yes')


def test_empty_mapping_still_means_no_gate() -> None:
    plan, scope, _ = plan_for({'vip': FALSE}, {})
    assert plan.invoke('original').status == 'completed'
    assert scope.calls


def test_stream_outcome_names_the_gate_without_new_event_fields() -> None:
    plan, _, _ = plan_for(
        {'vip': FALSE, 'public': FALSE}, any_of(match('vip', 'yes'), match('public', 'yes'))
    )
    events = list(plan.stream('original'))
    final = events[-1]
    assert isinstance(final, DecisionStreamEvent)
    assert final.outcome is not None
    assert final.outcome.skipped_gate == any_of(match('vip', 'yes'), match('public', 'yes'))
    assert final.data == {'status': 'skipped', 'skipped_by': 'gate'}


# ---------------------------------------------------------------- declaration validation


@pytest.mark.parametrize(
    ('require', 'error', 'message'),
    [
        (any_of(match('vip', 'yes'), match('missing', 'yes')), ValueError, "'missing'"),
        (all_of(match('vip', 'maybe')), ValueError, 'declared choice'),
        ({'vip': {'yes', 'maybe'}}, ValueError, 'declared choice'),
        ({'vip': set[str]()}, ValueError, 'at least one value'),
        ({'vip': 3}, ValueError, 'existing questions and string values'),
        ({'missing': 'yes'}, ValueError, 'existing questions and string values'),
        ({1: 'yes'}, ValueError, 'existing questions and string values'),
        ({'vip': {'yes': 'no'}}, ValueError, 'existing questions and string values'),
        (3, TypeError, 'mapping or a gate expression'),
        ('vip', TypeError, 'mapping or a gate expression'),
    ],
)
def test_invalid_gates_fail_before_any_inference(
    require: object, error: type[Exception], message: str
) -> None:
    provider = Provider({'vip': TRUE})
    with pytest.raises(error, match=message):
        DecisionInvocationBuilder(Scope(), client(provider)).decide(
            'gate',
            questions={'vip': request('vip')},
            require=require,  # pyright: ignore[reportArgumentType] - invalid shapes.
        )
    assert provider.calls == 0


def test_after_stages_still_cannot_gate() -> None:
    plan, _, _ = plan_for({'vip': TRUE}, None)
    with pytest.raises(ValueError, match='cannot gate'):
        plan.decide(
            'review', questions={'vip': request('vip')}, at='after', require=match('vip', 'yes')
        )


def test_after_stages_still_accept_an_empty_mapping() -> None:
    plan, _, _ = plan_for({'vip': TRUE}, None)
    after = plan.decide('review', questions={'vip': request('vip')}, at='after', require={})
    assert after.invoke('original').status == 'completed'


def test_factory_values_validated_before_dispatch() -> None:
    provider = Provider({'vip': TRUE, 'public': TRUE})

    def later(_context: DecisionContext) -> DecisionRequest:
        return request('public')

    plan = DecisionInvocationBuilder(Scope(), client(provider)).decide(
        'gate',
        questions={'vip': request('vip'), 'public': later},
        require=any_of(match('vip', 'yes'), match('public', {'yes', 'maybe'})),
    )
    with pytest.raises(ValueError, match='declared choice'):
        plan.invoke('original')
    assert provider.calls == 0


def test_key_value_pairs_keep_working_as_before() -> None:
    plan, _, _ = plan_for({'vip': FALSE}, [('vip', 'yes')])
    assert plan.invoke('original').skipped_gate == match('vip', 'yes')
    pairs = _bad([('vip', 'yes')])
    step = DecisionStep('gate', questions={'vip': request('vip')}, require=pairs)
    assert step.require == {'vip': 'yes'}


def test_mapping_collections_are_detached_from_the_caller() -> None:
    accepted = {'yes'}
    plan, _, _ = plan_for({'vip': FALSE}, {'vip': accepted})
    accepted.add('no')
    assert plan.invoke('original').status == 'skipped'


# ---------------------------------------------------------------- every require entry point


@pytest.mark.parametrize('kind', ['agent', 'swarm', 'structured', 'events', 'followup'])
def test_scope_builders_accept_gate_expressions(kind: str) -> None:
    provider = Provider({'vip': FALSE, 'public': FALSE})
    gate = any_of(match('vip', 'yes'), match('public', 'yes'))
    agent = Agent(name='synthetic-agent', api_key='synthetic-key')
    questions = {'vip': request('vip'), 'public': request('public')}
    decide = {
        'agent': agent.decide,
        'swarm': Swarm(name='synthetic-swarm').decide,
        'structured': agent.structured_output(Answer).decide,
        'events': agent.events().decide,
        'followup': agent.allow_followup_questions().decide,
    }[kind]
    plan = decide('gate', client=client(provider), questions=questions, require=gate)
    outcome = plan.invoke('original')
    assert outcome.status == 'skipped'
    assert outcome.skipped_gate == gate


def test_decision_step_and_decorator_accept_gate_expressions() -> None:
    provider = Provider({'kind': ('bug', 0.9), 'severity': ('low', 0.9), 'vip': FALSE})
    calls: list[str] = []
    step_gate = any_of(match('severity', {'high', 'critical'}), match('vip', 'yes'))

    @depends_on_decision(
        client=client(provider),
        decisions=[
            DecisionStep('triage', questions={'kind': request('kind')}, require={'kind': {'bug'}}),
            DecisionStep(
                'priority',
                questions={'severity': request('severity'), 'vip': request('vip')},
                after='triage',
                require=step_gate,
            ),
        ],
        arg_name='decision_results',
    )
    def target(message: str, decision_results: DecisionResults) -> str:
        calls.append(message)
        return f'{message}:{len(decision_results)}'

    outcome = decision_flow(target).invoke({'message': 'bulletin'})
    assert outcome.status == 'skipped'
    assert outcome.skipped_by == 'priority'
    assert outcome.skipped_gate == step_gate
    assert calls == []

    provider.verdicts['vip'] = LOW
    completed = decision_flow(target).invoke({'message': 'bulletin'})
    assert completed.status == 'completed'
    assert completed.skipped_gate is None
    assert completed.value == 'bulletin:2'


def test_decision_step_detaches_collection_values() -> None:
    accepted = {'yes'}
    step = DecisionStep('gate', questions={'vip': request('vip')}, require={'vip': accepted})
    accepted.add('no')
    assert step.require == {'vip': ('yes',)}
    gate = match('vip', 'yes')
    assert DecisionStep('gate', questions={'vip': request('vip')}, require=gate).require is gate


def test_decorator_rejects_invalid_gates_eagerly() -> None:
    provider = Provider({'vip': TRUE})
    with pytest.raises(ValueError, match='declared choice'):
        depends_on_decision(
            client=client(provider),
            decisions=[
                DecisionStep('a', questions={'vip': request('vip')}, require=match('vip', 'maybe'))
            ],
        )
    with pytest.raises(ValueError, match="'other'"):
        depends_on_decision(
            client=client(provider),
            decisions=[
                DecisionStep('a', questions={'vip': request('vip')}, require=match('other', 'yes'))
            ],
        )
    assert provider.calls == 0


def test_async_paths_share_the_same_gate() -> None:
    plan, _, _ = plan_for(
        {'vip': FALSE, 'public': LOW}, any_of(match('vip', 'yes'), match('public', 'yes'))
    )
    results = asyncio.run(plan.abatch(['one', 'two']))
    assert [result.status for result in results] == ['completed', 'completed']
