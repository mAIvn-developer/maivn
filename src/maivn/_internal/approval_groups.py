"""Local presentation of ready SDK actions. Only an opaque receipt leaves the process."""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

from maivn_contracts.runtime import SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall
from pydantic import BaseModel, ConfigDict, Field

from maivn._internal.compat.interrupts import call_input_handler
from maivn._internal.live_choice import marked_choice
from maivn._internal.local_action_review import accepts_review
from maivn._internal.tool_authority import registration_safety_labels

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from maivn._internal.choice_stream import InterruptFrame
    from maivn._internal.local_action_review import LocalAction
    from maivn._internal.models import ToolMetadata
    from maivn._internal.tool_runtime import LocalToolRuntime

_PROMPT = 'Approve all of these actions?'


@dataclass(frozen=True, slots=True, repr=False)
class ActionReply:
    """Keep the grants together until delivery succeeds."""

    keys: tuple[str, ...] = ()
    reason: Literal['not_shown', 'no_answer'] | None = 'not_shown'
    answer: object = False


def _presenter(tool: ToolMetadata, name: str) -> Callable[..., object]:
    handler = tool.metadata.get('approval_group_handler')
    if (
        tool.metadata.get('approval_group') != name
        or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', name)
        or registration_safety_labels(tool.metadata).approval_policy != 'ask'
        or not accepts_review(tool.metadata.get('approval_handler'))
        or marked_choice(tool) is not None
        or (isinstance(tool.target, type) and issubclass(tool.target, BaseModel))
        or not callable(handler)
    ):
        message = 'An approval group needs an ask rule and individual and group review handlers.'
        raise ValueError(message)
    try:
        inspect.signature(handler).bind(_PROMPT, actions=())
    except (TypeError, ValueError) as exc:
        message = 'The approval_group_handler must accept the prompt and actions.'
        raise ValueError(message) from exc
    return handler


def validate_groups(tools: Sequence[ToolMetadata]) -> None:
    """Only a deliberate shared registration can replace individual questions."""
    presenters: dict[str, object] = {}
    for tool in tools:
        if 'approval_group' not in tool.metadata and 'approval_group_handler' not in tool.metadata:
            continue
        name = tool.metadata.get('approval_group')
        if not isinstance(name, str):
            message = 'An approval_group must have a name.'
            raise TypeError(message)
        handler = _presenter(tool, name)
        if presenters.setdefault(name, handler) is not handler:
            message = 'All tools in an approval group must share one approval_group_handler.'
            raise ValueError(message)


class _Member(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    call: ToolCall
    sources: dict[str, dict[str, str | None]] | None
    review_id: str = Field(pattern=r'^[0-9a-f]{32}$')

    def bind(self, values: dict[str, object], primary: ToolCall) -> ToolCall:
        line = self.call.lineage
        if (
            self.call.arguments
            or self.call.spec_ref.namespace != 'sdk'
            or self.call.spec_ref.version != 'v1'
            or line.session_id != primary.lineage.session_id
            or line.invocation_id != primary.lineage.invocation_id
            or line.agent_id != primary.lineage.agent_id
        ):
            raise ValueError
        call = self.call.model_copy(update={'arguments': values})
        call._review_id = self.review_id  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        call._dependency_sources = self.sources  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        return call


class _Group(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    name: str
    receipt: str
    members: list[_Member] = Field(min_length=2)

    def bind(self, primary: ToolCall) -> list[ToolCall]:
        first = self.members[0]
        if (
            str(UUID(self.receipt)) != self.receipt
            or first.call.call_id != primary.call_id
            or first.call.spec_ref != primary.spec_ref
            or first.call.lineage != primary.lineage
            or first.review_id != primary._review_id  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            or len({m.call.call_id for m in self.members}) != len(self.members)
            or len({m.review_id for m in self.members}) != len(self.members)
        ):
            raise ValueError
        inputs = _Values.model_validate(primary.arguments)
        return [m.bind(v, primary) for m, v in zip(self.members, inputs.actions, strict=True)]


class _Values(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    actions: list[dict[str, object]]


async def _prepare(
    runtime: LocalToolRuntime, calls: list[ToolCall], name: str, held: list[LocalAction]
) -> Callable[..., object]:
    handler = None
    for call in calls:
        tool = runtime.metadata_for_call(call)
        if tool is None:
            raise ValueError
        presenter = _presenter(tool, name)
        if handler is not None and presenter is not handler:
            raise ValueError
        handler = presenter
        action = await runtime.review_action(call)
        if action is None or runtime.begin_action(action, conditional=False) is not False:
            raise ValueError
        held.append(action)
    if handler is None:
        raise ValueError
    return handler


async def _decide(
    group: _Group, runtime: LocalToolRuntime, calls: list[ToolCall], held: list[LocalAction]
) -> ActionReply:
    handler = await _prepare(runtime, calls, group.name, held)
    pairs = list(zip(calls, held, strict=True))
    if not runtime.can_review_together(pairs):
        return ActionReply()
    shown = tuple(
        {'tool_name': action.tool.name, 'call_id': call.call_id, 'arguments': action.shown()}
        for call, action in pairs
    )
    try:
        answer = await call_input_handler(handler, _PROMPT, {'actions': shown})
    except (EOFError, TimeoutError):
        return ActionReply(reason='no_answer')
    if answer is False:
        for action in held:
            runtime.answer_action(action, approved=False)
        return ActionReply(reason=None)
    if answer is not True or not runtime.can_review_together(pairs):
        return ActionReply()
    granted: list[str] = []
    for action in held:
        key = runtime.answer_action(action, approved=True)
        if key is None:
            for saved in granted:
                runtime.withdraw_tool_approval(saved)
            return ActionReply()
        granted.append(key)
    return ActionReply(
        tuple(granted),
        None,
        SingleChoiceInterruptResponse(kind='single_choice', value=group.receipt),
    )


async def group_decision(
    frame: InterruptFrame, primary: ToolCall, runtime: LocalToolRuntime
) -> ActionReply:
    """Fail closed on missing members, an invalid frame or an incomplete review."""
    held: list[LocalAction] = []
    try:
        routing = cast('dict[str, object]', frame.routing)
        if set(routing) != {'group'} or frame.question.get('response_schema') != {
            'anyOf': [{'const': False}, {'type': 'string', 'format': 'uuid'}]
        }:
            return ActionReply()
        group = _Group.model_validate(routing['group'])
        return await _decide(group, runtime, group.bind(primary), held)
    except Exception:  # noqa: BLE001 - never put a private value or a handler error in a reply.
        return ActionReply()
    finally:
        for action in held:
            runtime.close_action(action)
