"""A later completion that carries the result is not swallowed by an earlier bare one."""

from __future__ import annotations

from maivn._internal.models import StreamEvent
from maivn.events import normalize_stream


def _complete(position: int, outcome: dict[str, object]) -> StreamEvent:
    payload = {'tool_name': 'lookup', 'assignment_id': 'call-1', 'outcome': outcome}
    return StreamEvent(
        position=position,
        event_type='system_tool_complete',
        data={'type': 'system_tool_complete', 'session_id': 's', 'payload': payload},
    )


def test_a_result_bearing_completion_after_a_bare_one_is_reported() -> None:
    """The bare echo is reported, and the completion with the result still arrives."""
    events = [
        _complete(1, {'call_id': 'call-1', 'status': 'ok'}),
        _complete(2, {'call_id': 'call-1', 'status': 'ok', 'result': {'id': 'r-1'}}),
    ]

    tools = [event.tool for event in normalize_stream(events) if event.tool is not None]

    assert [tool.result for tool in tools if tool.result is not None] == [{'id': 'r-1'}]


def test_a_repeated_result_bearing_completion_is_reported_once() -> None:
    """An echo of a completion that already carried its result stays suppressed."""
    done: dict[str, object] = {'call_id': 'call-1', 'status': 'ok', 'result': {'id': 'r-1'}}
    events = [_complete(1, done), _complete(2, done)]

    tools = [event.tool for event in normalize_stream(events) if event.tool is not None]

    assert len(tools) == 1
