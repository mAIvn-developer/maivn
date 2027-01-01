"""A selected label reaches the tool as the type its argument declares.

Choices travel as labels. A tool that declares a boolean must still receive a
boolean, because every non-empty label, including "No", is truthy in Python.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Literal

import pytest
from maivn_contracts.tools import ToolCall

from maivn import depends_on_interrupt
from maivn._internal.compat.tooling import compile_tool_metadata
from maivn._internal.models import StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn._internal.wire import _function_tool_spec  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Callable

    from maivn_contracts.tools import ToolOutcomeVariant


def _never(_prompt: str) -> str:
    message = 'The platform already supplied this answer.'
    raise AssertionError(message)


def _run(target: Callable[..., object], value: object) -> ToolOutcomeVariant:
    runtime = LocalToolRuntime([ToolMetadata(name='record', target=target)], private_data={})
    call = ToolCall.model_validate(
        {
            'call_id': 'call-1',
            'spec_ref': {'namespace': 'sdk', 'tool_id': 'record', 'version': 'v1'},
            'arguments': {'value': value},
            'lineage': {'session_id': 'session-1', 'invocation_id': 'invocation-1'},
        }
    )
    event = StreamEvent(
        position=1,
        event_type='system_tool_start',
        data={'payload': {'tool_call': call.model_dump(mode='json')}},
    )
    outcome = asyncio.run(runtime.outcome_for_event(event))
    assert outcome is not None
    return outcome


def _tool(annotation: object, choices: list[str], got: list[object]) -> Callable[..., object]:
    def record(value: object) -> None:
        got.append(value)

    record.__annotations__['value'] = annotation
    return depends_on_interrupt('value', _never, choices=choices)(record)


@pytest.mark.parametrize(
    ('annotation', 'choices', 'label', 'expected'),
    [
        (bool, ['Yes', 'No'], 'No', False),
        (bool, ['Yes', 'No'], 'Yes', True),
        (bool, ['Yes', 'No'], False, False),
        (bool | None, ['Yes', 'No'], 'No', False),
        (Annotated[bool, 'note'], ['true', 'false'], 'false', False),
        (int, ['0', '2'], '0', 0),
        (float, ['0.5', '2'], '0.5', 0.5),
        (Literal[0, 1], ['0', '1'], '0', 0),
        (Literal[True, False], ['True', 'False'], 'False', False),
        (str, ['Yes', 'No'], 'No', 'No'),
        (bool | str, ['Yes', 'No'], 'No', 'No'),
        (Literal['Yes', 'No'], ['Yes', 'No'], 'No', 'No'),
    ],
)
def test_label_becomes_the_declared_type(
    annotation: object, choices: list[str], label: object, expected: object
) -> None:
    """Convert the label before the tool body can test it."""
    got: list[object] = []
    assert _run(_tool(annotation, choices, got), label).status == 'ok'
    assert got == [expected]
    assert type(got[0]) is type(expected)


@pytest.mark.parametrize(('annotation', 'label'), [(bool, 'Reject'), (int, '2.5'), (int, 'two')])
def test_label_without_a_declared_meaning_never_runs_the_tool(
    annotation: object, label: str
) -> None:
    """A boolean has no safe reading of "Reject", so the tool must not run."""
    got: list[object] = []
    assert _run(_tool(annotation, ['Approve', label], got), label).status == 'error'
    assert got == []


def test_unrelated_annotation_does_not_hide_a_boolean_question() -> None:
    """Another argument's type may exist only for type checkers."""

    def record(value: bool, other: object = None) -> None:  # noqa: FBT001
        del value, other

    record.__annotations__['other'] = 'OnlyForTypeCheckers'
    record = depends_on_interrupt('value', _never)(record)
    tool = compile_tool_metadata(ToolMetadata(name='record', target=record))
    (wire,) = _function_tool_spec(tool)['interrupt_dependencies']
    assert wire['response_schema'] == {'type': 'boolean'}
    (dependency,) = record.__maivn_interrupt_dependencies__  # type: ignore[attr-defined]
    assert dependency.input_type == 'boolean'
