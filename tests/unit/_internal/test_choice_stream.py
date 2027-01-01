# pyright: reportPrivateUsage=false
"""The private SDK review, selected label and question receipt must travel together."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from typing import TYPE_CHECKING, Never, cast
from uuid import uuid4

import httpx
import pytest
from maivn_contracts.runtime import SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall

from maivn._internal.client import Client
from maivn._internal.client_stream import (
    SDK_APPROVAL_ARGUMENTS_KEY,
    resolve_canonical_tool_interrupts,
)
from maivn._internal.compat.decorators import depends_on_interrupt
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

from maivn._internal.own_vault import OwnVault
from maivn._internal.tool_runtime import LocalToolRuntime

_RECEIPT = str(uuid4())
_WAIT = f'tool-choice-{uuid4()}'
_BODY = 'finished private note'
_ARGUMENTS = {'body': _BODY, 'decision': 'Send'}


def _offer(change: str = '') -> StreamEvent:
    call = ToolCall.model_validate(_start('send', {}).payload['tool_call'])
    interrupt: dict[str, object] = {
        'kind': 'tool_argument',
        'checkpoint_id': _WAIT,
        'session_id': call.lineage.session_id,
        'invocation_id': call.lineage.invocation_id,
        'thread_id': 'thread',
        'tool_name': 'send',
        'argument_name': 'decision',
        'question': 'Send the note?',
        'prompt_source': 'authored',
        'response_schema': {'type': 'string', 'enum': ['Send', 'Cancel']},
        'tool_call': call.model_dump(mode='json'),
    }
    offer: dict[str, object] = {
        'version': 1,
        'preview_id': _RECEIPT,
        'approval_choice': 'Send',
        'arguments': dict(_ARGUMENTS),
    }
    changes = {
        'other': ('session_id', 'other-session'),
        'invocation': ('invocation_id', 'other-invocation'),
        'thread': ('thread_id', 'another-thread'),
        'legacy': ('checkpoint_id', 'tool-argument-ses-rt-call-send-decision'),
    }
    if change in changes:
        field, replacement = changes[change]
        interrupt[field] = replacement
    elif change == 'choice':
        offer['approval_choice'] = 'Cancel'
    elif change == 'schema':
        interrupt['response_schema'] = {'type': 'string', 'enum': ['Send', 'Other']}
    elif change == 'filled':
        interrupt['tool_call'] = call.model_copy(update={'arguments': dict(_ARGUMENTS)}).model_dump(
            mode='json'
        )
    elif change == 'version':
        offer['version'] = True
    elif change == 'proof':
        offer['preview_id'] = 'unclear'
    elif change == 'value':
        offer['arguments'] = {**_ARGUMENTS, 'decision': 'Cancel'}
    payload: dict[str, object] = {'interrupt': interrupt}
    if change != 'absent':
        payload[SDK_APPROVAL_ARGUMENTS_KEY] = offer
    return StreamEvent(position=0, event_type='interrupt_required', data={'payload': payload})


class _Runtime:
    documents = None

    def __init__(self, selection: str | None) -> None:
        self.selection = selection
        self.views: list[ToolCall] = []
        self.withdrawn: list[ToolCall] = []

    async def review_choice(self, tool_call: ToolCall, *, argument_name: str) -> str | None:
        assert argument_name == 'decision'
        self.views.append(tool_call)
        return self.selection

    def withdraw_choice(self, tool_call: ToolCall) -> None:
        self.withdrawn.append(tool_call)


class _Server:
    def __init__(self, *, fail: bool = False) -> None:
        self.posts: list[dict[str, object]] = []
        self.fail = fail

    def for_user(self, user_id: str) -> _Server:
        assert user_id == 'person'
        return self

    async def post_run_start(
        self, path: str, payload: Mapping[str, object], *, saved_answer: bool = False
    ) -> dict[str, object]:
        assert saved_answer is True
        return self.receive(path, payload)

    def receive(self, path: str, payload: Mapping[str, object]) -> dict[str, object]:
        """Record the answer without the client's internal retry flag."""
        assert 'saved_answer' not in payload
        assert _WAIT in path
        self.posts.append(dict(payload))
        if self.fail:
            message = 'response unavailable'
            raise RuntimeError(message)
        return {'thread_id': 'thread', 'session_id': 'ses-rt', 'stream_position': 0}


def _resolve(
    monkeypatch: pytest.MonkeyPatch,
    runtime: _Runtime,
    server: _Server,
    *,
    change: str = '',
    studio: bool = False,
) -> None:
    def unreviewed(_prompt: str) -> str:
        pytest.fail('a plain menu cannot approve a reviewed action')

    @depends_on_interrupt(
        'decision',
        unreviewed,
        prompt='Send the note?',
        choices=['Send', 'Cancel'],
        approval_choice='Send',
    )
    def send(body: str, decision: str) -> None:
        raise AssertionError((body, decision))

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    client = Client(api_key='local-test', base_url='http://testserver', private_data_store=None)
    monkeypatch.setattr(client, '_http', lambda: server)
    event = _offer(change)
    saved = event.model_dump_json()

    async def events() -> AsyncIterator[StreamEvent]:
        yield event

    async def case() -> None:
        async for visible in resolve_canonical_tool_interrupts(
            events(),
            client=client,
            tools=[tool],
            options=RunOptions(
                thread_id='thread', user_id='person', origin='studio' if studio else None
            ),
            tool_runtime=cast('LocalToolRuntime', runtime),
        ):
            assert _BODY not in visible.model_dump_json()
            assert _RECEIPT not in visible.model_dump_json()
            assert SDK_APPROVAL_ARGUMENTS_KEY not in visible.payload
            # An event consumer has no authority to retarget the internal review.
            if change == 'mutated':
                copy = deepcopy(visible.payload)
                cast('dict[str,object]', copy['interrupt'])['thread_id'] = 'different-thread'
                visible.data['payload'] = copy

    asyncio.run(case())
    assert event.model_dump_json() == saved


@pytest.mark.parametrize('label', ['Send', 'Cancel'])
def test_selected_label_and_private_receipt_post_together(
    monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    """Use a typed list answer, preserving the exact label and hiding the complete call."""
    runtime, server = _Runtime(label), _Server()
    _resolve(monkeypatch, runtime, server, change='mutated')
    (call,) = runtime.views
    assert call.arguments == _ARGUMENTS
    assert call.spec_ref.tool_id == 'send'
    assert server.posts == [
        {
            'answer': {'kind': 'single_choice', 'value': label},
            'responded_by': 'person',
            'surface': 'sdk',
            'preview_id': _RECEIPT,
        }
    ]
    assert _BODY not in repr(server.posts)


@pytest.mark.parametrize(
    'change',
    [
        'other',
        'invocation',
        'thread',
        'legacy',
        'choice',
        'schema',
        'filled',
        'version',
        'proof',
        'value',
        'absent',
    ],
)
def test_incomplete_or_mismatched_offer_never_falls_back_to_plain_input(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Ignore an untrusted choice even when it contains the affirmative label."""
    runtime, server = _Runtime('Send'), _Server()
    _resolve(monkeypatch, runtime, server, change=change)
    assert not runtime.views
    assert not server.posts


def test_no_automatic_studio_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Studio needs its own authenticated review to collect a decision."""
    runtime, server = _Runtime('Send'), _Server()
    _resolve(monkeypatch, runtime, server, studio=True)
    assert not runtime.views
    assert not server.posts


@pytest.mark.parametrize('value', [None, 'send', 'Send '])
def test_no_answer_is_invented_when_the_review_returns_nothing_or_unknown(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    """Decline to manufacture a selection on behalf of the person."""
    runtime, server = _Runtime(value), _Server()
    _resolve(monkeypatch, runtime, server)
    assert not server.posts
    assert len(runtime.views) == 1
    assert runtime.withdrawn == runtime.views


def test_http_failure_withdraws_the_exact_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unaccepted or lost response must not authorize an unexpected local start."""
    runtime, server = _Runtime('Send'), _Server(fail=True)
    with pytest.raises(RuntimeError, match='response unavailable'):
        _resolve(monkeypatch, runtime, server)
    assert len(runtime.views) == 1
    assert runtime.withdrawn == runtime.views


def _with_transport(
    monkeypatch: pytest.MonkeyPatch, server: _Server, scenario: str
) -> tuple[Client, OwnVault]:
    async def post(request: httpx.Request) -> httpx.Response:
        assert request.headers.get('X-Maivn-User-Id') == 'person'
        assert not request.url.query
        result = server.receive(request.url.path, json.loads(request.content))
        if scenario == 'different-thread':
            result['thread_id'] = 'elsewhere'
        if scenario == 'different-session':
            result['session_id'] = 'another-session'
        return httpx.Response(200, json=result)

    client = Client(
        api_key='local-test',
        base_url='http://testserver',
        private_data_store=None,
        transport=httpx.MockTransport(post),
    )

    def replace_answer(*_args: object, **_kwargs: object) -> SingleChoiceInterruptResponse:
        return SingleChoiceInterruptResponse(kind='single_choice', value='Cancel')

    def no_network() -> Never:
        pytest.fail('no document fetch can follow a finished review')

    vault = OwnVault(no_network, None)
    monkeypatch.setattr(client, '_own_vault', vault)
    if scenario == 'replaced':
        monkeypatch.setattr(vault, 'cover_answer', replace_answer)
    return client, vault


@pytest.mark.parametrize(
    'scenario',
    ['accepted', 'declined', 'different-thread', 'different-session', 'replaced', 'foreign-frame'],
)
def test_stream_review_authorizes_one_matching_sdk_start(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Use the real client, documents, review handler and target with a local transport."""
    reviews: list[object] = []
    calls: list[object] = []

    def ask(prompt: str, *, arguments: Mapping[str, object] | None = None) -> str:
        assert arguments is not None
        assert 'Send the note?' in prompt
        reviews.append(dict(arguments))
        return 'Cancel' if scenario == 'declined' else 'Send'

    @depends_on_interrupt(
        'decision', ask, prompt='Send the note?', choices=['Send', 'Cancel'], approval_choice='Send'
    )
    def send(body: str, decision: str) -> str:
        calls.append((body, decision))
        return 'done'

    server = _Server()
    client, vault = _with_transport(monkeypatch, server, scenario)
    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    runtime = LocalToolRuntime(
        [tool], private_data=None, documents=vault.run('person', thread_id='thread')
    )

    async def events() -> AsyncIterator[StreamEvent]:
        yield _offer()

    async def consume() -> None:
        options = RunOptions(
            thread_id='thread',
            session_id='other' if scenario == 'foreign-frame' else 'ses-rt',
            user_id='person',
        )
        async for event in resolve_canonical_tool_interrupts(
            events(),
            client=client,
            tools=[tool],
            options=options,
            tool_runtime=runtime,
        ):
            assert _BODY not in event.model_dump_json()
            assert _RECEIPT not in event.model_dump_json()

    async def run() -> None:
        if scenario in {'different-thread', 'different-session', 'replaced'}:
            with pytest.raises(ValueError, match='review'):
                await consume()
        else:
            await consume()
        start = _start('send', _ARGUMENTS)
        outcome = await runtime.outcome_for_event(start)
        assert outcome is not None
        assert outcome.status == ('ok' if scenario == 'accepted' else 'error')
        second = await runtime.outcome_for_event(start)
        assert second is not None
        assert second.status == 'error'

    asyncio.run(run())
    assert calls == ([(_BODY, 'Send')] if scenario == 'accepted' else [])
    assert reviews == ([] if scenario == 'foreign-frame' else [_ARGUMENTS])
    if scenario in {'replaced', 'foreign-frame'}:
        assert not server.posts
    else:
        (submitted,) = server.posts
        assert submitted['answer'] == {
            'kind': 'single_choice',
            'value': 'Cancel' if scenario == 'declined' else 'Send',
        }
        assert submitted['preview_id'] == _RECEIPT
