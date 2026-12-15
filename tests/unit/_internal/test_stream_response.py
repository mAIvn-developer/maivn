"""Behavior and retention checks for result-only streams."""

from __future__ import annotations

import asyncio
import gc
import weakref
from typing import TYPE_CHECKING

import pytest

from maivn import MaivnSDKError, StreamEvent
from maivn._internal.compat.invocation import response_from_stream_events
from maivn._internal.stream_response import response_from_async_events

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator


class _Payload:
    """A weak-referenceable stand-in for a transient tool payload."""


def _events() -> Iterator[StreamEvent]:
    marker = _Payload()
    previous = weakref.ref(marker)
    yield StreamEvent(position=8, event_type='assignment_received', data={'item': marker})
    del marker
    yield StreamEvent(position=10, event_type='final', data={'content': 'initial'})
    yield StreamEvent(position=11, event_type='progress', data={})
    gc.collect()
    assert previous() is None, 'intermediate payloads must be released before stream completion'
    yield StreamEvent(position=13, event_type='session.completed', data={'content': 'done'})
    yield StreamEvent(position=13, event_type='error', data={'parent_session_id': 'root'})


def test_response_releases_bodies_but_preserves_order_and_duplicate_positions() -> None:
    """Sync and async projections use the last root terminal even with late child traffic."""

    async def source() -> AsyncIterator[StreamEvent]:
        for event in _events():
            yield event

    sync = response_from_stream_events(_events())
    assert sync == asyncio.run(response_from_async_events(source()))
    assert sync.response == 'done'
    assert sync.event_positions == [8, 10, 11, 13, 13]


def test_repeated_failure_uses_the_last_coded_root_tool_failure() -> None:
    """Later unclassified or child tool errors cannot erase the actionable root code."""

    def failure(position: int, code: str | None, parent: str | None = None) -> StreamEvent:
        return StreamEvent(
            position=position,
            event_type='system_tool_error',
            data={'parent_session_id': parent, 'payload': {'outcome': {'error': {'code': code}}}},
        )

    events = [
        failure(1, 'first'),
        failure(2, 'retry_reason'),
        failure(3, None),
        failure(4, 'nested', 'root'),
        StreamEvent(position=5, event_type='error', data={'error_code': 'tool_repeated_failure'}),
        StreamEvent(position=6, event_type='final', data={'parent_session_id': 'root'}),
    ]
    with pytest.raises(MaivnSDKError, match=r'^retry_reason$'):
        response_from_stream_events(iter(events))


def test_late_stream_failure_wins_and_closes_the_owned_iterator() -> None:
    """Never treat a transport failure after a root event as a successful final result."""

    class BrokenStream:
        closed = False
        sent = False

        def __aiter__(self) -> BrokenStream:
            return self

        async def __anext__(self) -> StreamEvent:
            if self.sent:
                message = 'transport failed'
                raise OSError(message)
            self.sent = True
            return StreamEvent(position=0, event_type='final', data={'content': 'partial'})

        async def aclose(self) -> None:
            self.closed = True

    source = BrokenStream()
    with pytest.raises(OSError, match='transport failed'):
        asyncio.run(response_from_async_events(source))
    assert source.closed
