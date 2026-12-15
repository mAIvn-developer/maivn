"""Bounded, in-memory event delivery for the SDK-local tool pump."""

from __future__ import annotations

import asyncio
import sys
from collections import deque
from itertools import chain
from typing import TYPE_CHECKING, cast

from maivn._internal.errors import MaivnSDKError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from maivn._internal.models import StreamEvent


_MAX_BUFFERED_EVENTS = 4096
_MAX_BUFFERED_BYTES = 8 * 1024 * 1024
_QUEUE_ENTRY_BYTES = sys.getsizeof((None, 0)) + sys.getsizeof(0)
_END = object()


class _StreamBufferCapacityError(MaivnSDKError):
    """The ordered SDK stream exceeded its in-memory delivery capacity."""

    error_code = 'stream_buffer_capacity_exceeded'

    def __init__(self) -> None:
        """Keep the terminal failure independent of event contents."""
        super().__init__('The SDK stream delivery buffer exceeded its capacity.')


def _buffered_size(event: StreamEvent, limit: int) -> int:
    """Estimate the retained event size, stopping once it cannot fit.

    The transport and local projections produce JSON containers. Count shared
    values again rather than tracking their identities across queued events.
    """
    size = (
        _QUEUE_ENTRY_BYTES
        + sys.getsizeof(event)
        + sys.getsizeof(event.__dict__)
        + sys.getsizeof(event.model_fields_set)
    )
    stack: list[Iterator[object]] = [
        iter(
            (event.position, event.event_type, event.data, event.compat_name, event.compat_payload)
        )
    ]
    while stack and size <= limit:
        value = next(stack[-1], _END)
        if value is _END:
            stack.pop()
            continue
        size += sys.getsizeof(value)
        if isinstance(value, dict):
            stack.append(chain.from_iterable(cast('dict[object, object]', value).items()))
        elif isinstance(value, (list, tuple)):
            stack.append(iter(cast('list[object] | tuple[object, ...]', value)))
    return size


class StreamDelivery:
    """Deliver the admitted FIFO prefix and one out-of-band terminal status."""

    def __init__(self) -> None:
        """Create a single-event-loop buffer shared by transport and local tools."""
        self._events: deque[tuple[StreamEvent, int]] = deque()
        self._bytes = 0
        self._ready = asyncio.Event()
        self._finished = False
        self._failure: BaseException | None = None
        self.overflowed = False

    def offer(self, event: StreamEvent) -> bool:
        """Admit an event without blocking tool callbacks or result submission."""
        if self.overflowed:
            return False
        if len(self._events) < _MAX_BUFFERED_EVENTS:
            available = _MAX_BUFFERED_BYTES - self._bytes
            size = _buffered_size(event, available)
            if size <= available:
                self._events.append((event, size))
                self._bytes += size
                self._ready.set()
                return True
        self.overflowed = True
        self.fail(_StreamBufferCapacityError())
        return False

    def needs_reader_turn(self) -> bool:
        """Give the reader a turn when a dense transport chunk fills the queue."""
        return self._bytes >= _MAX_BUFFERED_BYTES // 2 or (
            len(self._events) >= _MAX_BUFFERED_EVENTS // 2
        )

    def fail(self, failure: BaseException) -> None:
        """Remember the first terminal failure."""
        if self._failure is None:
            self._failure = failure

    def finish(self) -> None:
        """Wake a waiting reader after transport and tool cleanup."""
        self._finished = True
        self._ready.set()

    async def receive(self) -> StreamEvent | None:
        """Take the next event, then propagate the terminal status."""
        while not self._events:
            if self._finished:
                if self._failure is not None:
                    raise self._failure
                return None
            self._ready.clear()
            await self._ready.wait()
        event, size = self._events.popleft()
        self._bytes -= size
        return event
