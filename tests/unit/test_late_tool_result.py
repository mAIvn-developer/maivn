"""A tool result posted after the run moved on does not cost the caller the answer."""

from __future__ import annotations

from http import HTTPStatus

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig
from maivn._internal.errors import MaivnHTTPError
from tests.unit.test_agent_swarm import (
    _tool_request_sse_response,  # pyright: ignore[reportPrivateUsage]
)


def _agent(status: int, code: str) -> Agent:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED,
                json={'session_id': 'ses-tool-execution', 'stream_position': 0},
            )
        if request.url.path.endswith('/events'):
            return _tool_request_sse_response()
        assert request.url.path.endswith('/tools/results')
        return httpx.Response(status, json={'detail': 'late result', 'code': code})

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )
    agent = Agent(name='slow-tool-agent', client=client)

    @agent.toolify(name='lookup_account', description='Lookup one account.')
    def lookup_account(question: str) -> dict[str, str]:
        return {'answer': question}

    _ = lookup_account
    return agent


@pytest.mark.parametrize(
    ('status', 'code'),
    [(HTTPStatus.CONFLICT, 'invoke_not_running'), (HTTPStatus.NOT_FOUND, 'unknown_tool_call')],
)
def test_late_tool_result_rejection_is_benign(
    status: int, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    """409 invoke_not_running / 404 unknown_tool_call are logged; the answer still returns."""
    with caplog.at_level('WARNING', logger='maivn'):
        response = _agent(status, code).invoke('hello')

    assert response.response == 'Account is active.'
    assert any(code in record.getMessage() for record in caplog.records)


def test_other_tool_result_failures_still_raise() -> None:
    """Only the late-result codes are benign; other rejections still fail the call."""
    with pytest.raises(MaivnHTTPError) as caught:
        _ = _agent(HTTPStatus.CONFLICT, 'something_else').invoke('hello')
    assert caught.value.code == 'something_else'
