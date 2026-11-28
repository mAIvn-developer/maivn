"""A scope's own system prompt is resent every invoke and stored once per thread.

The platform keeps a system message marked ``system_prompt_scope='turn'`` in the
run's checkpoint (so the model sees it and time travel restores it) but leaves it
out of the thread's durable history. Without the mark, every invoke turn on a
thread stored another copy of the same prompt.
"""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import cast

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig, Swarm
from maivn.messages import SystemMessage

_TURN = {'system_prompt_scope': 'turn'}


def _final(session_id: str) -> httpx.Response:
    payload = {
        'event_id': 'evt-final',
        'ordinal': 'ord-final',
        'type': 'final',
        'session_id': session_id,
        'root_event_id': 'evt-root',
        'payload': {
            'message': {
                'message_id': 'msg-final',
                'role': 'assistant',
                'content': 'done',
                'ts': '2026-09-16T12:00:00Z',
            },
            'usage': {'input_tokens': 1, 'output_tokens': 1},
        },
        'ts': '2026-09-16T12:00:00Z',
    }
    return httpx.Response(
        HTTPStatus.OK,
        headers={'content-type': 'text/event-stream'},
        content=f'id: 1\nevent: final\ndata: {json.dumps(payload)}\n\n',
    )


def _recording_client(bodies: list[dict[str, object]]) -> Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == 'POST' and request.url.path in {'/v1/invoke', '/v1/threads'}:
            bodies.append(cast('dict[str, object]', json.loads(request.content)))
            accepted: dict[str, object] = {'session_id': 'ses-sys', 'stream_position': 0}
            if request.url.path == '/v1/threads':
                accepted['thread_id'] = 'thr-sys'
            return httpx.Response(HTTPStatus.ACCEPTED, json=accepted)
        return _final('ses-sys')

    return Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
    )


def _messages(body: dict[str, object]) -> list[dict[str, object]]:
    return cast('list[dict[str, object]]', body['messages'])


@pytest.mark.parametrize('scope_type', [Agent, Swarm])
def test_thread_sends_mark_the_scope_prompt_turn_scoped_every_turn(
    scope_type: type[Agent | Swarm],
) -> None:
    """Each send still carries the prompt, marked so the thread stores it once."""
    bodies: list[dict[str, object]] = []
    scope = scope_type(
        name='sys-scope', client=_recording_client(bodies), system_prompt='Be brief.'
    )
    thread = scope.thread('thr-sys')

    thread.send('first')
    thread.send('second')
    list(thread.stream('third'))

    expected_turns = 3
    assert len(bodies) == expected_turns
    for body in bodies:
        system, user = _messages(body)
        assert system['role'] == 'system'
        assert system['content'] == 'Be brief.'
        assert system['metadata'] == _TURN
        assert user['role'] == 'user'


@pytest.mark.parametrize('scope_type', [Agent, Swarm])
def test_thread_start_keeps_the_prompt_durable_for_message_continuations(
    scope_type: type[Agent | Swarm],
) -> None:
    """post_thread_message sends only a user message, so start_thread stores the prompt."""
    bodies: list[dict[str, object]] = []
    scope = scope_type(
        name='sys-scope', client=_recording_client(bodies), system_prompt='Be brief.'
    )

    scope.start_thread('hello')

    system, _user = _messages(bodies[0])
    assert system['role'] == 'system'
    assert 'metadata' not in system


def test_caller_system_messages_and_prompt_metadata_are_not_rewritten() -> None:
    """Only the scope's own prompt is marked; a caller's explicit scope wins."""
    bodies: list[dict[str, object]] = []
    client = _recording_client(bodies)
    agent = Agent(
        name='sys-own',
        client=client,
        system_prompt=SystemMessage(
            content='Keep me.', metadata={'source': 'app', 'system_prompt_scope': 'conversation'}
        ),
    )
    agent.invoke('hi')
    Agent(name='sys-caller', client=client, system_prompt='Ignored.').invoke(
        [SystemMessage(content='Caller rules.'), 'hi']
    )

    own_system = _messages(bodies[0])[0]
    assert own_system['metadata'] == {'source': 'app', 'system_prompt_scope': 'conversation'}
    caller_system = _messages(bodies[1])[0]
    assert caller_system['content'] == 'Caller rules.'
    assert 'metadata' not in caller_system
