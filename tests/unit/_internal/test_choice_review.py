"""An explicit list approval can authorize only the fully reviewed SDK call."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Never, cast

import pytest
from maivn_contracts.tools import ToolCall
from pydantic import BaseModel, ValidationError

from maivn import depends_on_interrupt
from maivn._internal.models import StreamEvent, ToolMetadata
from maivn._internal.own_vault import OwnVault
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import (
    _start,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from maivn_contracts.tools import ToolOutcomeVariant


def _event(*, name: str = 'send', changes: Mapping[str, object] | None = None) -> StreamEvent:
    return _start(
        name,
        {
            'decision': 'Send',
            'amount': 1,
            'body': {'lines': ['The reviewed draft']},
            **(changes or {}),
        },
    )


def _call(event: StreamEvent | None = None) -> ToolCall:
    return ToolCall.model_validate((event or _event()).payload['tool_call'])


def _tool(  # noqa: PLR0913 - vary one familiar tool across the admission cases.
    ask: Callable[..., object],
    calls: list[object] | None = None,
    *,
    before: Callable[..., object] | None = None,
    after: Callable[..., object] | None = None,
    policy: str = 'allow',
    destructive: bool = False,
    fail: bool = False,
) -> ToolMetadata:
    @depends_on_interrupt('amount', lambda _prompt: 1, input_type='number')
    @depends_on_interrupt(
        'decision',
        ask,
        choices=['Send', 'Cancel'],
        prompt='Send the draft?',
        approval_choice='Send',
    )
    def send(*, decision: str, amount: int, body: dict[str, object]) -> dict[str, object]:
        if calls is not None:
            calls.append((decision, amount, body))
        if fail:
            message = repr(body)
            raise RuntimeError(message)
        return body

    return ToolMetadata(
        name='send',
        target=send,
        before_execute=before,
        after_execute=after,
        metadata={'approval_policy': policy, 'destructive': destructive},
    )


def _require_refused(outcome: ToolOutcomeVariant | None) -> None:
    assert outcome is not None
    assert outcome.status == 'error'
    assert outcome.error.code == 'tool_authorization_required'


def _yes(_prompt: str, *, arguments: Mapping[str, object]) -> str:
    assert arguments['decision'] == 'Send'
    return 'Send'


@pytest.mark.parametrize('policy', ['allow', 'ask'])
def test_only_reviewed_arguments_reach_execution(policy: str) -> None:
    """Give the app, both hooks and the target independent copies."""
    calls: list[object] = []
    reviews: list[object] = []

    def ask(prompt: str, *, arguments: Mapping[str, object], call_id: str, tool_name: str) -> str:
        assert 'Send the draft?' in prompt
        assert 'Cancel' in prompt
        reviews.append((call_id, tool_name))
        assert arguments == _call().arguments
        cast('dict[str, object]', arguments['body'])['lines'] = ['Edited in review']
        return 'Send'

    def hook(payload: dict[str, object]) -> None:
        arguments = cast('dict[str, object]', payload['arguments'])
        assert arguments == _call().arguments
        cast('dict[str, object]', arguments['body'])['lines'] = ['Edited in hook']
        result = payload.get('result')
        if isinstance(result, dict):
            result['lines'] = ['Edited in after hook']

    tool = _tool(ask, calls, before=hook, after=hook, policy=policy, destructive=True)
    runtime = LocalToolRuntime([tool], private_data=None)

    async def run() -> None:
        assert await runtime.review_choice(_call(), argument_name='decision') == 'Send'
        outcome = await runtime.outcome_for_event(_event())
        assert outcome is not None
        assert outcome.status == 'ok'
        assert outcome.result == {'lines': ['The reviewed draft']}
        _require_refused(await runtime.outcome_for_event(_event()))
        assert await runtime.review_choice(_call(), argument_name='decision') is None

    asyncio.run(run())
    assert reviews == [(_call().call_id, 'send')]
    assert calls == [('Send', 1, {'lines': ['The reviewed draft']})]


@pytest.mark.parametrize(
    ('selection', 'response'),
    [('Cancel', 'Cancel'), ('send', None), ('Send ', None), (True, None), (1, None), (None, None)],
)
def test_only_the_exact_typed_choice_grants(selection: object, response: str | None) -> None:
    """Submit a real No choice while keeping normalized or inferred answers invalid."""

    def ask(_prompt: str, *, arguments: Mapping[str, object]) -> object:
        assert arguments == _call().arguments
        return selection

    runtime = LocalToolRuntime([_tool(ask)], private_data=None)

    async def run() -> None:
        assert await runtime.review_choice(_call(), argument_name='decision') == response
        _require_refused(await runtime.outcome_for_event(_event()))
        assert await runtime.review_choice(_call(), argument_name='decision') is None

    asyncio.run(run())


@pytest.mark.parametrize(
    'changes',
    [
        {'amount': True},
        {'amount': 1.0},
        {'body': {'lines': ['Another draft']}},
        {'decision': 'Cancel'},
    ],
)
def test_changed_start_consumes_the_grant(changes: Mapping[str, object]) -> None:
    """The original call cannot run after a changed start reused its id."""
    runtime = LocalToolRuntime([_tool(_yes)], private_data=None)

    async def run() -> None:
        assert await runtime.review_choice(_call(), argument_name='decision') == 'Send'
        _require_refused(await runtime.outcome_for_event(_event(changes=changes)))
        _require_refused(await runtime.outcome_for_event(_event()))

    asyncio.run(run())


def test_other_lineage_is_refused() -> None:
    """Bind the complete call, including an optional lineage value."""
    runtime = LocalToolRuntime([_tool(_yes)], private_data=None)
    call = _call()
    lineage = {**call.lineage.model_dump(), 'message_id': 'other-message'}
    changed = _start('send', call.arguments, call_id=call.call_id, lineage=lineage)

    async def run() -> None:
        assert await runtime.review_choice(call, argument_name='decision') == 'Send'
        _require_refused(await runtime.outcome_for_event(changed))
        _require_refused(await runtime.outcome_for_event(_event()))

    asyncio.run(run())


def test_withdrawal_and_failed_dispatch_cannot_be_replayed() -> None:
    """A submission failure can withdraw consent and a dispatch failure spends it."""
    calls: list[object] = []
    removed = LocalToolRuntime([_tool(_yes, calls)], private_data=None)
    failed = LocalToolRuntime([_tool(_yes, calls, fail=True)], private_data=None)
    call = _call()

    async def run() -> None:
        assert await removed.review_choice(call, argument_name='decision') == 'Send'
        removed.withdraw_choice(call)
        _require_refused(await removed.outcome_for_event(_event()))
        assert await failed.review_choice(call, argument_name='decision') == 'Send'
        outcome = await failed.outcome_for_event(_event())
        assert outcome is not None
        assert outcome.status == 'error'
        assert 'The reviewed draft' not in outcome.error.message
        _require_refused(await failed.outcome_for_event(_event()))

    asyncio.run(run())
    assert calls == [('Send', 1, {'lines': ['The reviewed draft']})]


def test_pending_review_grants_once_under_concurrency() -> None:
    """Reserve the call before awaiting the app's review."""

    async def run() -> None:
        pending = asyncio.Event()
        complete = asyncio.Event()

        async def ask(_prompt: str, *, arguments: Mapping[str, object]) -> str:
            assert arguments == _call().arguments
            pending.set()
            await complete.wait()
            return 'Send'

        runtime = LocalToolRuntime([_tool(ask)], private_data=None)
        first = asyncio.create_task(runtime.review_choice(_call(), argument_name='decision'))
        waiting = asyncio.create_task(pending.wait())
        await asyncio.wait({first, waiting}, return_when=asyncio.FIRST_COMPLETED)
        assert pending.is_set()
        assert await runtime.review_choice(_call(), argument_name='decision') is None
        complete.set()
        assert await first == 'Send'
        outcomes = await asyncio.gather(
            runtime.outcome_for_event(_event()), runtime.outcome_for_event(_event())
        )
        assert [outcome.status for outcome in outcomes if outcome is not None] == ['ok', 'error']

    asyncio.run(run())


@pytest.mark.parametrize(
    'preflight',
    [
        'prompt_only',
        'missing_prior_input',
        'wrong_prior_type',
        'wrong_version',
        'unresolved',
        'deny',
    ],
)
def test_unsupported_previews_fail_before_asking(preflight: str) -> None:
    """Fail closed rather than asking about incomplete or unsupported input."""

    def prompt_only(_prompt: str) -> str:
        pytest.fail('prompt-only handler called')

    def complete_handler(_prompt: str, *, arguments: Mapping[str, object]) -> str:
        pytest.fail(f'handler called with {len(arguments)} arguments')

    call = _call()
    policy = 'deny' if preflight == 'deny' else 'ask'
    ask = prompt_only if preflight == 'prompt_only' else complete_handler
    runtime = LocalToolRuntime([_tool(ask, policy=policy)], private_data=None)
    if preflight == 'missing_prior_input':
        call.arguments.pop('amount')
    elif preflight == 'wrong_prior_type':
        call.arguments.update(amount='1')
    elif preflight == 'wrong_version':
        call = call.model_copy(
            update={'spec_ref': call.spec_ref.model_copy(update={'version': 'v2'})}
        )
    elif preflight == 'unresolved':
        call.arguments.update(body={'lines': ['The ' + '{_{' + 'local_value' + '}_}']})
    assert asyncio.run(runtime.review_choice(call, argument_name='decision')) is None


def test_changed_registration_does_not_use_an_existing_choice() -> None:
    """Bind the mutable metadata as well as the callable and argument values."""
    tool = _tool(_yes)
    runtime = LocalToolRuntime([tool], private_data=None)

    async def run() -> None:
        assert await runtime.review_choice(_call(), argument_name='decision') == 'Send'
        tool.metadata['approval_policy'] = 'ask'
        _require_refused(await runtime.outcome_for_event(_event()))
        tool.metadata['approval_policy'] = 'allow'
        _require_refused(await runtime.outcome_for_event(_event()))

    asyncio.run(run())


def test_different_tool_cannot_reuse_the_pending_call_id() -> None:
    """Refuse a start for a different tool even when it ordinarily needs no approval."""
    called: list[str] = []
    other = ToolMetadata(name='other', target=lambda: called.append('other'))
    runtime = LocalToolRuntime([_tool(_yes), other], private_data=None)

    async def run() -> None:
        call = _call()
        assert await runtime.review_choice(call, argument_name='decision') == 'Send'
        _require_refused(await runtime.outcome_for_event(_start('other', call_id=call.call_id)))
        _require_refused(await runtime.outcome_for_event(_event()))

    asyncio.run(run())
    assert called == []


def test_empty_document_custody_does_not_need_to_open_the_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow ordinary calls in an SDK run with an empty document context."""

    def no_use(*_args: object, **_kwargs: object) -> Never:
        pytest.fail('ordinary choice review tried to open document state')

    documents = OwnVault(no_use, None).run('local-test')
    monkeypatch.setattr(documents, 'open_for', no_use)
    runtime = LocalToolRuntime([_tool(_yes)], private_data=None, documents=documents)

    async def run() -> None:
        assert await runtime.review_choice(_call(), argument_name='decision') == 'Send'
        outcome = await runtime.outcome_for_event(_event())
        assert outcome is not None
        assert outcome.status == 'ok'

    asyncio.run(run())


def test_annotated_model_is_not_filled_after_consent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse an argument whose native representation needs new validation and defaults."""

    class Body(BaseModel):
        lines: list[str]
        channel: str = 'default channel'

    def no_use(_prompt: str, *, arguments: Mapping[str, object] | None = None) -> Never:
        assert arguments is not None
        pytest.fail(f'unsupported argument was shown for review: {len(arguments)}')

    @depends_on_interrupt('amount', lambda _prompt: 1, input_type='number')
    @depends_on_interrupt('decision', no_use, choices=['Send', 'Cancel'], approval_choice='Send')
    def send(*, decision: str, amount: int, body: Body) -> None:
        pytest.fail(f'unsupported argument was accepted: {decision} {amount} {body.channel}')

    monkeypatch.setitem(send.__annotations__, 'body', Body)
    runtime = LocalToolRuntime([ToolMetadata(name='send', target=send)], private_data=None)
    assert asyncio.run(runtime.review_choice(_call(), argument_name='decision')) is None


@pytest.mark.parametrize('case', ['missing_fields', 'foreign', 'unknown'])
def test_invalid_start_uses_up_the_matching_choice(case: str) -> None:
    """A second well-formed start cannot reuse the choice after the first attempt."""
    called: list[object] = []
    runtime = LocalToolRuntime([_tool(_yes, called)], private_data=None)

    async def exercise() -> None:
        call = _call()
        assert await runtime.review_choice(call, argument_name='decision') == 'Send'
        start = _event()
        if case == 'missing_fields':
            data = {'payload': {'tool_call': {'call_id': call.call_id}}}
            start = start.model_copy(update={'data': data})
        if case == 'foreign':
            start = _start('send', call_id=call.call_id, namespace='hosted')
        if case == 'unknown':
            start = _start('another', call_id=call.call_id)
        outcome = await runtime.outcome_for_event(start)
        if case == 'unknown':
            assert outcome is not None
            assert outcome.status == 'error'
            assert outcome.error.code == 'unknown_sdk_tool'
        else:
            assert outcome is None
        _require_refused(await runtime.outcome_for_event(_event()))

    asyncio.run(exercise())
    assert not called


def test_an_incomplete_start_is_ignored_only_for_a_choice_tool() -> None:
    """A malformed ordinary start keeps its validation error."""
    runtime = LocalToolRuntime([_tool(_yes)], private_data=None)
    raw = {'spec_ref': {'tool_id': 'send'}}
    invalid = _event().model_copy(update={'data': {'payload': {'tool_call': raw}}})
    assert asyncio.run(runtime.outcome_for_event(invalid)) is None
    raw['spec_ref']['tool_id'] = 'other'
    with pytest.raises(ValidationError):
        asyncio.run(runtime.outcome_for_event(invalid))


def test_withdrawal_while_showing_a_choice_prevents_a_late_answer() -> None:
    """A withdrawn handler cannot restore its own approval after returning."""
    call = _call()
    called: list[object] = []

    def withdraw(_prompt: str, *, arguments: Mapping[str, object]) -> str:
        assert arguments == call.arguments
        runtime.withdraw_choice(call)
        return 'Send'

    runtime = LocalToolRuntime([_tool(withdraw, called)], private_data=None)
    assert asyncio.run(runtime.review_choice(call, argument_name='decision')) is None
    _require_refused(asyncio.run(runtime.outcome_for_event(_event())))
    assert not called


def test_changed_registration_during_the_prompt_cannot_authorize() -> None:
    """An exact choice applies only to the registration that was shown."""
    called: list[object] = []

    def change(_prompt: str, *, arguments: Mapping[str, object]) -> str:
        assert arguments == _call().arguments
        tool.metadata['approval_policy'] = 'deny'
        return 'Send'

    tool = _tool(change, called)
    runtime = LocalToolRuntime([tool], private_data=None)
    assert asyncio.run(runtime.review_choice(_call(), argument_name='decision')) is None
    _require_refused(asyncio.run(runtime.outcome_for_event(_event())))
    assert not called
