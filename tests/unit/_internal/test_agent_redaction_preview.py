"""Agent-level redaction previews cover the system prompt; deployment 503s say why."""

from __future__ import annotations

import asyncio
import json
from typing import cast

import httpx
import pytest

from maivn import Agent, Client, RedactionPreviewResponse, RunOptions
from maivn._internal.errors import MaivnHTTPError
from maivn.messages import RedactedMessage

_FINAL_SSE = (
    'id: 1\nevent: final\n'
    'data: {"event_id":"evt-final","ordinal":"ord-1","type":"final",'
    '"session_id":"ses-approved","root_event_id":"evt-root",'
    '"payload":{"message":{"message_id":"msg-final","role":"assistant",'
    '"content":"done","ts":"2026-10-26T12:00:00Z"},'
    '"assistant_id":"orchestrator_agent","stop_reason":"end_turn"},'
    '"ts":"2026-10-26T12:00:00Z"}\n\n'
)


def _server(invoked: list[list[dict[str, object]]]) -> httpx.MockTransport:
    """Return a transport whose preview endpoint approves exactly the messages sent."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/redaction-previews':
            body = json.loads(request.content)
            prompt = body['prompt']
            approved: list[object] = (
                cast('list[object]', prompt) if isinstance(prompt, list) else [prompt]
            )
            return httpx.Response(
                200,
                json={'preview_id': 'ticket-1', 'inputs': [], 'approved_request': approved},
            )
        if request.url.path == '/v1/invoke':
            invoked.append(json.loads(request.content)['messages'])
            return httpx.Response(202, json={'session_id': 'ses-approved', 'stream_position': 0})
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=_FINAL_SSE
        )

    return httpx.MockTransport(handler)


@pytest.mark.parametrize('asynchronous', [False, True])
def test_agent_preview_includes_system_prompt_so_approved_messages_run(
    *, asynchronous: bool
) -> None:
    """An agent with a system prompt can run the exact copy its own preview approved."""
    invoked: list[list[dict[str, object]]] = []
    client = Client(api_key='test', base_url='https://example.test', transport=_server(invoked))
    agent = Agent(name='intake', client=client, system_prompt='Only report placeholder tags.')
    message = RedactedMessage(content='Email: dana@example.com')

    preview = (
        asyncio.run(agent.apreview_redaction(message))
        if asynchronous
        else agent.preview_redaction(message)
    )
    response = agent.invoke(
        preview.approved_messages(),
        options=RunOptions(redaction_preview_id=preview.preview_id),
    )

    assert response.response == 'done'
    assert [m['role'] for m in invoked[0]] == ['system', 'user']
    assert invoked[0][0]['content'] == 'Only report placeholder tags.'


def test_client_preview_with_agent_system_prompt_explains_the_mismatch() -> None:
    """Previewing on the client, then running an agent with a system prompt, says what to do."""
    client = Client(api_key='test', base_url='https://example.test', transport=_server([]))
    agent = Agent(name='intake', client=client, system_prompt='Only report placeholder tags.')
    preview = client.preview_redaction(RedactedMessage(content='Email: dana@example.com'))

    with pytest.raises(ValueError, match='redaction_preview_mismatch') as caught:
        _ = agent.invoke(
            preview.approved_messages(),
            options=RunOptions(redaction_preview_id=preview.preview_id),
        )
    assert 'preview_redaction' in str(caught.value)
    assert 'system' in str(caught.value)


@pytest.mark.parametrize('operation', ['preview', 'review', 'approve'])
def test_bare_503_on_redaction_endpoints_names_deployment_configuration(operation: str) -> None:
    """A bare 503 explains the vault/tenant-key/custody configuration it comes from."""
    failing_path = {
        'preview': '/v1/redaction-previews',
        'review': '/v1/redaction-previews/review',
        'approve': '/v1/redaction-previews/approve',
    }[operation]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == failing_path:
            return httpx.Response(503, json={'detail': 'Service Unavailable'})
        return httpx.Response(
            200, json={'preview_id': 'ticket-1', 'inputs': [], 'approved_request': None}
        )

    client = Client(
        api_key='test', base_url='https://example.test', transport=httpx.MockTransport(handler)
    )
    preview = RedactionPreviewResponse.model_validate(
        {'preview_id': 'ticket-1', 'inputs': [], 'thread_id': 'thr-1', 'user_id': 'u'}
    )
    calls = {
        'preview': lambda: client.preview_redaction('hello'),
        'review': lambda: client.review_redaction(preview, released_keys=[]),
        'approve': lambda: client.approve_redaction(preview),
    }
    with pytest.raises(MaivnHTTPError) as caught:
        _ = calls[operation]()
    assert caught.value.status_code == 503  # noqa: PLR2004
    text = str(caught.value)
    assert 'vault' in text
    assert 'tenant' in text
    assert 'custody' in text
