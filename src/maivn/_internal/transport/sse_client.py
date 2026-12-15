"""Parse server-sent events without accumulating an open-ended line or frame."""

from __future__ import annotations

import json
import re
from io import StringIO
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from maivn._internal.models import StreamEvent

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import httpx

DEFAULT_EVENT_NAME = 'message'
EVENT_FIELD_PREFIX = 'event:'
DATA_FIELD_PREFIX = 'data:'
ID_FIELD_PREFIX = 'id:'
_MAX_LINE_BYTES = 8 * 1024 * 1024
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_WIRE_LINE_BREAK = re.compile(r'\r\n?|\n')
# Preserve the decoded line endings accepted by HTTPX's line iterator.
_STREAM_LINE_BREAK = re.compile(r'\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]')

JsonObject: TypeAlias = dict[str, Any]


class SseParseError(ValueError):
    """Raised when an SSE frame cannot be parsed into a stream event."""

    def __init__(self, reason: str) -> None:
        """Build the parse error."""
        super().__init__(reason)


def _utf8_size(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode('utf-8', errors='replace'))


def _check_line_size(size: int) -> None:
    if size > _MAX_LINE_BYTES:
        message = 'SSE line exceeded the size limit'
        raise SseParseError(message)


def _checked_line_size(text: str, existing: int = 0) -> int:
    # Every decoded character uses at least one UTF-8 byte. Reject a large
    # fragment before making a second encoded copy to count non-ASCII bytes.
    _check_line_size(existing + len(text))
    size = existing + _utf8_size(text)
    _check_line_size(size)
    return size


class _Frame:
    def __init__(self) -> None:
        self.size = 0
        self.event_id: int | None = None
        self.event_type = DEFAULT_EVENT_NAME
        self.data = StringIO()
        self._has_data = False

    def add(self, line: str, size: int) -> None:
        if not line or line.startswith(':'):
            return
        # Count one normalized newline per non-comment field line.
        self.size += size + 1
        if self.size > _MAX_FRAME_BYTES:
            message = 'SSE frame exceeded the size limit'
            raise SseParseError(message)
        if line.startswith(ID_FIELD_PREFIX):
            self.event_id = _parse_event_id(line)
        elif line.startswith(EVENT_FIELD_PREFIX):
            self.event_type = line[len(EVENT_FIELD_PREFIX) :].strip() or DEFAULT_EVENT_NAME
        elif line.startswith(DATA_FIELD_PREFIX):
            if self._has_data:
                self.data.write('\n')
            self.data.write(line[len(DATA_FIELD_PREFIX) :].strip())
            self._has_data = True

    def event(self) -> StreamEvent:
        if self.event_id is None:
            message = 'SSE frame is missing an id field'
            raise SseParseError(message)
        return StreamEvent(
            position=self.event_id,
            event_type=self.event_type,
            data=_parse_data(self.data.getvalue()),
        )


def parse_sse_frame(frame: bytes | str) -> StreamEvent:
    """Parse one complete SSE frame into a typed SDK stream event."""
    text = frame.decode('utf-8', errors='replace') if isinstance(frame, bytes) else frame
    parsed = _Frame()
    start = 0
    for end in _WIRE_LINE_BREAK.finditer(text):
        line = text[start : end.start()]
        parsed.add(line, _checked_line_size(line))
        start = end.end()
    line = text[start:]
    parsed.add(line, _checked_line_size(line))
    return parsed.event()


async def iter_sse_events(lines: AsyncIterator[str]) -> AsyncIterator[StreamEvent]:
    """Yield stream events from an async iterator of decoded SSE lines."""

    async def sized_lines() -> AsyncIterator[tuple[str, int]]:
        async for line in lines:
            yield line, _checked_line_size(line)

    async for event in _parse_events(sized_lines()):
        yield event


async def iter_sse_response(response: httpx.Response) -> AsyncIterator[StreamEvent]:
    """Read decoded transport chunks and enforce limits before a line is complete."""
    # Pull each available chunk promptly. Fixed-size text chunks would delay
    # small frames and heartbeats until the chunk reaches its target size.
    async for event in _parse_events(_bounded_lines(response.aiter_text())):
        yield event


async def _bounded_lines(chunks: AsyncIterator[str]) -> AsyncIterator[tuple[str, int]]:
    line = StringIO()
    size = 0
    pending_cr = False
    async for chunk in chunks:
        if not chunk:
            continue
        start = int(pending_cr and chunk.startswith('\n'))
        pending_cr = chunk.endswith('\r')
        for end in _STREAM_LINE_BREAK.finditer(chunk, start):
            part = chunk[start : end.start()]
            size = _checked_line_size(part, size)
            line.write(part)
            yield line.getvalue(), size
            line = StringIO()
            size = 0
            start = end.end()
        part = chunk[start:]
        size = _checked_line_size(part, size)
        line.write(part)
    if size:
        yield line.getvalue(), size


async def _parse_events(lines: AsyncIterator[tuple[str, int]]) -> AsyncIterator[StreamEvent]:
    frame = _Frame()
    async for line, size in lines:
        if line:
            frame.add(line, size)
        elif frame.size:
            event = frame.event()
            frame = _Frame()
            yield event
    if frame.size:
        yield frame.event()


def _parse_event_id(line: str) -> int:
    raw_position = line[len(ID_FIELD_PREFIX) :].strip()
    if raw_position.isascii() and raw_position.isdecimal():
        try:
            return int(raw_position)
        except ValueError:
            pass
    message = 'SSE id field must be a non-negative integer'
    raise SseParseError(message)


def _parse_data(data: str) -> JsonObject:
    if not data:
        return {}
    try:
        value: object = json.loads(data)
    except (ValueError, RecursionError):
        # The decode error can own the original payload. Keep it out of the chain.
        value = None
    if not isinstance(value, dict):
        message = 'SSE data field must contain a JSON object'
        raise SseParseError(message)
    return cast('JsonObject', value)


__all__ = ['SseParseError', 'iter_sse_events', 'iter_sse_response', 'parse_sse_frame']
