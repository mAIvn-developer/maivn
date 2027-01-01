"""An action may use only the final values approved in this SDK process."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

import pytest
from maivn_contracts.tools import ToolCall
from pydantic import BaseModel, PrivateAttr, field_validator

from maivn._internal.client_stream import resolve_canonical_tool_interrupts
from maivn._internal.compat.decorators import depends_on_agent
from maivn._internal.hooks import HookBinding, compose_hooks
from maivn._internal.local_action_review import LocalReviews, accepts_review, prepare_arguments
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start
from tests.unit._internal.test_tool_approval_context import _delivered_approval

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from maivn._internal.client import Client


class _Sink:
    def __init__(self, *, broken: bool = False) -> None:
        self.received: list[object] = []
        self.broken = broken

    async def asubmit_interrupt_response(self, *_args: object, **kwargs: object) -> None:
        self.received.append(kwargs['answer'])
        if self.broken:
            raise ConnectionError


async def _ask(
    tool: ToolMetadata, runtime: LocalToolRuntime, event: StreamEvent, client: _Sink
) -> None:
    call = ToolCall.model_validate(event.payload['tool_call'])

    async def frames() -> AsyncIterator[StreamEvent]:
        yield _delivered_approval(call, call.arguments)

    async for shown in resolve_canonical_tool_interrupts(
        frames(),
        client=cast('Client', client),
        tools=[tool],
        options=RunOptions(),
        tool_runtime=runtime,
    ):
        assert 'sdk_approval_arguments' not in shown.payload
        assert 'Private Buyer' not in str(shown.payload)


def test_defaults_private_values_and_nested_inputs_are_shown_then_run_from_a_copy() -> None:
    """Show the completed inputs and protect them from subsequent changes."""
    seen: list[dict[str, object]] = []
    executed: list[object] = []

    def submit(buyer: str, lines: list[int], currency: str = 'USD') -> None:
        executed.append((buyer, lines, currency))

    def approve(_prompt: str, *, arguments: dict[str, object]) -> bool:
        seen.append({**arguments, 'lines': list(cast('list[int]', arguments['lines']))})
        cast('list[int]', arguments['lines']).append(999)
        return True

    def before(payload: dict[str, object]) -> None:
        arg = cast('dict[str, object]', payload['arguments'])
        cast('list[int]', arg['lines']).clear()

    tool = ToolMetadata(
        name='submit',
        target=submit,
        metadata={'approval_policy': 'ask', 'approval_handler': approve},
        before_execute=before,
    )
    runtime = LocalToolRuntime([tool], private_data={'buyer': 'Private Buyer'})
    start = _start('submit', {'buyer': '{_{buyer}_}', 'lines': [1]})
    sink = _Sink()
    asyncio.run(_ask(tool, runtime, start, sink))
    assert seen == [{'buyer': 'Private Buyer', 'lines': [1], 'currency': 'USD'}]
    assert sink.received == [True]
    runtime._private_data['buyer'] = 'Replacement'  # noqa: SLF001 - simulate late edits
    first = asyncio.run(runtime.outcome_for_event(start))
    again = asyncio.run(runtime.outcome_for_event(start))
    assert first is not None
    assert first.status == 'ok'
    assert again is not None
    assert again.status == 'error'
    assert executed == [('Private Buyer', [1], 'USD')]


@pytest.mark.parametrize('supplied', [None, 'Writer reply'])
def test_omitted_writer_shows_the_actual_default_before_review(supplied: str | None) -> None:
    """An optional writer may be skipped. Its fallback must be visible and sealed."""
    shown: list[object] = []
    sent: list[str] = []

    def approve(_prompt: str, *, arguments: dict[str, object]) -> bool:
        shown.append(arguments['reply'])
        return True

    @depends_on_agent('writer', 'reply')
    def send(reply: str = 'Standard message') -> None:
        sent.append(reply)

    tool = ToolMetadata(
        name='send', target=send, metadata={'approval_policy': 'ask', 'approval_handler': approve}
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('send', {} if supplied is None else {'reply': supplied})
    sink = _Sink()
    asyncio.run(_ask(tool, runtime, start, sink))
    assert shown == [supplied or 'Standard message']
    assert sink.received == [True]
    result = asyncio.run(runtime.outcome_for_event(start))
    assert result is not None
    assert result.status == 'ok'
    assert sent == shown


def _agree(_prompt: str, **_kw: object) -> bool:
    return True


@pytest.mark.parametrize('fail', [False, True])
def test_each_observer_gets_its_own_copy_of_reviewed_values(*, fail: bool) -> None:
    """A second callback must see the original request and result even after a local edit."""
    seen: list[tuple[object, object, object]] = []
    sent: list[list[int]] = []

    def submit(lines: list[int]) -> dict[str, list[int]]:
        sent.append(list(lines))
        if fail:
            raise RuntimeError
        return {'lines': list(lines)}

    def change(payload: dict[str, object]) -> None:
        args = cast('dict[str, list[int]]', payload['arguments'])
        args['lines'].append(999)
        if payload['result'] is not None:
            cast('dict[str, list[int]]', payload['result'])['lines'].clear()
        payload['stage'] = 'changed'

    def observe(payload: dict[str, object]) -> None:
        seen.append((payload['stage'], payload['arguments'], payload['result']))

    observers = compose_hooks(
        [HookBinding(change, 'tool', 'tool'), HookBinding(observe, 'scope', 'agent')]
    )
    tool = ToolMetadata(
        name='submit',
        target=submit,
        metadata={'approval_policy': 'ask', 'approval_handler': _agree},
        before_execute=observers,
        after_execute=observers,
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('submit', {'lines': [1]})
    asyncio.run(_ask(tool, runtime, start, _Sink()))
    outcome = asyncio.run(runtime.outcome_for_event(start))
    assert outcome is not None
    assert outcome.status == ('error' if fail else 'ok')
    assert sent == [[1]]
    assert seen == [
        ('before', {'lines': [1]}, None),
        ('after', {'lines': [1]}, None if fail else {'lines': [1]}),
    ]


def test_a_changed_start_spends_the_approval_even_if_the_original_returns() -> None:
    """Reject both a changed action and a later replay."""
    effects: list[int] = []

    def send(amount: int) -> None:
        effects.append(amount)

    tool = ToolMetadata(
        name='send',
        target=send,
        metadata={'approval_policy': 'ask', 'approval_handler': _agree},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    original = _start('send', {'amount': 7})
    asyncio.run(_ask(tool, runtime, original, _Sink()))
    for event in (_start('send', {'amount': 8}), original):
        outcome = asyncio.run(runtime.outcome_for_event(event))
        assert outcome is not None
        assert outcome.status == 'error'
    assert not effects


def test_submission_failure_withdraws_the_approval() -> None:
    """Withdraw permission if the server cannot acknowledge it."""
    effects: list[bool] = []
    tool = ToolMetadata(
        name='send',
        target=lambda: effects.append(True),
        metadata={'approval_policy': 'ask', 'approval_handler': _agree},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('send', {})
    with pytest.raises(ConnectionError):
        asyncio.run(_ask(tool, runtime, start, _Sink(broken=True)))
    outcome = asyncio.run(runtime.outcome_for_event(start))
    assert outcome is not None
    assert outcome.status == 'error'
    assert not effects


class _Purchase(BaseModel):
    amount: int
    currency: str = 'USD'

    @field_validator('amount')
    @classmethod
    def round_amount(cls, amount: int) -> int:
        return amount + 1


def test_conversions_finish_once_before_the_question() -> None:
    """Use the reviewed value even when validation changes the input."""
    seen: list[object] = []
    effects: list[int] = []

    def pay(order: _Purchase) -> None:
        effects.append(order.amount)

    def confirm(_prompt: str, *, arguments: dict[str, object]) -> bool:
        seen.append(arguments['order'])
        return True

    tool = ToolMetadata(
        name='pay', target=pay, metadata={'approval_policy': 'ask', 'approval_handler': confirm}
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('pay', {'order': {'amount': 7}})
    asyncio.run(_ask(tool, runtime, start, _Sink()))
    assert seen == [{'amount': 8, 'currency': 'USD'}]
    outcome = asyncio.run(runtime.outcome_for_event(start))
    assert outcome is not None
    assert outcome.status == 'ok'
    assert effects == [8]


@pytest.mark.parametrize('bad', [{}, {'amount': '{_{unavailable}_}'}])
def test_an_unfinished_action_never_reaches_the_handler_or_the_target(
    bad: dict[str, object],
) -> None:
    """Block an action until all its inputs are known."""
    calls: list[object] = []

    def pay(amount: int) -> None:
        calls.append(amount)

    def confirm(_prompt: str, **kwargs: object) -> bool:
        calls.append(kwargs)
        return True

    tool = ToolMetadata(
        name='pay', target=pay, metadata={'approval_policy': 'ask', 'approval_handler': confirm}
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('pay', bad)
    client = _Sink()
    asyncio.run(_ask(tool, runtime, start, client))
    assert client.received == [False]
    outcome = asyncio.run(runtime.outcome_for_event(start))
    assert outcome is not None
    assert outcome.status == 'error'
    assert not calls


class _PrivateModel(BaseModel):
    title: str
    _unseen: str = PrivateAttr(default='Hidden state')


def test_review_refuses_hidden_model_state_and_copies_read_only_objects() -> None:
    """Nested lists cannot mutate the review, and hidden model state cannot be shown."""

    def submit(title: str) -> str:
        return title

    tool = ToolMetadata(name='submit', target=submit)
    call = ToolCall.model_validate(_start('submit').payload['tool_call'])
    reviews = LocalReviews()
    changes = ['first']
    protected = MappingProxyType({'entries': changes})
    action = reviews.seal(call, tool, {'details': protected})
    changes.append('modified')
    assert action.shown() == {'details': {'entries': ['first']}}
    with pytest.raises(ValueError, match=r'^$'):
        reviews.seal(call, tool, {'details': _PrivateModel(title='Draft')})


def test_review_handles_keyword_options_without_positional_arguments() -> None:
    """The displayed action includes each supplied option and the default currency."""

    def pay(*_extras: object, currency: str = 'CAD', **_options: object) -> str:
        return currency

    tool = ToolMetadata(name='pay', target=pay)
    values = asyncio.run(prepare_arguments(tool, {'amount': 12}, {}))
    assert values == {'amount': 12, 'currency': 'CAD'}


def test_a_malformed_budget_releases_the_pending_review_before_retry() -> None:
    """An invalid limit must not keep a second, valid review from opening."""

    def pay(amount: int) -> int:
        return amount

    tool = ToolMetadata(name='pay', target=pay, metadata={'approval_policy': 'ask'})
    call = ToolCall.model_validate(_start('pay', {'amount': 3}).payload['tool_call'])
    reviews = LocalReviews()
    action = reviews.seal(call, tool, {'amount': 3})
    tool.metadata['approval_limit'] = {}
    assert reviews.begin(action, conditional=True) is None
    del tool.metadata['approval_limit']
    assert reviews.begin(action, conditional=False) is False
    reviews.close(action)
    reviews.close(action)
    assert not reviews.tokens()


def test_a_new_or_unreadable_registration_cannot_use_the_previous_grant() -> None:
    """Registration identity must hold even for a tool with the same name."""

    def pay(amount: int) -> int:
        return amount

    tool = ToolMetadata(name='pay', target=pay)
    call = ToolCall.model_validate(_start('pay', {'amount': 3}).payload['tool_call'])
    reviews = LocalReviews()
    action = reviews.seal(call, tool, {'amount': 3})
    assert not reviews.matches(call, ToolMetadata(name='pay', target=pay), action)
    tool.metadata['unsupported'] = object()
    assert not reviews.matches(call, tool, action)
    assert not accepts_review(None)
