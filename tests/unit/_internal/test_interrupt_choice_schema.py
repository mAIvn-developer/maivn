"""Interrupt choices always serialize as a satisfiable string enum (U05-D15).

The brain renders a single choice only as ``{'type': 'string', 'enum': [...]}`` and the
SDK declares ``choices`` as strings, so the schema must say string whatever the argument's
annotation is.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

import pytest

from maivn import Agent, depends_on_interrupt
from maivn._internal import tool_runtime
from maivn._internal.client_stream import _interrupt_dependency_for, interrupt_response
from maivn._internal.compat.tooling import compile_tool_metadata
from maivn._internal.models import ToolMetadata
from maivn._internal.wire import _function_tool_spec  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Callable


def _ask(prompt: str) -> str:
    return prompt


def pick_count(count: int) -> int:
    """Use a numeric answer."""
    return count


def pick_level(level: Literal[1, 2]) -> int:
    """Use a literal numeric answer."""
    return level


def pick_name(name: str) -> str:
    """Use a text answer."""
    return name


@pytest.mark.parametrize(
    ('target', 'arg_name', 'choices'),
    [
        (pick_count, 'count', ['1', '2']),
        (pick_level, 'level', None),
        (pick_name, 'name', ['a', 'b']),
    ],
)
def test_choices_serialize_as_a_string_enum(
    target: Callable[..., object],
    arg_name: str,
    choices: list[str] | None,
) -> None:
    """Numeric and literal annotations no longer pair a numeric type with string values."""
    agent = Agent(name='asker', api_key='test-key', base_url='http://testserver')
    decorated = depends_on_interrupt(arg_name, _ask, prompt='Pick one', choices=choices)(target)
    _ = agent.add_tool(decorated, name='pick')

    (tool,) = agent.compile_tools()
    (dependency,) = _function_tool_spec(tool)['interrupt_dependencies']

    expected = ['1', '2'] if choices is None else choices
    assert dependency['response_schema'] == {'type': 'string', 'enum': expected}


@pytest.mark.parametrize('annotation', ['boolean', 'number', 'text'])
def test_choice_selection_preserves_the_declared_wire_value(
    annotation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected label must arrive unchanged even when the tool expects a scalar."""
    monkeypatch.setattr(tool_runtime, 'get_current_reporter', lambda: None)

    def pick_bool(value: bool) -> bool:  # noqa: FBT001 - exercise an annotated tool.
        return value

    def pick_count(value: int) -> int:
        return value

    def pick_text(value: str) -> str:
        return value

    targets: dict[str, Callable[..., object]] = {
        'boolean': pick_bool,
        'number': pick_count,
        'text': pick_text,
    }
    pick = targets[annotation]
    choices = ['1', '2'] if annotation == 'number' else ['Yes', 'No']
    selected = choices[0]
    decorated = depends_on_interrupt('value', lambda _prompt: selected, choices=choices)(pick)
    tool = compile_tool_metadata(ToolMetadata(name='pick', target=decorated))
    (wire,) = _function_tool_spec(tool)['interrupt_dependencies']
    dependency = _interrupt_dependency_for([tool], tool_name='pick', arg_name='value')
    assert dependency is not None
    assert dependency.input_type == 'choice'
    result = asyncio.run(tool_runtime.collect_interrupt_value(dependency, tool_name='pick'))
    assert result == selected
    assert interrupt_response(result).value in wire['response_schema']['enum']
