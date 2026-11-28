"""Continuing another user's thread surfaces the durable code, not a bare failure."""

from __future__ import annotations

import json
from http import HTTPStatus

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Client, ClientConfig, MaivnHTTPError, MaivnSDKError, RunOptions
from maivn._internal.error_diagnostics import error_action_hint


def _client(error_payload: dict[str, object]) -> Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': 'ses-1', 'stream_position': 0}
            )
        event = {
            'event_id': 'evt-error',
            'ordinal': 'ord-1',
            'type': 'error',
            'session_id': 'ses-1',
            'root_event_id': 'evt-root',
            'payload': error_payload,
            'ts': '2026-07-04T12:00:00Z',
        }
        return httpx.Response(
            HTTPStatus.OK,
            headers={'content-type': 'text/event-stream'},
            content=f'id: 1\nevent: error\ndata: {json.dumps(event)}\n\n',
        )

    return Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )


def test_stream_error_with_only_the_code_explains_the_thread_owner() -> None:
    """A code-only terminal error says the thread belongs to another user."""
    client = _client({'error_code': 'thread_user_mismatch'})
    with pytest.raises(MaivnSDKError) as caught:
        _ = client.invoke('hi', options=RunOptions(thread_id='thr-1', user_id='bob'))
    assert caught.value.error_code == 'thread_user_mismatch'
    assert 'another user' in str(caught.value)
    assert 'invoke failed' not in str(caught.value)


def test_stream_error_message_from_the_server_is_kept() -> None:
    """When the server sends its own message, that message is what the caller sees."""
    client = _client(
        {'error_code': 'thread_user_mismatch', 'message': 'thread belongs to another user'}
    )
    with pytest.raises(MaivnSDKError, match='thread belongs to another user') as caught:
        _ = client.invoke('hi', options=RunOptions(thread_id='thr-1', user_id='bob'))
    assert caught.value.error_code == 'thread_user_mismatch'


def test_http_refusal_keeps_the_code() -> None:
    """A 409 envelope with the code is a MaivnHTTPError carrying it."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            HTTPStatus.CONFLICT,
            json={'detail': 'thread belongs to another user', 'code': 'thread_user_mismatch'},
        )

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )
    with pytest.raises(MaivnHTTPError) as caught:
        _ = client.invoke('hi', options=RunOptions(thread_id='thr-1', user_id='bob'))
    assert caught.value.error_code == 'thread_user_mismatch'
    assert 'thread belongs to another user' in str(caught.value)


def test_action_hint_for_thread_user_mismatch() -> None:
    """The action hint tells the caller to use the owner's user_id or a new thread."""
    hint = error_action_hint('thread_user_mismatch')
    assert 'user_id' in hint
    assert 'new thread' in hint
