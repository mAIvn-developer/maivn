"""An exact live list answer stays local and only a matching selection may start the action."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import pytest
from maivn_contracts.runtime import SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall

from maivn import Agent, depends_on_interrupt
from maivn._internal.client_stream import resolve_canonical_tool_interrupts
from maivn._internal.compat.decorators import InterruptDependency
from maivn._internal.compat.interrupts import default_terminal_interrupt
from maivn._internal.live_choice import ask_reviewed_choice
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn._internal.transport.http import review_outcome
from maivn._internal.wire import invocation_tools
from tests.unit._internal.test_runtime_tool_runtime_characterization import (
    _start,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit._internal.test_tool_approval_context import (
    _delivered_approval,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from maivn._internal.client import Client


def _frame(start: StreamEvent, receipt: str, nonce: str, *, defect: str = '') -> StreamEvent:
    call = ToolCall.model_validate(start.payload['tool_call'])
    payload = _delivered_approval(call, call.arguments).payload
    invite = dict(payload['interrupt'])
    invite['checkpoint_id'] += f'-review-{nonce}'
    invite['response_schema'] = {'anyOf': [{'const': False}, {'type': 'string', 'format': 'uuid'}]}
    proof = {
        'label': 'Deliver',
        'argument': 'decision',
        'options': ['Deliver', 'Hold'],
        'receipt': receipt,
    }
    routing: dict[str, object] = {'retained': None, 'sources': None, 'selection': proof}
    if defect == 'broken_receipt':
        proof['receipt'] = 'invalid'
    if defect == 'wrong_version':
        proof['receipt'] = '00000000-0000-0000-0000-000000000000'
    if defect == 'wrong_label':
        proof['label'] = 'Hold'
    if defect == 'wrong_options':
        proof['options'] = ['Deliver', 'Ignore']
    if defect == 'old':
        del routing['selection']
        invite['response_schema'] = {'type': 'boolean'}
    if defect == 'unknown_argument':
        proof['argument'] = 'unknown'
    return StreamEvent(
        position=0,
        event_type='interrupt_required',
        data={
            'payload': {
                **payload,
                'interrupt': invite,
                'sdk_approval_sources': routing,
            }
        },
    )


class _Receiver:
    def __init__(self) -> None:
        self.answers: list[object] = []
        self.status: list[str | None] = []

    async def asubmit_interrupt_response(self, *_args: object, **kwargs: object) -> None:
        self.answers.append(kwargs['answer'])
        self.status.append(review_outcome.get())


async def _trial(
    answer: object, *, defect: str = '', change: bool = False, policy: str | None = 'ask'
) -> tuple[list[object], list[object], _Receiver, str]:
    seen: list[object] = []
    sent: list[object] = []
    sink = _Receiver()
    receipt = str(uuid4())
    nonce = uuid4().hex

    def choose(_prompt: str, *, arguments: Mapping[str, object]) -> object:
        seen.append(dict(arguments))
        if isinstance(answer, Exception):
            raise answer
        return answer

    @depends_on_interrupt(
        'decision',
        choose,
        prompt='Deliver now?',
        choices=['Deliver', 'Hold'],
        approval_choice='Deliver',
    )
    def send(body: str, decision: str, to: str = 'team') -> None:
        sent.append((body, decision, to))

    tool = ToolMetadata(name='send', target=send, metadata={'approval_policy': policy})
    runtime = LocalToolRuntime(
        [tool], private_data={'draft': 'Private draft'}, canonical_interrupts=True
    )
    args: dict[str, object] = {'body': '{_{draft}_}'}
    if defect == 'model':
        args['decision'] = 'Deliver'
    start = _start('send', args)
    question = _frame(start, receipt, nonce, defect=defect)

    async def events() -> AsyncIterator[StreamEvent]:
        yield question

    async for event in resolve_canonical_tool_interrupts(
        events(),
        client=cast('Client', sink),
        tools=[tool],
        options=RunOptions(),
        tool_runtime=runtime,
    ):
        assert receipt not in repr(event.data)
        assert 'Private draft' not in repr(event.data)
        assert 'sdk_approval_sources' not in event.payload
    call = _start('send', {'body': 'replacement'}) if change else start
    for proposed in (call, start):
        frame = proposed.model_copy(
            update={'data': {'payload': {**proposed.payload, 'sdk_review_id': nonce}}}
        )
        await runtime.outcome_for_event(frame)
    return seen, sent, sink, receipt


@pytest.mark.parametrize('policy', ['ask', 'allow', None])
def test_only_the_positive_choice_runs_once_with_the_values_reviewed(policy: str | None) -> None:
    """A named review includes defaults and local values without copying them to the server."""
    seen, sent, sink, receipt = asyncio.run(_trial('Deliver', policy=policy))
    assert seen == [{'body': 'Private draft', 'decision': 'Deliver', 'to': 'team'}]
    assert sent == [('Private draft', 'Deliver', 'team')]
    assert sink.answers == [SingleChoiceInterruptResponse(kind='single_choice', value=receipt)]
    assert sink.status == [None]


@pytest.mark.parametrize('answer', ['Hold', 'deliver', ' Deliver', True, 1, None, TimeoutError()])
def test_an_unmatched_list_response_never_runs_the_tool(answer: object) -> None:
    """A boolean, an almost matching caption and a missing answer are never selections."""
    seen, sent, sink, _ = asyncio.run(_trial(answer))
    assert len(seen) == 1
    assert not sent
    assert sink.answers == [False]
    if answer == 'Hold':
        assert sink.status == [None]
    elif isinstance(answer, TimeoutError):
        assert sink.status == ['no_answer']
    else:
        assert sink.status == ['not_shown']


@pytest.mark.parametrize(
    'defect',
    [
        'model',
        'wrong_options',
        'wrong_label',
        'unknown_argument',
        'old',
        'broken_receipt',
        'wrong_version',
    ],
)
def test_untrusted_or_unavailable_choices_never_reach_the_handler(defect: str) -> None:
    """Reject a substituted question before it can be presented."""
    seen, sent, sink, _ = asyncio.run(_trial('Deliver', defect=defect))
    assert not seen
    assert not sent
    assert sink.answers == [False]
    assert sink.status == ['not_shown']


def test_configured_choice_can_approve_without_a_second_handler(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Accept a properly configured local question with no misleading warning."""

    def choose(_prompt: str, *, arguments: Mapping[str, object]) -> str:
        return 'Deliver' if arguments.get('body') else 'Hold'

    @depends_on_interrupt(
        'decision', choose, choices=['Deliver', 'Hold'], approval_choice='Deliver'
    )
    def send(body: str, decision: str) -> str:
        return body if decision == 'Deliver' else ''

    agent = Agent(name='sender', api_key='local-test')
    agent.add_tool(send, destructive=True, metadata={'approval_policy': 'ask'})
    invocation_tools(agent.compile_tools(), [])
    assert 'no approval_handler' not in caplog.text


def test_prompt_only_choice_is_rejected_before_a_run() -> None:
    """A prompt that cannot display the action cannot be used as approval."""

    @depends_on_interrupt(
        'decision',
        lambda _prompt: 'Deliver',
        choices=['Deliver', 'Hold'],
        approval_choice='Deliver',
    )
    def send(decision: str) -> str:
        return decision

    agent = Agent(name='sender', api_key='local-test')
    agent.add_tool(send)
    with pytest.raises(ValueError, match='arguments'):
        invocation_tools(agent.compile_tools(), [])


def test_terminal_choice_displays_the_finished_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """The terminal must show what is approved before accepting the choice."""
    seen: list[str] = []

    def read(prompt: str) -> str:
        seen.append(prompt)
        return 'Deliver'

    monkeypatch.setattr('builtins.input', read)
    assert (
        default_terminal_interrupt(
            'Deliver now?', arguments={'body': 'For review', 'to': 'team'}, tool_name='send'
        )
        == 'Deliver'
    )
    (prompt,) = seen
    assert all(value in prompt for value in ('send', 'body', 'For review', 'to', 'team'))
    assert prompt.endswith('Deliver now? ')


def test_terminal_says_which_answer_approves_the_action(monkeypatch: pytest.MonkeyPatch) -> None:
    """The prompt must identify the accepting answer even when it isn't listed first."""
    shown: list[str] = []

    def read(prompt: str) -> str:
        shown.append(prompt)
        return 'Publish'

    monkeypatch.setattr('builtins.input', read)
    question = InterruptDependency(
        arg_name='response',
        input_handler=default_terminal_interrupt,
        input_type='choice',
        choices=('Hold', 'Publish'),
        approval_choice='Publish',
        prompt='Ready?',
    )
    result = asyncio.run(
        ask_reviewed_choice(
            question, 'post', 'call-a', {'response': 'Publish', 'note': 'Entire note'}
        )
    )
    assert result == 'Publish'
    (prompt,) = shown
    assert "Choose 'Publish' to approve post." in prompt
    assert 'Ready?' in prompt
    assert 'Hold' in prompt
    assert 'Entire note' in prompt


def test_a_changed_start_spends_the_list_answer() -> None:
    """A correction needs a new question even if the first message is replayed."""
    seen, sent, sink, receipt = asyncio.run(_trial('Deliver', change=True))
    assert seen
    assert not sent
    assert sink.answers == [SingleChoiceInterruptResponse(kind='single_choice', value=receipt)]
