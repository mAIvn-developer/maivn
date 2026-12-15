# pyright: reportPrivateUsage=false, reportUnusedFunction=false
"""Transport replay is distinct from a model requesting the same procedure again."""

from __future__ import annotations

import asyncio
import gc
import weakref
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest

from maivn import Agent
from maivn._internal.client import _stream_with_local_tools
from maivn._internal.models import StreamEvent
from maivn._internal.tool_runtime import LocalToolRuntime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from typing import Self


class _StubToolHttp:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
        _ = path, body
        return {}


def _start(call_id: str, block: str) -> StreamEvent:
    return StreamEvent(
        position=1,
        event_type='system_tool_start',
        data={
            'payload': {
                'tool_call': {
                    'call_id': call_id,
                    'spec_ref': {'tool_id': 'put_block', 'namespace': 'sdk', 'version': 'v1'},
                    'arguments': {'block': block},
                    'lineage': {'session_id': 'ses-replay', 'invocation_id': 'inv-replay'},
                }
            },
        },
    )


def _run(
    starts: list[StreamEvent], calls: list[str], *, completed_replay: bool = False
) -> list[StreamEvent]:
    agent = Agent(name='Writer', api_key='mvn_test_key')
    first_completed = asyncio.Event()

    @agent.toolify(name='put_block', description='Place one block.')
    async def put_block(block: str) -> str:
        calls.append(block)
        await asyncio.sleep(0)
        first_completed.set()
        return 'placed'

    async def source() -> AsyncIterator[StreamEvent]:
        for event in starts:
            yield event
            if completed_replay:
                await first_completed.wait()

    async def collect() -> list[StreamEvent]:
        return [
            event
            async for event in _stream_with_local_tools(
                events=source(),
                tool_runtime=LocalToolRuntime(agent.compile_tools(), private_data=None),
                tool_http=cast('Any', _StubToolHttp()),
                session_id='ses-replay',
            )
        ]

    return asyncio.run(collect())


@pytest.mark.parametrize('completed_replay', [False, True])
def test_replayed_start_executes_once_but_distinct_call_executes_again(
    *,
    completed_replay: bool,
) -> None:
    """An in-flight or completed duplicate runs once; a new image call still runs."""
    calls: list[str] = []
    title = _start('title-call', 'title')
    events = _run(
        [title, title, _start('image-call', 'image'), title],
        calls,
        completed_replay=completed_replay,
    )
    assert calls == ['title', 'image']
    assert [
        event.payload['outcome']['call_id']
        for event in events
        if event.event_type == 'system_tool_complete'
    ] == ['title-call', 'image-call']


@pytest.mark.parametrize('fail', [False, True])
def test_completed_batches_release_successes_and_keep_failures_observable(*, fail: bool) -> None:
    """A long-lived stream must retain a failed post but release a successful one."""
    agent = Agent(name='Writer', api_key='mvn_test_key')
    posted = asyncio.Event()
    call_ids = ['call-a', 'call-b', 'call-c']
    retained: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()

    @agent.toolify(name='put_block', description='Place one block.')
    async def put_block(block: str) -> str:
        return block

    class RecordingHttp(_StubToolHttp):
        async def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
            del path, body
            task = asyncio.current_task()
            assert task is not None
            retained.add(task)
            posted.set()
            if fail:
                message = 'fixture post failed'
                raise RuntimeError(message)
            return {}

    async def source() -> AsyncIterator[StreamEvent]:
        for index, call_id in enumerate(call_ids):
            posted.clear()
            yield _start(call_id, 'title')
            yield StreamEvent(
                position=index + 1,
                event_type='system_tool_chunk',
                data={'payload': {'phase': 'started'}},
            )
            await asyncio.wait_for(posted.wait(), timeout=2)
            # Let the task's completion callbacks run before the next layer.
            await asyncio.sleep(0)
            if fail:
                return
            gc.collect()
            assert not retained

    async def collect() -> list[StreamEvent]:
        return [
            event
            async for event in _stream_with_local_tools(
                events=source(),
                tool_runtime=LocalToolRuntime(agent.compile_tools(), private_data=None),
                tool_http=cast('Any', RecordingHttp()),
                session_id='ses-replay',
            )
        ]

    if fail:
        with pytest.raises(RuntimeError, match='fixture post failed'):
            asyncio.run(collect())
    else:
        events = asyncio.run(collect())
        assert [
            event.payload['outcome']['call_id']
            for event in events
            if event.event_type == 'system_tool_complete'
        ] == call_ids


def test_reused_call_identity_with_changed_arguments_fails_closed() -> None:
    """Conflicting transport identities cannot execute a second set of arguments."""
    calls: list[str] = []
    with pytest.raises(ValueError, match='Conflicting SDK tool call identity'):
        _run([_start('same-call', 'title'), _start('same-call', 'conflicting')], calls)
    assert 'conflicting' not in calls


def test_local_completion_records_current_time_instead_of_dispatch_timestamp() -> None:
    """A delayed dispatch must not produce a completion dated before execution."""
    start = _start('timed-call', 'title')
    start.data['ts'] = '2000-01-01T00:00:00+00:00'
    before = datetime.now(UTC)
    events = _run([start], [])
    after = datetime.now(UTC)
    complete = next(event for event in events if event.event_type == 'system_tool_complete')
    recorded = datetime.fromisoformat(str(complete.data['ts']))
    assert before <= recorded <= after
    assert start.data['ts'] == '2000-01-01T00:00:00+00:00'
