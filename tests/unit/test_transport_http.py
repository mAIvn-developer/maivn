"""HTTP transport connection-pool behavior."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx
import pytest

from maivn._internal.errors import MaivnHTTPError
from maivn._internal.transport.http import HttpJsonClient, close_stream_response
from maivn._internal.transport.leases import LoopLocalTransport

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class _CountingHttpJsonClient(HttpJsonClient):
    """HTTP client exposing how many connection pools it creates."""

    created_clients: int = 0

    def _client(self) -> httpx.AsyncClient:
        self.created_clients += 1
        return super()._client()


def test_bounded_context_reuses_one_async_client() -> None:
    """Concurrent tool-result posts share one invocation-scoped connection pool."""
    client = _CountingHttpJsonClient(
        base_url='http://testserver',
        api_key='test-key',
        timeout_seconds=1,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(HTTPStatus.ACCEPTED, json={'accepted': True}),
        ),
    )

    async def exercise() -> None:
        async with client:
            await asyncio.gather(
                client.post('/one', {'value': 1}),
                client.post('/two', {'value': 2}),
            )

    asyncio.run(exercise())

    assert client.created_clients == 1


def test_bounded_context_reuses_one_client_for_all_nonstreaming_verbs() -> None:
    """Client reuse preserves method, authentication, headers, query, and timeout."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get('Accept') == 'application/octet-stream':
            return httpx.Response(HTTPStatus.OK, content=b'bytes')
        return httpx.Response(HTTPStatus.OK, json={'ok': True})

    client = _CountingHttpJsonClient(
        base_url='http://testserver',
        api_key='test-key',
        timeout_seconds=2,
        transport=httpx.MockTransport(handle),
    )

    async def exercise() -> None:
        async with client:
            assert await client.get('/one', params={'after': 0}, headers={'X-Trace': 'yes'}) == {
                'ok': True
            }
            assert await client.patch('/two', {'value': 1}) == {'ok': True}
            assert await client.delete('/three') == {'ok': True}
            assert (await client.get_bytes('/four')).content == b'bytes'
            assert await client.post('/five', {'value': 2}) == {'ok': True}

    asyncio.run(exercise())
    assert client.created_clients == 1
    assert [request.method for request in seen] == ['GET', 'PATCH', 'DELETE', 'GET', 'POST']
    assert seen[0].url.params['after'] == '0'
    assert seen[0].headers['X-Trace'] == 'yes'
    assert seen[3].headers['Accept'] == 'application/octet-stream'
    assert all(request.headers['Authorization'] == 'Bearer test-key' for request in seen)
    assert all(
        request.extensions['timeout'] == {'connect': 2, 'read': 2, 'write': 2, 'pool': 2}
        for request in seen
    )


def test_bounded_context_only_reuses_its_client_on_the_owning_loop() -> None:
    """Other loops keep their own request-scoped clients during a bounded context."""

    class LoopBoundTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.loop = asyncio.get_running_loop()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            del request
            assert asyncio.get_running_loop() is self.loop
            return httpx.Response(HTTPStatus.OK, json={'ok': True})

    client = _CountingHttpJsonClient(
        base_url='http://testserver',
        api_key='test-key',
        timeout_seconds=1,
        transport=LoopLocalTransport(LoopBoundTransport),
    )

    async def other_loop() -> None:
        assert await client.get('/other') == {'ok': True}
        assert await client.post('/other', {}) == {'ok': True}

    async def exercise() -> None:
        async with client:
            assert await client.get('/owner') == {'ok': True}
            await asyncio.to_thread(lambda: asyncio.run(other_loop()))
            assert await client.get('/owner') == {'ok': True}

    asyncio.run(exercise())
    expected_clients = 3  # One bounded client and one for each request on the other loop.
    assert client.created_clients == expected_clients


class _CloseFailureBody(httpx.AsyncByteStream):
    def __init__(self, *, pause_on_close: bool) -> None:
        self._pause_on_close = pause_on_close
        self.closing = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'id: 1\n\n'

    async def aclose(self) -> None:
        self.closing.set()
        if self._pause_on_close:
            await asyncio.Event().wait()
        message = 'response close failed'
        raise OSError(message)


class _CloseFailureTransport(httpx.AsyncBaseTransport):
    def __init__(self, body: _CloseFailureBody) -> None:
        self.body = body
        self.closes = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == '/events':
            return httpx.Response(HTTPStatus.OK, stream=self.body)
        if request.url.path == '/error':
            return httpx.Response(HTTPStatus.BAD_REQUEST, stream=self.body)
        return httpx.Response(HTTPStatus.OK, json={'ok': True})

    async def aclose(self) -> None:
        self.closes += 1


@pytest.mark.parametrize('cancel_close', [False, True])
def test_response_close_failure_or_cancellation_releases_its_transport_lease(
    *, cancel_close: bool
) -> None:
    """A response close problem cannot keep the injected pool bound to its old loop."""
    body = _CloseFailureBody(pause_on_close=cancel_close)
    transport = _CloseFailureTransport(body)
    client = HttpJsonClient(
        base_url='http://testserver', api_key='test-key', timeout_seconds=1, transport=transport
    )

    async def exercise() -> None:
        response = await client.stream('/events')
        if cancel_close:
            closing = asyncio.create_task(close_stream_response(response))
            await body.closing.wait()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
        else:
            with pytest.raises(OSError, match='response close failed'):
                await close_stream_response(response)

    asyncio.run(exercise())
    assert transport.closes == 1
    assert asyncio.run(asyncio.wait_for(client.get('/later'), timeout=1)) == {'ok': True}


def test_stream_open_status_has_priority_over_cleanup_failure() -> None:
    """A broken response close cannot replace the already known HTTP status."""
    transport = _CloseFailureTransport(_CloseFailureBody(pause_on_close=False))
    client = HttpJsonClient(
        base_url='http://testserver', api_key='test-key', timeout_seconds=1, transport=transport
    )

    with pytest.raises(MaivnHTTPError) as failure:
        asyncio.run(client.stream('/error'))
    assert failure.value.status_code == HTTPStatus.BAD_REQUEST
    assert transport.closes == 1
