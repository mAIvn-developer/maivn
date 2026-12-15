"""Unit tests for copied-and-adapted SSE frame parsing."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx
import pytest

from maivn._internal.transport import sse_client
from maivn._internal.transport.sse_client import (
    SseParseError,
    iter_sse_response,
    parse_sse_frame,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_FINAL_POSITION = 7
_UPDATE_POSITION = 8


def test_parse_sse_frame_reads_id_event_and_json_payload() -> None:
    """A complete SSE frame is parsed into a typed stream event."""
    event = parse_sse_frame(
        f'id: {_FINAL_POSITION}\nevent: final\n'
        'data: {"type":"final","payload":{"ok":true}}\n\n',
    )

    assert event.position == _FINAL_POSITION
    assert event.event_type == 'final'
    assert event.name == 'final'
    assert event.data['type'] == 'final'
    assert event.payload == {'ok': True}


def test_parse_sse_frame_joins_multiline_data() -> None:
    """Multiline SSE data is joined before JSON decoding."""
    event = parse_sse_frame(
        f'id: {_UPDATE_POSITION}\nevent: update\ndata: {{"text":\ndata: "hello"}}\n\n',
    )

    assert event.position == _UPDATE_POSITION
    assert event.event_type == 'update'
    assert event.data == {'text': 'hello'}
    assert event.name == 'update'
    assert event.payload == {'text': 'hello'}


class _StreamingBody(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, gate: asyncio.Event | None = None) -> None:
        self._chunks = chunks
        self._gate = gate

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._gate is not None:
            await self._gate.wait()


def _response(chunks: list[bytes], *, gate: asyncio.Event | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        request=httpx.Request('GET', 'https://events.test'),
        stream=_StreamingBody(chunks, gate=gate),
    )


def test_streaming_sse_accepts_split_crlf_and_utf8_without_waiting_for_more_bytes() -> None:
    """A complete short frame reaches the caller even while transport remains open."""

    async def exercise() -> None:
        gate = asyncio.Event()
        response = _response(
            [
                b': ping\r',
                b'\nid: 5\r',
                b'\nevent: update\r',
                b'\ndata: {"text":"\xc3',
                b'\xa9"}\r',
                b'\n\r\n',
            ],
            gate=gate,
        )
        events = iter_sse_response(response)
        try:
            event = await asyncio.wait_for(anext(events), timeout=1)
            assert (event.position, event.event_type, event.data) == (
                5,
                'update',
                {'text': 'é'},
            )
            waiting = asyncio.ensure_future(anext(events))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        finally:
            gate.set()
            await response.aclose()
        assert response.is_closed

    asyncio.run(exercise())


@pytest.mark.parametrize('offset', [0, -1])
def test_streaming_sse_line_limit_counts_decoded_utf8_at_the_boundary(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """A line exactly at the limit is valid; one extra byte fails before a newline."""
    line = 'data: {"text":"é"}'.encode()
    monkeypatch.setattr(sse_client, '_MAX_LINE_BYTES', len(line) + offset)

    async def exercise() -> None:
        split = line.index(b'\xc3') + 1
        chunks = [b'id: 1\n', line[:split], line[split:]]
        if offset == 0:
            chunks.append(b'\n\n')
        response = _response(chunks, gate=asyncio.Event())
        try:
            events = iter_sse_response(response)
            if offset == 0:
                assert (await asyncio.wait_for(anext(events), timeout=1)).data == {'text': 'é'}
            else:
                with pytest.raises(SseParseError, match=r'^SSE line exceeded the size limit$'):
                    await asyncio.wait_for(anext(events), timeout=1)
        finally:
            await response.aclose()

    asyncio.run(exercise())


@pytest.mark.parametrize('offset', [0, -1])
def test_sse_multiline_frame_limit_counts_normalized_non_comment_bytes(
    monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """CRLF and comments do not drift the exact aggregate frame budget."""
    field_lines = ['id: 1', 'data: {"text":', 'data: "é"}']
    frame_size = sum(len(line.encode()) + 1 for line in field_lines)
    monkeypatch.setattr(sse_client, '_MAX_FRAME_BYTES', frame_size + offset)
    frame = '\r\n'.join([field_lines[0], ': heartbeat', *field_lines[1:], '', ''])
    if offset == 0:
        assert parse_sse_frame(frame).data == {'text': 'é'}
    else:
        with pytest.raises(SseParseError, match=r'^SSE frame exceeded the size limit$'):
            parse_sse_frame(frame)

    async def exercise() -> None:
        response = _response([frame.encode()])
        try:
            events = iter_sse_response(response)
            if offset == 0:
                assert [event.data async for event in events] == [{'text': 'é'}]
            else:
                with pytest.raises(SseParseError, match=r'^SSE frame exceeded the size limit$'):
                    await anext(events)
        finally:
            await response.aclose()

    asyncio.run(exercise())
