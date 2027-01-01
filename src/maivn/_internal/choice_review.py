"""Bind an SDK list approval to one finished, locally reviewable tool call."""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast, get_args, get_type_hints

from maivn_contracts.runtime import PLACEHOLDER_PATTERN
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from maivn_contracts.tools import ToolCall

    from maivn._internal.compat.decorators import InterruptDependency
    from maivn._internal.models import ToolMetadata


@dataclass(slots=True, repr=False)
class ChoiceReview:
    """Content held only inside the local runtime while an approval can be used."""

    tool: ToolMetadata
    dependency: InterruptDependency
    call_digest: str
    registration_digest: str
    _arguments_json: str = field(repr=False)
    approved: bool = False

    def same_binding(self, other: ChoiceReview) -> bool:
        """Match the original registration and complete reviewed call."""
        return (
            self.tool is other.tool
            and self.call_digest == other.call_digest
            and self.registration_digest == other.registration_digest
        )

    def arguments(self) -> dict[str, object]:
        """Give each reader an independent JSON copy of the reviewed arguments."""
        return cast('dict[str, object]', json.loads(self._arguments_json))


def prepare_choice_review(
    tool_call: ToolCall,
    tool: ToolMetadata,
    dependencies: Sequence[InterruptDependency],
    argument_name: str,
) -> ChoiceReview | None:
    """Seal the complete call without resolving or inferring any input."""
    marked = [dependency for dependency in dependencies if dependency.approval_choice is not None]
    if len(marked) != 1:
        return None
    selected = marked[0]
    arguments = tool_call.arguments
    arguments_json = canonical_choice_arguments(arguments)
    if (
        arguments_json is None
        or selected.arg_name != argument_name
        or arguments.get(argument_name) != selected.approval_choice
        or len({item.arg_name for item in dependencies}) != len(dependencies)
        or not all(_has_typed_answer(item, arguments) for item in dependencies)
    ):
        return None
    try:
        if not _fully_bound(tool, arguments) or _requires_model_materialization(tool, arguments):
            return None
        registration_digest = _registration_digest(tool, dependencies)
        call_digest = _call_digest(tool_call, arguments_json)
    except (TypeError, ValueError, RecursionError):
        return None
    return ChoiceReview(tool, selected, call_digest, registration_digest, arguments_json)


def choice_call_digest(tool_call: ToolCall) -> str | None:
    """Return a content-free identifier for withdrawing a matching grant."""
    arguments = canonical_choice_arguments(tool_call.arguments)
    if arguments is None:
        return None
    try:
        return _call_digest(tool_call, arguments)
    except (TypeError, ValueError, RecursionError):
        return None


def canonical_choice_arguments(arguments: Mapping[str, object]) -> str | None:
    """Encode exact reviewed input without accepting coerced or unresolved values."""
    try:
        if _plain_arguments(arguments):
            return _canonical_json(arguments)
    except (TypeError, ValueError, RecursionError):
        return None
    return None


def _call_digest(tool_call: ToolCall, arguments_json: str) -> str:
    return _digest(
        [
            tool_call.call_id,
            tool_call.spec_ref.model_dump(),
            tool_call.lineage.model_dump(),
            arguments_json,
            tool_call.retained_dependencies,
        ]
    )


def _registration_digest(tool: ToolMetadata, dependencies: Sequence[InterruptDependency]) -> str:
    return _digest(
        [
            tool.input_schema,
            {key: value for key, value in tool.metadata.items() if key != 'approval_handler'},
            id(tool.metadata.get('approval_handler')),
            id(tool.target),
            id(getattr(tool.target, '__code__', None)),
            id(tool.before_execute),
            id(tool.after_execute),
            [
                (
                    item.arg_name,
                    item.input_type,
                    item.prompt,
                    item.choices,
                    item.approval_choice,
                    id(item.input_handler),
                )
                for item in dependencies
            ],
        ]
    )


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()


def _plain_arguments(value: object) -> bool:
    """Reject coerced JSON values and strings that can be resolved into other inputs."""
    if value is None or type(value) in {bool, int, float}:
        return True
    if type(value) is str:
        return PLACEHOLDER_PATTERN.search(value) is None
    if type(value) is list:
        return all(_plain_arguments(item) for item in cast('list[object]', value))
    if type(value) is dict:
        return all(
            type(key) is str and _plain_arguments(key) and _plain_arguments(item)
            for key, item in cast('dict[object, object]', value).items()
        )
    return False


def _fully_bound(tool: ToolMetadata, arguments: Mapping[str, object]) -> bool:
    signature = inspect.signature(tool.target)
    signature.bind(**arguments)
    # An omitted default would be applied by Python after review.
    return all(
        name in arguments or parameter.kind in {parameter.VAR_KEYWORD, parameter.VAR_POSITIONAL}
        for name, parameter in signature.parameters.items()
    )


def _requires_model_materialization(tool: ToolMetadata, arguments: Mapping[str, object]) -> bool:
    try:
        hints = get_type_hints(tool.target, include_extras=True)
    except (TypeError, NameError):
        return False  # The established function dispatcher ignores these unresolved annotations.

    def contains_model(hint: object) -> bool:
        if isinstance(hint, type) and issubclass(hint, BaseModel):
            return True
        return any(contains_model(inner) for inner in get_args(hint))

    return any(name in arguments and contains_model(hint) for name, hint in hints.items())


def _has_typed_answer(dependency: InterruptDependency, arguments: Mapping[str, object]) -> bool:
    answer = arguments.get(dependency.arg_name)
    if dependency.input_type == 'boolean':
        return type(answer) is bool
    if dependency.input_type == 'number':
        return type(answer) in {int, float}
    return type(answer) is str and (not dependency.choices or answer in dependency.choices)
