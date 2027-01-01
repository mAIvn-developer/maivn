"""The financial rule applies to what the registered handler and target actually receive."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest
from maivn_contracts.tools import ToolCall

from maivn._internal.client_stream import resolve_canonical_tool_interrupts
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn._internal.wire import invocation_tools
from tests.unit._internal.test_runtime_tool_runtime_characterization import (
    _start,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit._internal.test_tool_approval_context import (
    _delivered_approval,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from maivn._internal.client import Client

LIMIT = {'amount_field': 'amount', 'currency': 'USD', 'currency_field': 'unit', 'limit': '100.00'}


def _refuse(_prompt: str, **_kwargs: object) -> bool:
    return False


def _metadata(**kwargs: object) -> dict[str, object]:
    return {
        'approval_policy': 'ask',
        'approval_handler': _refuse,
        'approval_limit': dict(LIMIT),
        **kwargs,
    }


class _LocalClient:
    def __init__(self) -> None:
        self.replies: list[object] = []

    async def asubmit_interrupt_response(self, *_args: object, **kwargs: object) -> None:
        self.replies.append(kwargs['answer'])
        if len(self.replies) == 1:
            raise ConnectionError


@pytest.mark.parametrize('policy', [None, 'allow', 'deny'])
def test_a_conditional_review_cannot_override_an_incompatible_policy(policy: str | None) -> None:
    """Require an explicit request before applying a spending limit."""
    tool = ToolMetadata(
        name='send', target=lambda: None, metadata=_metadata(approval_policy=policy)
    )
    with pytest.raises(ValueError, match='approval_limit'):
        invocation_tools([tool], [])


def test_owners_cannot_silently_choose_one_of_two_limits() -> None:
    """Reject duplicate registrations that disagree about spending."""

    def send() -> None:
        pass

    a = ToolMetadata(name='send', target=send, metadata=_metadata())
    b = a.model_copy(
        update={'metadata': {**a.metadata, 'approval_limit': {**LIMIT, 'limit': '800'}}}
    )
    with pytest.raises(ValueError, match='Conflicting local'):
        invocation_tools([a, b], [])


def test_final_amount_must_fit_the_whole_run_before_suppressing_a_question() -> None:
    """Two recipients, two tools and a failed acknowledgement share one local ledger."""
    asked: list[object] = []
    paid: list[object] = []
    client = _LocalClient()

    def ask(_prompt: str, *, arguments: dict[str, object]) -> bool:
        asked.append(arguments['amount'])
        return False

    def send(amount: object, unit: str = 'USD') -> None:
        paid.append((amount, unit))

    tools = [
        ToolMetadata(name=name, target=send, metadata=_metadata(approval_handler=ask))
        for name in ('pay', 'transfer')
    ]
    runtime = LocalToolRuntime(
        invocation_tools(tools, []), private_data=None, canonical_interrupts=True
    )

    async def one(index: int, name: str, amount: object, *, conditional: bool = True) -> None:
        args = {'amount': amount}
        start = _start(name, args, call_id=f'call-{index}')
        call = ToolCall.model_validate(start.payload['tool_call'])
        approval = _delivered_approval(call, args)
        invite = dict(approval.payload['interrupt'])
        nonce = f'{index:032x}'
        invite['checkpoint_id'] += f'-review-{nonce}'
        routing = {'sources': None, 'retained': None, 'conditional': conditional}

        async def events() -> AsyncIterator[StreamEvent]:
            yield StreamEvent(
                position=0,
                event_type='interrupt_required',
                data={
                    'payload': {
                        **approval.payload,
                        'interrupt': invite,
                        'sdk_approval_sources': routing,
                    }
                },
            )
            if client.replies[-1] is True:
                yield StreamEvent(
                    position=1,
                    event_type='system_tool_start',
                    data={'payload': {**start.payload, 'sdk_review_id': nonce}},
                )

        async for event in resolve_canonical_tool_interrupts(
            events(),
            client=cast('Client', client),
            tools=tools,
            options=RunOptions(),
            tool_runtime=runtime,
        ):
            if event.event_type == 'system_tool_start':
                result = await runtime.outcome_for_event(event)
                assert result is not None
                assert result.status == 'ok'

    async def run() -> None:
        with pytest.raises(ConnectionError):
            await one(1, 'pay', '85')
        await one(2, 'pay', '60')
        await one(3, 'transfer', '40.01')
        await one(4, 'transfer', 'unknown')
        await one(5, 'transfer', 2, conditional=False)
        await one(6, 'pay', 40)
        await one(7, 'pay', '0.01')

    asyncio.run(run())
    assert client.replies == [True, True, False, False, False, True, False]
    assert paid == [('60', 'USD'), (40, 'USD')]
    assert asked == ['40.01', 'unknown', 2, '0.01']
