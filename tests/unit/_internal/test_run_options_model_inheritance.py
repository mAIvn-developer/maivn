"""Per-call RunOptions keep the agent's model unless the caller chose one (U05-D13)."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, cast

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig, RunOptions

JsonObject = dict[str, Any]


def _final_sse() -> httpx.Response:
    event: JsonObject = {
        'event_id': 'evt-final',
        'ordinal': 'ord-1',
        'type': 'final',
        'session_id': 'ses-opt',
        'root_event_id': 'evt-root',
        'payload': {
            'message': {
                'message_id': 'msg-final',
                'role': 'assistant',
                'content': 'done',
                'ts': '2026-07-04T12:00:00Z',
            },
            'usage': {},
            'tool_calls': {'count': 0, 'names': []},
        },
        'ts': '2026-07-04T12:00:00Z',
    }
    return httpx.Response(
        HTTPStatus.OK,
        headers={'content-type': 'text/event-stream'},
        content=f'id: 1\nevent: final\ndata: {json.dumps(event)}\n\n',
    )


def _sent_model(agent_model: str | None, options: RunOptions) -> tuple[str, object]:
    """Return the invoke request's ``model`` and ``run_config.model_directive``."""
    bodies: list[JsonObject] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            bodies.append(cast('JsonObject', json.loads(request.content)))
            return httpx.Response(
                HTTPStatus.ACCEPTED,
                json={'session_id': 'ses-opt', 'stream_position': 0},
            )
        return _final_sse()

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )
    if agent_model is None:
        client.invoke('hello', options=options)
    else:
        Agent(name='opts', client=client, model=agent_model).invoke('hello', options=options)
    (body,) = bodies
    return body['model'], body['run_config'].get('model_directive')


@pytest.mark.parametrize(
    ('agent_model', 'expected'),
    [
        ('fast', ('auto', 'fast')),
        ('vendor/exact-model', ('vendor/exact-model', 'force')),
    ],
)
def test_options_without_a_model_keep_the_agent_model(
    agent_model: str,
    expected: tuple[str, object],
) -> None:
    """Options set only for a thread inherit the agent's tier or exact model id."""
    assert _sent_model(agent_model, RunOptions(thread_id='thr-1')) == expected


def test_an_explicit_auto_model_overrides_the_agent_tier() -> None:
    """A caller who writes model='auto' gets automatic routing, not the agent's tier."""
    assert _sent_model('fast', RunOptions(model='auto')) == ('auto', None)


def test_an_explicit_directive_overrides_the_agent_model() -> None:
    """A caller-set directive wins over an agent's exact model id."""
    assert _sent_model('vendor/exact-model', RunOptions(model_directive='max')) == (
        'auto',
        'max',
    )


def test_an_explicit_exact_model_overrides_the_agent_tier() -> None:
    """A caller-set exact model id is sent unchanged, exactly as the caller's options say."""
    assert _sent_model('fast', RunOptions(model='vendor/other-model')) == (
        'vendor/other-model',
        'force',
    )


def test_client_exact_model_requires_a_forced_response_route() -> None:
    """A model name alone is an Auto hint to older servers. Send an explicit pin."""
    options = RunOptions(model='vendor/review-model', reasoning='max', max_cycles=1)
    assert _sent_model(None, options) == ('vendor/review-model', 'force')
    assert options.model_directive is None


@pytest.mark.parametrize('tier', ['auto', 'fast', 'balanced', 'max', 'ultra'])
def test_client_named_tiers_are_not_forced_ids(tier: str) -> None:
    """The service continues to interpret plain tier names."""
    assert _sent_model(None, RunOptions(model=tier)) == (tier, None)


def test_client_explicit_directive_takes_priority_over_model_name() -> None:
    """Keep explicit automatic routing for callers that supply a default model too."""
    options = RunOptions(model='vendor/default', model_directive='auto')
    assert _sent_model(None, options) == ('vendor/default', 'auto')
