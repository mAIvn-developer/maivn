# ruff: noqa: PLR0913 - preserve the public Agent and Swarm call signatures.
"""Methods with identical contracts on both authoring scopes.

Both dataclasses bind these functions directly. Their constructors, public
class hierarchy and scope-specific execution defaults stay independent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, cast, overload

from maivn._internal.api.async_stream import run_blocking
from maivn._internal.compat.interrupts import (
    FollowupInputHandler,
    FollowupQuestionsConfig,
    default_terminal_followup,
)
from maivn._internal.compat.invocation import EventInvocationBuilder, run_abatch, run_batch
from maivn._internal.scope.followup import FollowupInvocationBuilder
from maivn._internal.scope.options import messages_with_system_prompt
from maivn._internal.scope.preparation import merge_system_tools_config
from maivn._internal.scope.skill_authoring import append_unique
from maivn._internal.scope.tools import compile_scope_tools
from maivn._internal.thread import BoundThread

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable, Mapping

    from pydantic import BaseModel

    from maivn._internal.client import Client
    from maivn._internal.compat.options import SystemToolsConfig
    from maivn._internal.compat.privacy import DocumentAdjustmentResponse, RedactionPreviewResponse
    from maivn._internal.decisions.flow import DecisionInvocationBuilder
    from maivn._internal.decisions.flow_models import DecisionQuestion
    from maivn._internal.decisions.gates import DecisionRequirement
    from maivn._internal.decisions.runtime import DecisionClient
    from maivn._internal.models import (
        ApprovalDecision,
        InvokeResponse,
        JsonObject,
        RunOptions,
        StreamEvent,
        ThreadAccepted,
        ThreadState,
        ToolMetadata,
    )
    from maivn._internal.scope.agent import Agent
    from maivn._internal.scope.swarm import Swarm
    from maivn.messages import SdkMessagesInput


def _client(scope: Agent | Swarm) -> Client:
    # Each scope owns its credential check and client resolution.
    return scope._client  # pyright: ignore[reportPrivateUsage] # noqa: SLF001 - scope implementation.


def decide(
    self: Agent | Swarm,
    name: str,
    *,
    client: DecisionClient,
    questions: Mapping[str, DecisionQuestion],
    at: Literal['before', 'after'] = 'before',
    require: DecisionRequirement | None = None,
    max_concurrency: int = 4,
    native_batch: bool = False,
) -> DecisionInvocationBuilder:
    """Declare optional decisions around an invocation without executing them."""
    from maivn._internal.decisions.flow import (  # noqa: PLC0415 - avoid initialization cycles.
        DecisionInvocationBuilder,
    )

    return DecisionInvocationBuilder(self, client).decide(
        name,
        questions=questions,
        at=at,
        require=require,
        max_concurrency=max_concurrency,
        native_batch=native_batch,
    )


def allow_followup_questions(
    self: Agent | Swarm,
    *,
    input_handler: FollowupInputHandler = default_terminal_followup,
    max_questions: int = 3,
    max_questions_per_thread: int = 10,
    response_schema: JsonObject | type[BaseModel] | None = None,
    timeout: int | None = None,
) -> FollowupInvocationBuilder:
    """Return an inline per-call builder that enables runtime follow-up questions."""
    return FollowupInvocationBuilder(
        self,
        FollowupQuestionsConfig(
            input_handler=input_handler,
            max_questions=max_questions,
            max_questions_per_thread=max_questions_per_thread,
            response_schema=response_schema,
            timeout=timeout,
        ),
    )


def events(
    self: Agent | Swarm,
    *,
    include: Iterable[str] | str | None = None,
    exclude: Iterable[str] | str | None = None,
    on_event: Callable[[dict[str, object]], None] | None = None,
    auto_verbose: bool = False,
) -> EventInvocationBuilder:
    """Return a bound event-stream invocation wrapper."""
    return EventInvocationBuilder(
        self,
        include=include,
        exclude=exclude,
        on_event=on_event,
        auto_verbose=auto_verbose,
    )


def preview_redaction(
    self: Agent | Swarm, prompt: SdkMessagesInput, **preview_options: object
) -> RedactionPreviewResponse:
    """Preview the shielded copy this scope would send, system prompt included.

    Prepends ``system_prompt`` exactly as :meth:`invoke` does, so
    ``preview.approved_messages()`` can be passed straight back to
    :meth:`invoke` with ``RunOptions(redaction_preview_id=...)``. Keyword
    options are those of :meth:`Client.preview_redaction`.
    """
    return run_blocking(lambda: self.apreview_redaction(prompt, **preview_options))


async def apreview_redaction(
    self: Agent | Swarm, prompt: SdkMessagesInput, **preview_options: object
) -> RedactionPreviewResponse:
    """Asynchronously preview the shielded copy, system prompt included."""
    messages = messages_with_system_prompt(prompt, self.system_prompt)
    preview = cast(
        'Callable[..., Awaitable[RedactionPreviewResponse]]', _client(self).apreview_redaction
    )
    return await preview(messages, **preview_options)


def adjust_documents(
    self: Agent | Swarm, prompt: SdkMessagesInput | None = None, **adjust_options: object
) -> DocumentAdjustmentResponse:
    """Pre-run document outline, skew, and tilt adjustment (enabled by default)."""
    return run_blocking(lambda: self.aadjust_documents(prompt, **adjust_options))


async def aadjust_documents(
    self: Agent | Swarm, prompt: SdkMessagesInput | None = None, **adjust_options: object
) -> DocumentAdjustmentResponse:
    """Asynchronously adjust document outline, skew, and tilt before invocation."""
    messages = (
        messages_with_system_prompt(prompt, self.system_prompt, turn_scoped=True)
        if prompt is not None
        else None
    )
    adjust = cast(
        'Callable[..., Awaitable[DocumentAdjustmentResponse]]',
        _client(self).aadjust_documents,
    )
    return await adjust(messages, **adjust_options)


@overload
def batch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: Literal[False] = False,
    **invoke_kwargs: object,
) -> list[InvokeResponse]: ...


@overload
def batch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: Literal[True],
    **invoke_kwargs: object,
) -> list[InvokeResponse | BaseException]: ...


def batch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: bool = False,
    **invoke_kwargs: object,
) -> list[InvokeResponse] | list[InvokeResponse | BaseException]:
    """Invoke this scope for multiple inputs concurrently.

    ``max_concurrency=None`` uses ``DEFAULT_BATCH_CONCURRENCY`` (shared with
    :meth:`abatch`). With ``return_exceptions=True`` a failing input yields
    its exception in place and the other inputs still return.
    """
    return run_batch(
        self,
        inputs,
        max_concurrency=max_concurrency,
        invoke_kwargs=invoke_kwargs,
        return_exceptions=return_exceptions,
    )


@overload
async def abatch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: Literal[False] = False,
    **invoke_kwargs: object,
) -> list[InvokeResponse]: ...


@overload
async def abatch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: Literal[True],
    **invoke_kwargs: object,
) -> list[InvokeResponse | BaseException]: ...


async def abatch(
    self: Agent | Swarm,
    inputs: Iterable[SdkMessagesInput],
    *,
    max_concurrency: int | None = None,
    return_exceptions: bool = False,
    **invoke_kwargs: object,
) -> list[InvokeResponse] | list[InvokeResponse | BaseException]:
    """Asynchronously invoke this scope for multiple inputs concurrently.

    Same concurrency default and ``return_exceptions`` semantics as :meth:`batch`.
    """
    return await run_abatch(
        self,
        inputs,
        max_concurrency=max_concurrency,
        invoke_kwargs=invoke_kwargs,
        return_exceptions=return_exceptions,
    )


def start_thread(
    self: Agent | Swarm,
    messages: SdkMessagesInput,
    *,
    options: RunOptions | None = None,
) -> ThreadAccepted:
    """Start a thread session for this scope."""
    return run_blocking(lambda: self.astart_thread(messages, options=options))


def post_thread_message(
    self: Agent | Swarm,
    thread_id: str,
    message: SdkMessagesInput,
    *,
    options: RunOptions | None = None,
) -> ThreadAccepted:
    """Continue a thread with a user message."""
    return run_blocking(lambda: self.apost_thread_message(thread_id, message, options=options))


def time_travel_thread(
    self: Agent | Swarm,
    thread_id: str,
    *,
    checkpoint_id: str,
    message: SdkMessagesInput,
    branch_from_message_id: str | None = None,
    options: RunOptions | None = None,
) -> ThreadAccepted:
    """Continue this scope from a prior checkpoint without changing thread id."""
    return run_blocking(
        lambda: self.atime_travel_thread(
            thread_id,
            checkpoint_id=checkpoint_id,
            message=message,
            branch_from_message_id=branch_from_message_id,
            options=options,
        )
    )


def submit_approval(
    self: Agent | Swarm,
    thread_id: str,
    interrupt_id: str,
    *,
    decision: ApprovalDecision,
) -> ThreadAccepted:
    """Submit a thread approval decision."""
    return _client(self).submit_approval(thread_id, interrupt_id, decision=decision)


async def asubmit_approval(
    self: Agent | Swarm,
    thread_id: str,
    interrupt_id: str,
    *,
    decision: ApprovalDecision,
) -> ThreadAccepted:
    """Submit a thread approval decision asynchronously."""
    return await _client(self).asubmit_approval(thread_id, interrupt_id, decision=decision)


def get_thread(self: Agent | Swarm, thread_id: str) -> ThreadState:
    """Fetch thread state and history."""
    return _client(self).get_thread(thread_id)


async def aget_thread(self: Agent | Swarm, thread_id: str) -> ThreadState:
    """Fetch thread state and history asynchronously."""
    return await _client(self).aget_thread(thread_id)


def thread(
    self: Agent | Swarm, thread_id: str | None = None, *, options: RunOptions | None = None
) -> BoundThread:
    """Bind a conversation identity while preserving this scope's execution defaults."""
    return BoundThread(
        self,
        thread_id,
        options=options,
        pass_thread_id=True,
        session_events=lambda session_id, replay_options: _client(self).stream_session(
            session_id, options=replay_options
        ),
    )


def thread_events(
    self: Agent | Swarm,
    thread_id: str,
    *,
    options: RunOptions | None = None,
) -> Generator[StreamEvent, None, None]:
    """Stream thread events."""
    return _client(self).thread_events(thread_id, options=options)


async def athread_events(
    self: Agent | Swarm,
    thread_id: str,
    *,
    options: RunOptions | None = None,
) -> AsyncGenerator[StreamEvent, None]:
    """Stream thread events asynchronously."""
    events = _client(self).athread_events(thread_id, options=options)
    try:
        async for event in events:
            yield event
    finally:
        await events.aclose()


def compile_tools(self: Agent | Swarm) -> list[ToolMetadata]:
    """Return the v1-compatible cached local tool metadata list."""
    return compile_scope_tools(self)


def resolve_system_tools_config(
    self: Agent | Swarm,
    override: object = None,
    *,
    allow_private: bool | None = None,
) -> SystemToolsConfig:
    """Merge the scope's system-tool defaults with optional per-call values.

    ``allow_private``, when set, wins over the scope's
    ``allow_private_in_system_tools`` and any ``allow_private_data``.
    """
    return merge_system_tools_config(
        self.system_tools_config,
        override,
        allow_private=self.allow_private_in_system_tools,
        allow_private_override=allow_private,
    )


def attach_skill(self: Agent | Swarm, skill_id: str) -> str:
    """Pin one stored skill for explicit injection on future runs."""
    append_unique(self.attached_skill_ids, skill_id)
    return skill_id
