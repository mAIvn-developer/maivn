"""A yes for an ordinary question must never authorize a different action."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from maivn_contracts.tools import ToolCall

from maivn import Agent, depends_on_interrupt, depends_on_private_data
from maivn._internal.live_choice import approval_question
from maivn._internal.local_action_review import LocalReviews
from maivn._internal.tool_runtime import LocalToolRuntime, collect_interrupt_value
from maivn._internal.wire import _function_tool_spec, invocation_tools
from tests.unit._internal.test_local_action_review import _ask, _Sink
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start
from tests.unit._internal.test_saved_step import _run

if TYPE_CHECKING:
    from collections.abc import Mapping

    from maivn._internal.compat.decorators import InputType
    from maivn._internal.compat.tooling import ToolTarget
    from maivn._internal.models import ToolMetadata


def _yes(_prompt: str, **_kwargs: object) -> bool:
    return True


def _prepare(target: ToolTarget, handler: object = _yes) -> ToolMetadata:
    agent = Agent(name='author', api_key='local-test', base_url='http://testserver')
    agent.add_tool(
        target, destructive=True, metadata={'approval_policy': 'ask', 'approval_handler': handler}
    )
    (tool,) = agent.compile_tools()
    invocation_tools([tool], [])
    return tool


@pytest.mark.parametrize('answer', [True, False])
def test_action_only_runs_once_after_exact_review(*, answer: bool) -> None:
    """Ask once after collecting details. Supply the approved input only to that exact call."""
    questions: list[tuple[str, dict[str, object]]] = []
    ran: list[tuple[str, bool, bool]] = []

    def confirm(prompt: str, *, arguments: Mapping[str, object]) -> bool:
        questions.append((prompt, dict(arguments)))
        return answer

    @depends_on_interrupt(
        'approved', confirm, prompt='Send this reply?', input_type='boolean', approval=True
    )
    @depends_on_interrupt('attach', _yes, prompt='Attach the form?', input_type='boolean')
    def reply(text: str, *, approved: bool, attach: bool) -> None:
        ran.append((text, approved, attach))

    tool = _prepare(reply, confirm)
    spec = _function_tool_spec(tool)
    assert [entry['arg_name'] for entry in spec['interrupt_dependencies']] == ['attach']
    assert set(spec['input_schema']['properties']) == {'text'}
    assert spec['approval_policy'] == 'ask'
    event = _start('reply', {'text': 'Here', 'attach': True})
    runtime = LocalToolRuntime([tool], private_data=None, canonical_interrupts=True)
    sink = _Sink()
    asyncio.run(_ask(tool, runtime, event, sink))
    assert questions == [('Send this reply?', {'text': 'Here', 'attach': True})]
    assert sink.received == [answer]
    for _ in range(2):
        asyncio.run(runtime.outcome_for_event(event))
    assert ran == ([('Here', True, True)] if answer else [])


@pytest.mark.parametrize('arguments', [{'approved': True}, {'approved': False}, {}])
def test_an_action_cannot_supply_its_own_yes(arguments: dict[str, object]) -> None:
    """An unreviewed start, including one carrying its own flag, is never authorized."""
    asked: list[str] = []
    ran: list[bool] = []

    def confirm(prompt: str, **_kwargs: object) -> bool:
        asked.append(prompt)
        return True

    @depends_on_interrupt('approved', confirm, approval=True)
    def publish(*, approved: bool) -> None:
        ran.append(approved)

    tool = _prepare(publish, confirm)
    event = _start('publish', arguments)
    runtime = LocalToolRuntime([tool], private_data=None)
    if arguments:
        asyncio.run(_ask(tool, runtime, event, _Sink()))
    outcome = asyncio.run(runtime.outcome_for_event(event))
    assert outcome is not None
    assert outcome.status == 'error'
    assert not asked
    assert not ran


def test_ordinary_boolean_does_not_authorize_a_run() -> None:
    """An ordinary detail stays in the declaration even when its name looks affirmative."""

    @depends_on_interrupt('approved', _yes, prompt='Approved before?', input_type='boolean')
    def inspect_message(*, approved: bool) -> bool:
        return approved

    agent = Agent(name='reader', api_key='local-test')
    agent.add_tool(inspect_message)
    (tool,) = agent.compile_tools()
    spec = _function_tool_spec(tool)
    assert spec['interrupt_dependencies'][0]['arg_name'] == 'approved'
    assert spec.get('approval_policy') != 'ask'


def test_saved_action_uses_only_a_real_approval_without_an_answer_in_the_call() -> None:
    """The verified saved action supplies the marker locally. No caller may provide it."""
    calls: list[tuple[str, bool]] = []

    @depends_on_interrupt('approved', _yes, input_type='boolean', approval=True)
    def reply(text: str, *, approved: bool) -> str:
        calls.append((text, approved))
        return text

    tool = _prepare(reply)
    assert LocalToolRuntime.asks_through(tool, None)
    assert not LocalToolRuntime.asks_through(tool, 'approved')
    assert _run(tool, {'text': 'Shown', 'approved': True}).status == 'error'
    assert _run(tool, {'text': 'Shown'}).status == 'ok'
    assert calls == [('Shown', True)]


def test_a_saved_boolean_preference_cannot_start_an_action() -> None:
    """An ordinary input question has no authority to start work after a restart."""
    seen: list[bool] = []

    @depends_on_interrupt('include_note', _yes, input_type='boolean')
    def send(*, include_note: bool) -> None:
        seen.append(include_note)

    agent = Agent(name='mail', api_key='local-test')
    agent.add_tool(send)
    (tool,) = agent.compile_tools()
    assert not LocalToolRuntime.asks_through(tool, 'include_note')
    assert _run(tool, {'include_note': True}).status == 'error'
    assert not seen


def test_an_explicit_approval_requires_an_ask_policy() -> None:
    """Dropping the action policy must refuse registration, even for a yes handler."""

    @depends_on_interrupt('approved', _yes, input_type='boolean', approval=True)
    def publish(*, approved: bool) -> bool:
        return approved

    agent = Agent(name='publisher', api_key='local-test')
    agent.add_tool(publish)
    with pytest.raises(ValueError, match='approval'):
        invocation_tools(agent.compile_tools(), [])


def test_rejects_a_second_source_for_the_approval() -> None:
    """A personal value and a human decision cannot share the same input."""

    @depends_on_private_data('value', arg_name='approved')
    @depends_on_interrupt('approved', _yes, input_type='boolean', approval=True)
    def publish(*, approved: bool) -> bool:
        return approved

    with pytest.raises(ValueError, match='approval'):
        _prepare(publish)


def test_rejects_two_approval_declarations() -> None:
    """A single action needs one authoritative question."""

    @depends_on_interrupt('approved', _yes, input_type='boolean', approval=True)
    @depends_on_interrupt('confirmed', _yes, input_type='boolean', approval=True)
    def publish(*, approved: bool, confirmed: bool) -> bool:
        return approved and confirmed

    with pytest.raises(ValueError, match='approval'):
        _prepare(publish)


@pytest.mark.parametrize('kind', ['text', 'choice', 'number'])
def test_approval_requires_a_boolean(kind: InputType) -> None:
    """Free text and lists cannot be interpreted as an explicit boolean approval."""
    with pytest.raises(ValueError, match='boolean'):
        depends_on_interrupt('answer', _yes, input_type=kind, approval=True)(_yes)


@pytest.mark.parametrize('remove_policy', [True, False])
def test_gated_input_cannot_be_supplied_to_a_changed_registration(*, remove_policy: bool) -> None:
    """An SDK call bound as an approval cannot be reclassified while running."""
    ran: list[bool] = []

    @depends_on_interrupt('approved', _yes, approval=True)
    def send(*, approved: bool) -> None:
        ran.append(approved)

    tool = _prepare(send)
    runtime = LocalToolRuntime([tool], private_data=None)
    if remove_policy:
        tool.metadata.pop('approval_policy')
        tool.metadata.pop('destructive', None)
    else:
        tool.metadata['approval_policy'] = 'allow'
    event = _start('send', {'approved': True})
    outcome = asyncio.run(runtime.outcome_for_event(event))
    assert outcome is not None
    assert outcome.status == 'error'
    assert not ran


def test_an_approval_input_cannot_be_collected_as_an_ordinary_answer() -> None:
    """An approval dependency is available only to the full review flow."""

    @depends_on_interrupt('approved', _yes, input_type='boolean', approval=True)
    def send(*, approved: bool) -> bool:
        return approved

    tool = _prepare(send)
    gate = approval_question(tool)
    assert gate is not None
    with pytest.raises(ValueError, match=r'^$'):
        asyncio.run(collect_interrupt_value(gate, tool_name='send'))
    call = ToolCall.model_validate(_start('send').payload['tool_call'])
    sealed = LocalReviews().seal(call, tool, {'approved': False})
    with pytest.raises(ValueError, match=r'^$'):
        sealed.shown()
    tool.metadata.pop('approval_handler')
    assert not LocalToolRuntime.asks_through(tool, None)
    runtime = LocalToolRuntime([tool], private_data=None)
    assert asyncio.run(runtime.review_action(call)) is None
