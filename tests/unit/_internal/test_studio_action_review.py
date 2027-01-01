# ruff: noqa: SLF001 - exercise Studio's local, process-bound handoff
# pyright: reportPrivateUsage=false
"""A Studio Yes needs a live read of exactly the inputs the tool will use."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import pytest
from maivn_contracts.runtime import BooleanInterruptResponse
from maivn_contracts.tools import ToolCall

from maivn import depends_on_interrupt
from maivn._internal import client_stream as stream_api
from maivn._internal.api.async_stream import close_async_iterator
from maivn._internal.choice_stream import InterruptFrame
from maivn._internal.client_stream import resolve_canonical_tool_interrupts
from maivn._internal.live_choice import LiveChoice, marked_choice
from maivn._internal.local_action_review import LocalReviews, accepts_review
from maivn._internal.models import RunOptions, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start
from tests.unit._internal.test_tool_approval_context import _delivered_approval
from tests.unit._internal.test_tool_approval_policy import _checkpoint, _client, _Http

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from maivn._internal.models import StreamEvent


def test_handler_must_take_the_actual_prompt_and_arguments() -> None:
    """A bare keyword collector cannot take a positional prompt."""

    def keywords(**_fields: object) -> bool:
        return True

    def missing_prompt(arguments: object) -> bool:
        return bool(arguments)

    def extra(prompt: str, arguments: object, unavailable: object) -> bool:
        return bool(prompt and arguments and unavailable)

    def explicit(prompt: str, *, arguments: object) -> bool:
        return bool(prompt and arguments)

    def accepts_keywords(prompt: str, **_fields: object) -> bool:
        return bool(prompt)

    assert not accepts_review(keywords)
    assert not accepts_review(missing_prompt)
    assert not accepts_review(extra)
    assert accepts_review(explicit)
    assert accepts_review(accepts_keywords)


@pytest.mark.parametrize('change', [False, True])
def test_live_studio_review_is_required_and_bound_to_the_finished_action(
    monkeypatch: pytest.MonkeyPatch, *, change: bool
) -> None:
    """A hidden input, a changed start or a retry cannot use a different review."""
    asyncio.run(_trial(monkeypatch, change=change))


def _studio_question() -> tuple[StreamEvent, StreamEvent, str]:
    args: dict[str, object] = {'destination': 'Sam'}
    start = _start('send', args)
    call = ToolCall.model_validate(start.payload['tool_call'])
    wait = _checkpoint(call) + '-review-' + 'a' * 32
    approval = _delivered_approval(call, args)
    cast('dict[str,object]', approval.payload['interrupt'])['checkpoint_id'] = wait
    approval = approval.model_copy(
        update={
            'data': {
                'payload': {
                    **approval.payload,
                    'sdk_approval_sources': {
                        'retained': call.retained_dependencies,
                        'sources': None,
                    },
                }
            }
        }
    )
    return start, approval, wait


async def _trial(monkeypatch: pytest.MonkeyPatch, *, change: bool) -> None:
    http = _Http(failures=1)
    client = _client(monkeypatch, http)
    called: list[str] = []

    def send(destination: str, subject: str = 'Draft') -> None:
        called.append(f'{subject} to {destination}')

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    runtime = LocalToolRuntime([tool], private_data=None)
    start, approval, wait = _studio_question()

    async def events() -> AsyncIterator[StreamEvent]:
        yield approval

    stream = resolve_canonical_tool_interrupts(
        events(),
        client=client,
        tools=[tool],
        options=RunOptions(origin='studio'),
        tool_runtime=runtime,
    )
    shown = await anext(stream)
    assert 'Sam' not in repr(shown.data)
    assert 'sdk_approval_sources' not in shown.payload
    try:
        with pytest.raises(ValueError, match='review'):
            await client.asubmit_interrupt_response(
                'thread', wait, answer=True, responded_by='person'
            )
        assert http.failures == 1
        live = await client._open_studio_action('thread', wait)
        assert live['tool'] == 'send'
        assert live['arguments'] == {'destination': 'Sam', 'subject': 'Draft'}
        cast('dict[str,object]', live['arguments'])['destination'] = 'Changed'
        rid = str(live['review_id'])
        with pytest.raises(ValueError, match='review'):
            await client._answer_studio_action('thread', wait, review_id='0' * 32)
        assert not runtime._tool_approvals
        with pytest.raises(RuntimeError, match='concurrent job'):
            await client._answer_studio_action('thread', wait, review_id=rid)
        assert not runtime._tool_approvals
        reopened = await client._open_studio_action('thread', wait)
        assert reopened['arguments'] == {'destination': 'Sam', 'subject': 'Draft'}
        await client._answer_studio_action('thread', wait, review_id=str(reopened['review_id']))
        with pytest.raises(ValueError, match='review'):
            await client._answer_studio_action('thread', wait, review_id=rid)
        assert http.answers == [True]
        target = _start('send', {'destination': 'Eli'}) if change else start
        actual = target.model_copy(
            update={
                'data': {**target.data, 'payload': {**target.payload, 'sdk_review_id': 'a' * 32}}
            }
        )
        outcome = await runtime.outcome_for_event(actual)
        assert outcome is not None
        assert outcome.status == ('error' if change else 'ok')
        assert called == ([] if change else ['Draft to Sam'])
        assert not runtime._tool_approvals
    finally:
        await close_async_iterator(stream)
    with pytest.raises(ValueError, match='review'):
        await client._open_studio_action('thread', wait)


@pytest.mark.parametrize('decision', ['Send it', 'Hold', 'plain refusal'])
def test_studio_reviews_a_named_choice_once(monkeypatch: pytest.MonkeyPatch, decision: str) -> None:
    """Only one exact choice after a live display may send the server receipt."""

    async def run() -> None:
        http = _Http()
        client = _client(monkeypatch, http)
        called: list[tuple[str, str]] = []

        def choose(_prompt: str, **_fields: object) -> str:
            pytest.fail('Studio owns the decision')

        @depends_on_interrupt(
            'decision',
            choose,
            prompt='Send?',
            choices=['Hold', 'Send it'],
            approval_choice='Send it',
        )
        def send(destination: str, decision: str) -> None:
            called.append((destination, decision))

        tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
        runtime = LocalToolRuntime([tool], private_data=None, canonical_interrupts=True)
        start, question, wait = _studio_question()
        receipt = str(uuid4())
        gate = cast('dict[str,object]', question.payload['interrupt'])
        gate['response_schema'] = {
            'anyOf': [{'const': False}, {'type': 'string', 'format': 'uuid'}]
        }
        routes = cast('dict[str,object]', question.payload['sdk_approval_sources'])
        routes['selection'] = {
            'receipt': receipt,
            'argument': 'decision',
            'label': 'Send it',
            'options': ['Hold', 'Send it'],
        }

        async def events() -> AsyncIterator[StreamEvent]:
            yield question

        stream = resolve_canonical_tool_interrupts(
            events(),
            client=client,
            tools=[tool],
            options=RunOptions(origin='studio'),
            tool_runtime=runtime,
        )
        try:
            shown = await anext(stream)
            for value in ('Send it', 'Sam', receipt):
                assert value not in repr(shown.data)
            if decision == 'plain refusal':
                await client.asubmit_interrupt_response(
                    'thread', wait, answer=False, responded_by='reviewer', surface='studio'
                )
            else:
                view = await client._open_studio_action('thread', wait)
                assert view['arguments'] == {'destination': 'Sam', 'decision': 'Send it'}
                assert view['choice'] == {'labels': ['Hold', 'Send it'], 'approve': 'Send it'}
                assert receipt not in repr(view)
                rid = str(view['review_id'])
                for wrong in (None, 'send it', 'Send it ', 'yes'):
                    with pytest.raises(ValueError, match='review'):
                        await client._answer_studio_action(
                            'thread', wait, review_id=rid, choice=wrong
                        )
                with pytest.raises(ValueError, match='review'):
                    await client._answer_studio_action(
                        'thread', wait, review_id='f' * 32, choice=decision
                    )
                assert not http.answers
                await client._answer_studio_action('thread', wait, review_id=rid, choice=decision)
                with pytest.raises(ValueError, match='review'):
                    await client._answer_studio_action(
                        'thread', wait, review_id=rid, choice=decision
                    )
            assert http.answers == ([receipt] if decision == 'Send it' else [False])
            start = start.model_copy(
                update={
                    'data': {**start.data, 'payload': {**start.payload, 'sdk_review_id': 'a' * 32}}
                }
            )
            outcome = await runtime.outcome_for_event(start)
            assert outcome is not None
            assert outcome.status == ('ok' if decision == 'Send it' else 'error')
            assert called == ([('Sam', 'Send it')] if decision == 'Send it' else [])
        finally:
            await close_async_iterator(stream)

    asyncio.run(run())


def _delivery() -> tuple[ToolMetadata, ToolCall, InterruptFrame]:
    def send(destination: str) -> str:
        return destination

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    start, request, _ = _studio_question()
    call = ToolCall.model_validate(start.payload['tool_call'])
    return (
        tool,
        call,
        InterruptFrame(
            request.payload['interrupt'],
            call.arguments,
            request.event_type,
            request.payload['sdk_approval_sources'],
        ),
    )


@pytest.mark.parametrize(
    'routing',
    [
        'foreign',
        {'sources': None},
        {'sources': ('wrong',), 'retained': None},
        {'sources': None, 'retained': 'not a dependency'},
        None,
    ],
)
def test_studio_never_keeps_a_partial_review(
    monkeypatch: pytest.MonkeyPatch, routing: object
) -> None:
    """A replacement must include both the original inputs and valid routing."""
    tool, _, frame = _delivery()
    client = _client(monkeypatch, _Http())
    runtime = LocalToolRuntime([tool], private_data=None)
    broken = replace(frame, routing=routing)
    assert stream_api._remember_studio_approval(client, broken, [tool], runtime) is None
    assert not client._pending_tool_approvals
    assert not runtime._tool_approvals


@pytest.mark.parametrize(
    'change',
    [
        {'tool_name': 'other'},
        {'tool_call': None},
        {'checkpoint_id': 'tool-approval-unrelated'},
        {'checkpoint_id': 'tool-approval-session-call-review-short'},
    ],
)
def test_unknown_action_or_invalid_attempt_never_registers(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, object]
) -> None:
    """Untrusted answers cannot select the call being reviewed."""
    tool, _, frame = _delivery()
    client = _client(monkeypatch, _Http())
    runtime = LocalToolRuntime([tool], private_data=None)
    broken = replace(frame, question={**frame.question, **change})
    assert stream_api._remember_studio_approval(client, broken, [tool], runtime) is None
    assert not client._pending_tool_approvals


def test_duplicate_review_does_not_replace_the_first_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated frames share one decision, and cleanup removes only that decision."""
    tool, call, frame = _delivery()
    runtime = LocalToolRuntime([tool], private_data=None)
    client = _client(monkeypatch, _Http())
    invalid = _checkpoint(call) + '-review-' + 'z' * 32
    assert not stream_api._read_review_id({'checkpoint_id': invalid}, call)
    original = stream_api._remember_studio_approval(client, frame, [tool], runtime)
    assert original is not None
    assert stream_api._remember_studio_approval(client, frame, [tool], runtime) is None
    key, pending = original
    assert client._pending_tool_approvals[key] is pending
    stream_api._forget_studio_approvals(client, [original, original])
    assert not client._pending_tool_approvals
    with pytest.raises(ValueError, match='review'):
        asyncio.run(pending.open_review())
    with pytest.raises(ValueError, match='review'):
        pending.record()


def test_studio_rejects_substituted_inputs_answers_and_receipts() -> None:
    """A displayed yes cannot authorize an alternate answer or be recorded twice."""
    tool, call, _ = _delivery()
    runtime = LocalToolRuntime([tool], private_data=None)
    pending = stream_api.PendingToolApproval(runtime, call, arguments_delivered=True)
    view = asyncio.run(pending.open_review())
    rid = str(view['review_id'])
    with pytest.raises(ValueError, match='review'):
        pending.decision(stream_api.StudioDecision(rid, choice='yes'))
    with pytest.raises(ValueError, match='review'):
        pending.record('unrelated')
    yes = BooleanInterruptResponse(kind='boolean', value=True)
    no = BooleanInterruptResponse(kind='boolean', value=False)
    with pytest.raises(ValueError, match='review'):
        pending.record_answer(stream_api.StudioDecision(rid), yes, no)
    assert not runtime._tool_approvals
    key = pending.record(rid)
    with pytest.raises(ValueError, match='review'):
        pending.record(rid)
    assert runtime._tool_approvals == {key}
    pending.withdraw(key)
    pending.close()
    assert not runtime._tool_approvals


def test_concurrent_or_revoked_review_cannot_succeed() -> None:
    """If a review becomes unavailable it must not open or grant a call."""
    tool, call, _ = _delivery()
    runtime = LocalToolRuntime([tool], private_data=None)
    a = stream_api.PendingToolApproval(runtime, call, arguments_delivered=True)
    b = stream_api.PendingToolApproval(runtime, call, arguments_delivered=True)
    rid = str(asyncio.run(a.open_review())['review_id'])
    with pytest.raises(ValueError, match='review'):
        asyncio.run(b.open_review())
    assert a._action is not None
    assert runtime.answer_action(a._action, approved=False) is None
    with pytest.raises(ValueError, match='review'):
        a.record(rid)
    a.close()
    b.close()
    assert not runtime._tool_approvals


def test_withdrawn_review_cannot_reopen_after_an_explicit_refusal() -> None:
    """A failed submission cannot override a later refusal of those same values."""
    tool, call, _ = _delivery()
    runtime = LocalToolRuntime([tool], private_data=None)
    item = stream_api.PendingToolApproval(runtime, call, arguments_delivered=True)
    key = item.record(str(asyncio.run(item.open_review())['review_id']))
    assert item._action is not None
    runtime.answer_action(item._action, approved=False)
    item.withdraw(key)
    with pytest.raises(ValueError, match='review'):
        asyncio.run(item.open_review())
    assert not runtime._tool_approvals


def test_missing_or_unregistered_tool_has_no_legacy_grant() -> None:
    """An old question for an absent tool cannot create modern consent."""
    _, call, _ = _delivery()
    runtime = LocalToolRuntime([], private_data=None)
    assert asyncio.run(runtime.review_action(call)) is None
    assert asyncio.run(runtime.review_choice(call, argument_name='destination')) is None
    runtime.withdraw_choice(call)
    pending = stream_api.PendingToolApproval(runtime, call, arguments_delivered=False)
    with pytest.raises(ValueError, match='review'):
        pending.record()
    assert not runtime._tool_approvals


@pytest.mark.parametrize('group', [False, True])
def test_unattached_or_incomplete_action_cannot_start_a_decision(*, group: bool) -> None:
    """Detached groups and incomplete single questions both need a fresh review."""
    tool, call, frame = _delivery()
    assert stream_api._read_review_id(frame.question, call)
    runtime = LocalToolRuntime([tool], private_data=None)
    incomplete = replace(frame, routing={'group': []} if group else None)
    reply = asyncio.run(
        stream_api._local_decision(incomplete, (tool, call), runtime, attached=False)
    )
    assert not reply.keys
    assert not runtime._tool_approvals


def test_named_choice_cannot_be_replaced_with_a_plain_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner must see and select the named option before any grant is recorded."""
    _, call, frame = _delivery()

    def choose(_prompt: str, **_fields: object) -> str:
        pytest.fail('this action must not ask or execute')

    @depends_on_interrupt(
        'decision', choose, prompt='Send?', choices=['Hold', 'Send it'], approval_choice='Send it'
    )
    def send(destination: str, decision: str) -> str:
        return destination + decision

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    question = marked_choice(tool)
    assert question is not None
    runtime = LocalToolRuntime([tool], private_data=None, canonical_interrupts=True)
    client = _client(monkeypatch, _Http())
    missing = replace(frame, routing=None)
    assert stream_api._remember_studio_approval(client, missing, [tool], runtime) is None
    assert not client._pending_tool_approvals
    assert asyncio.run(runtime.review_action(call)) is None
    choice = LiveChoice(question, str(uuid4()))
    pending = stream_api.PendingToolApproval(runtime, call, arguments_delivered=True, choice=choice)
    yes = BooleanInterruptResponse(kind='boolean', value=True)
    with pytest.raises(ValueError, match='review'):
        pending.record_answer(None, yes, yes)
    assert not runtime._tool_approvals


def test_a_changed_choice_cannot_be_presented_after_preparation() -> None:
    """Changing either the registered question or the selected value stops presentation."""
    other, call, _ = _delivery()
    seen: list[str] = []

    def choose(prompt: str, **_fields: object) -> str:
        seen.append(prompt)
        return 'Send'

    @depends_on_interrupt('decision', choose, choices=['Send', 'Hold'], approval_choice='Send')
    def send(destination: str, decision: str) -> str:
        return destination + decision

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'})
    question = marked_choice(tool)
    assert question is not None
    choice = LiveChoice(question, str(uuid4()))
    reviews = LocalReviews()
    replaced = reviews.seal(call, other, {'destination': 'Sam'})
    changed = reviews.seal(call, tool, {'destination': 'Sam', 'decision': 'Hold'})
    assert asyncio.run(choice.choose(replaced, call.call_id)) is None
    assert asyncio.run(choice.choose(changed, call.call_id)) is None
    assert not seen
    tool.metadata['approval_policy'] = 'deny'
    assert marked_choice(tool) is None


def test_duplicate_presentation_never_reaches_a_second_handler() -> None:
    """Two clients trying to ask the same question may only display one review."""
    tool, call, _ = _delivery()
    runtime = LocalToolRuntime([tool], private_data=None)
    action = asyncio.run(runtime.review_action(call))
    assert action is not None
    assert runtime.begin_action(action, conditional=False) is False
    try:
        assert asyncio.run(
            stream_api._present_action(action, runtime, call, conditional=False, choice=None)
        ) == (None, 'not_shown')
    finally:
        runtime.close_action(action)
    assert not runtime._tool_approvals
