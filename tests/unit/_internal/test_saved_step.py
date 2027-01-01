# pyright: reportPrivateUsage=false
"""One approved step runs later, in another process, with exactly what a person saw."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest
from maivn_contracts.tools import ToolCall
from pydantic import BaseModel

from maivn._internal.compat.decorators import (
    depends_on_agent,
    depends_on_interrupt,
    depends_on_private_data,
    depends_on_tool,
)
from maivn._internal.errors import ToolBlockedError
from maivn._internal.models import ToolMetadata
from maivn._internal.scope.agent import Agent
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import _call_payload

if TYPE_CHECKING:
    from collections.abc import Callable

    from maivn_contracts.tools import ToolOutcomeVariant


def _call(tool_id: str, arguments: dict[str, object] | None = None) -> ToolCall:
    return ToolCall.model_validate(_call_payload(tool_id, arguments))


ASK: dict[str, object] = {'approval_policy': 'ask'}


class Reply(BaseModel):
    """A form step's input."""

    text: str


def _run(
    tool: ToolMetadata,
    arguments: dict[str, object],
    private_data: dict[object, object] | None = None,
) -> ToolOutcomeVariant:
    runtime = LocalToolRuntime([tool], private_data=private_data)
    return asyncio.run(runtime.run_saved_call(_call(tool.name, arguments=arguments)))


def _code(outcome: ToolOutcomeVariant) -> str:
    assert outcome.status == 'error'
    return outcome.error.code


def test_runs_a_tool_that_asks_with_the_saved_inputs() -> None:
    """A new process never heard the yes, so an ordinary call would be refused."""
    sent: list[tuple[str, str]] = []

    def send(to: str, text: str) -> str:
        sent.append((to, text))
        return 'sent'

    outcome = _run(
        ToolMetadata(name='send', target=send, metadata=ASK), {'to': 'a@b.c', 'text': 'Hello'}
    )

    assert outcome.status == 'ok'
    assert outcome.result == 'sent'
    assert sent == [('a@b.c', 'Hello')]


def test_uses_the_saved_words_of_another_agent() -> None:
    """The other agent isn't asked again. Without its words the step doesn't run."""
    writer = Agent(name='writer', system_prompt='Write.', api_key='test-key')

    @depends_on_agent(writer, arg_name='reply')
    def send(reply: str) -> str:
        return reply

    tool = ToolMetadata(name='send', target=send, metadata=ASK)

    outcome = _run(tool, {'reply': 'Dear Ann'})
    assert outcome.status == 'ok'
    assert outcome.result == 'Dear Ann'
    assert _code(_run(tool, {})) == 'saved_step_changed'


def test_saved_optional_writer_can_be_omitted_when_there_is_no_text() -> None:
    """A saved omission means no optional text. No writer needs to run during recovery."""

    @depends_on_agent('writer', arg_name='note')
    def send(subject: str, note: str | None = None) -> list[str | None]:
        return [subject, note]

    tool = ToolMetadata(name='send', target=send, metadata=ASK)
    result = _run(tool, {'subject': 'Notice'})
    assert result.status == 'ok'
    assert result.result == ['Notice', None]


def test_saved_omission_never_adds_an_unseen_message() -> None:
    """A nonempty fallback must be part of the actual saved decision."""
    sent: list[str] = []

    @depends_on_agent('writer', arg_name='note')
    def send(note: str = 'Replacement') -> None:
        sent.append(note)

    tool = ToolMetadata(name='send', target=send, metadata=ASK)
    assert _code(_run(tool, {})) == 'saved_step_changed'
    assert not sent
    assert _run(tool, {'note': 'As reviewed'}).status == 'ok'
    assert sent == ['As reviewed']


def test_text_that_looks_like_a_placeholder_stays_text() -> None:
    """The person saw these words. A private value must not take their place."""

    def send(text: str) -> str:
        return text

    text = 'Your key is {_{api_key}_}'
    outcome = _run(
        ToolMetadata(name='send', target=send, metadata=ASK), {'text': text}, {'api_key': 'secret'}
    )

    assert outcome.status == 'ok'
    assert outcome.result == text


def test_adds_the_private_value_the_step_declares() -> None:
    """Passwords and keys aren't saved. They come from the flow itself."""
    seen: list[str] = []

    @depends_on_private_data(data_key='mail_key', arg_name='key')
    def send(text: str, key: str) -> str:
        seen.append(key)
        return text

    tool = ToolMetadata(name='send', target=send, metadata=ASK)

    assert _run(tool, {'text': 'Hi'}, {'mail_key': 'k'}).status == 'ok'
    assert seen == ['k']
    assert _code(_run(tool, {'text': 'Hi'})) == 'saved_step_changed'
    assert _code(_run(tool, {'text': 'Hi', 'key': 'x'}, {'mail_key': 'k'})) == 'saved_step_changed'
    assert seen == ['k']


@pytest.mark.parametrize('answer', [{}, {'approved': False}, {'approved': 'yes'}, {'approved': 1}])
def test_a_question_needs_a_real_yes(answer: dict[str, object]) -> None:
    """A saved detail question cannot grant approval, even when its answer is true."""
    calls: list[object] = []

    @depends_on_interrupt(arg_name='approved', input_handler=input, input_type='boolean')
    def pass_on(text: str, approved: object) -> str:
        calls.append(approved)
        return text

    tool = ToolMetadata(name='pass_on', target=pass_on)

    assert _code(_run(tool, {'text': 'Hi', **answer})) == 'saved_step_changed'
    assert calls == []
    assert _code(_run(tool, {'text': 'Hi', 'approved': True})) == 'saved_step_changed'
    assert calls == []


def test_a_step_that_takes_another_tools_result_is_refused() -> None:
    """Only a plain copy of that result was saved, which may not be what the step expects."""

    def find() -> str:
        raise AssertionError

    @depends_on_tool(find, arg_name='order')
    def refund(order: object) -> str:
        raise AssertionError(order)

    tool = ToolMetadata(name='refund', target=refund)
    assert _code(_run(tool, {})) == 'saved_step_changed'
    assert _code(_run(tool, {'order': {'id': 'A-1'}})) == 'saved_step_changed'


def test_a_hook_cannot_change_what_was_approved() -> None:
    """The person approved one recipient."""

    def send(to: list[str]) -> list[str]:
        return to

    def add(payload: object) -> None:
        cast('dict[str, dict[str, list[str]]]', payload)['arguments']['to'].append('x@y.z')

    outcome = _run(
        ToolMetadata(name='send', target=send, metadata=ASK, before_execute=add), {'to': ['a@b.c']}
    )

    assert outcome.status == 'ok'
    assert outcome.result == ['a@b.c']


def test_an_error_never_repeats_the_inputs() -> None:
    """Private values are real here, and the error leaves this process."""

    def send(text: str) -> None:
        raise RuntimeError(text)

    def stop(_payload: object) -> None:
        reason = 'Ann Smith'
        raise ToolBlockedError(reason)

    for hook in (None, stop):
        tool = ToolMetadata(name='send', target=send, metadata=ASK, before_execute=hook)
        outcome = _run(tool, {'text': 'Ann Smith'})
        assert outcome.status == 'error'
        assert 'Ann' not in outcome.model_dump_json()


def test_saved_validation_cannot_repeat_a_dictionary_key(caplog: pytest.LogCaptureFixture) -> None:
    """A validation path can hold the person's input even when the value is omitted."""
    seen: list[object] = []

    class Report(BaseModel):
        items: dict[str, int]

    def record(payload: dict[str, object]) -> None:
        seen.append(payload['error'])

    tool = ToolMetadata(name='report', target=Report, metadata=ASK, after_execute=record)
    outcome = _run(tool, {'items': {'synthetic-review-key-15': 'synthetic-invalid-count'}})
    assert _code(outcome) == 'sdk_tool_validation_error'
    assert len(seen) == 1
    for value in ('synthetic-review-key-15', 'synthetic-invalid-count'):
        assert value not in outcome.model_dump_json()
        assert value not in str(seen)
        assert value not in caplog.text


def test_saved_tool_failure_uses_a_safe_hook_error(caplog: pytest.LogCaptureFixture) -> None:
    """The error field must be safe before it reaches the hook or the outbound refusal."""
    seen: list[object] = []

    def apply(text: str) -> None:
        raise RuntimeError(text)

    def record(payload: dict[str, object]) -> None:
        seen.append(payload['error'])

    tool = ToolMetadata(name='apply', target=apply, metadata=ASK, after_execute=record)
    marker = 'synthetic-approved-detail-795'
    outcome = _run(tool, {'text': marker})
    assert _code(outcome) == 'sdk_tool_error'
    assert len(seen) == 1
    assert marker not in str(seen)
    assert marker not in outcome.model_dump_json()
    assert marker not in caplog.text


def test_a_step_that_is_gone_or_denied_does_not_run() -> None:
    """The flow's code decides, as it does for every call."""

    def send() -> None:
        raise AssertionError

    runtime = LocalToolRuntime([], private_data=None)
    assert _code(asyncio.run(runtime.run_saved_call(_call('send')))) == 'saved_step_changed'
    denied = ToolMetadata(name='send', target=send, metadata={'approval_policy': 'deny'})
    assert _code(_run(denied, {})) == 'tool_authorization_required'


def test_runs_once_per_process() -> None:
    """A repeated message must not start it twice."""
    calls: list[int] = []
    tool = ToolMetadata(name='send', target=lambda: calls.append(1), metadata=ASK)
    runtime = LocalToolRuntime([tool], private_data=None)

    async def twice() -> list[ToolOutcomeVariant]:
        call = _call('send')
        return list(await asyncio.gather(*(runtime.run_saved_call(call) for _ in range(2))))

    first, second = asyncio.run(twice())

    assert first.status == 'ok'
    assert _code(second) == 'saved_step_used'
    assert calls == [1]


def test_the_steps_own_hooks_still_run() -> None:
    """A check the developer put before the step can still stop it."""
    calls: list[str] = []

    def stop(_payload: object) -> None:
        reason = 'closed today'
        raise ToolBlockedError(reason)

    def note(_payload: object) -> None:
        calls.append('before')

    def tool(before: Callable[..., object] | None) -> ToolMetadata:
        return ToolMetadata(
            name='send', target=lambda: calls.append('sent'), metadata=ASK, before_execute=before
        )

    assert _code(_run(tool(stop), {})) == 'tool_blocked_by_hook'
    assert calls == []
    assert _run(tool(note), {}).status == 'ok'
    assert calls == ['before', 'sent']


def test_inputs_are_checked_against_the_steps_own_types() -> None:
    """A form step gets its form, not a loose dictionary."""

    def send(reply: Reply) -> str:
        return reply.text

    tool = ToolMetadata(name='send', target=send, metadata=ASK)

    outcome = _run(tool, {'reply': {'text': 'Hi'}})
    assert outcome.status == 'ok'
    assert outcome.result == 'Hi'
    assert _code(_run(tool, {'reply': {'text': 3}})) == 'sdk_tool_validation_error'


def test_knows_which_input_takes_the_yes() -> None:
    """Whoever saved the step may be wrong about it, so the tool itself is asked."""

    @depends_on_interrupt(arg_name='approved', input_handler=lambda _prompt: True)
    def send(text: str, *, approved: bool, copy: bool = False) -> str:
        return f'{text} {approved} {copy}'

    @depends_on_interrupt(arg_name='text', input_handler=lambda _prompt: '')
    def words(text: str) -> str:
        return text

    asks = LocalToolRuntime.asks_through
    tool = ToolMetadata(name='send', target=send)
    assert not any(asks(tool, name) for name in ('approved', 'copy', None))
    assert not asks(ToolMetadata(name='words', target=words), 'text')
    assert not asks(ToolMetadata(name='send', target=send, metadata=ASK), 'approved')
    policy = ToolMetadata(name='plain', target=str, metadata=ASK)
    assert [asks(policy, name) for name in (None, 'text')] == [True, False]
    assert not asks(ToolMetadata(name='plain', target=str), None)


def test_a_saved_call_cannot_use_files_from_a_previous_workspace() -> None:
    """A restarted runtime no longer has the workspace that was shown at approval."""

    class Workspace:
        def sdk_private_workspace(self) -> None:
            pytest.fail('a saved step must not reopen a workspace')

        def send(self, text: str) -> str:
            del text
            pytest.fail('a saved step must not call a workspace tool')

    tool = ToolMetadata(name='send', target=Workspace().send, metadata=ASK)
    assert _code(_run(tool, {'text': 'Saved'})) == 'saved_step_changed'
