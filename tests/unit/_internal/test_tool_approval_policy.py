# pyright: reportPrivateUsage=false
# ruff: noqa: SLF001 - the consent store is private.
"""An approval policy is obeyed on every tool, whoever collects the answer."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping

import pytest
from maivn_contracts.tools import ToolCall

from maivn import Agent, toolify
from maivn._internal.client import Client
from maivn._internal.client_stream import (
    PendingToolApproval,
    resolve_canonical_tool_interrupts,
)
from maivn._internal.compat.decorators import InterruptDependency
from maivn._internal.models import RunOptions, StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime, collect_interrupt_value
from tests.unit._internal.test_runtime_tool_runtime_characterization import _start

_ORDINARY = [{}, {'permissions': ['write']}]


class _Http:
    """Accept or refuse the answers a client posts."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.answers: list[object] = []

    async def post_run_start(
        self, _path: str, payload: Mapping[str, Mapping[str, object]], *, saved_answer: bool = False
    ) -> dict[str, object]:
        """Record one posted answer the way the platform receives it."""
        assert saved_answer is False
        if self.failures:
            self.failures -= 1
            message = 'concurrent job limit'
            raise RuntimeError(message)
        self.answers.append(payload['answer']['value'])
        return {'thread_id': 'thread', 'session_id': 'session', 'stream_position': 0}


def _client(monkeypatch: pytest.MonkeyPatch, http: _Http) -> Client:
    client = Client(api_key='test-key')

    def fake(**_kwargs: object) -> _Http:
        return http

    monkeypatch.setattr(client, '_http', fake)
    return client


def _checkpoint(call: ToolCall) -> str:
    return f'tool-approval-{call.lineage.session_id}-{call.call_id}'


def _interrupt(call: ToolCall) -> StreamEvent:
    return StreamEvent(
        position=0,
        event_type='interrupt_required',
        data={
            'interrupt': {
                'kind': 'tool_argument',
                'tool_name': call.spec_ref.tool_id,
                'argument_name': '__tool_approval__',
                'thread_id': 'thread',
                'checkpoint_id': _checkpoint(call),
                'session_id': call.lineage.session_id,
                'tool_call': call.model_copy(update={'arguments': {}}).model_dump(mode='json'),
            }
        },
    )


def _run(
    client: Client,
    metadata: dict[str, object],
    *,
    origin: str | None = None,
    answers: tuple[object, ...] = (),
) -> tuple[list[str], str]:
    """Pause on one approval, submit each outside answer, then start the call."""
    calls: list[str] = []
    tool = ToolMetadata(name='note', target=lambda: calls.append('ran'), metadata=metadata)
    runtime = LocalToolRuntime([tool], private_data=None)
    start = _start('note')
    call = ToolCall.model_validate(start.payload['tool_call'])

    async def events() -> AsyncIterator[StreamEvent]:
        yield _interrupt(call)
        yield start

    async def run() -> str:
        status = ''
        async for event in resolve_canonical_tool_interrupts(
            events(),
            client=client,
            tools=[tool],
            options=RunOptions(origin=origin),
            tool_runtime=runtime,
        ):
            if event.event_type == 'interrupt_required':
                for answer in answers:
                    try:
                        await client.asubmit_interrupt_response(
                            'thread', _checkpoint(call), answer=answer, responded_by='person'
                        )
                    except RuntimeError:
                        continue
            if event.event_type == 'system_tool_start':
                outcome = await runtime.outcome_for_event(event)
                assert outcome is not None
                status = outcome.status
        return status

    return calls, asyncio.run(run())


@pytest.mark.parametrize('labels', _ORDINARY)
@pytest.mark.parametrize('policy', ['ask', 'deny'])
def test_an_unapproved_ordinary_tool_never_runs(policy: str, labels: dict[str, object]) -> None:
    """The last check in this process refuses even when the platform started the call."""
    calls: list[str] = []
    tool = ToolMetadata(
        name='note',
        target=lambda: calls.append('ran'),
        metadata={**labels, 'approval_policy': policy},
    )
    outcome = asyncio.run(
        LocalToolRuntime([tool], private_data=None).outcome_for_event(_start('note'))
    )
    assert outcome is not None
    assert outcome.status == 'error'
    assert outcome.error.code == 'tool_authorization_required'
    assert 'rivileged' not in outcome.error.message
    assert calls == []


@pytest.mark.parametrize('labels', _ORDINARY)
@pytest.mark.parametrize('policy', [{}, {'approval_policy': 'allow'}])
def test_an_ordinary_tool_without_a_limit_still_runs(
    policy: dict[str, object], labels: dict[str, object]
) -> None:
    """'allow' and no setting keep running without a question."""
    calls: list[str] = []
    tool = ToolMetadata(
        name='note', target=lambda: calls.append('ran'), metadata={**labels, **policy}
    )
    outcome = asyncio.run(
        LocalToolRuntime([tool], private_data=None).outcome_for_event(_start('note'))
    )
    assert outcome is not None
    assert outcome.status == 'ok'
    assert calls == ['ran']


@pytest.mark.parametrize('labels', [*_ORDINARY, {'destructive': True}])
@pytest.mark.parametrize('approved', [True, False])
def test_an_answer_given_in_studio_decides_the_call(
    monkeypatch: pytest.MonkeyPatch, labels: dict[str, object], *, approved: bool
) -> None:
    """Studio collects the answer itself and submits it through this process's client."""
    http = _Http()
    calls, status = _run(
        _client(monkeypatch, http),
        {**labels, 'approval_policy': 'ask'},
        origin='studio',
        answers=(approved,),
    )
    assert http.answers == [approved]
    assert (calls, status) == ((['ran'], 'ok') if approved else ([], 'error'))


def test_a_studio_answer_the_platform_refused_can_be_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the concurrent job limit the person sends the same answer a second time."""
    http = _Http(failures=1)
    calls, status = _run(
        _client(monkeypatch, http),
        {'approval_policy': 'ask'},
        origin='studio',
        answers=(True, True),
    )
    assert (calls, status, http.answers) == (['ran'], 'ok', [True])


@pytest.mark.parametrize('policy', ['ask', 'deny'])
@pytest.mark.parametrize('how', ['constructor', 'add_tool'])
def test_a_limit_recorded_on_a_function_holds_however_it_is_registered(
    policy: str, how: str
) -> None:
    """``maivn.toolify`` registers nothing, but the limits written with it are kept."""

    @toolify(destructive=True, metadata={'approval_policy': policy, 'approval_handler': bool})
    def wipe(table: str) -> str:
        return table

    agent = Agent(
        name='ops',
        system_prompt='Work.',
        api_key='test-key',
        tools=[wipe] if how == 'constructor' else [],
    )
    if how == 'add_tool':
        agent.add_tool(wipe)
    (registered,) = agent.tools
    assert isinstance(registered, ToolMetadata)
    assert registered.metadata['approval_policy'] == policy
    assert registered.metadata['destructive'] is True


def test_a_registration_can_change_a_recorded_policy() -> None:
    """What the author writes at registration is the later, more specific word."""

    @toolify(destructive=True, metadata={'approval_policy': 'deny'})
    def wipe(table: str) -> str:
        return table

    agent = Agent(name='ops', system_prompt='Work.', api_key='test-key')
    agent.add_tool(wipe, metadata={'approval_policy': 'allow'})
    (registered,) = agent.tools
    assert isinstance(registered, ToolMetadata)
    assert registered.metadata == {'approval_policy': 'allow', 'destructive': True}


def test_a_terminal_reporter_never_answers_for_the_approval_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``verbose=True`` shows progress; the author's own rule still decides."""
    asked: list[str] = []

    class _Reporter:
        def get_input(self, prompt: str, **_kwargs: object) -> str:
            asked.append(prompt)
            return 'yes'

    monkeypatch.setattr('maivn._internal.tool_runtime.get_current_reporter', _Reporter)
    dependency = InterruptDependency(
        arg_name='__tool_approval__',
        input_handler=lambda _prompt: False,
        prompt='Approve?',
        input_type='boolean',
    )
    assert asyncio.run(collect_interrupt_value(dependency, tool_name='note')) is False
    assert asked == []


def test_a_second_yes_that_fails_leaves_the_accepted_one_standing() -> None:
    """Two people can press Yes at once, and one of the two answers can get lost."""
    tool = ToolMetadata(name='note', target=lambda: None, metadata={'approval_policy': 'ask'})
    runtime = LocalToolRuntime([tool], private_data=None)
    call = ToolCall.model_validate(_start('note').payload['tool_call'])
    pending = PendingToolApproval(runtime, call, arguments_delivered=False)
    accepted, lost = pending.record(), pending.record()
    assert accepted == lost
    pending.withdraw(lost)
    assert runtime._tool_approvals == {accepted}
    pending.withdraw(accepted)
    assert runtime._tool_approvals == set()


def test_a_no_after_a_yes_that_never_arrived_is_final(monkeypatch: pytest.MonkeyPatch) -> None:
    """Consent whose submission failed is withdrawn, so a later No cannot run the tool."""
    calls, status = _run(
        _client(monkeypatch, _Http(failures=1)),
        {'approval_policy': 'ask'},
        origin='studio',
        answers=(True, False),
    )
    assert (calls, status) == ([], 'error')


def test_only_a_boolean_yes_from_studio_approves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text that looks like a yes is not consent."""
    calls, status = _run(
        _client(monkeypatch, _Http()),
        {'approval_policy': 'ask'},
        origin='studio',
        answers=('yes',),
    )
    assert (calls, status) == ([], 'error')


@pytest.mark.parametrize('handler', [None, 'not-callable'])
def test_a_tool_nobody_can_approve_is_refused_at_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, handler: object
) -> None:
    """Without a handler the run gets a No instead of waiting for a person."""
    http = _Http()
    with caplog.at_level(logging.WARNING, logger='maivn'):
        calls, status = _run(
            _client(monkeypatch, http), {'approval_policy': 'ask', 'approval_handler': handler}
        )
    assert (calls, status, http.answers) == ([], 'error', [False])
    assert "'note'" in caplog.text
    assert 'approval_handler' in caplog.text


def _registered(policy: dict[str, object]) -> Callable[[], None]:
    agent = Agent(name='keeper', api_key='test-key')

    @agent.toolify(metadata=policy)
    def note() -> None:
        """Save a note."""

    return note


def test_registering_ask_without_a_handler_warns(caplog: pytest.LogCaptureFixture) -> None:
    """The developer learns about it when the agent is created, not at the first call."""
    with caplog.at_level(logging.WARNING, logger='maivn'):
        _registered({'approval_policy': 'ask'})
    assert [record.levelname for record in caplog.records] == ['WARNING']
    assert "'note'" in caplog.text


@pytest.mark.parametrize(
    'policy',
    [
        {},
        {'approval_policy': 'allow'},
        {'approval_policy': 'deny'},
        {'approval_policy': 'ask', 'approval_handler': bool},
    ],
)
def test_other_registrations_do_not_warn(
    caplog: pytest.LogCaptureFixture, policy: dict[str, object]
) -> None:
    """Only a tool that can never be approved is worth a warning."""
    with caplog.at_level(logging.WARNING, logger='maivn'):
        _registered(policy)
    assert caplog.records == []
