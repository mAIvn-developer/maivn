"""A reviewed hosted action stays bound to the active caller, question and run."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import httpx
import pytest
from maivn_contracts.tools import ToolCall

from maivn import Client, MaivnHTTPError, ThreadState

if TYPE_CHECKING:
    from collections.abc import Mapping


_ENTRY = 'local private note'
_USER = 'Customer A'
_TIME = '2026-12-27T10:00:00Z'
_LABEL = 'File it'
_OTHER = 'Leave it'
_CHOICES = [_LABEL, _OTHER]
_ID = str(uuid4())


class _Server:
    def __init__(self, *, choice: bool = False, scenario: str = '') -> None:
        self.wait = f'tool-choice-{uuid4()}' if choice else f'tool-approval-{uuid4().hex}'
        self.scenario = scenario
        self.requests: list[httpx.Request] = []
        self.choice = choice

    def thread(self) -> ThreadState:
        call = ToolCall.model_validate(
            {
                'call_id': 'c-1',
                'spec_ref': {
                    'tool_id': 'record',
                    'namespace': 'sdk' if self.scenario == 'local' else 'support',
                    'version': 'v1',
                },
                'lineage': {'session_id': 'ses-1', 'invocation_id': 'inv-1'},
                'arguments': {'entry': _ENTRY} if self.scenario == 'public' else {},
            }
        )
        interrupt = {
            'kind': 'tool_argument',
            'checkpoint_id': self.wait,
            'session_id': 'ses-1',
            'thread_id': 'thr-1',
            'tool_name': 'record',
            'tool_call': call.model_dump(mode='json'),
            'invocation_id': 'inv-1',
            'prompt_source': 'authored',
            'requested_at': _TIME,
            'argument_name': 'decision' if self.choice else '__tool_approval__',
            'question': 'File this record?',
            'response_schema': {'type': 'string', 'enum': _CHOICES}
            if self.choice
            else {'type': 'boolean'},
        }
        if self.scenario.startswith('sealed'):
            interrupt.update(
                question='Review the proposed action.',
                response_schema={'type': 'string', 'writeOnly': True},
            )
        for name in (
            'thread_id',
            'tool_name',
            'invocation_id',
            'session_id',
            'checkpoint_id',
            'argument_name',
        ):
            if self.scenario == name:
                interrupt[name] = 'other'
        return ThreadState(
            thread_id='thr-1',
            status='completed' if self.scenario == 'closed' else 'interrupted',
            active_checkpoint_id=self.wait,
            active_session_id='ses-1',
            created_at=_TIME,
            updated_at=_TIME,
            interrupt=interrupt,
        )

    def client(self) -> Client:
        return Client(
            api_key='local-test',
            base_url='http://testserver',
            private_data_store=None,
            transport=httpx.MockTransport(self.reply),
        )

    async def reply(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json=self.thread().model_dump(mode='json'))
        if request.url.path.endswith('/cancel'):
            return httpx.Response(204)
        if request.url.path.endswith('/review'):
            arguments: dict[str, object] = {'entry': {'lines': [_ENTRY]}}
            if self.choice:
                arguments['decision'] = _OTHER if self.scenario == 'substituted' else _LABEL
            offered: dict[str, object] = {
                'wait_id': self.wait,
                'call_id': 'c-1',
                'tool_name': 'record',
                'arguments': arguments,
                'approval_choice': _LABEL if self.choice else None,
                'preview_id': _ID,
            }
            if self.scenario.startswith('review-'):
                offered[self.scenario.removeprefix('review-')] = _ENTRY
            if self.scenario.startswith('sealed') and self.scenario != 'sealed-missing':
                choices = {
                    'sealed-ambiguous': [_LABEL, ' FILE IT '],
                    'sealed-unlisted': [_OTHER, 'Another time'],
                }.get(self.scenario, _CHOICES)
                offered['choice_prompt'] = {
                    'question': ' ' if self.scenario == 'sealed-blank' else 'File this record?',
                    'response_schema': {'type': 'string', 'enum': choices},
                }
            if self.scenario == 'sealed-text':
                offered['choice_prompt'] = _ENTRY
            if self.scenario == 'sealed-extra':
                offered['choice_prompt'] = {
                    'question': 'File?',
                    'response_schema': {},
                    'answer': _ENTRY,
                }
            return httpx.Response(200, json=offered)
        assert request.url.path.endswith('/responses')
        return httpx.Response(
            202,
            json={
                'thread_id': 'other' if self.scenario == 'wrong-thread' else 'thr-1',
                'session_id': 'other' if self.scenario == 'wrong-session' else 'ses-1',
                'stream_position': 0,
            },
        )


@pytest.mark.parametrize('answer', [_LABEL, _OTHER])
def test_private_list_is_visible_only_with_the_bound_action(answer: str) -> None:
    """The public thread does not carry the list, even when a label is also a private reply."""
    server = _Server(choice=True, scenario='sealed')
    thread = server.thread()
    assert _LABEL not in thread.model_dump_json()
    review = server.client().review_action(thread, user_id=_USER)
    assert review.question == 'File this record?'
    assert review.choices == tuple(_CHOICES)
    assert review.approval_choice == _LABEL
    assert _LABEL not in repr(review)
    review.respond(answer=answer)
    assert json.loads(server.requests[-1].content)['answer']['value'] == answer


@pytest.mark.parametrize(
    'scenario',
    [
        'sealed-missing',
        'sealed-ambiguous',
        'sealed-unlisted',
        'sealed-blank',
        'sealed-text',
        'sealed-extra',
    ],
)
def test_incomplete_private_list_cannot_be_treated_as_a_yes_no_review(scenario: str) -> None:
    """A marker by itself is not a usable action."""
    server = _Server(choice=True, scenario=scenario)
    with pytest.raises(ValueError, match='cannot be reviewed'):
        server.client().review_action(server.thread(), user_id=_USER)
    assert len(server.requests) == 1


def test_workspace_answer_returns_only_the_receipt_of_the_shown_action() -> None:
    """A native workspace uses the same review flow as other hosted actions."""
    server = _Server()
    server.wait = f'tool-approval-w{uuid4().hex}'
    client = server.client()
    thread = client.get_thread('thr-1', user_id=_USER)
    review = client.review_action(thread, user_id=_USER)
    assert review.arguments['entry'] == {'lines': [_ENTRY]}
    assert review.respond(answer=True).session_id == 'ses-1'
    fetch, view, reply = server.requests
    assert fetch.method == 'GET'
    assert view.url.path.endswith(f'/{server.wait}/review')
    assert reply.url.path.endswith(f'/{server.wait}/responses')
    assert json.loads(reply.content)['preview_id'] == _ID
    assert _ENTRY.encode() not in reply.content


@pytest.mark.parametrize('answer', [True, False, _LABEL, _OTHER])
@pytest.mark.parametrize('user', [_USER, 'sdk-user'])
def test_customer_can_review_a_pending_action_and_submit_one_answer(
    *, answer: bool | str, user: str
) -> None:
    """Only the reviewed call has a receipt, and only the answer carries it back."""
    server = _Server(choice=isinstance(answer, str))
    client = server.client()
    thread = client.get_thread('thr-1', user_id=user)
    review = client.review_action(thread, user_id=user)
    assert review.tool_name == 'record'
    assert review.approval_choice == (_LABEL if server.choice else None)
    assert review.choices == (tuple(_CHOICES) if server.choice else ())
    assert review.question == 'File this record?'
    assert _ENTRY not in repr(review)
    assert _ID not in repr(review)
    assert _ENTRY not in thread.model_dump_json()
    shown = review.arguments
    assert shown['entry'] == {'lines': [_ENTRY]}
    shown['entry']['lines'][0] = 'changed'
    assert review.arguments['entry'] == {'lines': [_ENTRY]}
    assert thread.interrupt is not None
    thread.interrupt['checkpoint_id'] = 'changed'
    assert review.respond(answer=answer).session_id == 'ses-1'
    with pytest.raises(ValueError, match='used'):
        review.respond(answer=answer)
    fetch, view, reply = server.requests
    assert fetch.method == 'GET'
    assert view.url.path == f'/v1/threads/thr-1/interrupts/{server.wait}/review'
    assert json.loads(view.content) == {}
    assert reply.url.path == f'/v1/threads/thr-1/interrupts/{server.wait}/responses'
    response = cast('Mapping[str, object]', json.loads(reply.content))
    assert response['answer'] == {
        'kind': 'single_choice' if server.choice else 'boolean',
        'value': answer,
    }
    assert response['preview_id'] == _ID
    assert response['responded_by'] == user
    assert _ENTRY.encode() not in reply.content
    for request in server.requests:
        assert request.headers.get('X-Maivn-User-Id') == ('Customer%20A' if user == _USER else None)
        assert request.url.query == (b'' if user == _USER else b'user_id=sdk-user')


@pytest.mark.parametrize(
    'scenario',
    [
        'closed',
        'public',
        'local',
        'thread_id',
        'tool_name',
        'invocation_id',
        'session_id',
        'checkpoint_id',
        'argument_name',
        'review-wait_id',
        'review-call_id',
        'review-tool_name',
        'review-extra',
        'review-approval_choice',
        'review-arguments',
        'review-preview_id',
        'substituted',
    ],
)
def test_cannot_review_a_different_or_unbound_action(scenario: str) -> None:
    """A mismatched view can neither authorize the action nor leak its values in an error."""
    server = _Server(choice=scenario == 'substituted', scenario=scenario)
    with pytest.raises(ValueError, match='cannot be reviewed') as error:
        server.client().review_action(server.thread(), user_id=_USER)
    assert _ENTRY not in str(error.value)
    assert _ID not in str(error.value)
    assert len(server.requests) == int(scenario.startswith('review-') or scenario == 'substituted')


@pytest.mark.parametrize(
    'choices',
    [[_LABEL], [_LABEL, ' FILE IT '], [_LABEL, '\uff26ile it'], [_LABEL, _OTHER, 'leave IT']],
)
def test_approval_needs_distinguishable_choices_before_loading_the_action(
    choices: list[str],
) -> None:
    """A person must have a distinct way to decline before any values are requested."""
    server = _Server(choice=True)
    thread = server.thread()
    assert thread.interrupt is not None
    thread.interrupt['response_schema'] = {'type': 'string', 'enum': choices}
    with pytest.raises(ValueError, match='cannot be reviewed'):
        server.client().review_action(thread, user_id=_USER)
    assert not server.requests


@pytest.mark.parametrize('choice', [True, False])
def test_wrong_answer_type_cannot_consume_or_approve_the_review(*, choice: bool) -> None:
    """A plain yes is not a list selection. Numeric one is not an approval."""
    server = _Server(choice=choice)
    review = server.client().review_action(server.thread(), user_id=_USER)
    for bad in (1, True if choice else 'yes', 'file it', _LABEL + ' '):
        with pytest.raises(ValueError, match='boolean or an exact choice'):
            review.respond(answer=cast('bool | str', bad))
    assert len(server.requests) == 1
    assert review.respond(answer=_LABEL if choice else True).thread_id == 'thr-1'


@pytest.mark.parametrize('scenario', ['wrong-thread', 'wrong-session'])
def test_answer_cannot_be_reused_after_an_uncertain_acceptance(scenario: str) -> None:
    """Never treat another run as confirmation of this one."""
    server = _Server(scenario=scenario)

    async def case() -> None:
        review = await server.client().areview_action(server.thread(), user_id=_USER)
        with pytest.raises(ValueError, match='resume'):
            await review.arespond(answer=True)
        with pytest.raises(ValueError, match='used'):
            await review.arespond(answer=True)

    asyncio.run(case())
    assert [r.url.path.rsplit('/', 1)[-1] for r in server.requests] == ['review', 'responses']


@pytest.mark.parametrize('operation', ['review', 'responses'])
@pytest.mark.parametrize('scenario', ['pending', 'busy', 'unclear', 'number', 'status', 'disabled'])
def test_slow_save_retries_only_the_unaccepted_request(
    operation: str, scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the exact same review or response can wait for a confirmed pending save."""
    server = _Server(choice=True)
    attempts: list[httpx.Request] = []
    waits: list[float] = []

    async def delay(seconds: float) -> None:
        waits.append(seconds)

    async def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith('/' + operation):
            return await server.reply(request)
        attempts.append(request)
        if scenario == 'pending' and waits:
            return await server.reply(request)
        body: dict[str, object] = {'code': 'checkpoint_storage_unavailable'}
        if scenario != 'unclear':
            body['context'] = {'checkpoint_save_pending': 1 if scenario == 'number' else True}
        return httpx.Response(502 if scenario == 'status' else 503, json=body)

    monkeypatch.setattr('maivn._internal.transport.http._sleep', delay)
    client = Client(
        api_key='local-test',
        base_url='http://testserver',
        private_data_store=None,
        transport=httpx.MockTransport(handler),
        concurrent_jobs_wait_seconds=0 if scenario == 'disabled' else 10,
    )

    def respond() -> None:
        review = client.review_action(server.thread(), user_id=_USER)
        assert review.respond(answer=_LABEL).session_id == 'ses-1'
        with pytest.raises(ValueError, match='used'):
            review.respond(answer=_LABEL)

    if scenario == 'pending':
        respond()
    else:
        with pytest.raises(MaivnHTTPError) as failure:
            respond()
        assert failure.value.code == 'checkpoint_storage_unavailable'
    assert waits == ([1] if scenario in ('pending', 'busy') else [])
    assert len(attempts) == 1 + len(waits)
    original = attempts[0]
    for repeat in attempts[1:]:
        assert repeat.content == original.content
        assert repeat.url == original.url
        assert repeat.headers['X-Maivn-User-Id'] == original.headers['X-Maivn-User-Id']


def test_cancellation_needs_no_review_or_typed_answer() -> None:
    """The user may cancel the waiting generation even while storage is unavailable."""
    server = _Server()
    server.client().cancel_question(server.thread(), user_id=_USER)
    (request,) = server.requests
    assert request.url.path == f'/v1/threads/thr-1/interrupts/{server.wait}/cancel'
    assert request.headers['X-Maivn-User-Id'] == 'Customer%20A'
    assert json.loads(request.content) == {}


def test_pending_agent_followup_can_be_cancelled_but_cannot_be_reviewed_as_an_action() -> None:
    """A non-acting question is never accepted as a reviewable yes/no action."""
    server = _Server()
    server.wait = f'followup-{uuid4().hex}'
    original = server.thread()
    assert original.interrupt is not None
    question = {
        'kind': 'agent_followup',
        'checkpoint_id': server.wait,
        'session_id': 'ses-1',
        'thread_id': 'thr-1',
        'question': 'Which region?',
        'response_schema': {'type': 'string'},
    }
    thread = original.model_copy(update={'interrupt': question})
    client = server.client()
    with pytest.raises(ValueError, match='cannot be reviewed'):
        client.cancel_question(original, user_id=_USER)
    with pytest.raises(ValueError, match='cannot be reviewed'):
        client.review_action(thread, user_id=_USER)
    assert not server.requests
    client.cancel_question(thread, user_id=_USER)
    (request,) = server.requests
    assert request.url.path == f'/v1/threads/thr-1/interrupts/{server.wait}/cancel'
    assert request.headers['X-Maivn-User-Id'] == 'Customer%20A'


def test_fresh_client_followup_uses_configured_customer_and_ignores_answer_display_name() -> None:
    """The person named in the response is never the access assertion."""
    server = _Server()
    client = Client(
        api_key='local-test',
        base_url='http://testserver',
        private_data_store=None,
        default_user_id=_USER,
        transport=httpx.MockTransport(server.reply),
    )
    wait_id = f'followup-{uuid4().hex}'
    client.submit_interrupt_response('thr-1', wait_id, answer='East', responded_by='display')
    (request,) = server.requests
    assert request.headers['X-Maivn-User-Id'] == 'Customer%20A'
    assert json.loads(request.content)['responded_by'] == 'display'
    assert request.url.path == f'/v1/threads/thr-1/interrupts/{wait_id}/responses'


@pytest.mark.parametrize(
    'schema',
    [
        'yes',
        {'type': 'string', 'enum': 'File it'},
        {'type': 'string', 'enum': []},
        {'type': 'string', 'enum': [_LABEL, '  ']},
        {'type': 'string', 'enum': [_LABEL, True]},
        {'type': 'string', 'enum': _CHOICES, 'default': _LABEL},
    ],
)
def test_invalid_action_choices_never_load_the_details(schema: object) -> None:
    """Reject ambiguous or malformed menus before requesting any private inputs."""
    server = _Server(choice=True)
    thread = server.thread()
    assert thread.interrupt is not None
    thread.interrupt['response_schema'] = schema
    with pytest.raises(ValueError, match='cannot be reviewed'):
        server.client().review_action(thread, user_id=_USER)
    assert not server.requests


def test_a_review_requires_a_valid_call_before_it_can_fetch_inputs() -> None:
    """Missing call identity makes the checkpoint unusable."""
    server = _Server()
    thread = server.thread()
    assert thread.interrupt is not None
    thread.interrupt['tool_call'] = {'arguments': {'entry': _ENTRY}}
    with pytest.raises(ValueError, match='cannot be reviewed') as error:
        server.client().review_action(thread, user_id=_USER)
    assert _ENTRY not in str(error.value)
    assert not server.requests
