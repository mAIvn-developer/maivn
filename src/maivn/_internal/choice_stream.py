"""Validate a caller-only review separately from the public question and event log."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import UUID

from maivn_contracts.runtime import SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall
from pydantic import ValidationError

from maivn._internal.wire import interrupt_declarations

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from maivn_contracts.runtime import InterruptResponse

    from maivn._internal.client import Client
    from maivn._internal.compat.decorators import InterruptDependency
    from maivn._internal.models import RunOptions, ToolMetadata
    from maivn._internal.tool_runtime import LocalToolRuntime


@dataclass(frozen=True, slots=True, repr=False)
class CheckpointReply:
    """Carry an asserted subject outside the answer and any optional review receipt."""

    answer: InterruptResponse
    user_id: str
    preview_id: UUID | None = None


@dataclass(frozen=True, slots=True, repr=False)
class _Offer:
    thread_id: str
    wait_id: str
    preview_id: UUID
    call: ToolCall

    def check_resumed(self, thread_id: str, session_id: str) -> None:
        if thread_id != self.thread_id or session_id != self.call.lineage.session_id:
            message = 'The answer did not resume the reviewed run.'
            raise ValueError(message)


_PLAIN = re.compile(r'tool-(?:approval-w?|argument-)[0-9a-f]{32}')
_FOLLOWUP = re.compile(r'followup-[0-9a-f]{32}')
_RECEIPT_VERSION = 4


def review_receipt(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        receipt = UUID(value)
    except ValueError:
        return None
    return receipt if str(receipt) == value and receipt.version == _RECEIPT_VERSION else None


def checkpoint_id_kind(wait: str) -> str | None:
    """Recognize only current opaque ids, never older call-derived ids."""
    if _FOLLOWUP.fullmatch(wait):
        return 'followup'
    if _PLAIN.fullmatch(wait):
        return 'approval' if wait.startswith('tool-approval-') else 'argument'
    if wait.startswith('tool-choice-') and review_receipt(wait.removeprefix('tool-choice-')):
        return 'choice'
    return None


def _offer(
    question: Mapping[str, object],
    private: Mapping[str, object] | None,
    dependency: InterruptDependency,
    thread_id: str | None,
) -> _Offer | None:
    if private is None or set(private) != {'version', 'preview_id', 'approval_choice', 'arguments'}:
        return None
    label = dependency.approval_choice
    receipt = review_receipt(private['preview_id'])
    wait = question.get('checkpoint_id')
    thread = question.get('thread_id')
    if (
        label is None
        or private['approval_choice'] != label
        or type(private['version']) is not int
        or private['version'] != 1
        or receipt is None
        or not isinstance(wait, str)
        or not wait.startswith('tool-choice-')
        or checkpoint_id_kind(wait) != 'choice'
        or not isinstance(thread, str)
        or not thread
        or (thread_id and thread != thread_id)
        or question.get('argument_name') != dependency.arg_name
        or question.get('prompt_source') != 'authored'
        or question.get('response_schema') != {'type': 'string', 'enum': list(dependency.choices)}
    ):
        return None
    try:
        call = ToolCall.model_validate(question.get('tool_call'))
    except ValidationError:
        return None
    supplied = private['arguments']
    if (
        call.spec_ref.namespace != 'sdk'
        or call.spec_ref.version != 'v1'
        or call.spec_ref.tool_id != question.get('tool_name')
        or call.lineage.session_id != question.get('session_id')
        or call.lineage.invocation_id != question.get('invocation_id')
        or call.arguments
        or call.retained_dependencies is not None
        or not isinstance(supplied, dict)
    ):
        return None
    arguments = cast('dict[str,object]', supplied)
    if arguments.get(dependency.arg_name) != label:
        return None
    return _Offer(
        thread, wait, receipt, call.model_copy(update={'arguments': arguments}, deep=True)
    )


@dataclass(frozen=True, slots=True, repr=False)
class InterruptFrame:
    """Keep the original identities and SDK-only values detached from public events."""

    question: Mapping[str, object]
    private: Mapping[str, object] | None
    event_type: str
    routing: object = None

    @property
    def scoped(self) -> bool:
        """Identify held questions separately from pre-checkpoint composite ids."""
        return _PLAIN.fullmatch(str(self.question.get('checkpoint_id'))) is not None

    def accepts_detail(self, options: RunOptions, tools: Sequence[ToolMetadata]) -> bool:
        """Ensure the same authored detail was requested for this run and tool."""
        question = self.question
        if (
            self.event_type != 'interrupt_required'
            or self.private is not None
            or not str(question.get('checkpoint_id')).startswith('tool-argument-')
            or question.get('argument_name') == '__tool_approval__'
            or question.get('prompt_source') != 'authored'
            or (options.thread_id and options.thread_id != question.get('thread_id'))
            or (options.session_id and options.session_id != question.get('session_id'))
            or (options.invocation_id and options.invocation_id != question.get('invocation_id'))
        ):
            return False
        try:
            call = ToolCall.model_validate(question.get('tool_call'))
        except ValidationError:
            return False
        matched = [tool for tool in tools if tool.name == question.get('tool_name')]
        if (
            len(matched) != 1
            or call.spec_ref.namespace != 'sdk'
            or call.spec_ref.version != 'v1'
            or call.spec_ref.tool_id != question.get('tool_name')
            or call.arguments
            or call.retained_dependencies is not None
            or call.lineage.relation is not None
            or call.lineage.session_id != question.get('session_id')
            or call.lineage.invocation_id != question.get('invocation_id')
        ):
            return False
        declared = [
            item
            for item in interrupt_declarations(matched[0])
            if item['arg_name'] == question.get('argument_name')
        ]
        return len(declared) == 1 and declared[0] == {
            'arg_name': question.get('argument_name'),
            'question': question.get('question'),
            'prompt_source': 'authored',
            'response_schema': question.get('response_schema'),
        }

    def can_publish(self) -> bool:
        """Reject a malformed public review containing the private arguments."""
        if not self.scoped and not str(self.question.get('checkpoint_id')).startswith(
            'tool-choice-'
        ):
            return True
        try:
            call = ToolCall.model_validate(self.question.get('tool_call'))
        except ValidationError:
            return False
        return not call.arguments and call.retained_dependencies is None

    async def review(
        self,
        dependency: InterruptDependency | None,
        client: Client,
        options: RunOptions,
        runtime: LocalToolRuntime | None,
    ) -> None:
        """Deliver only a matching review and withdraw consent when submission fails."""
        if dependency is None or runtime is None or self.event_type != 'interrupt_required':
            return
        offer = _offer(self.question, self.private, dependency, options.thread_id)
        if offer is None or (
            options.session_id and offer.call.lineage.session_id != options.session_id
        ):
            return
        try:
            choice = await runtime.review_choice(offer.call, argument_name=dependency.arg_name)
            if not isinstance(choice, str) or choice not in dependency.choices:
                runtime.withdraw_choice(offer.call)
                return
            accepted = await client.asubmit_interrupt_response(
                offer.thread_id,
                offer.wait_id,
                answer=CheckpointReply(
                    SingleChoiceInterruptResponse(kind='single_choice', value=choice),
                    options.user_id,
                    offer.preview_id,
                ),
                responded_by=options.user_id,
                surface='sdk',
            )
            offer.check_resumed(accepted.thread_id, accepted.session_id)
        except BaseException:
            runtime.withdraw_choice(offer.call)
            raise
