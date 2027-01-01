"""Answer an authored detail for the correct customer without granting execution."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import httpx
import pytest
from maivn_contracts.tools import ToolCall

from maivn._internal.client import Client
from maivn._internal.client_stream import (
    SDK_APPROVAL_ARGUMENTS_KEY,
    resolve_canonical_tool_interrupts,
)
from maivn._internal.compat.decorators import depends_on_interrupt
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


_WAIT = f'tool-argument-{uuid4().hex}'
_APPROVAL = f'tool-approval-{uuid4().hex}'
_PROMPT = 'Which account?'
_PRIVATE = 'private input'
_DEFAULT = 'sdk-user'
_USER = 'customer 6'


def _frame(scenario: str) -> StreamEvent:
    call = ToolCall.model_validate(
        {
            'call_id': 'call-file',
            'spec_ref': {'tool_id': 'file', 'namespace': 'sdk', 'version': 'v1'},
            'arguments': {},
            'lineage': {'session_id': 'ses-rt', 'invocation_id': 'inv-rt'},
        }
    )
    field = 'account'
    if scenario == 'filled':
        call = call.model_copy(update={'arguments': {'account': _PRIVATE}})
    if scenario == 'approval':
        field = '__tool_approval__'
    interrupt: dict[str, object] = {
        'kind': 'tool_argument',
        'checkpoint_id': _WAIT,
        'thread_id': 'thread',
        'invocation_id': call.lineage.invocation_id,
        'session_id': call.lineage.session_id,
        'tool_name': 'file',
        'tool_call': call.model_dump(mode='json'),
        'argument_name': field,
        'prompt_source': 'authored',
        'question': _PROMPT,
        'response_schema': {'type': 'string'},
    }
    change: dict[str, tuple[str, object]] = {
        'other-thread': ('thread_id', 'other'),
        'other-session': ('session_id', 'other'),
        'other-invocation': ('invocation_id', 'other'),
        'schema': ('response_schema', {'type': 'boolean'}),
        'prompt': ('question', 'Other question'),
        'source': ('prompt_source', 'agent_generated'),
        'approval-id': ('checkpoint_id', _APPROVAL),
        'approval': ('checkpoint_id', _APPROVAL),
        'legacy': ('checkpoint_id', 'tool-argument-ses-rt-call-file-account'),
    }
    if scenario in change:
        key, value = change[scenario]
        interrupt[key] = value
    payload: dict[str, object] = {'interrupt': interrupt}
    if scenario == 'private':
        payload[SDK_APPROVAL_ARGUMENTS_KEY] = {'account': _PRIVATE}
    return StreamEvent(
        position=0,
        event_type='detail_update' if scenario == 'other-event' else 'interrupt_required',
        data={'payload': payload},
    )


class _Run:
    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.questions: list[str] = []
        self.posts: list[httpx.Request] = []
        self.visible: list[str] = []

    def ask(self, prompt: str) -> str:
        self.questions.append(prompt)
        return 'checking'

    async def post(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(request)
        if self.scenario == 'pending' and len(self.posts) == 1:
            return httpx.Response(
                503,
                json={
                    'code': 'checkpoint_storage_unavailable',
                    'context': {'checkpoint_save_pending': True},
                },
            )
        return httpx.Response(
            202,
            json={
                'session_id': 'other' if self.scenario == 'changed-session' else 'ses-rt',
                'thread_id': 'other' if self.scenario == 'changed-thread' else 'thread',
                'stream_position': 0,
            },
        )

    async def events(self) -> AsyncIterator[StreamEvent]:
        yield _frame(self.scenario)

    async def run(self) -> None:
        @depends_on_interrupt('account', self.ask, prompt=_PROMPT)
        def file(account: str) -> str:
            raise AssertionError(account)

        tool = ToolMetadata(name='file', target=file, metadata={'approval_policy': 'ask'})
        client = Client(
            api_key='local-test',
            base_url='http://testserver',
            private_data_store=None,
            transport=httpx.MockTransport(self.post),
        )
        options = RunOptions(
            thread_id='thread',
            user_id=_DEFAULT if self.scenario == 'default' else _USER,
            session_id='wrong' if self.scenario == 'foreign-session' else 'ses-rt',
            origin='studio' if self.scenario == 'studio' else None,
        )
        async for event in resolve_canonical_tool_interrupts(
            self.events(),
            client=client,
            tools=[tool, tool] if self.scenario == 'duplicate' else [tool],
            options=options,
        ):
            self.visible.append(event.model_dump_json())


def test_repeating_a_delayed_reply_does_not_ask_the_person_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collect once and send only the original customer's covered answer."""
    waits: list[float] = []

    async def delay(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr('maivn._internal.transport.http._sleep', delay)
    run = _Run('pending')
    asyncio.run(run.run())
    original, repeated = run.posts
    assert repeated.content == original.content
    assert original.url == repeated.url
    assert repeated.headers['X-Maivn-User-Id'] == 'customer%206'
    assert run.questions == [_PROMPT]
    assert waits == [1]


@pytest.mark.parametrize('scenario', ['default', 'person', 'legacy'])
def test_detail_response_keeps_the_run_subject_and_a_typed_answer(scenario: str) -> None:
    """The caller name in the body is never used as the customer assertion."""
    run = _Run(scenario)
    asyncio.run(run.run())
    assert run.questions == [_PROMPT]
    (post,) = run.posts
    body = cast('dict[str,object]', json.loads(post.content))
    assert body['answer'] == {'kind': 'free_text', 'value': 'checking'}
    assert 'preview_id' not in body
    assert set(body) == {'answer', 'surface', 'responded_by'}
    assert post.headers.get('X-Maivn-User-Id') == ('customer%206' if scenario == 'person' else None)
    assert post.url.query == (b'user_id=sdk-user' if scenario == 'default' else b'')
    assert '/interrupts/' in post.url.path
    assert post.url.path.endswith('/responses')


@pytest.mark.parametrize(
    'scenario',
    [
        'studio',
        'filled',
        'other-thread',
        'other-session',
        'other-invocation',
        'schema',
        'source',
        'prompt',
        'approval-id',
        'approval',
        'other-event',
        'foreign-session',
        'duplicate',
        'private',
    ],
)
def test_only_the_registered_detail_can_collect_an_answer(scenario: str) -> None:
    """Never show the handler a substituted question or grant approval through a detail."""
    run = _Run(scenario)
    asyncio.run(run.run())
    assert _PRIVATE not in ''.join(run.visible)
    assert not run.questions
    assert not run.posts


@pytest.mark.parametrize('scenario', ['changed-session', 'changed-thread'])
def test_a_detail_must_resume_the_same_work(scenario: str) -> None:
    """Refuse an acceptance for another run."""
    run = _Run(scenario)
    with pytest.raises(ValueError, match='resume'):
        asyncio.run(run.run())
    assert len(run.posts) == 1
