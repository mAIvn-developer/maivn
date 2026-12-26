"""SDK-local function-tool execution driven by canonical SSE events."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast, get_type_hints

from maivn_contracts.artifacts import GeneratedFile, GeneratedFiles
from maivn_contracts.tools import (
    ErrorToolOutcome,
    OkToolOutcome,
    ToolCall,
    ToolOutcomeError,
    ToolOutcomeVariant,
)
from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from maivn._internal.api.async_stream import owning_tool_loop
from maivn._internal.compat.decorators import (
    INTERRUPT_DEPENDENCIES_ATTR,
    PRIVATE_DATA_DEPENDENCIES_ATTR,
    TOOL_DEPENDENCIES_ATTR,
    AgentDependency,
    InterruptDependency,
    PrivateDataDependency,
    ToolDependency,
)
from maivn._internal.compat.interrupts import typed_interrupt_answer
from maivn._internal.decisions.dependencies import (
    dependency_arg_names,
    dispatch_decision_target,
    execute_decision_call,
    validate_decision_dependencies,
)
from maivn._internal.errors import ToolBlockedError
from maivn._internal.hooks import HookBinding, hook_bindings, safe_hook_error
from maivn._internal.inspection import (
    LocalInspectionInvoke,
    dispatch_owner_inspection,
    inspection_worker,
)
from maivn._internal.private_model_inputs import validate_private_models
from maivn._internal.private_placeholders import resolve_private_placeholders
from maivn._internal.private_workspace import PrivateWorkspaceValues, workspace_scope
from maivn._internal.reporting.context import get_current_reporter
from maivn._internal.retained_dependencies import validated_retained_dependencies
from maivn._internal.tool_authority import (
    APPROVAL_REQUIRED_MESSAGE,
    registration_safety_labels,
    runs_without_approval,
)

if TYPE_CHECKING:
    from maivn_contracts.tools.model import RetainedToolResult

    from maivn._internal.models import StreamEvent, ToolMetadata

logger = logging.getLogger(__name__)

_MAX_CONCURRENT_LOCAL_TOOL_TARGETS = 32

_REVISION_INVALID_LINEAGE = 'sdk_dependency_revision_invalid_lineage'
_REVISION_ROOT_NOT_FAILED = 'sdk_dependency_revision_root_not_failed'
_REVISION_PARENT_MISMATCH = 'sdk_dependency_revision_parent_mismatch'
_REVISION_UNSUPPORTED = 'sdk_dependency_revision_unsupported'
_REVISION_NOT_OPTED_IN = 'sdk_dependency_revision_not_opted_in'
_REVISION_STALE = 'sdk_dependency_revision_stale'
_REVISION_CONFLICT = 'sdk_dependency_revision_conflict'
_REVISION_NO_DEPENDENCY_CHANGE = 'sdk_dependency_revision_no_dependency_change'


@dataclass(frozen=True, slots=True)
class _DecisionToolSkip:
    """Content-free tool outcome; deliberately unavailable as a dependency value."""

    status: str = 'skipped'
    skipped_by: str | None = None


@dataclass(frozen=True, slots=True)
class HookFiring:
    """One developer hook callback that ran around a local tool call.

    Names and outcome only: the payload the callback received is the
    developer's own data and never travels with the firing.
    """

    name: str
    stage: str
    """``"before"`` or ``"after"``."""
    status: str
    """``"completed"``, ``"failed"`` or ``"blocked"`` (a before hook refused the call)."""
    source: str
    """``"tool"`` / ``"scope"`` / ``"swarm"`` - which level registered the hook."""
    target_type: str
    """``"tool"`` / ``"agent"`` / ``"swarm"`` - which card the firing attaches to."""
    target_name: str | None
    error: str | None
    elapsed_ms: int


TOOL_BLOCKED_BY_HOOK = 'tool_blocked_by_hook'
_BLOCKED_PRIVATE_MESSAGE = 'Tool call blocked by a before_execute hook.'


class _HookBlockedCall(Exception):  # noqa: N818 - internal control signal, not an error type.
    """A ``before_execute`` hook raised ``ToolBlockedError`` for this call."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DependencyRevisionError(RuntimeError):
    """Value-free rejection for an unauthorized dependency reconstruction."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.sdk_error_code = code


@dataclass(frozen=True, slots=True)
class _CallRecord:
    """Local provenance for one accepted SDK tool call."""

    call_id: str
    invocation_id: str
    tool_name: str
    accepted_arguments: dict[str, object]
    error_code: str | None


@dataclass(frozen=True, slots=True)
class _ResultBinding:
    """One immutable producer result and the exact call that supplied it."""

    call_id: str
    invocation_id: str
    result: object


@dataclass(frozen=True, slots=True)
class _RevisionContext:
    """The isolated result branch selected by an admitted revision call."""

    invocation_id: str
    root_call_id: str


@dataclass(slots=True)
class _ToolExecution:
    """State owned by one authorized SDK tool execution."""

    call: ToolCall
    tool: ToolMetadata
    on_started: Callable[[ToolCall], None] | None
    on_completed: Callable[[ToolCall, ToolOutcomeVariant], None] | None
    on_hook: Callable[[HookFiring], None] | None
    revision: _RevisionContext | None = None
    arguments: dict[str, object] | None = None
    owned_keys: dict[str, asyncio.Event] = field(default_factory=dict)
    started: float | None = None
    private_workspace: bool = False
    result_bound: bool = False

    @property
    def revision_requested(self) -> bool:
        return self.call.lineage.relation == 'dependency_revision'


class _TargetExecutionSlots:
    """Bound active targets and keep cancelled sync workers charged to the limit."""

    def __init__(self) -> None:
        self.available = asyncio.Semaphore(_MAX_CONCURRENT_LOCAL_TOOL_TARGETS)
        self._detached: set[asyncio.Task[object]] = set()

    async def dispatch_sync(
        self,
        target: Callable[..., object],
        arguments: Mapping[str, object],
        on_dispatch: Callable[[], None],
    ) -> object:
        await self.available.acquire()
        detached = False
        try:
            on_dispatch()
            with owning_tool_loop():
                worker = asyncio.create_task(asyncio.to_thread(target, **arguments))
            try:
                result = await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A worker thread cannot be stopped. Let the caller cancel
                # while its permit and late completion stay with the worker.
                detached = True
                self._detached.add(worker)
                worker.add_done_callback(self._settle_detached)
                raise
            if inspect.isawaitable(result):
                return await cast('Awaitable[object]', result)
            return result
        finally:
            if not detached:
                self.available.release()

    def _settle_detached(self, worker: asyncio.Task[object]) -> None:
        try:
            if not worker.cancelled() and worker.exception() is None:
                result = worker.result()
                if inspect.iscoroutine(result):
                    result.close()
        finally:
            self._detached.discard(worker)
            self.available.release()


class LocalToolRuntime:
    """Resolve invocation-local SDK callables and dependency arguments."""

    def __init__(
        self,
        tools: Sequence[ToolMetadata],
        *,
        private_data: Mapping[object, object] | None,
        canonical_interrupts: bool = False,
        thread_id: str | None = None,
        inspection_context: LocalInspectionInvoke | None = None,
    ) -> None:
        """Bind registered callables and private values for one invocation."""
        self._tools = {tool.name: tool for tool in tools}
        self._private_data = {str(key): value for key, value in (private_data or {}).items()}
        self._canonical_interrupts = canonical_interrupts
        self._tool_approvals: set[str] = set()
        self._thread_id = thread_id
        self._inspection_context = inspection_context
        # Keys some other tool's dependency edge reads. An agent may call one tool many
        # times with different inputs, and `_results` is what gets INJECTED into a
        # consumer later - so an extra call must not replace the value the graph was
        # built on. Without this, calling a producer again before its consumer runs feeds
        # the consumer the last call's result instead of the planned one, silently.
        self._dependency_target_keys = frozenset(
            dependency.tool_name
            for tool in tools
            for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
            if isinstance(dependency, ToolDependency)
        ) | frozenset(
            dependency.tool_id
            for tool in tools
            for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
            if isinstance(dependency, ToolDependency)
        )
        self._results: dict[str, object] = {}
        self._calls: dict[str, _CallRecord] = {}
        self._base_bindings: dict[tuple[str, str], _ResultBinding] = {}
        self._revision_bindings: dict[tuple[str, str, str], _ResultBinding] = {}
        self._revision_claims: set[tuple[str, str, str]] = set()
        # Dependency-fed keys already spoken for by an in-flight or finished call.
        self._reserved_keys: set[str] = set()
        self._failures: dict[str, str] = {}
        self._completion_events: dict[str, asyncio.Event] = {}
        self._input_result_batches: dict[str, set[tuple[str, str]]] = {}
        self._serialized_locks: dict[int, asyncio.Lock] = {}
        self._execution_slots = _TargetExecutionSlots()
        self._workspace_values: dict[tuple[int, str | None], PrivateWorkspaceValues] = {}
        self._private_workspace_calls: set[str] = set()
        self._file_sources: dict[str, tuple[bytes | None, ...]] = {}
        self._file_output_models: dict[str, type[GeneratedFile | GeneratedFiles]] = {}

    def take_generated_file_sources(self, tool_call: ToolCall) -> tuple[bytes | None, ...]:
        """Transfer only this exact completed call's local source bytes to custody intake."""
        return self._file_sources.pop(tool_call.call_id, ())

    def private_data_keys_for_call(self, tool_call: ToolCall) -> tuple[str, ...]:
        """Return custody markers for generated outputs in this private invocation.

        A later render often receives only a handle to source authored earlier.
        It must inherit private custody even without a direct data dependency.
        """
        tool = self._tools.get(tool_call.spec_ref.tool_id)
        if tool is None:
            return ()
        return tuple(
            dict.fromkeys(
                (
                    *self._private_data,
                    *(
                        ('sdk_private_source',)
                        if tool_call.call_id in self._private_workspace_calls
                        else ()
                    ),
                    *(
                        dependency.data_key
                        for dependency in _metadata_list(
                            tool.target, PRIVATE_DATA_DEPENDENCIES_ATTR
                        )
                        if isinstance(dependency, PrivateDataDependency)
                    ),
                )
            )
        )

    def _hook_may_see_private_values(self, tool: ToolMetadata, tool_call: ToolCall) -> bool:
        """Return whether a before hook's arguments could hold a private value.

        The platform passes a blocking hook's reason to the model and keeps it with
        the run, so it must be replaced whenever the hook could have seen one:
        invocation private data (caller, thread or known-PII values, which also
        cover agent and swarm-member arguments resolved from placeholders), a
        declared private-data dependency, a private-workspace owner (its source
        tokens resolve to real values before the hook), or any earlier
        private-workspace call (its raw result can reach this call through a
        tool dependency).
        """
        if self.private_data_keys_for_call(tool_call) or self._private_workspace_calls:
            return True
        owner = getattr(tool.target, '__self__', None)
        return callable(getattr(owner, 'sdk_private_workspace', None))

    def metadata_for_call(self, tool_call: ToolCall) -> ToolMetadata | None:
        """Return the registered local metadata for an SDK call without executing it."""
        if tool_call.spec_ref.namespace != 'sdk':
            return None
        tool = self._tools.get(tool_call.spec_ref.tool_id)
        output_model = self._file_output_models.get(tool_call.call_id)
        if tool is not None and output_model is not None:
            # Nominal local values require custody intake even when their callable
            # omitted a return annotation. This evidence belongs to this call only.
            return tool.model_copy(update={'output_schema': output_model.model_json_schema()})
        return tool

    @staticmethod
    def _approval_key(tool_call: ToolCall, *, bind_arguments: bool = True) -> str:
        # Consent covers exactly the call the human was shown: with arguments
        # bound, the same call id with other arguments is not approved.
        identity: list[object] = [
            tool_call.call_id,
            tool_call.spec_ref.model_dump(),
            tool_call.lineage.model_dump(),
        ]
        if bind_arguments:
            identity.append(
                hashlib.sha256(
                    json.dumps(tool_call.arguments, sort_keys=True, default=str).encode('utf-8')
                ).hexdigest()
            )
        return json.dumps(identity, sort_keys=True)

    def record_tool_approval(
        self, tool_call: ToolCall, *, arguments_delivered: bool = False
    ) -> str:
        """Record this stream's local human consent before submitting its response.

        Returns the key ``withdraw_tool_approval`` takes when the response never arrived.

        ``arguments_delivered`` says the platform handed this process the call's real
        arguments (its SDK-only approval arguments). Consent is bound to the arguments
        the approval request carried, except in the cases
        ``_approval_arguments_filled_later`` names.
        """
        key = self._approval_key(
            tool_call,
            bind_arguments=not self._approval_arguments_filled_later(
                tool_call, arguments_delivered=arguments_delivered
            ),
        )
        self._tool_approvals.add(key)
        return key

    def withdraw_tool_approval(self, key: str) -> None:
        """Forget consent whose response the platform did not accept."""
        self._tool_approvals.discard(key)

    def _approval_arguments_filled_later(
        self, tool_call: ToolCall, *, arguments_delivered: bool
    ) -> bool:
        """Whether this approval was shown a call whose arguments the platform binds itself.

        These match by call identity; the platform's own grant is bound to the complete
        call. Every other approval, including one for a tool without parameters, is
        bound to the exact arguments.

        - A deferred-interrupt placeholder: an interrupt argument the server fills in
          after approval.
        - A tool with an agent dependency: the server binds the delegated agent's result
          into the call after approval, so the executed arguments differ by design.
        - Only from a platform that does not deliver approval arguments (no SDK-only
          arguments on the interrupt): its approval surface strips the argument values
          of a tool that declares parameters, so there is nothing to bind to.
        """
        if self.is_deferred_call(tool_call):
            return True
        tool = self.metadata_for_call(tool_call)
        if tool is not None and _has_agent_dependency(tool):
            return True
        if arguments_delivered or tool_call.arguments:
            return False
        return tool is not None and _declares_model_arguments(tool)

    def is_deferred_call(self, tool_call: ToolCall) -> bool:
        """Identify an interrupt placeholder whose arguments the server must bind."""
        tool = self.metadata_for_call(tool_call)
        return (
            self._canonical_interrupts
            and tool is not None
            and _has_missing_interrupt_argument(tool, tool_call.arguments)
        )

    async def outcome_for_event(
        self,
        event: StreamEvent,
        *,
        on_started: Callable[[ToolCall], None] | None = None,
        on_completed: Callable[[ToolCall, ToolOutcomeVariant], None] | None = None,
        on_hook: Callable[[HookFiring], None] | None = None,
    ) -> ToolOutcomeVariant | None:
        """Execute an actionable SDK tool-start event and return its owned outcome.

        ``on_hook`` receives one :class:`HookFiring` per developer callback that
        runs around the call, in the order the callbacks fire.
        """
        tool_call = _sdk_tool_start(event)
        if tool_call is None:
            return None
        tool = self._tools.get(tool_call.spec_ref.tool_id)
        if tool is None:
            return _report_outcome(
                tool_call,
                _error_outcome(
                    tool_call.call_id,
                    started=time.perf_counter(),
                    code='unknown_sdk_tool',
                    message=f'SDK tool is not registered: {tool_call.spec_ref.tool_id}',
                ),
                on_completed,
            )
        if not self._consume_tool_authorization(tool_call, tool):
            return _report_outcome(
                tool_call,
                _error_outcome(
                    tool_call.call_id,
                    started=time.perf_counter(),
                    code='tool_authorization_required',
                    message=APPROVAL_REQUIRED_MESSAGE,
                ),
                on_completed,
            )
        if self.is_deferred_call(tool_call):
            return None
        execution = _ToolExecution(tool_call, tool, on_started, on_completed, on_hook)
        return await self._execute_admitted_tool(execution)

    def _consume_tool_authorization(self, tool_call: ToolCall, tool: ToolMetadata) -> bool:
        labels = registration_safety_labels(tool.metadata)
        approval_keys = {
            self._approval_key(tool_call),
            self._approval_key(tool_call, bind_arguments=False),
        }
        locally_approved = labels.approval_policy == 'ask' and bool(
            approval_keys & self._tool_approvals
        )
        self._tool_approvals.difference_update(approval_keys)
        return runs_without_approval(labels) or locally_approved

    async def _execute_admitted_tool(self, execution: _ToolExecution) -> ToolOutcomeVariant:
        tool_call, tool = execution.call, execution.tool
        try:
            self._admit_result_binding(execution)
            retained = validated_retained_dependencies(
                tool_call,
                _tool_dependencies(tool),
                thread_id=self._thread_id,
                private_data=self._private_data,
            )
            arguments = await self._resolved_arguments(
                tool, tool_call.arguments, revision=execution.revision, retained=retained
            )
            execution.arguments = arguments
            if execution.revision is not None:
                self._require_revised_root_dependency(
                    tool_call, tool, arguments, execution.revision
                )
            raw_result, started = await self._run_tool_with_hooks(execution, arguments)
            outcome = self._successful_tool_outcome(execution, arguments, raw_result, started)
            return _report_outcome(tool_call, outcome, execution.on_completed)
        except asyncio.CancelledError:
            if not execution.result_bound:
                self._reserved_keys.difference_update(execution.owned_keys)
            raise
        except Exception as exc:  # noqa: BLE001 - callable failures cross the SDK boundary.
            return self._failed_tool_outcome(execution, exc)
        finally:
            if execution.revision is not None:
                self._revision_claims.discard(
                    (execution.revision.invocation_id, execution.revision.root_call_id, tool.name)
                )
            for completion_event in execution.owned_keys.values():
                completion_event.set()

    def _admit_result_binding(self, execution: _ToolExecution) -> None:
        tool_call, tool = execution.call, execution.tool
        if execution.revision_requested:
            execution.revision = self._revision_context(tool_call, tool)
            return

        # Reserve in arrival order before awaiting arguments or tool execution.
        # The first planned producer owns both the value and its completion signal.
        keys = tuple(dict.fromkeys((tool.name, tool_call.spec_ref.tool_id)))
        self._begin_input_round(tool_call, tool, keys)
        for key in keys:
            if key in self._dependency_target_keys:
                if key in self._reserved_keys:
                    continue
                self._reserved_keys.add(key)
            completion = self._completion_events.get(key)
            if completion is None or completion.is_set():
                completion = self._completion_events[key] = asyncio.Event()
            execution.owned_keys[key] = completion

    async def _run_tool_with_hooks(
        self, execution: _ToolExecution, arguments: dict[str, object]
    ) -> tuple[object, float]:
        tool_call, tool = execution.call, execution.tool
        owner = getattr(tool.target, '__self__', None)
        workspace_check = getattr(owner, 'sdk_private_workspace', None)

        async def assess_workspace() -> None:
            if callable(workspace_check):
                # Trusted callbacks may acquire a workspace RLock. Run them
                # in a worker while retaining this toolset's execution lane.
                prior_private = execution.private_workspace
                execution.private_workspace = True
                selected_check = workspace_check
                async with self._execution_slots.available:
                    selected = await inspection_worker(lambda: selected_check(arguments))
                execution.private_workspace = (
                    prior_private or bool(self._private_data) or selected is True
                )
                if execution.private_workspace:
                    self._private_workspace_calls.add(tool_call.call_id)

        started = execution.started = time.perf_counter()
        if execution.on_started is not None:
            execution.on_started(tool_call)
        _fire_execution_hook(
            tool.before_execute,
            tool=tool,
            tool_id=tool_call.spec_ref.tool_id,
            stage='before',
            arguments=arguments,
            on_hook=execution.on_hook,
        )
        raw_result = await self._call_target_in_order(tool, arguments, assess_workspace, tool_call)
        _fire_execution_hook(
            tool.after_execute,
            tool=tool,
            tool_id=tool_call.spec_ref.tool_id,
            stage='after',
            arguments=arguments,
            result=raw_result,
            on_hook=execution.on_hook,
        )
        return raw_result, started

    def _successful_tool_outcome(
        self,
        execution: _ToolExecution,
        arguments: dict[str, object],
        raw_result: object,
        started: float,
    ) -> OkToolOutcome:
        tool_call, tool = execution.call, execution.tool
        self._bind_tool_result(execution, raw_result)
        self._record_call(tool_call, tool, arguments, error_code=None)
        if isinstance(raw_result, (GeneratedFile, GeneratedFiles)):
            self._remember_generated_files(tool_call.call_id, raw_result)
        result = to_jsonable_python(raw_result)
        if execution.private_workspace and not isinstance(
            raw_result, (GeneratedFile, GeneratedFiles)
        ):
            result = self._source_values(
                tool, result if workspace_scope(result) else arguments
            ).shield(result)
        return OkToolOutcome(
            call_id=tool_call.call_id,
            duration_ms=_duration_ms(started),
            status='ok',
            result=result,
        )

    def _bind_tool_result(self, execution: _ToolExecution, raw_result: object) -> None:
        tool_call, tool = execution.call, execution.tool
        if execution.revision is not None:
            if not isinstance(raw_result, _DecisionToolSkip):
                branch = execution.revision
                self._revision_bindings[(branch.invocation_id, branch.root_call_id, tool.name)] = (
                    _ResultBinding(tool_call.call_id, branch.invocation_id, raw_result)
                )
        else:
            for key in execution.owned_keys:
                if isinstance(raw_result, _DecisionToolSkip):
                    self._failures[key] = 'Producer skipped by decision gate'
                    self._results.pop(key, None)
                    continue
                # A successful retry supersedes its earlier failure.
                self._failures.pop(key, None)
                self._results[key] = raw_result
                invocation_id = tool_call.lineage.invocation_id
                self._base_bindings.setdefault(
                    (invocation_id, key),
                    _ResultBinding(tool_call.call_id, invocation_id, raw_result),
                )
        execution.result_bound = True

    def _remember_generated_files(
        self, call_id: str, raw_result: GeneratedFile | GeneratedFiles
    ) -> None:
        self._file_output_models[call_id] = (
            GeneratedFiles if isinstance(raw_result, GeneratedFiles) else GeneratedFile
        )
        files = raw_result.files if isinstance(raw_result, GeneratedFiles) else (raw_result,)
        self._file_sources[call_id] = tuple(
            source if isinstance(source := getattr(item, '_source_archive', None), bytes) else None
            for item in files
        )

    def _failed_tool_outcome(self, execution: _ToolExecution, exc: Exception) -> ErrorToolOutcome:
        tool_call, tool = execution.call, execution.tool
        error_code, message = self._tool_failure_details(execution, exc)
        if execution.started is not None and not isinstance(exc, _HookBlockedCall):
            _fire_execution_hook(
                tool.after_execute,
                tool=tool,
                tool_id=tool_call.spec_ref.tool_id,
                stage='after',
                arguments=tool_call.arguments,
                error=message,
                on_hook=execution.on_hook,
            )
        for key in execution.owned_keys:
            self._failures[key] = message
        self._reserved_keys.difference_update(execution.owned_keys)
        outcome = _error_outcome(
            tool_call.call_id,
            started=execution.started if execution.started is not None else time.perf_counter(),
            code=error_code,
            message=message,
            retryable=getattr(type(exc), 'sdk_retryable', False) is True,
        )
        if not execution.revision_requested or tool_call.call_id not in self._calls:
            self._record_call(tool_call, tool, execution.arguments, error_code=error_code)
        _report_outcome(tool_call, outcome, execution.on_completed)
        return outcome

    def _tool_failure_details(self, execution: _ToolExecution, exc: Exception) -> tuple[str, str]:
        tool_call, tool = execution.call, execution.tool
        message = str(exc) or type(exc).__name__
        error_code = 'sdk_tool_error'
        if execution.private_workspace:
            message = 'Private workspace operation refused'
            error_code = 'sdk_private_workspace_error'
            if getattr(type(exc), 'sdk_error_code', None) == 'sdk_composition_reference_error':
                error_code = 'sdk_composition_reference_error'
                message = (
                    'Composition reference is unavailable in this workspace. '
                    'Call compose_artifact for text/tables in this toolset and workspace, '
                    'or compose_artifact_image for an attached image. '
                    'Retry with the returned reference.'
                )
        sdk_error_code = getattr(exc, 'sdk_error_code', None)
        if isinstance(sdk_error_code, str):
            error_code = sdk_error_code
        if sdk_error_code == 'sdk_workbook_range_overlap':
            # This fixed recovery text is safe in ordinary and private custody.
            # Never carry the exception's range identifiers across the boundary.
            error_code = 'sdk_workbook_range_overlap'
            message = (
                'The new range overlaps an existing range. Read the workbook, '
                'update the existing range using its exact range_id and start_cell '
                'with a replacement composition, or choose unused cells.'
            )
        if isinstance(exc, _HookBlockedCall):
            # The hook saw resolved arguments, so with private data bound to
            # this call its reason may echo a private value. Fixed text then,
            # mirroring the private-workspace rule above.
            error_code = TOOL_BLOCKED_BY_HOOK
            message = (
                _BLOCKED_PRIVATE_MESSAGE
                if self._hook_may_see_private_values(tool, tool_call)
                else f'Tool call blocked by a before_execute hook: {exc}'
            )
        if isinstance(exc, ValidationError):
            # Locations and rule types only: str(ValidationError) echoes the
            # offending input values (`input_value=...`), and this outcome
            # travels beyond the developer's process. The dedicated code marks
            # the message value-free so downstream projections may carry it.
            error_code = 'sdk_tool_validation_error'
            message = _validation_summary(exc)
            # PARALLEL-BENCHMARK-NOTE(2026-08-16): keep invalid structured-tool
            # calls diagnosable without logging arguments or Pydantic's input values.
            # The v2 Studio benchmark exposed a repeat loop that otherwise retained
            # only `sdk_tool_error`, making every retry indistinguishable.
            logger.warning(
                'SDK tool validation failed tool=%s errors=%s',
                tool.name,
                [
                    {'location': tuple(item['loc']), 'type': item['type']}
                    for item in exc.errors(include_input=False, include_url=False)
                ],
            )
        return error_code, message

    def _begin_input_round(self, call: ToolCall, tool: ToolMetadata, keys: Sequence[str]) -> None:
        """Replace an answer for a later model decision, never for a sibling call.

        Arrival still chooses one producer per assistant batch. Calls from a
        previously seen batch cannot rewind the selected answer, and an in-flight
        round keeps its reservation until it finishes.
        """
        message_id = call.lineage.message_id
        if message_id is None or not _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR):
            return
        batch = (call.lineage.invocation_id, message_id)
        for key in keys:
            seen = self._input_result_batches.setdefault(key, set())
            if batch in seen:
                continue
            seen.add(batch)
            completion = self._completion_events.get(key)
            if completion is None or not completion.is_set():
                continue
            self._reserved_keys.discard(key)
            self._results.pop(key, None)
            self._failures.pop(key, None)
            self._completion_events[key] = asyncio.Event()

    async def _call_target_in_order(  # noqa: C901 - serial lane and cancellation custody.
        self,
        tool: ToolMetadata,
        arguments: Mapping[str, object],
        assess_workspace: Callable[[], Awaitable[None]],
        tool_call: ToolCall,
    ) -> object:
        """Keep opted-in stateful toolsets ordered before entering worker threads."""
        inspection_started = False
        target_started = False

        def target_dispatch_started() -> None:
            nonlocal target_started
            target_started = True

        def owner_dispatch_started() -> None:
            nonlocal inspection_started
            inspection_started = True

        async def execute() -> object:
            await assess_workspace()
            cancelled = False
            try:

                async def dispatch() -> object:
                    return await _call_target(
                        tool,
                        arguments,
                        private_data=self._private_data,
                        execution_slots=self._execution_slots,
                        on_dispatch=target_dispatch_started,
                    )

                return await dispatch_owner_inspection(
                    tool,
                    arguments,
                    self._inspection_context,
                    tool_call,
                    dispatch,
                    self._private_data,
                    owner_dispatch_started,
                )
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                # A call can promote custody itself, including before it fails.
                try:
                    await assess_workspace()
                except Exception:  # cleanup cannot replace owned cancellation.
                    if not cancelled:
                        raise

        if tool.metadata.get('serialize_calls') is not True:
            return await execute()
        owner = getattr(tool.target, '__self__', tool.target)
        lock = self._serialized_locks.setdefault(id(owner), asyncio.Lock())
        async with lock:
            running = asyncio.create_task(execute())
            try:
                return await asyncio.shield(running)
            except asyncio.CancelledError:
                if inspection_started or not target_started:
                    # Cancel a queued target or async review. Its owned snapshot
                    # workers join before the same serialized lane can release.
                    running.cancel()
                # A sync worker cannot be cancelled once started. Keep its lane
                # until it exits so a subsequent edit cannot race a hidden writer.
                while not running.done():
                    try:
                        await asyncio.shield(running)
                    except asyncio.CancelledError:
                        continue
                    except Exception:  # noqa: BLE001 - original cancellation owns the result.
                        break
                if not running.cancelled():
                    running.exception()
                raise

    def _source_values(self, tool: ToolMetadata, payload: object) -> PrivateWorkspaceValues:
        owner = getattr(tool.target, '__self__', tool.target)
        key = (id(owner), workspace_scope(payload))
        return self._workspace_values.setdefault(key, PrivateWorkspaceValues())

    async def _resolved_arguments(
        self,
        tool: ToolMetadata,
        supplied: Mapping[str, object],
        *,
        revision: _RevisionContext | None,
        retained: Mapping[str, RetainedToolResult],
    ) -> dict[str, object]:
        arguments = cast(
            'dict[str, object]',
            resolve_private_placeholders(
                self._source_values(tool, supplied).resolve(dict(supplied)), self._private_data
            ),
        )
        for dependency in _metadata_list(tool.target, PRIVATE_DATA_DEPENDENCIES_ATTR):
            if not isinstance(dependency, PrivateDataDependency):
                continue
            if dependency.data_key not in self._private_data:
                message = f'private data is missing key {dependency.data_key!r}'
                raise KeyError(message)
            arguments[dependency.arg_name] = self._private_data[dependency.data_key]
        for dependency in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR):
            if not isinstance(dependency, InterruptDependency):
                continue
            if dependency.arg_name in arguments:
                continue
            arguments[dependency.arg_name] = await collect_interrupt_value(
                dependency,
                tool_name=tool.name,
            )
        # Agent dependencies are absent here on purpose: the SERVER delegates, runs the
        # sub-agent as a nested session, and binds its result into the call before the
        # tool_call event is published - so the value is already in `supplied`.
        for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR):
            if isinstance(dependency, ToolDependency):
                arguments[dependency.arg_name] = await self._tool_dependency_result(
                    dependency,
                    invocation_id=revision.invocation_id if revision is not None else None,
                    root_call_id=revision.root_call_id if revision is not None else None,
                    retained=retained.get(dependency.arg_name),
                )
        return arguments

    async def _tool_dependency_result(  # noqa: C901 - base and branch lifecycle resolution.
        self,
        dependency: ToolDependency,
        *,
        invocation_id: str | None,
        root_call_id: str | None,
        retained: RetainedToolResult | None = None,
    ) -> object:
        if invocation_id is not None and root_call_id is not None:
            for key in (dependency.tool_id, dependency.tool_name):
                binding = self._revision_bindings.get((invocation_id, root_call_id, key))
                if binding is not None:
                    return binding.result
            for key in (dependency.tool_id, dependency.tool_name):
                binding = self._base_bindings.get((invocation_id, key))
                if binding is not None:
                    return binding.result
            message = f'tool dependency has not completed: {dependency.tool_name}'
            raise RuntimeError(message)
        dependency_key = _dependency_result_key(
            dependency,
            results=self._results,
            failures=self._failures,
            completion_events=self._completion_events,
        )
        if dependency_key is None:
            # Start events in one graph phase are emitted in topological order,
            # but their execution tasks begin on the next event-loop tick.
            await asyncio.sleep(0)
            dependency_key = _dependency_result_key(
                dependency,
                results=self._results,
                failures=self._failures,
                completion_events=self._completion_events,
            )
        if dependency_key is None:
            if retained is not None:
                return retained.result
            message = f'tool dependency has not completed: {dependency.tool_name}'
            raise RuntimeError(message)
        completion = self._completion_events.get(dependency_key)
        if completion is not None:
            await completion.wait()
        failure = self._failures.get(dependency_key)
        if failure is not None:
            message = f'tool dependency failed: {dependency.tool_name}: {failure}'
            raise RuntimeError(message)
        if dependency_key not in self._results:
            message = f'tool dependency has not completed: {dependency.tool_name}'
            raise RuntimeError(message)
        return self._results[dependency_key]

    def _revision_context(  # noqa: C901, PLR0912 - explicit lineage admission states.
        self,
        tool_call: ToolCall,
        tool: ToolMetadata,
    ) -> _RevisionContext:
        """Validate an explicitly opted-in reconstruction before it can execute."""
        lineage = tool_call.lineage
        root_call_id = lineage.root_call_id
        parent_call_id = lineage.parent_call_id
        if tool_call.call_id in self._calls:
            raise DependencyRevisionError(
                _REVISION_STALE,
                'dependency revision call id has already been accepted',
            )
        if root_call_id is None or parent_call_id is None:
            raise DependencyRevisionError(
                _REVISION_INVALID_LINEAGE,
                'dependency revision requires root and parent call ids',
            )
        root = self._calls.get(root_call_id)
        parent = self._calls.get(parent_call_id)
        if root is None or parent is None or root.invocation_id != lineage.invocation_id:
            raise DependencyRevisionError(
                _REVISION_INVALID_LINEAGE,
                'dependency revision lineage does not match this invocation',
            )
        if root.error_code != 'sdk_tool_validation_error':
            raise DependencyRevisionError(
                _REVISION_ROOT_NOT_FAILED,
                'dependency revision root was not a validation failure',
            )
        if parent.invocation_id != lineage.invocation_id or parent.tool_name != tool.name:
            raise DependencyRevisionError(
                _REVISION_PARENT_MISMATCH,
                'dependency revision parent does not identify this tool generation',
            )
        root_tool = self._tools.get(root.tool_name)
        if root_tool is None:
            raise DependencyRevisionError(
                _REVISION_UNSUPPORTED,
                'dependency revision root is not registered',
            )
        paths = self._revision_paths(tool, root_tool)
        edges: list[tuple[ToolMetadata, ToolDependency]] = []
        for path in paths:
            for edge in path:
                if edge not in edges:
                    edges.append(edge)
        participants = [tool, *(consumer for consumer, _dependency in edges)]
        if not all(_is_model_constructor(item) for item in participants):
            raise DependencyRevisionError(
                _REVISION_UNSUPPORTED,
                'dependency revision requires SDK Pydantic constructors',
            )
        if any(dependency.revision_policy != 'on_validation_error' for _, dependency in edges):
            raise DependencyRevisionError(
                _REVISION_NOT_OPTED_IN,
                'dependency revision is not explicitly authorized for this edge',
            )
        visible_call_id = self._visible_call_id(
            lineage.invocation_id,
            root_call_id,
            tool.name,
            initial_root_call_id=root_call_id if tool.name == root.tool_name else None,
        )
        if visible_call_id != parent_call_id:
            raise DependencyRevisionError(
                _REVISION_STALE,
                'dependency revision parent is not the current tool generation',
            )
        claim = (lineage.invocation_id, root_call_id, tool.name)
        if claim in self._revision_claims:
            raise DependencyRevisionError(
                _REVISION_CONFLICT,
                'dependency revision generation is already executing',
            )
        self._revision_claims.add(claim)
        return _RevisionContext(invocation_id=lineage.invocation_id, root_call_id=root_call_id)

    def _revision_paths(
        self,
        producer: ToolMetadata,
        root: ToolMetadata,
    ) -> list[list[tuple[ToolMetadata, ToolDependency]]]:
        """Find every declared producer-to-root path for a revision frontier."""
        if producer.name == root.name:
            return [[]]

        def search(
            current: ToolMetadata,
            visited: frozenset[str],
        ) -> list[list[tuple[ToolMetadata, ToolDependency]]]:
            paths: list[list[tuple[ToolMetadata, ToolDependency]]] = []
            for consumer in self._tools.values():
                if consumer.name in visited:
                    continue
                for dependency in _tool_dependencies(consumer):
                    if not _dependency_matches_tool(dependency, current):
                        continue
                    edge = (consumer, dependency)
                    if consumer.name == root.name:
                        paths.append([edge])
                    else:
                        paths.extend(
                            [[edge, *tail] for tail in search(consumer, visited | {consumer.name})]
                        )
            return paths

        paths = search(producer, frozenset({producer.name}))
        if not paths:
            raise DependencyRevisionError(
                _REVISION_UNSUPPORTED,
                'dependency revision requires a path to the failed root',
            )
        return paths

    def _visible_call_id(
        self,
        invocation_id: str,
        root_call_id: str,
        tool_name: str,
        *,
        initial_root_call_id: str | None = None,
    ) -> str | None:
        revision = self._revision_bindings.get((invocation_id, root_call_id, tool_name))
        if revision is not None:
            return revision.call_id
        binding = self._base_bindings.get((invocation_id, tool_name))
        if binding is not None:
            return binding.call_id
        return initial_root_call_id

    def _require_revised_root_dependency(
        self,
        tool_call: ToolCall,
        tool: ToolMetadata,
        arguments: Mapping[str, object],
        revision: _RevisionContext,
    ) -> None:
        """Refuse a marked root retry unless a reconstructed dependency changed it."""
        if tool_call.call_id == revision.root_call_id:
            raise DependencyRevisionError(
                _REVISION_PARENT_MISMATCH,
                'dependency revision must use a new call id',
            )
        root = self._calls[revision.root_call_id]
        if tool.name != root.tool_name:
            return
        dependency_names = {dependency.arg_name for dependency in _tool_dependencies(tool)}
        if not dependency_names or all(
            arguments.get(name) == root.accepted_arguments.get(name) for name in dependency_names
        ):
            raise DependencyRevisionError(
                _REVISION_NO_DEPENDENCY_CHANGE,
                'dependency revision root has no reconstructed dependency change',
            )

    def _record_call(
        self,
        tool_call: ToolCall,
        tool: ToolMetadata,
        arguments: Mapping[str, object] | None,
        *,
        error_code: str | None,
    ) -> None:
        """Keep only local provenance needed to validate later revision calls."""
        invocation_id = tool_call.lineage.invocation_id
        self._calls[tool_call.call_id] = _CallRecord(
            call_id=tool_call.call_id,
            invocation_id=invocation_id,
            tool_name=tool.name,
            accepted_arguments=dict(arguments or {}),
            error_code=error_code,
        )


def _sdk_tool_start(event: StreamEvent) -> ToolCall | None:
    if event.event_type != 'system_tool_start':
        return None
    raw_call = event.payload.get('tool_call')
    if not isinstance(raw_call, Mapping):
        return None
    call = ToolCall.model_validate(raw_call)
    return call if call.spec_ref.namespace == 'sdk' else None


def _report_outcome(
    call: ToolCall,
    outcome: ToolOutcomeVariant,
    on_completed: Callable[[ToolCall, ToolOutcomeVariant], None] | None,
) -> ToolOutcomeVariant:
    if on_completed is not None:
        on_completed(call, outcome)
    return outcome


def _dependency_result_key(
    dependency: ToolDependency,
    *,
    results: Mapping[str, object],
    failures: Mapping[str, str],
    completion_events: Mapping[str, asyncio.Event],
) -> str | None:
    for key in (dependency.tool_id, dependency.tool_name):
        if key in results or key in failures or key in completion_events:
            return key
    return None


def _tool_dependencies(tool: ToolMetadata) -> tuple[ToolDependency, ...]:
    """Return declared SDK tool dependencies without accepting foreign metadata."""
    return tuple(
        dependency
        for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
        if isinstance(dependency, ToolDependency)
    )


def _dependency_matches_tool(dependency: ToolDependency, tool: ToolMetadata) -> bool:
    """Match compatibility metadata by either of its registered identifiers."""
    return tool.name in {dependency.tool_id, dependency.tool_name}


def _is_model_constructor(tool: ToolMetadata) -> bool:
    """Revision is safe only for SDK-registered Pydantic constructors."""
    return isinstance(tool.target, type) and issubclass(tool.target, BaseModel)


def _declares_model_arguments(tool: ToolMetadata) -> bool:
    properties = tool.input_schema.get('properties')
    if isinstance(properties, Mapping) and properties:
        return True
    target = tool.target
    if isinstance(target, type) and issubclass(target, BaseModel):
        return bool(target.model_fields)
    try:
        parameters = inspect.signature(cast('Callable[..., object]', target)).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in parameters
    )


def _has_agent_dependency(tool: ToolMetadata) -> bool:
    return any(
        isinstance(dependency, AgentDependency)
        for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
    )


def _has_missing_interrupt_argument(
    tool: ToolMetadata,
    supplied: Mapping[str, object],
) -> bool:
    return any(
        isinstance(dependency, InterruptDependency) and dependency.arg_name not in supplied
        for dependency in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
    )


async def collect_interrupt_value(
    dependency: InterruptDependency,
    *,
    tool_name: str,
    prompt_override: str | None = None,
    handler_context: Mapping[str, object] | None = None,
) -> object:
    """Ask the human for this argument, on the machine the human is sitting at.

    ``handler_context`` (for tool approvals: ``tool_name``, ``arguments`` and
    ``call_id``) is passed as keywords to an ``input_handler`` that declares
    them, or accepts ``**kwargs``; a prompt-only handler is called as before.

    An interrupt argument is the one kind of dependency the server structurally cannot
    resolve: its input_handler is the developer's own callable, running in the developer's
    process. The server can announce that it needs the value; only the client can go and get
    it.

    The decorator has always recorded this dependency and nothing ever read it. The tool
    therefore declared an argument that only a human could supply, nobody asked the human,
    and - because interrupt args were also the one dependency kind still left in the
    model-facing schema - the model kept trying to invent one until the loop ran out of
    iterations.
    """
    prompt = prompt_override if prompt_override is not None else dependency.prompt
    prompt = prompt or f'{dependency.arg_name}: '
    if dependency.choices:
        prompt = f'{prompt}{list(dependency.choices)} '
    reporter = get_current_reporter()
    get_input = getattr(reporter, 'get_input', None)
    # An approval belongs to the author's own handler: a terminal prompt could neither show
    # the call nor apply the author's rule.
    if callable(get_input) and dependency.arg_name != '__tool_approval__':
        value = await asyncio.to_thread(
            get_input,
            prompt,
            input_type=dependency.input_type,
            choices=list(dependency.choices) or None,
            data_key=dependency.arg_name,
            arg_name=dependency.arg_name,
            tool_name=tool_name,
        )
    else:
        handler = dependency.input_handler
        extra = _accepted_keywords(handler, handler_context or {})
        value = await asyncio.to_thread(handler, prompt, **extra)
    if inspect.isawaitable(value):
        value = await cast('Awaitable[object]', value)
    return typed_interrupt_answer(value, dependency.input_type)


def _accepted_keywords(
    handler: Callable[..., object], context: Mapping[str, object]
) -> dict[str, object]:
    """Return the ``context`` entries ``handler`` can take as keywords."""
    if not context:
        return {}
    try:
        parameters = inspect.signature(handler).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return dict(context)
    named = {
        parameter.name
        for parameter in parameters
        if parameter.kind
        in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    }
    return {key: value for key, value in context.items() if key in named}


def _validation_summary(exc: ValidationError) -> str:
    """Summarize a validation failure from locations and rule types alone."""
    failures = '; '.join(
        '{location}: {rule}'.format(
            location='.'.join(str(part) for part in item['loc']) or '<root>',
            rule=item['type'],
        )
        for item in exc.errors(include_input=False, include_url=False)
    )
    return f'invalid arguments: {failures or "validation failed"}'


async def _call_target(
    tool: ToolMetadata,
    arguments: Mapping[str, object],
    *,
    private_data: Mapping[str, object],
    execution_slots: _TargetExecutionSlots,
    on_dispatch: Callable[[], None],
) -> object:
    target = tool.target
    if inspect.isclass(target) and issubclass(target, BaseModel):
        async with execution_slots.available:
            on_dispatch()
            return validate_private_models(target, arguments, private_data)
    managed = bool(validate_decision_dependencies(target))
    if dependency_arg_names(target) & arguments.keys():
        message = 'Decision dependency arguments cannot be supplied by the caller'
        raise ValueError(message)
    try:
        hints = get_type_hints(target, include_extras=True)
    except (TypeError, NameError):
        hints = {}
    arguments = {
        name: validate_private_models(hints[name], value, private_data) if name in hints else value
        for name, value in arguments.items()
    }

    async def dispatch(prepared: Mapping[str, object]) -> object:
        # The caller's decision DAG resolves before a target acquires a permit.
        owns_sync_worker = managed or tool.metadata.get('serialize_calls') is True
        if not owns_sync_worker and not inspect.iscoroutinefunction(target):
            return await execution_slots.dispatch_sync(target, prepared, on_dispatch)
        async with execution_slots.available:
            on_dispatch()
            return await dispatch_decision_target(target, prepared)

    outcome = await execute_decision_call(target, arguments, dispatch)
    if outcome.status == 'skipped':
        return _DecisionToolSkip(skipped_by=outcome.skipped_by)
    return outcome.value


def _fire_execution_hook(  # noqa: PLR0913 - one keyword per payload field.
    hook: Callable[..., object] | None,
    *,
    tool: ToolMetadata,
    tool_id: str,
    stage: str,
    arguments: Mapping[str, object],
    result: object | None = None,
    error: str | None = None,
    on_hook: Callable[[HookFiring], None] | None = None,
) -> None:
    """Fire a developer execution hook without letting it break the tool call.

    Hooks observe; they gate only on purpose. A ``before`` callback that raises
    :class:`ToolBlockedError` refuses this one call: its firing reports
    ``blocked``, the rest of the chain is skipped and :class:`_HookBlockedCall`
    is raised so the caller returns a refusal without running the tool. Any
    other exception - and ``ToolBlockedError`` from an ``after`` callback,
    when the tool has already run - is a developer bug in observability code,
    and failing the underlying tool for it would turn a logging mistake into a
    run failure, so the exception is logged and dropped. A raising hook still
    ends its own chain - the callbacks composed inside it were registered to
    run around a hook that completed, and that is the behaviour this chain has
    always had.

    Each callback in the chain reports its own firing through ``on_hook`` so a
    trace can name it. Without that, a run that fired six callbacks looks
    identical to a run that registered none.
    """
    if hook is None:
        return
    payload: dict[str, object | None] = {
        'stage': stage,
        'tool': tool,
        'tool_id': tool_id,
        'tool_name': tool.name,
        'arguments': dict(arguments),
        'result': result,
        'error': error,
    }
    for binding in hook_bindings(hook, target_name=tool.name):
        started = time.perf_counter()
        blocked, hook_error = _run_hook_callback(binding, payload, stage=stage, tool_name=tool.name)
        status = 'completed'
        if blocked is not None:
            status = 'blocked'
        elif hook_error is not None:
            status = 'failed'
        if on_hook is not None:
            on_hook(
                HookFiring(
                    name=binding.name,
                    stage=stage,
                    status=status,
                    source=binding.source,
                    target_type=binding.target_type,
                    target_name=binding.target_name or tool.name,
                    error=hook_error,
                    elapsed_ms=max(0, round((time.perf_counter() - started) * 1000)),
                )
            )
        if blocked is not None:
            raise _HookBlockedCall(blocked.reason)
        if hook_error is not None:
            return


def _run_hook_callback(
    binding: HookBinding,
    payload: dict[str, object | None],
    *,
    stage: str,
    tool_name: str,
) -> tuple[ToolBlockedError | None, str | None]:
    """Run one callback; return a before-stage block or a value-free failure label."""
    try:
        binding.hook(payload)
    except ToolBlockedError as exc:
        if stage == 'before':
            logger.info('tool call blocked by hook (hook=%s tool=%s)', binding.name, tool_name)
            return exc, None
        logger.exception('tool execution hook failed (stage=%s tool=%s)', stage, tool_name)
        return None, safe_hook_error(exc)
    except Exception as exc:
        logger.exception('tool execution hook failed (stage=%s tool=%s)', stage, tool_name)
        return None, safe_hook_error(exc)
    return None, None


def _metadata_list(target: object, attr_name: str) -> list[object]:
    raw = getattr(target, attr_name, ())
    if isinstance(raw, list):
        return cast('list[object]', raw)
    return []


def _duration_ms(started: float) -> int:
    # A completed tool always consumed positive time. Preserve that invariant at
    # millisecond resolution so fast local callables do not become misleading
    # zero-duration spans in the canonical trace.
    return max(1, round((time.perf_counter() - started) * 1000))


def _error_outcome(
    call_id: str,
    *,
    started: float,
    code: str,
    message: str,
    retryable: bool = False,
) -> ErrorToolOutcome:
    return ErrorToolOutcome(
        call_id=call_id,
        duration_ms=_duration_ms(started),
        status='error',
        error=ToolOutcomeError(
            code=code,
            message=message[:2048],
            # Removing or resizing a conflicting range can make the same
            # placement valid. The loop still bounds failed decision rounds.
            retryable=retryable or code == 'sdk_workbook_range_overlap',
        ),
    )


__all__ = ['LocalToolRuntime', 'collect_interrupt_value']
