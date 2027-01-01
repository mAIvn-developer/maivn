"""Review the exact pending server action in the authenticated customer's scope."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING, cast
from unicodedata import normalize

from maivn_contracts.runtime import BooleanInterruptResponse, SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall
from pydantic import ValidationError

from maivn._internal.api.async_stream import run_blocking
from maivn._internal.choice_stream import CheckpointReply, checkpoint_id_kind, review_receipt
from maivn._internal.wire import THREAD_INTERRUPT_REVIEW_PATH

if TYPE_CHECKING:
    from uuid import UUID

    from maivn._internal.client import Client
    from maivn._internal.models import JsonObject, ThreadAccepted, ThreadState
    from maivn._internal.transport.http import HttpJsonClient


def scope_request(http: HttpJsonClient, path: str, user_id: str) -> tuple[HttpJsonClient, str]:
    """Use the same customer for reading, reviewing, cancelling and answering."""
    if user_id == 'sdk-user':
        return http, path + '?user_id=sdk-user'
    return http.for_user(user_id), path


def _invalid() -> ValueError:
    return ValueError('This action cannot be reviewed for the requested question.')


def pending_id(thread: ThreadState) -> str:
    """Require the exact active question. Do not let an identifier rewrite the URL."""
    question, wait = thread.interrupt, thread.active_checkpoint_id
    kind = checkpoint_id_kind(wait) if wait else None
    if (
        thread.status != 'interrupted'
        or not thread.active_session_id
        or question is None
        or wait is None
        or kind is None
        or question.get('kind') != ('agent_followup' if kind == 'followup' else 'tool_argument')
        or question.get('checkpoint_id') != wait
        or question.get('thread_id') != thread.thread_id
        or question.get('session_id') != thread.active_session_id
        or thread.thread_id in {'.', '..'}
        or any(c in thread.thread_id for c in '/\\?#%')
    ):
        raise _invalid()
    return wait


@dataclass(frozen=True, slots=True, repr=False)
class _Pending:
    thread_id: str
    session_id: str
    wait_id: str
    tool_name: str
    call_id: str
    question: str
    argument: str
    choices: tuple[str, ...]
    private_choices: bool


def _choices(schema: object) -> tuple[str, ...]:
    if not isinstance(schema, dict):
        raise _invalid()
    data = cast('dict[str, object]', schema)
    raw = data.get('enum')
    if not isinstance(raw, list) or data != {'type': 'string', 'enum': raw}:
        raise _invalid()
    items = cast('list[object]', raw)
    if not items or not all(isinstance(x, str) and x.strip() for x in items):
        raise _invalid()
    values = tuple(cast('list[str]', items))
    # Check distinguishability before requesting the private action. Preserve
    # the original labels for the exact comparison when the customer replies.
    labels = {normalize('NFKC', value).strip().casefold() for value in values}
    if len(labels) <= 1 or len(labels) != len(values):
        raise _invalid()
    return values


def _review_marker(schema: object) -> bool:
    if not isinstance(schema, dict):
        return False
    data = cast('dict[str, object]', schema)
    return (
        set(data) == {'type', 'writeOnly'}
        and data['type'] == 'string'
        and data['writeOnly'] is True
    )


def _pending(thread: ThreadState) -> _Pending:
    wait = pending_id(thread)
    question = thread.interrupt
    if question is None or checkpoint_id_kind(wait) == 'followup':
        raise _invalid()
    try:
        tool = ToolCall.model_validate(question.get('tool_call'))
    except ValidationError:
        raise _invalid() from None
    prompt, argument = question.get('question'), question.get('argument_name')
    if (
        tool.spec_ref.namespace == 'sdk'
        or tool.spec_ref.tool_id != question.get('tool_name')
        or tool.lineage.session_id != thread.active_session_id
        or tool.lineage.invocation_id != question.get('invocation_id')
        or tool.arguments
        or tool.retained_dependencies is not None
        or not isinstance(prompt, str)
        or not prompt.strip()
        or not isinstance(argument, str)
        or not argument
    ):
        raise _invalid()
    schema = question.get('response_schema')
    kind = checkpoint_id_kind(wait)
    private_choices = (
        kind == 'choice' and prompt == 'Review the proposed action.' and _review_marker(schema)
    )
    if kind == 'approval' and argument == '__tool_approval__' and schema == {'type': 'boolean'}:
        options: tuple[str, ...] = ()
    elif kind == 'choice' and argument != '__tool_approval__':
        options = () if private_choices else _choices(schema)
    else:
        raise _invalid()
    return _Pending(
        thread.thread_id,
        tool.lineage.session_id,
        wait,
        tool.spec_ref.tool_id,
        tool.call_id,
        prompt,
        argument,
        options,
        private_choices,
    )


@dataclass(slots=True, repr=False)
class _Receipt:
    preview_id: UUID | None
    lock: Lock = field(default_factory=Lock, init=False)

    def take(self) -> UUID:
        with self.lock:
            if self.preview_id is None:
                message = 'This action review has already been used.'
                raise ValueError(message)
            value, self.preview_id = self.preview_id, None
            return value


@dataclass(frozen=True, slots=True, repr=False)
class ActionReview:
    """The completed arguments of one hosted action awaiting a person's decision.

    Read the question, tool name and arguments before responding. A list question
    also indicates which choice authorizes the action. Use a fresh review after
    an unsuccessful submission. This view never sends a tool's values back.
    """

    _client: Client
    _pending: _Pending
    _user: str
    _receipt: _Receipt
    _values: str
    approval_choice: str | None

    @property
    def tool_name(self) -> str:
        """Return the name of the action under review."""
        return self._pending.tool_name

    @property
    def question(self) -> str:
        """Return the original question."""
        return self._pending.question

    @property
    def choices(self) -> tuple[str, ...]:
        """List the permitted labels. An empty tuple means a boolean answer."""
        return self._pending.choices

    @property
    def arguments(self) -> JsonObject:
        """Return a detached copy of the arguments shown for this decision."""
        return cast('JsonObject', json.loads(self._values))

    def respond(self, *, answer: bool | str) -> ThreadAccepted:
        """Answer once using a boolean or the exact label from this review."""
        return run_blocking(lambda: self.arespond(answer=answer))

    async def arespond(self, *, answer: bool | str) -> ThreadAccepted:
        """Submit only the selected response and the original receipt."""
        if self.choices and type(answer) is str and answer in self.choices:
            typed: SingleChoiceInterruptResponse | BooleanInterruptResponse = (
                SingleChoiceInterruptResponse(kind='single_choice', value=answer)
            )
        elif not self.choices and type(answer) is bool:
            typed = BooleanInterruptResponse(kind='boolean', value=answer)
        else:
            message = 'Answer with a boolean or an exact choice from this review.'
            raise ValueError(message)
        # Consume before I/O. A lost response cannot prove the server did not act.
        receipt = self._receipt.take()
        target = self._pending
        accepted = await self._client.asubmit_interrupt_response(
            target.thread_id,
            target.wait_id,
            answer=CheckpointReply(typed, self._user, receipt),
            responded_by=self._user,
        )
        if (accepted.thread_id, accepted.session_id) != (target.thread_id, target.session_id):
            message = 'The answer did not resume the reviewed run.'
            raise ValueError(message)
        return accepted


def _with_choices(target: _Pending, raw: object) -> _Pending:
    if not isinstance(raw, dict):
        raise _invalid()
    prompt = cast('dict[str, object]', raw)
    if set(prompt) != {'question', 'response_schema'}:
        raise _invalid()
    text = prompt['question']
    if not isinstance(text, str) or not text.strip():
        raise _invalid()
    return replace(target, question=text, choices=_choices(prompt['response_schema']))


async def load_action(
    client: Client, http: HttpJsonClient, thread: ThreadState, user_id: str
) -> ActionReview:
    """Keep the server's private reply outside the public thread and all stream events."""
    target = _pending(thread)
    path = THREAD_INTERRUPT_REVIEW_PATH.format(
        thread_id=target.thread_id, interrupt_id=target.wait_id
    )
    scoped, path = scope_request(http, path, user_id)
    view = await scoped.post_checkpoint_review(path)
    expected = {
        'wait_id',
        'call_id',
        'tool_name',
        'arguments',
        'approval_choice',
        'preview_id',
    }
    if target.private_choices:
        expected.add('choice_prompt')
    if set(view) != expected:
        raise _invalid()
    receipt = review_receipt(view['preview_id'])
    label, arguments = view['approval_choice'], view['arguments']
    if (
        view['wait_id'] != target.wait_id
        or view['call_id'] != target.call_id
        or view['tool_name'] != target.tool_name
        or receipt is None
        or not isinstance(arguments, dict)
    ):
        raise _invalid()
    values = cast('JsonObject', arguments)
    if target.private_choices:
        target = _with_choices(target, view['choice_prompt'])
    if target.choices:
        if (
            not isinstance(label, str)
            or label not in target.choices
            or values.get(target.argument) != label
        ):
            raise _invalid()
    elif label is not None:
        raise _invalid()
    try:
        saved = json.dumps(values, allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise _invalid() from None
    return ActionReview(client, target, user_id, _Receipt(receipt), saved, label)
