# ruff: noqa: PLR0913 - preserve the public Agent and Swarm call signatures.
"""Methods with identical contracts on both authoring scopes.

Both dataclasses bind these functions directly. Their constructors, public
class hierarchy and scope-specific execution defaults stay independent.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Literal, cast, overload

from maivn._internal.api.async_stream import run_blocking
from maivn._internal.claiming import RunReport
from maivn._internal.compat.interrupts import (
    FollowupInputHandler,
    FollowupQuestionsConfig,
    default_terminal_followup,
)
from maivn._internal.compat.invocation import EventInvocationBuilder, run_abatch, run_batch
from maivn._internal.compat.logging import get_logger
from maivn._internal.models import RunOptions
from maivn._internal.scope.followup import FollowupInvocationBuilder
from maivn._internal.scope.options import messages_with_system_prompt
from maivn._internal.scope.preparation import merge_system_tools_config
from maivn._internal.scope.skill_authoring import append_unique
from maivn._internal.scope.tools import compile_scope_tools
from maivn._internal.serving import (
    HEARTBEAT_INTERVAL_SECONDS,
    ServingSession,
    build_serving_manifest,
    resolve_project_id,
)
from maivn._internal.thread import BoundThread

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable, Mapping

    from maivn_contracts.agents import ServingTransport
    from pydantic import BaseModel

    from maivn._internal.claiming import ClaimedWork, ClaimListener, WorkRunner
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
        StreamEvent,
        ThreadAccepted,
        ThreadState,
        ToolMetadata,
    )
    from maivn._internal.scope.agent import Agent
    from maivn._internal.scope.swarm import Swarm
    from maivn._internal.serving import ServingListener
    from maivn.messages import SdkMessagesInput


_RESPOND_TO_A_NO_URL = 'https://developer.maivn.io/docs/tools#respond-to-a-no'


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


def serving(
    self: Agent | Swarm,
    *,
    project_id: str | None = None,
    agent_id: str | None = None,
    version: int | None = None,
    transport: ServingTransport = 'worker',
    endpoint_url: str | None = None,
    heartbeat_interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    listener: ServingListener | None = None,
    runner: WorkRunner | None = None,
    claim_listener: ClaimListener | None = None,
    client: Client | None = None,
) -> ServingSession:
    """Build the serving session this process would announce, without announcing.

    Useful when serving has to be composed with other work
    (``async with agent.serving(...):``); :meth:`serve` is the whole-process
    form. Identity defaults to this scope's ``agent_id`` (or name) and
    ``version``, shared with its trigger declarations. Per-session overrides
    do not retarget triggers that have already been declared or registered.

    ``runner`` is what a claimed fire is actually run against. It defaults
    to this agent or swarm, which is the only sensible answer for the worker
    transport: the process announced it, so the work belongs to it.
    A webhook-transport process receives its work as a signed push instead,
    so it takes no runner and never claims.

    ``client`` is who *announces*, which is not always who *runs*. It
    defaults to this agent's own client, the right answer for `maivn serve`
    in a developer's environment. It exists because Studio serves an app it
    has open from its own process: the announcement is then Studio's - its
    credential, its heartbeat, its lifetime - while the agent keeps running
    against whatever client the app gave it.

    Without the override an app whose client is a stub cannot be served at
    all. The bundled sample is exactly that: a `MockTransport` over a fake
    key, and because a Client shares one transport across every origin
    unless told otherwise, its announcement never left the process. It came
    back as the stub's own 404, indistinguishable from the server
    refusing a stranger.
    """
    resolved_runner = runner
    if resolved_runner is None and transport == 'worker':
        resolved_runner = self._claimed_work_runner  # pyright: ignore[reportPrivateUsage] - scope implementation.
    announcing = client if client is not None else _client(self)
    scope_id = self._scope_id  # pyright: ignore[reportPrivateUsage] - scope implementation.
    return ServingSession(
        announcing,
        project_id=resolve_project_id(project_id, announcing.config),
        manifest=build_serving_manifest(
            self,
            agent_id=agent_id if agent_id is not None else scope_id,
            version=self.version if version is None else version,
            transport=transport,
            endpoint_url=endpoint_url,
        ),
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        listener=listener,
        runner=resolved_runner,
        claim_listener=claim_listener,
    )


async def claimed_work_runner(self: Agent | Swarm, work: ClaimedWork) -> RunReport:
    """Run one claimed fire against this agent or swarm and return what it produced.

    The platform hands over an event and the message binding the trigger
    declared; the binding is rendered here because only this process can -
    the instructions, the tools and any callable the binding names all live
    here. Correlation travels as ``thread_id`` so a trigger that fires
    repeatedly for one session continues that conversation instead of
    starting a new one each time.

    The run is named after the fire and the claim it was handed out under, so
    the platform finds this run's record, not that of another run in the same
    conversation. A second attempt has another claim and so a name of its own.

    The usage goes back with the answer. A served run persists in the
    ledger like any other and meters like any other, and this process is
    the only one that can see what the run consumed - the tokens were spent
    here, against whatever client this agent holds. The platform records
    the number as self-attested, because that is what it is.
    """
    response = await self.ainvoke(
        work.messages(),
        thread_id=work.session_id,
        options=RunOptions(invocation_id=f'{work.invocation_id}-{work.claim_token}'),
    )
    if response.output_withheld:
        names = dict.fromkeys(refused.tool for refused in response.refused_tools)
        # The run is done: an application's own log handler must not turn it into a failure.
        with contextlib.suppress(Exception):
            get_logger().warning(
                'The answer of run %s was not sent, because a person did not approve %s. '
                'To send a message after a No, give the agent a final tool that writes it: %s',
                work.session_id,
                ', '.join(names) or 'a step',
                _RESPOND_TO_A_NO_URL,
            )
    return RunReport(
        output=response.response,
        usage=response.usage,
        output_withheld=response.output_withheld,
    )


async def serve(
    self: Agent | Swarm,
    *,
    project_id: str | None = None,
    agent_id: str | None = None,
    version: int | None = None,
    transport: ServingTransport = 'worker',
    endpoint_url: str | None = None,
    heartbeat_interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    listener: ServingListener | None = None,
    runner: WorkRunner | None = None,
    claim_listener: ClaimListener | None = None,
) -> None:
    """Announce this agent or swarm to the platform and serve it until stopped.

    A swarm is served as one unit: each fire is one run of the whole roster.

    We do not host agents: this process is the agent, so publishing a
    version means announcing that it is running here and heartbeating until
    it is not. The platform learns an identity and a fingerprint of the
    runnable definition; the instructions, model settings and tool schemas
    never leave.

    On the worker transport - the default - this also claims the work the
    agent's triggers produce, runs it here, and reports the result. Nothing
    is pushed at this process; it asks. Returns after a clean stop, which is
    also what Ctrl-C produces: the DELETE goes out on the way past, and a
    fire taken but not finished is handed back rather than lost.
    """
    await self.serving(
        project_id=project_id,
        agent_id=agent_id,
        version=version,
        transport=transport,
        endpoint_url=endpoint_url,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        listener=listener,
        runner=runner,
        claim_listener=claim_listener,
    ).run()
