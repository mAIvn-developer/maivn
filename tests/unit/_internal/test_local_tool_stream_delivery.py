"""Bounded ordered streaming while SDK-local tools run independently."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from contextvars import ContextVar
from typing import TYPE_CHECKING, cast

import pytest

from maivn import Agent, MaivnSDKError
from maivn._internal import stream_delivery
from maivn._internal.client_stream import stream_with_local_tools
from maivn._internal.errors import MaivnHTTPError
from maivn._internal.models import StreamEvent
from maivn._internal.tool_runtime import LocalToolRuntime

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
    from typing import Self

    from maivn._internal.transport.http import HttpJsonClient


_TIMEOUT = 10
_LAYER_COUNT = 500
_SESSION = 'ses-bounded-delivery'
_CAPACITY_ERROR = 'stream_buffer_capacity_exceeded'


class _ToolHttp:
    def __init__(self, post: Callable[[list[str]], Awaitable[None]] | None = None) -> None:
        self._post = post

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
        assert path.endswith('/tools/results')
        if self._post is not None:
            outcomes = cast('list[dict[str, object]]', body['outcomes'])
            await self._post([cast('str', outcome['call_id']) for outcome in outcomes])
        return {}


def _event(
    position: int, event_type: str = 'chunk', payload: dict[str, object] | None = None
) -> StreamEvent:
    return StreamEvent(position=position, event_type=event_type, data={'payload': payload or {}})


def _tool_start(position: int, call_id: str) -> StreamEvent:
    return _event(
        position,
        'system_tool_start',
        {
            'tool_name': 'echo',
            'tool_call': {
                'call_id': call_id,
                'spec_ref': {'tool_id': 'echo', 'namespace': 'sdk', 'version': 'v1'},
                'arguments': {'text': call_id},
                'lineage': {'session_id': _SESSION, 'invocation_id': 'inv-bounded-delivery'},
            },
        },
    )


def _layer_started(position: int) -> StreamEvent:
    return _event(position, 'system_tool_chunk', {'phase': 'started'})


def _stream(
    source: AsyncIterator[StreamEvent],
    agent: Agent,
    http: _ToolHttp,
) -> AsyncGenerator[StreamEvent, None]:
    return cast(
        'AsyncGenerator[StreamEvent, None]',
        stream_with_local_tools(
            events=source,
            tool_runtime=LocalToolRuntime(agent.compile_tools(), private_data=None),
            tool_http=cast('HttpJsonClient', http),
            session_id=_SESSION,
        ),
    )


def test_paused_reader_can_receive_500_acknowledged_layers_in_order() -> None:
    """A paused reader never delays result submission below the default budget."""

    async def exercise() -> None:
        agent = Agent(name='Echo', api_key='mvn_test_key')
        reader_paused = asyncio.Event()
        all_posted = asyncio.Event()
        next_ack: asyncio.Queue[str] = asyncio.Queue(maxsize=1)

        @agent.toolify(name='echo', description='Echo one value.')
        async def echo(text: str) -> str:
            return text

        _ = echo

        async def acknowledge(ids: list[str]) -> None:
            (call_id,) = ids
            next_ack.put_nowait(call_id)

        async def source() -> AsyncIterator[StreamEvent]:
            yield _event(0)
            await reader_paused.wait()
            for index in range(_LAYER_COUNT):
                call_id = f'call-{index}'
                yield _tool_start(index * 2 + 1, call_id)
                yield _layer_started(index * 2 + 2)
                assert await next_ack.get() == call_id
            all_posted.set()

        async with aclosing(_stream(source(), agent, _ToolHttp(acknowledge))) as stream:
            assert (await anext(stream)).position == 0
            reader_paused.set()
            await all_posted.wait()
            received = [(event.position, event.event_type) async for event in stream]

        assert received == [
            event
            for index in range(_LAYER_COUNT)
            for event in (
                (index * 2 + 2, 'system_tool_chunk'),
                (index * 2 + 1, 'system_tool_start'),
                (index * 2 + 1, 'system_tool_complete'),
            )
        ]

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


def test_count_overflow_during_a_stalled_transport_keeps_tool_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local callback may overflow while the server waits for a result."""
    monkeypatch.setattr(stream_delivery, '_MAX_BUFFERED_EVENTS', 2)

    async def exercise() -> None:
        baseline_tasks = asyncio.all_tasks()
        agent = Agent(name='Echo', api_key='mvn_test_key')
        reader_paused = asyncio.Event()
        source_waiting = asyncio.Event()
        source_closed = asyncio.Event()
        posted = asyncio.Event()

        @agent.toolify(name='echo', description='Echo one value.')
        async def echo(text: str) -> str:
            await source_waiting.wait()
            return text

        _ = echo

        async def acknowledge(ids: list[str]) -> None:
            assert ids == ['call-overflow']
            posted.set()

        async def source() -> AsyncIterator[StreamEvent]:
            try:
                yield _event(0)
                await reader_paused.wait()
                yield _tool_start(1, 'call-overflow')
                yield _layer_started(2)
                source_waiting.set()
                await asyncio.Event().wait()
            finally:
                source_closed.set()

        async with aclosing(_stream(source(), agent, _ToolHttp(acknowledge))) as stream:
            assert (await anext(stream)).position == 0
            reader_paused.set()
            await posted.wait()
            await source_closed.wait()
            assert (await anext(stream)).event_type == 'system_tool_chunk'
            assert (await anext(stream)).event_type == 'system_tool_start'
            with pytest.raises(MaivnSDKError) as failure:
                await anext(stream)
            assert failure.value.error_code == _CAPACITY_ERROR
            assert str(failure.value) == 'The SDK stream delivery buffer exceeded its capacity.'
        assert asyncio.all_tasks() == baseline_tasks

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


@pytest.mark.parametrize('use_compat_payload', [False, True])
def test_byte_budget_counts_nested_transport_and_compatibility_payloads(
    monkeypatch: pytest.MonkeyPatch, *, use_compat_payload: bool
) -> None:
    """One oversized event seals admission even when the count budget has space."""
    monkeypatch.setattr(stream_delivery, '_MAX_BUFFERED_BYTES', 8 * 1024)

    async def exercise() -> None:
        baseline_tasks = asyncio.all_tasks()
        agent = Agent(name='Echo', api_key='mvn_test_key')
        reader_paused = asyncio.Event()
        source_closed = asyncio.Event()
        source_context = ContextVar('source_context', default='initial')
        closed_context_values: list[str] = []
        secret = 'synthetic-event-content' * 1500

        async def source() -> AsyncIterator[StreamEvent]:
            token = source_context.set('transport')
            try:
                yield _event(0)
                await reader_paused.wait()
                payload: dict[str, object] = {'nested': [{'text': secret}]}
                yield (
                    StreamEvent(position=1, event_type='chunk', data={}, compat_payload=payload)
                    if use_compat_payload
                    else _event(1, payload=payload)
                )
                pytest.fail('the transport read past the overflow')
            finally:
                try:
                    source_context.reset(token)
                    closed_context_values.append(source_context.get())
                finally:
                    source_closed.set()

        async with aclosing(_stream(source(), agent, _ToolHttp())) as stream:
            assert (await anext(stream)).position == 0
            reader_paused.set()
            await source_closed.wait()
            with pytest.raises(MaivnSDKError) as failure:
                await anext(stream)
            assert failure.value.error_code == _CAPACITY_ERROR
            assert 'synthetic-event-content' not in str(failure.value)
        assert closed_context_values == ['initial']
        assert asyncio.all_tasks() == baseline_tasks

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


def test_close_joins_waiting_transport_running_tool_and_batch_post() -> None:
    """Early reader close cancels all owned work when no result can arrive."""

    async def exercise() -> None:
        baseline_tasks = asyncio.all_tasks()
        agent = Agent(name='Echo', api_key='mvn_test_key')
        source_closed = asyncio.Event()
        tool_started = asyncio.Event()
        tool_stopped = asyncio.Event()
        post_started = asyncio.Event()
        post_stopped = asyncio.Event()
        never = asyncio.Event()

        @agent.toolify(name='echo', description='Echo one value.')
        async def echo(text: str) -> str:
            if text == 'call-waiting':
                tool_started.set()
                try:
                    await never.wait()
                finally:
                    tool_stopped.set()
            return text

        _ = echo

        async def acknowledge(ids: list[str]) -> None:
            assert ids == ['call-posting']
            post_started.set()
            try:
                await never.wait()
            finally:
                post_stopped.set()

        async def source() -> AsyncIterator[StreamEvent]:
            try:
                yield _event(0)
                yield _tool_start(1, 'call-posting')
                yield _layer_started(2)
                yield _tool_start(3, 'call-waiting')
                yield _layer_started(4)
                await never.wait()
            finally:
                source_closed.set()

        async with aclosing(_stream(source(), agent, _ToolHttp(acknowledge))) as stream:
            assert (await anext(stream)).position == 0
            await tool_started.wait()
            await post_started.wait()
        assert source_closed.is_set()
        assert tool_stopped.is_set()
        assert post_stopped.is_set()
        assert asyncio.all_tasks() == baseline_tasks

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


def test_dense_transport_gives_an_active_reader_time_to_drain() -> None:
    """Consecutive frames in a transport chunk need no external scheduling point."""

    async def exercise() -> None:
        agent = Agent(name='Echo', api_key='mvn_test_key')
        expected = list(range(10_000))

        async def source() -> AsyncIterator[StreamEvent]:
            for position in expected:
                yield _event(position)

        async with aclosing(_stream(source(), agent, _ToolHttp())) as stream:
            assert [event.position async for event in stream] == expected

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


def test_first_completed_post_failure_survives_later_delivery_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later buffer failure cannot replace an earlier failed acknowledgement."""
    monkeypatch.setattr(stream_delivery, '_MAX_BUFFERED_BYTES', 16 * 1024)

    async def exercise() -> None:
        agent = Agent(name='Echo', api_key='mvn_test_key')
        reader_paused = asyncio.Event()
        post_failed = asyncio.Event()
        failure = RuntimeError('tool post failed')

        @agent.toolify(name='echo', description='Echo one value.')
        async def echo(text: str) -> str:
            return text

        _ = echo

        async def acknowledge(ids: list[str]) -> None:
            assert ids == ['call-failed']
            asyncio.get_running_loop().call_soon(post_failed.set)
            raise failure

        async def source() -> AsyncIterator[StreamEvent]:
            yield _event(0)
            await reader_paused.wait()
            yield _tool_start(1, 'call-failed')
            yield _layer_started(2)
            await post_failed.wait()
            yield _event(3, payload={'text': 'x' * 32_768})

        async with aclosing(_stream(source(), agent, _ToolHttp(acknowledge))) as stream:
            assert (await anext(stream)).position == 0
            reader_paused.set()
            received = [(await anext(stream)).event_type for _ in range(3)]
            assert received == ['system_tool_chunk', 'system_tool_start', 'system_tool_complete']
            with pytest.raises(RuntimeError) as raised:
                await anext(stream)
            assert raised.value is failure

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))


async def _one_layer(count: int, http: _ToolHttp, idle: asyncio.Event) -> list[str]:
    """Run one layer of `count` calls on a run that then says nothing more by itself."""
    agent = Agent(name='Echo', api_key='mvn_test_key')

    @agent.toolify(name='echo', description='Echo one value.')
    async def echo(text: str) -> str:
        return text

    _ = echo

    async def source() -> AsyncIterator[StreamEvent]:
        for index in range(count):
            yield _tool_start(index + 1, f'call-{index}')
        yield _layer_started(count + 1)
        await idle.wait()
        yield _event(count + 2)

    async with aclosing(_stream(source(), agent, http)) as stream:
        return [event.event_type async for event in stream]


@pytest.mark.parametrize(('count', 'sizes'), [(256, [256]), (257, [256, 1]), (600, [256, 256, 88])])
def test_a_large_layer_is_sent_in_groups_the_platform_takes(count: int, sizes: list[int]) -> None:
    """Every result arrives once and in order, never more than 256 in one request."""
    posted: list[list[str]] = []

    async def exercise() -> list[str]:
        idle = asyncio.Event()

        async def acknowledge(ids: list[str]) -> None:
            posted.append(ids)
            if sum(map(len, posted)) == count:
                idle.set()

        return await _one_layer(count, _ToolHttp(acknowledge), idle)

    received = asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))

    assert [len(ids) for ids in posted] == sizes
    assert [call_id for ids in posted for call_id in ids] == [f'call-{n}' for n in range(count)]
    assert received.count('system_tool_complete') == count


@pytest.mark.parametrize('refused', [1, 2])
def test_a_refused_group_ends_the_stream_at_once(refused: int) -> None:
    """The run would wait for these results until its time limit, so nobody waits with it."""
    posted: list[int] = []

    async def exercise() -> None:
        async def acknowledge(ids: list[str]) -> None:
            posted.append(len(ids))
            if len(posted) == refused:
                raise MaivnHTTPError(status_code=422, reason='refused', code='validation_error')

        await _one_layer(600, _ToolHttp(acknowledge), asyncio.Event())

    with pytest.raises(MaivnHTTPError) as raised:
        asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))

    assert raised.value.code == 'validation_error'
    assert posted == [256] * refused


def test_a_late_group_does_not_hold_back_the_next(caplog: pytest.LogCaptureFixture) -> None:
    """One call that ran out of time says nothing about the results in the other groups."""
    posted: list[int] = []

    async def exercise() -> None:
        idle = asyncio.Event()

        async def acknowledge(ids: list[str]) -> None:
            posted.append(len(ids))
            if len(posted) == 1:
                raise MaivnHTTPError(status_code=404, reason='late', code='unknown_tool_call')
            idle.set()

        await _one_layer(300, _ToolHttp(acknowledge), idle)

    asyncio.run(asyncio.wait_for(exercise(), timeout=_TIMEOUT))

    assert posted == [256, 44]
    assert 'unknown_tool_call' in caplog.text
    assert 'batch_size=256' in caplog.text
    assert 'discarded' not in caplog.text
