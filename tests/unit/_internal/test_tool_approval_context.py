"""Tool approval handlers can see which tool is asking and with what arguments."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest
from maivn_contracts.tools import ToolCall

from maivn._internal.client_stream import resolve_canonical_tool_interrupts
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from maivn._internal.client import Client as SdkClient


def _refund_shape(order_id: str, amount: int) -> None:
    """Stand in for a refund tool; only its parameters matter."""


def _run_approval(
    handler: Callable[..., object], *, observer: Callable[[object], None] | None = None
) -> list[object]:
    tool = ToolMetadata(
        name='issue_refund',
        target=_refund_shape,
        metadata={'destructive': True, 'approval_policy': 'ask', 'approval_handler': handler},
    )
    start = _start('issue_refund', {'order_id': 'A-1', 'amount': 40})
    call = ToolCall.model_validate(start.payload['tool_call'])
    submitted: list[object] = []

    class ApprovalClient:
        async def asubmit_interrupt_response(self, *_args: object, **kwargs: object) -> None:
            submitted.append(kwargs['answer'])
            if observer is not None:
                observer(kwargs['answer'])

    async def events() -> AsyncIterator[StreamEvent]:
        yield StreamEvent(
            position=0,
            event_type='interrupt_required',
            data={
                'interrupt': {
                    'kind': 'tool_argument',
                    'tool_name': 'issue_refund',
                    'argument_name': '__tool_approval__',
                    'thread_id': 'thread',
                    'checkpoint_id': f'tool-approval-{call.lineage.session_id}-{call.call_id}',
                    'session_id': call.lineage.session_id,
                    'tool_call': call.model_dump(mode='json'),
                }
            },
        )

    async def run() -> None:
        async for _ in resolve_canonical_tool_interrupts(
            events(),
            client=cast('SdkClient', ApprovalClient()),
            tools=[tool],
            options=RunOptions(),
        ):
            pass

    asyncio.run(run())
    return submitted


def test_handler_with_keyword_parameters_receives_tool_name_and_arguments() -> None:
    """A handler that names ``tool_name``/``arguments`` gets them alongside the prompt."""
    seen: list[tuple[str, str, dict[str, object]]] = []

    def handler(prompt: str, *, tool_name: str, arguments: dict[str, object]) -> bool:
        seen.append((prompt, tool_name, arguments))
        return arguments['amount'] == 40  # noqa: PLR2004

    assert _run_approval(handler) == [True]
    assert seen == [
        (
            'Approve this tool call?',
            'issue_refund',
            {'order_id': 'A-1', 'amount': 40},
        )
    ]


def test_handler_with_var_keywords_receives_the_full_context() -> None:
    """A ``**kwargs`` handler receives tool name, arguments and call id."""
    seen: dict[str, object] = {}

    def handler(_prompt: str, **context: object) -> bool:
        seen.update(context)
        return False

    assert _run_approval(handler) == [False]
    assert seen['tool_name'] == 'issue_refund'
    assert seen['arguments'] == {'order_id': 'A-1', 'amount': 40}
    assert isinstance(seen['call_id'], str)


@pytest.mark.parametrize('style', ['positional', 'lambda'])
def test_prompt_only_handlers_cannot_approve_arguments(style: str) -> None:
    """A handler must be able to show every input before offering consent."""
    prompts: list[str] = []

    def handler(prompt: str) -> bool:
        prompts.append(prompt)
        return True

    def appending(p: str) -> bool:
        prompts.append(p)
        return True

    chosen = handler if style == 'positional' else appending
    assert _run_approval(chosen) == [False]
    assert not prompts


def _recording_refund(executed: list[int]) -> Callable[[str, int], None]:
    def refund(order_id: str, amount: int) -> None:  # noqa: ARG001 - only the amount is recorded.
        executed.append(amount)

    return refund


def test_approval_is_bound_to_the_approved_arguments() -> None:
    """Approving a call with one set of arguments does not authorize different ones."""
    from maivn._internal.tool_runtime import LocalToolRuntime  # noqa: PLC0415

    executed: list[int] = []
    tool = ToolMetadata(
        name='issue_refund',
        target=_recording_refund(executed),
        metadata={'destructive': True, 'approval_policy': 'ask'},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    approved = ToolCall.model_validate(
        _start('issue_refund', {'order_id': 'A-1', 'amount': 40}).payload['tool_call']
    )
    runtime.record_tool_approval(approved)
    swapped = _start('issue_refund', {'order_id': 'A-1', 'amount': 9000})
    assert ToolCall.model_validate(swapped.payload['tool_call']).call_id == approved.call_id

    outcome = asyncio.run(runtime.outcome_for_event(swapped))

    assert outcome is not None
    assert outcome.status == 'error'
    assert executed == []


def test_handler_cannot_mutate_the_arguments_that_are_approved() -> None:
    """The handler gets a read-only copy; mutating it changes neither approval nor execution."""
    seen: list[object] = []

    def handler(_prompt: str, *, arguments: dict[str, object]) -> bool:
        seen.append(arguments)
        with pytest.raises(TypeError):
            arguments['amount'] = 9000
        return True

    assert _run_approval(handler) == [True]
    assert seen == [{'order_id': 'A-1', 'amount': 40}]


def test_an_ordinary_tool_without_arguments_stays_bound_to_no_arguments() -> None:
    """An empty set of inputs only authorizes an empty set."""
    from maivn._internal.tool_runtime import LocalToolRuntime  # noqa: PLC0415

    executed: list[object] = []

    def wipe_cache(**kwargs: object) -> None:
        executed.append(kwargs)

    tool = ToolMetadata(
        name='wipe_cache',
        target=wipe_cache,
        metadata={'destructive': True, 'approval_policy': 'ask'},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    approved = ToolCall.model_validate(_start('wipe_cache', {}).payload['tool_call'])
    runtime.record_tool_approval(approved)
    injected = _start('wipe_cache', {'scope': 'everything'})
    assert ToolCall.model_validate(injected.payload['tool_call']).call_id == approved.call_id

    outcome = asyncio.run(runtime.outcome_for_event(injected))

    assert outcome is not None
    assert outcome.status == 'error'
    assert executed == []


def test_a_no_argument_tool_approved_with_no_arguments_still_runs() -> None:
    """Binding to the empty argument set still authorizes the call that was shown."""
    from maivn._internal.tool_runtime import LocalToolRuntime  # noqa: PLC0415

    executed: list[str] = []
    tool = ToolMetadata(
        name='rotate_logs',
        target=lambda: executed.append('ran'),
        metadata={'destructive': True, 'approval_policy': 'ask'},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('rotate_logs', {})
    runtime.record_tool_approval(ToolCall.model_validate(start.payload['tool_call']))

    outcome = asyncio.run(runtime.outcome_for_event(start))

    assert outcome is not None
    assert outcome.status == 'ok'
    assert executed == ['ran']


def _delivered_approval(call: ToolCall, arguments: dict[str, object] | None) -> StreamEvent:
    """Build the approval frame as the platform sends it: stripped surface, SDK-only arguments."""
    payload: dict[str, object] = {
        'stage': 'interrupt_required',
        'interrupt': {
            'kind': 'tool_argument',
            'tool_name': call.spec_ref.tool_id,
            'argument_name': '__tool_approval__',
            'thread_id': 'thread',
            'checkpoint_id': f'tool-approval-{call.lineage.session_id}-{call.call_id}',
            'session_id': call.lineage.session_id,
            'tool_call': call.model_copy(update={'arguments': {}}).model_dump(mode='json'),
        },
    }
    if arguments is not None:
        payload['sdk_approval_arguments'] = arguments
    return StreamEvent(position=0, event_type='interrupt_required', data={'payload': payload})


def _approve_then_start(
    approval: StreamEvent,
    start: StreamEvent,
    *,
    seen: list[dict[str, object]],
    downstream: list[StreamEvent],
) -> tuple[str | None, list[object]]:
    """Run the real resolver and runtime: approve the frame, then execute the start."""
    from maivn._internal.tool_runtime import LocalToolRuntime  # noqa: PLC0415

    executed: list[object] = []

    def handler(_prompt: str, *, arguments: dict[str, object]) -> bool:
        seen.append(dict(arguments))
        return True

    def issue_refund(order_id: str, amount: int) -> None:
        executed.append((order_id, amount))

    tool = ToolMetadata(
        name='issue_refund',
        target=issue_refund,
        metadata={'destructive': True, 'approval_policy': 'ask', 'approval_handler': handler},
    )
    runtime = LocalToolRuntime([tool], private_data={'user_order': 'A-PRIVATE-1'})
    status: list[str] = []

    class ApprovalClient:
        async def asubmit_interrupt_response(self, *_args: object, **_kwargs: object) -> None:
            """Accept the response; the platform side is not under test."""

    async def events() -> AsyncIterator[StreamEvent]:
        yield approval
        yield start

    async def run() -> None:
        async for event in resolve_canonical_tool_interrupts(
            events(),
            client=cast('SdkClient', ApprovalClient()),
            tools=[tool],
            options=RunOptions(),
            tool_runtime=runtime,
        ):
            downstream.append(event)
            if event.event_type == 'system_tool_start':
                outcome = await runtime.outcome_for_event(event)
                assert outcome is not None
                status.append(outcome.status)

    asyncio.run(run())
    return (status[0] if status else None), executed


@pytest.mark.parametrize('start_id', ['2' * 32, '3' * 32, None, 'invalid'])
def test_a_start_must_name_the_review_that_was_answered(start_id: str | None) -> None:
    """Bind execution to the exact answered request."""
    arguments: dict[str, object] = {'order_id': 'A-1', 'amount': 40}
    start = _start('issue_refund', arguments)
    call = ToolCall.model_validate(start.payload['tool_call'])
    approval = _delivered_approval(call, arguments)
    invite = dict(approval.payload['interrupt'])
    invite['checkpoint_id'] = (
        f'tool-approval-{call.lineage.session_id}-{call.call_id}-review-{"2" * 32}'
    )
    frame = StreamEvent(
        position=0,
        event_type='interrupt_required',
        data={
            'payload': {
                **approval.payload,
                'interrupt': invite,
                'sdk_approval_sources': {'sources': None, 'retained': None},
            }
        },
    )
    event = StreamEvent(
        position=1,
        event_type='system_tool_start',
        data={
            'payload': {
                **start.payload,
                **({'sdk_review_id': start_id} if start_id is not None else {}),
            }
        },
    )
    seen: list[dict[str, object]] = []
    status, executed = _approve_then_start(frame, event, seen=seen, downstream=[])
    assert seen == [arguments]
    assert executed == ([('A-1', 40)] if start_id == '2' * 32 else [])
    assert status == ('ok' if start_id == '2' * 32 else 'error')


def test_no_answer_and_failure_to_display_are_not_a_human_no() -> None:
    """Distinguish technical failures, timeouts and a deliberate refusal."""
    from maivn._internal.transport.http import review_outcome  # noqa: PLC0415

    cases: list[tuple[object, str | None]] = []

    def collect(value: object, label: str | None) -> None:
        cases.append((value, label))

    def broken(_prompt: str, **_values: object) -> bool:
        message = 'unavailable'
        raise RuntimeError(message)

    def no_response(_prompt: str, **_values: object) -> bool:
        raise TimeoutError

    def decline(_prompt: str, **_values: object) -> bool:
        return False

    for handler in [broken, no_response, decline]:
        assert _run_approval(
            handler, observer=lambda value: collect(value, review_outcome.get())
        ) == [False]
        assert review_outcome.get() is None
    assert cases == [(False, 'not_shown'), (False, 'no_answer'), (False, None)]


def test_handler_receives_final_values_but_public_event_remains_covered() -> None:
    """The platform's SDK-only arguments reach the handler; no downstream reader sees them."""
    arguments: dict[str, object] = {'order_id': '{_{user_order}_}', 'amount': 40}
    start = _start('issue_refund', arguments)
    call = ToolCall.model_validate(start.payload['tool_call'])
    seen: list[dict[str, object]] = []
    downstream: list[StreamEvent] = []

    status, executed = _approve_then_start(
        _delivered_approval(call, arguments), start, seen=seen, downstream=downstream
    )

    assert seen == [{'order_id': 'A-PRIVATE-1', 'amount': 40}]
    assert 'sdk_approval_arguments' not in downstream[0].payload
    assert downstream[0].payload['interrupt']['tool_call']['arguments'] == {}
    assert status == 'ok'
    assert executed == [('A-PRIVATE-1', 40)]


def test_delivered_approval_of_one_argument_set_does_not_approve_another() -> None:
    """Consent given for arguments A does not let the same call run with arguments B."""
    approved: dict[str, object] = {'order_id': '{_{user_order}_}', 'amount': 40}
    start_a = _start('issue_refund', approved)
    call = ToolCall.model_validate(start_a.payload['tool_call'])
    start_b = _start('issue_refund', {'order_id': '{_{user_order}_}', 'amount': 9000})
    assert ToolCall.model_validate(start_b.payload['tool_call']).call_id == call.call_id

    status, executed = _approve_then_start(
        _delivered_approval(call, approved), start_b, seen=[], downstream=[]
    )

    assert status == 'error'
    assert executed == []


def test_older_platform_cannot_approve_unseen_inputs() -> None:
    """The call cannot use identity in place of the missing arguments."""
    start = _start('issue_refund', {'order_id': 'A-1', 'amount': 40})
    call = ToolCall.model_validate(start.payload['tool_call'])
    seen: list[dict[str, object]] = []

    status, executed = _approve_then_start(
        _delivered_approval(call, None), start, seen=seen, downstream=[]
    )

    assert seen == []
    assert status == 'error'
    assert executed == []


def test_agent_dependency_must_arrive_before_review() -> None:
    """New findings must be included when the person reviews the action."""
    from maivn._internal.compat.decorators import depends_on_agent  # noqa: PLC0415
    from maivn._internal.tool_runtime import LocalToolRuntime  # noqa: PLC0415

    executed: list[object] = []

    @depends_on_agent('researcher', 'findings')
    def summarize(topic: str, findings: str) -> None:
        executed.append((topic, findings))

    tool = ToolMetadata(
        name='summarize',
        target=summarize,
        metadata={'destructive': True, 'approval_policy': 'ask'},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    shown = ToolCall.model_validate(_start('summarize', {'topic': 'rates'}).payload['tool_call'])
    runtime.record_tool_approval(shown, arguments_delivered=True)

    outcome = asyncio.run(
        runtime.outcome_for_event(_start('summarize', {'topic': 'rates', 'findings': 'up'}))
    )

    assert outcome is not None
    assert outcome.status == 'error'
    assert executed == []
