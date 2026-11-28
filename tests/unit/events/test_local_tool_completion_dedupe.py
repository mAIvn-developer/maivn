# pyright: reportPrivateUsage=false, reportUnusedFunction=false
"""A local SDK tool completes once in the normalized stream and in telemetry.

The SDK projects its own local completion (without the result) as soon as a local
tool returns, and the server then emits the authoritative completion carrying the
result. Consumers must see exactly one completion per call, carrying the result,
labelled with the tool's real type rather than ``system``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

import pytest

from maivn import Agent
from maivn._internal.client import _stream_with_local_tools
from maivn._internal.models import StreamEvent
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn.events import normalize_stream
from maivn.telemetry import RunTelemetryEvent, register_listener
from maivn.telemetry._registry import publish_stream_event, reset_listeners_for_testing

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from typing_extensions import Self


class _StubToolHttp:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
        _ = path, body
        return {}


def _start(call_id: str) -> StreamEvent:
    return StreamEvent(
        position=1,
        event_type='system_tool_start',
        data={
            'event_id': 'evt-start',
            'type': 'system_tool_start',
            'payload': {
                'stage': 'tool_start',
                'tool_name': 'lookup_order',
                'tool_call': {
                    'call_id': call_id,
                    'spec_ref': {'tool_id': 'lookup_order', 'namespace': 'sdk', 'version': 'v1'},
                    'arguments': {'order_id': 'A-1'},
                    'lineage': {'session_id': 'ses-1', 'invocation_id': 'inv-1'},
                },
            },
        },
    )


def _server_completion(call_id: str) -> StreamEvent:
    return StreamEvent(
        position=2,
        event_type='system_tool_complete',
        data={
            'event_id': 'evt-server-complete',
            'type': 'system_tool_complete',
            'correlation_id': call_id,
            'payload': {
                'stage': 'tool_complete',
                'tool_name': 'lookup_order',
                'outcome': {
                    'call_id': call_id,
                    'status': 'ok',
                    'result': {'status': 'shipped'},
                    'duration_ms': 3,
                },
            },
        },
    )


def _local_run_events(call_id: str = 'call-1') -> list[StreamEvent]:
    """Run one real local tool through the SDK pump, then append the server echo."""
    agent = Agent(name='Orders', api_key='mvn_test_key')

    @agent.toolify(name='lookup_order', description='Look up an order.')
    def lookup_order(order_id: str) -> dict[str, str]:
        return {'order_id': order_id, 'status': 'shipped'}

    async def source() -> AsyncIterator[StreamEvent]:
        yield _start(call_id)

    async def collect() -> list[StreamEvent]:
        return [
            event
            async for event in _stream_with_local_tools(
                events=source(),
                tool_runtime=LocalToolRuntime(agent.compile_tools(), private_data=None),
                tool_http=cast('Any', _StubToolHttp()),
                session_id='ses-1',
            )
        ]

    local_events = asyncio.run(collect())
    # Guard the premise: the pump really projects its own local completion.
    assert [event.event_type for event in local_events] == [
        'system_tool_start',
        'system_tool_complete',
    ]
    return [*local_events, _server_completion(call_id)]


def test_local_tool_emits_one_completion_carrying_the_result() -> None:
    """V23: one ``completed`` tool event per call, with the server's result."""
    tool_events = [
        event for event in normalize_stream(_local_run_events()) if event.tool is not None
    ]

    assert [event.tool.status for event in tool_events if event.tool] == [
        'executing',
        'completed',
    ]
    completion = tool_events[-1].tool
    assert completion is not None
    assert completion.result == {'status': 'shipped'}


def test_local_user_function_is_labelled_func_not_system() -> None:
    """V31: a plain Python tool keeps its ``func`` type on completion."""
    tool_events = [
        event for event in normalize_stream(_local_run_events()) if event.tool is not None
    ]

    assert {event.tool.type for event in tool_events if event.tool} == {'func'}


def test_completion_without_a_seen_start_uses_the_scope_tool_metadata() -> None:
    """A completion whose start was not observed still resolves a known local tool."""
    events = list(
        normalize_stream(
            [_server_completion('call-9')],
            tool_metadata_map={'lookup_order': {'tool_type': 'func'}},
        )
    )

    assert len(events) == 1
    assert events[0].tool is not None
    assert events[0].tool.type == 'func'


def test_repeated_server_completion_for_one_call_is_dropped() -> None:
    """A replayed terminal event for an already-completed call is not re-emitted."""
    events = list(normalize_stream([_server_completion('call-2'), _server_completion('call-2')]))

    assert len(events) == 1


def test_telemetry_reports_one_completion_per_local_tool() -> None:
    """V30: listeners see one ``system_tool_complete`` per local tool call."""
    reset_listeners_for_testing()
    seen: list[RunTelemetryEvent] = []
    try:
        with register_listener(seen.append):
            for event in _local_run_events():
                publish_stream_event(event)
    finally:
        reset_listeners_for_testing()

    completions = [event for event in seen if event.event_name == 'system_tool_complete']
    assert len(completions) == 1
    assert completions[0].tool_call is not None
    assert completions[0].tool_call.call_id == 'call-1'


def test_cycle_marker_normalizes_to_an_enrichment_not_a_tool_event() -> None:
    """V15: the server's cycle boundary passes through as a cycle enrichment."""
    marker = StreamEvent(
        position=3,
        event_type='system_tool_chunk',
        data={
            'event_id': 'evt-cycle',
            'type': 'system_tool_chunk',
            'payload': {
                'stage': 'cycle',
                'phase': 'cycle_started',
                'turn_index': 4,
                'cycle': 2,
                'max_cycles': 3,
            },
        },
    )

    events = list(normalize_stream([marker]))

    assert len(events) == 1
    event = events[0]
    assert event.event_name == 'enrichment'
    assert event.tool is None
    assert event.enrichment is not None
    assert event.enrichment.phase == 'cycle_started'
    assert event.enrichment.message == 'Cycle 2/3'
    assert event.enrichment.reevaluate == {'cycle': 2, 'max_cycles': 3, 'turn_index': 4}


@pytest.mark.parametrize(
    ('counters', 'message'),
    [({}, 'Cycle'), ({'cycle': 2}, 'Cycle 2'), ({'cycle': True, 'max_cycles': 3}, 'Cycle')],
)
def test_cycle_marker_message_names_only_the_counters_it_has(
    counters: dict[str, object], message: str
) -> None:
    """A marker without a cycle, or without a limit, still projects a readable boundary."""
    marker = StreamEvent(
        position=3,
        event_type='system_tool_chunk',
        data={
            'event_id': 'evt-cycle',
            'type': 'system_tool_chunk',
            'payload': {'stage': 'cycle', **counters},
        },
    )

    (event,) = list(normalize_stream([marker]))

    assert event.event_name == 'enrichment'
    assert event.enrichment is not None
    assert event.enrichment.phase == 'cycle_started'
    assert event.enrichment.message == message
