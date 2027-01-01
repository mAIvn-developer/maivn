"""A tool result reaches the server that continues the run, also during an update."""

from __future__ import annotations

from http import HTTPStatus

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig
from maivn._internal import client_stream
from maivn._internal.errors import MaivnHTTPError
from tests.unit.test_agent_swarm import (
    _tool_request_sse_response,  # pyright: ignore[reportPrivateUsage]
)


def _agent(refusals: int | None, posts: list[bytes], calls: list[str]) -> Agent:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED,
                json={'session_id': 'ses-tool-execution', 'stream_position': 0},
            )
        if request.url.path.endswith('/events'):
            return _tool_request_sse_response()
        assert request.url.path.endswith('/tools/results')
        posts.append(request.content)
        if refusals is None or len(posts) <= refusals:
            return httpx.Response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                json={'detail': 'another server has this run', 'code': 'run_on_another_server'},
            )
        return httpx.Response(HTTPStatus.ACCEPTED, json={'accepted': True})

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )
    agent = Agent(name='moved-run-agent', client=client)

    @agent.toolify(name='lookup_account', description='Lookup one account.')
    def lookup_account(question: str) -> dict[str, str]:
        calls.append(question)
        return {'answer': question}

    _ = lookup_account
    return agent


def test_the_same_result_is_sent_again_without_running_the_tool_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two refusals cost nothing: one execution and one unchanged result."""
    monkeypatch.setattr(client_stream, '_MOVED_RUN_DELAY_SECONDS', 0.001)
    posts: list[bytes] = []
    calls: list[str] = []
    response = _agent(2, posts, calls).invoke('hello')
    assert response.response == 'Account is active.'
    assert len(posts) == len(('refused', 'refused', 'accepted'))
    assert len(set(posts)) == 1
    assert len(calls) == 1


def test_a_run_that_is_never_found_ends_with_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait has a limit, and the caller then sees why the result was not taken."""
    monkeypatch.setattr(client_stream, '_MOVED_RUN_DELAY_SECONDS', 0.001)
    monkeypatch.setattr(client_stream, '_MOVED_RUN_LIMIT_SECONDS', 0.02)
    posts: list[bytes] = []
    calls: list[str] = []
    with pytest.raises(MaivnHTTPError) as caught:
        _ = _agent(None, posts, calls).invoke('hello')
    assert caught.value.code == 'run_on_another_server'
    assert len(posts) > 1
    assert len(calls) == 1
