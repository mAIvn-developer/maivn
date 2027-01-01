"""SDK-local function-tool execution driven by canonical SSE events."""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, cast, get_args, get_type_hints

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
from pydantic_core.core_schema import ErrorType

from maivn._internal.api.async_stream import owning_tool_loop
from maivn._internal.choice_review import (
    ChoiceReview,
    canonical_choice_arguments,
    choice_call_digest,
    prepare_choice_review,
)
from maivn._internal.compat.decorators import (
    ARGUMENT_PRODUCER_REQUIREMENTS_ATTR,
    COMPOSE_ARGUMENT_POLICIES_ATTR,
    INTERRUPT_DEPENDENCIES_ATTR,
    PRIVATE_DATA_DEPENDENCIES_ATTR,
    TOOL_DEPENDENCIES_ATTR,
    AgentDependency,
    InterruptDependency,
    PrivateDataDependency,
    ToolDependency,
    typed_choice_argument,
)
from maivn._internal.compat.interrupts import call_input_handler, typed_interrupt_answer
from maivn._internal.compat.mcp import MCPToolTarget
from maivn._internal.decisions.dependencies import (
    dependency_arg_names,
    dispatch_decision_target,
    execute_decision_call,
    validate_decision_dependencies,
)
from maivn._internal.dependency_sources import NamedResults, SourceUnavailableError
from maivn._internal.document_masking import DocumentValueConflictError
from maivn._internal.errors import RunRefusedError, ToolBlockedError
from maivn._internal.hooks import HookBinding, hook_bindings, safe_hook_error
from maivn._internal.inspection import (
    LocalInspectionInvoke,
    dispatch_owner_inspection,
    inspection_worker,
    presentation_owner,
)
from maivn._internal.live_choice import approval_question, ask_reviewed_choice, marked_choice
from maivn._internal.local_action_review import (
    LocalAction,
    LocalReviews,
    optional_agent_argument,
    prepare_arguments,
)
from maivn._internal.own_vault import (
    DocumentFileRefusedError,
    DocumentValueDeclaredError,
    DocumentValueNotAllowedError,
)
from maivn._internal.private_model_inputs import validate_private_models
from maivn._internal.private_placeholders import resolve_private_placeholders
from maivn._internal.private_workspace import PrivateWorkspaceValues, workspace_scope
from maivn._internal.reporting.context import get_current_reporter
from maivn._internal.retained_dependencies import (
    RetainedDependencyError,
    validated_retained_dependencies,
)
from maivn._internal.tool_authority import (
    APPROVAL_REQUIRED_MESSAGE,
    registration_safety_labels,
    runs_without_approval,
)
from maivn._internal.tool_files import declares_generated_file

if TYPE_CHECKING:
    from maivn._internal.models import StreamEvent, ToolMetadata
    from maivn._internal.own_vault import RunDocuments

_AdmitDocumentFile = Callable[[ToolCall, ToolOutcomeVariant], Awaitable[ToolOutcomeVariant]]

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


class _MissingPrivateDependencyError(KeyError):
    """The declared key was absent before any tool code received arguments."""


class DependencyRevisionError(RuntimeError):
    """Value-free rejection for an unauthorized dependency reconstruction."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.sdk_error_code = code


_ResultScope = tuple[str, str, str | None]


def _result_scope(call: ToolCall) -> _ResultScope:
    line = call.lineage
    return line.session_id, line.invocation_id, line.agent_id


@dataclass(frozen=True, slots=True)
class _CallRecord:
    """Local provenance for one accepted SDK tool call."""

    tool_name: str
    accepted_arguments: dict[str, object]
    error_code: str | None


@dataclass(frozen=True, slots=True)
class _ResultBinding:
    """One immutable producer result and the exact call that supplied it."""

    call_id: str
    result: object


@dataclass(frozen=True, slots=True)
class _RevisionContext:
    """The isolated result branch selected by an admitted revision call."""

    scope: _ResultScope
    root_call_id: str


@dataclass(slots=True)
class _ToolExecution:
    """State owned by one authorized SDK tool execution."""

    call: ToolCall = field(repr=False)
    tool: ToolMetadata
    on_started: Callable[[ToolCall], None] | None
    on_completed: Callable[[ToolCall, ToolOutcomeVariant], None] | None
    on_hook: Callable[[HookFiring], None] | None
    admit_document_file: _AdmitDocumentFile | None = None
    admitted_file: OkToolOutcome | None = None
    revision: _RevisionContext | None = None
    arguments: dict[str, object] | None = field(default=None, repr=False)
    choice_reviewed: bool = False
    materialized: bool = False
    owned_keys: dict[str, asyncio.Event] = field(default_factory=dict)
    started: float | None = None
    saved: bool = False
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

    def __init__(  # noqa: PLR0913 - the invocation's local facts, all optional but one.
        self,
        tools: Sequence[ToolMetadata],
        *,
        private_data: Mapping[object, object] | None,
        canonical_interrupts: bool = False,
        thread_id: str | None = None,
        inspection_context: LocalInspectionInvoke | None = None,
        documents: RunDocuments | None = None,
    ) -> None:
        """Bind registered callables and private values for one invocation."""
        self._documents = documents
        self._tools = {tool.name: tool for tool in tools}
        self._supplied_private_data = {
            str(key): value for key, value in (private_data or {}).items()
        }
        self._private_data = self._supplied_private_data
        self._canonical_interrupts = canonical_interrupts
        self._reviews = LocalReviews()
        self._choice_tool_names = {tool.name for tool in tools if _requires_choice_preview(tool)}
        self._confirmation_names = {
            tool.name
            for tool in tools
            if any(
                isinstance(item, InterruptDependency) and item.approval
                for item in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
            )
        }
        self._tool_name_counts = Counter(tool.name for tool in tools)
        # A None entry is spent, including refusal, withdrawal, and failed execution.
        self._choice_reviews: dict[str, ChoiceReview | None] = {}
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
        self._named_results = NamedResults()
        self._results: dict[str, object] = {}
        self._result_scopes: dict[str, _ResultScope] = {}
        self._calls: dict[tuple[_ResultScope, str], _CallRecord] = {}
        self._base_bindings: dict[tuple[_ResultScope, str], _ResultBinding] = {}
        self._revision_bindings: dict[tuple[_ResultScope, str, str], _ResultBinding] = {}
        self._revision_claims: set[tuple[_ResultScope, str, str]] = set()
        # Dependency-fed keys already spoken for by an in-flight or finished call.
        self._reserved_keys: set[str] = set()
        self._failures: dict[str, str] = {}
        self._completion_events: dict[str, asyncio.Event] = {}
        self._input_result_batches: dict[str, set[tuple[str, str]]] = {}
        self._serialized_locks: dict[int, asyncio.Lock] = {}
        self._execution_slots = _TargetExecutionSlots()
        self._workspace_values: dict[tuple[int, str | None], PrivateWorkspaceValues] = {}
        self._private_workspace_calls: set[str] = set()
        self._external_workspace_used = False
        self._file_sources: dict[str, tuple[bytes | None, ...]] = {}
        self._file_output_models: dict[str, type[GeneratedFile | GeneratedFiles]] = {}
        self._saved_call_used = False

    @property
    def documents(self) -> RunDocuments | None:
        """The documents of the customer's own vault this run may open."""
        return self._documents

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

    def _has_unmaskable_inputs(self, tool: ToolMetadata) -> bool:
        """Document values are covered on output. Other private values cannot be replayed."""
        if (
            self._supplied_private_data
            or self._private_workspace_calls
            or _metadata_list(tool.target, PRIVATE_DATA_DEPENDENCIES_ATTR)
        ):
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

    @property
    def _tool_approvals(self) -> set[str]:
        return self._reviews.tokens()

    def record_tool_approval(
        self, tool_call: ToolCall, *, arguments_delivered: bool = False
    ) -> str:
        """Compatibility for a call with no inputs. Every other call needs a local review."""
        del arguments_delivered
        tool = self.metadata_for_call(tool_call)
        if (
            tool is None
            or tool_call.arguments
            or tool_call.retained_dependencies
            or tool_call.spec_ref.version != 'v1'
            or _is_model_constructor(tool)
            or tool.input_schema.get('properties')
            or self._tool_name_counts[tool.name] != 1
            or _requires_choice_preview(tool)
            or registration_safety_labels(tool.metadata).approval_policy != 'ask'
        ):
            return ''
        try:
            if inspect.signature(tool.target).parameters or validate_decision_dependencies(
                tool.target
            ):
                return ''
            action = self._reviews.seal(tool_call, tool, {})
        except (ValueError, TypeError, RecursionError):
            return ''
        return self._reviews.accept(action) or (
            action.token if action.token in self._tool_approvals else ''
        )

    def withdraw_tool_approval(self, key: str) -> None:
        """Take back consent whose response did not reach the platform."""
        self._reviews.withdraw(key)

    async def review_action(
        self, call: ToolCall, *, selection: InterruptDependency | None = None
    ) -> LocalAction | None:
        """Finish all input preparation in this process before asking a person."""
        tool = self.metadata_for_call(call)
        if tool is None:
            return None
        try:
            supplied = _review_inputs(tool, call, selection)
        except ValueError:
            return None
        if (
            supplied is None
            or self._tool_name_counts[tool.name] != 1
            or call.spec_ref.version != 'v1'
            or _is_model_constructor(tool)
            or _has_missing_interrupt_argument(tool, supplied)
            or any(
                isinstance(item, AgentDependency)
                and item.arg_name not in call.arguments
                and not optional_agent_argument(tool, item.arg_name)
                for item in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
            )
            or presentation_owner(tool.target) is not None
        ):
            return None
        try:
            await self._open_documents(call, tool)
            revision = (
                self._revision_context(call, tool, claim_generation=False)
                if call.lineage.relation == 'dependency_revision'
                else None
            )
            arguments = await self._resolved_arguments(
                tool, supplied, revision=revision, source_call=call, review=True
            )
            if revision is not None:
                self._require_revised_root_dependency(call, tool, arguments, revision)
            values = await prepare_arguments(tool, arguments, self._private_data)
            action = self._reviews.seal(call, tool, values)
        except Exception:  # noqa: BLE001 - input errors must not expose any of the resolved values.
            return None
        return action if self._reviews.available(action) else None

    def begin_action(self, action: LocalAction, *, conditional: bool) -> bool | None:
        """Keep all members on the same budget, even when two questions overlap."""
        return self._reviews.begin(action, conditional=conditional and self._canonical_interrupts)

    def can_review_together(self, pairs: Sequence[tuple[ToolCall, LocalAction]]) -> bool:
        """Recheck every registered action after the user answers."""
        return self._canonical_interrupts and all(
            self._reviews.available(action)
            and self._reviews.matches(call, self.metadata_for_call(call), action)
            for call, action in pairs
        )

    def close_action(self, action: LocalAction) -> None:
        """Release a cancelled question without cancelling a submitted action."""
        self._reviews.close(action)

    def answer_action(self, action: LocalAction, *, approved: bool) -> str | None:
        """Remember a refusal and grant permission only for an approved action."""
        if not approved:
            self._reviews.decline(action)
            return None
        return self._reviews.accept(action)

    async def review_choice(self, tool_call: ToolCall, *, argument_name: str) -> str | None:
        """Ask the registered handler to review one finished local call.

        The caller must supply the SDK-only arguments with the approval label already
        inserted. A real No choice is returned unchanged and never authorizes execution.
        """
        call_id = tool_call.call_id
        if call_id in self._choice_reviews or (_result_scope(tool_call), call_id) in self._calls:
            return None
        tool = self._tools.get(tool_call.spec_ref.tool_id)
        if tool is None:
            return None
        review = self._prepare_choice(tool_call, tool, argument_name)
        if review is None:
            return None
        dependency = review.dependency
        self._choice_reviews[call_id] = review
        try:
            answer = await _ask_reviewed_choice(review, call_id)
        finally:
            # A competing start or a withdrawal supersedes the pending review.
            still_pending = self._choice_reviews.get(call_id) is review
            if still_pending:
                self._choice_reviews[call_id] = None
        if not still_pending or answer is None:
            return None
        current_tool = self._tools.get(tool_call.spec_ref.tool_id)
        current = (
            self._prepare_choice(tool_call, current_tool, argument_name)
            if current_tool is not None
            else None
        )
        if current is None or not review.same_binding(current):
            return None
        if answer == dependency.approval_choice:
            review.approved = True
            self._choice_reviews[call_id] = review
        return answer

    def withdraw_choice(self, tool_call: ToolCall) -> None:
        """Withdraw this exact review when the platform did not accept the answer."""
        review = self._choice_reviews.get(tool_call.call_id)
        if review is not None and review.call_digest == choice_call_digest(tool_call):
            self._choice_reviews[tool_call.call_id] = None

    def _prepare_choice(
        self, tool_call: ToolCall, tool: ToolMetadata, argument_name: str
    ) -> ChoiceReview | None:
        labels = registration_safety_labels(tool.metadata)
        if (
            tool_call.spec_ref.namespace != 'sdk'
            or tool_call.spec_ref.version != 'v1'
            or tool_call.spec_ref.tool_id != tool.name
            or not tool_call.call_id.strip()
            or not tool_call.lineage.session_id.strip()
            or not tool_call.lineage.invocation_id.strip()
            or tool_call.lineage.relation is not None
            or tool_call.retained_dependencies is not None
            or self._tool_name_counts[tool.name] != 1
            or (labels.approval_policy != 'ask' and not runs_without_approval(labels))
        ):
            return None
        if (
            self._has_unmaskable_inputs(tool)
            or self.document_values_used
            or _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR)
            or _metadata_list(tool.target, ARGUMENT_PRODUCER_REQUIREMENTS_ATTR)
            or _metadata_list(tool.target, COMPOSE_ARGUMENT_POLICIES_ATTR)
            or validate_decision_dependencies(tool.target)
            or _is_model_constructor(tool)
            or presentation_owner(tool.target) is not None
        ):
            return None
        dependencies = [
            item
            for item in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
            if isinstance(item, InterruptDependency)
        ]
        review = prepare_choice_review(tool_call, tool, dependencies, argument_name)
        if review is None or workspace_scope(tool_call.arguments) is not None:
            return None
        return review

    def _consume_choice_review(
        self, tool_call: ToolCall, tool: ToolMetadata
    ) -> ChoiceReview | None:
        review = self._choice_reviews.get(tool_call.call_id)
        self._choice_reviews[tool_call.call_id] = None
        if review is None or not review.approved:
            return None
        current = self._prepare_choice(tool_call, tool, review.dependency.arg_name)
        return review if current is not None and review.same_binding(current) else None

    def is_deferred_call(self, tool_call: ToolCall) -> bool:
        """Identify an interrupt placeholder whose arguments the server must bind."""
        tool = self.metadata_for_call(tool_call)
        return (
            self._canonical_interrupts
            and tool is not None
            and _has_missing_interrupt_argument(tool, tool_call.arguments, details_only=True)
        )

    def _tool_start_call(self, event: StreamEvent) -> ToolCall | None:
        if event.event_type != 'system_tool_start':
            return None
        raw_call = event.payload.get('tool_call')
        if not isinstance(raw_call, Mapping):
            return None
        raw_call = cast('Mapping[str, object]', raw_call)
        raw_id = raw_call.get('call_id')
        choice_started = isinstance(raw_id, str) and raw_id in self._choice_reviews
        try:
            tool_call = ToolCall.model_validate(raw_call)
        except ValidationError:
            raw_ref = raw_call.get('spec_ref')
            raw_tool = (
                cast('dict[str, object]', raw_ref).get('tool_id')
                if isinstance(raw_ref, dict)
                else None
            )
            choice_tool = isinstance(raw_tool, str) and raw_tool in self._choice_tool_names
            if not (choice_started or choice_tool):
                raise
            if isinstance(raw_id, str):
                self._choice_reviews[raw_id] = None
            return None
        if tool_call.spec_ref.namespace == 'sdk':
            if 'sdk_review_id' in event.payload:
                review_id = event.payload.get('sdk_review_id')
                tool_call._review_id = (  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
                    review_id if isinstance(review_id, str) and review_id else 'invalid'
                )
            if 'sdk_dependency_sources' in event.payload:
                sources = event.payload['sdk_dependency_sources']
                tool_call._dependency_sources = (  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
                    cast('dict[str, dict[str, str | None]]', sources)
                    if isinstance(sources, dict)
                    else {}
                )
            return tool_call
        if choice_started:
            self._choice_reviews[tool_call.call_id] = None
        return None

    async def outcome_for_event(
        self,
        event: StreamEvent,
        *,
        on_started: Callable[[ToolCall], None] | None = None,
        on_completed: Callable[[ToolCall, ToolOutcomeVariant], None] | None = None,
        on_hook: Callable[[HookFiring], None] | None = None,
        admit_document_file: _AdmitDocumentFile | None = None,
    ) -> ToolOutcomeVariant | None:
        """Execute an actionable SDK tool-start event and return its owned outcome.

        ``on_hook`` receives one :class:`HookFiring` per developer callback that
        runs around the call, in the order the callbacks fire.
        """
        tool_call = self._tool_start_call(event)
        if tool_call is None:
            return None
        choice_started = tool_call.call_id in self._choice_reviews
        tool = self._tools.get(tool_call.spec_ref.tool_id)
        prepared = self._reviews.consume(tool_call, tool)
        if tool is None:
            if choice_started:
                self._choice_reviews[tool_call.call_id] = None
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
        needs_preview = (
            choice_started or tool.name in self._choice_tool_names or _requires_choice_preview(tool)
        )
        review = self._consume_choice_review(tool_call, tool) if needs_preview else None
        labels = registration_safety_labels(tool.metadata)
        authorized = (
            (review is not None or (prepared is not None and not choice_started))
            if needs_preview
            else runs_without_approval(labels)
            or (labels.approval_policy == 'ask' and prepared is not None)
        )
        if not authorized or (tool.name in self._confirmation_names and prepared is None):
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
        if review is not None:
            tool_call = tool_call.model_copy(update={'arguments': review.arguments()})
        execution = _ToolExecution(
            tool_call,
            tool,
            on_started,
            on_completed,
            on_hook,
            admit_document_file,
            arguments=review.arguments() if review is not None else prepared,
            choice_reviewed=review is not None or prepared is not None,
            materialized=prepared is not None,
        )
        return await self._execute_admitted_tool(execution)

    async def run_saved_call(self, tool_call: ToolCall) -> ToolOutcomeVariant:
        """Run the one call a person approved while no process was waiting for the answer.

        The call carries every input the person saw. Nothing is asked, fetched or replaced
        again: text that looks like a private placeholder stays text. Only the private values
        the tool declares are added, because they are never saved. Whoever calls this has
        already recorded the yes, so it works once for each runtime.
        """
        started = time.perf_counter()

        def refused(code: str, message: str) -> ToolOutcomeVariant:
            return _error_outcome(tool_call.call_id, started=started, code=code, message=message)

        if self._saved_call_used:
            return refused('saved_step_used', 'The saved step was already started.')
        self._saved_call_used = True
        tool = self.metadata_for_call(tool_call)
        arguments = (
            None
            if tool is None
            or tool.name in self._choice_tool_names
            or tool_call.call_id in self._choice_reviews
            else self._saved_arguments(tool, tool_call.arguments)
        )
        if tool is None or arguments is None:
            return refused('saved_step_changed', 'The saved step does not fit this tool any more.')
        labels = registration_safety_labels(tool.metadata)
        if labels.approval_policy != 'ask':
            return refused('tool_authorization_required', APPROVAL_REQUIRED_MESSAGE)
        execution = _ToolExecution(tool_call, tool, None, None, None, saved=True)
        execution.arguments = arguments
        try:
            raw_result, started = await self._run_tool_with_hooks(execution, arguments)
            return self._successful_tool_outcome(execution, arguments, raw_result, started)
        except Exception as exc:  # noqa: BLE001 - callable failures cross the SDK boundary.
            outcome = self._failed_tool_outcome(execution, exc)
        code = outcome.error.code
        if code == 'sdk_tool_validation_error':
            return outcome  # Only fixed rules. A validation path can contain an input key.
        # The inputs are real values here, and nothing in this process knows which are private.
        # An error's own words could repeat them.
        return refused(
            code,
            _BLOCKED_PRIVATE_MESSAGE if code == TOOL_BLOCKED_BY_HOOK else 'The saved step failed.',
        )

    @staticmethod
    def asks_through(tool: ToolMetadata, argument: str | None) -> bool:
        """Only a verified action approval can resume a saved step."""
        if (
            argument is not None
            or registration_safety_labels(tool.metadata).approval_policy != 'ask'
        ):
            return False
        try:
            gate = approval_question(tool)
        except ValueError:
            return False
        return all(
            item is gate for item in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
        )

    def _saved_arguments(
        self, tool: ToolMetadata, saved: Mapping[str, object]
    ) -> dict[str, object] | None:
        """Add the declared private values, or None where the saved inputs don't fit."""
        owner = getattr(tool.target, '__self__', None)
        if callable(getattr(owner, 'sdk_private_workspace', None)):
            return None  # Its files went away with the process that made them.
        if _requires_choice_preview(tool) or validate_decision_dependencies(tool.target):
            return None  # A saved yes cannot stand in for a choice or a later model decision.
        arguments = _saved_input_values(tool, saved)
        if arguments is None:
            return None
        for item in _metadata_list(tool.target, PRIVATE_DATA_DEPENDENCIES_ATTR):
            if isinstance(item, PrivateDataDependency):
                if item.arg_name in saved or item.data_key not in self._private_data:
                    return None
                arguments[item.arg_name] = self._private_data[item.data_key]
        return arguments

    async def _execute_admitted_tool(self, execution: _ToolExecution) -> ToolOutcomeVariant:
        tool_call, tool = execution.call, execution.tool
        try:
            self._admit_result_binding(execution)
            arguments = execution.arguments
            if arguments is None:
                await self._open_documents(tool_call, tool)
                arguments = await self._resolved_arguments(
                    tool,
                    tool_call.arguments,
                    revision=execution.revision,
                    source_call=tool_call,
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
                    (execution.revision.scope, execution.revision.root_call_id, tool.name)
                )
            for completion_event in execution.owned_keys.values():
                completion_event.set()

    async def _open_documents(self, tool_call: ToolCall, tool: ToolMetadata) -> None:
        """Add the private values of the documents this call refers to."""
        if self._documents is None:
            return
        retained = [item.result for item in (tool_call.retained_dependencies or {}).values()]
        refers = await self._documents.open_for([tool_call.arguments, retained], recheck_open=True)
        live = self._documents.values
        previously_bound = self._private_data.keys() - self._supplied_private_data.keys()
        values = {key: value for key, value in live.items() if key in previously_bound}
        # Remove revoked bindings even if the next call does not name that document again.
        self._private_data = {**self._supplied_private_data, **values}
        if not refers:
            return
        if getattr(tool.target, 'refuses_document_values', False) is True:
            raise DocumentValueNotAllowedError
        if any(self._private_data.get(key, value) != value for key, value in live.items()):
            raise DocumentValueConflictError
        # A new mapping: another call of this run may be reading the present one.
        self._private_data = {**self._private_data, **live}

    @property
    def document_values_used(self) -> bool:
        """Whether this run has opened a document, in a tool call or in what the caller reads."""
        return self._documents is not None and bool(self._documents.received_values)

    def _covered(self, value: object) -> object:
        """Cover private values from documents, which the platform can't recognize."""
        return value if self._documents is None else self._documents.cover(value)

    def _admit_result_binding(self, execution: _ToolExecution) -> None:
        tool_call, tool = execution.call, execution.tool
        if tool.name in self._dependency_target_keys:
            self._named_results.begin(tool_call, tool.name)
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
                self._result_scopes[key] = _result_scope(tool_call)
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
                    checked = copy.deepcopy(arguments) if execution.choice_reviewed else arguments
                    selected = await inspection_worker(lambda: selected_check(checked))
                if selected is True:
                    self._external_workspace_used = True
                execution.private_workspace = (
                    prior_private or bool(self._private_data) or selected is True
                )
                if execution.private_workspace:
                    self._private_workspace_calls.add(tool_call.call_id)

        started = execution.started = time.perf_counter()
        if execution.on_started is not None:
            execution.on_started(
                tool_call.model_copy(deep=True) if execution.choice_reviewed else tool_call
            )
        before_arguments = arguments
        if execution.choice_reviewed:
            before_arguments = tool_call.arguments
        elif execution.saved:
            before_arguments = {**arguments, **copy.deepcopy(tool_call.arguments)}
        _fire_execution_hook(
            tool.before_execute,
            tool=tool,
            tool_id=tool_call.spec_ref.tool_id,
            stage='before',
            arguments=before_arguments,
            reviewed=execution.choice_reviewed,
            on_hook=execution.on_hook,
        )
        raw_result = await self._call_target_in_order(execution, arguments, assess_workspace)
        if self.document_values_used and (
            isinstance(raw_result, (GeneratedFile, GeneratedFiles)) or declares_generated_file(tool)
        ):
            execution.admitted_file = await self._publish_document_file(
                execution, raw_result, started
            )
        _fire_execution_hook(
            tool.after_execute,
            tool=tool,
            tool_id=tool_call.spec_ref.tool_id,
            stage='after',
            arguments=tool_call.arguments if execution.choice_reviewed else arguments,
            result=raw_result,
            reviewed=execution.choice_reviewed,
            on_hook=execution.on_hook,
        )
        return raw_result, started

    async def _publish_document_file(
        self, execution: _ToolExecution, raw_result: object, started: float
    ) -> OkToolOutcome:
        """Bind a file locally only after the customer's own vault accepted its exact output."""
        admit = execution.admit_document_file
        if (
            admit is None
            or self._documents is None
            or not self._documents.generated_files.enabled
            or self._supplied_private_data
            or self._external_workspace_used
            or _metadata_list(execution.tool.target, PRIVATE_DATA_DEPENDENCIES_ATTR)
            or not isinstance(raw_result, (GeneratedFile, GeneratedFiles))
        ):
            raise DocumentFileRefusedError(DocumentFileRefusedError.message)
        call = execution.call
        self._remember_generated_files(call.call_id, raw_result)
        temporary = OkToolOutcome(
            call_id=call.call_id,
            duration_ms=_duration_ms(started),
            status='ok',
            result=to_jsonable_python(raw_result),
        )
        # Neither this temporary path-bearing result nor an unconfirmed intake may
        # be returned to the stream, cached for dependencies, or passed to a hook.
        admitted = await admit(call, temporary)
        if not isinstance(admitted, OkToolOutcome) or not admitted.artifact_refs:
            raise DocumentFileRefusedError(DocumentFileRefusedError.message)
        return admitted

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
        if execution.admitted_file is not None:
            return execution.admitted_file
        if isinstance(raw_result, (GeneratedFile, GeneratedFiles)):
            self._remember_generated_files(tool_call.call_id, raw_result)
        result = to_jsonable_python(raw_result)
        if execution.private_workspace and not isinstance(
            raw_result, (GeneratedFile, GeneratedFiles)
        ):
            result = self._source_values(
                tool, result if workspace_scope(result) else arguments
            ).shield(result)
        if not (
            isinstance(raw_result, (GeneratedFile, GeneratedFiles)) or declares_generated_file(tool)
        ):
            result = self._covered(result)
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
                self._revision_bindings[(branch.scope, branch.root_call_id, tool.name)] = (
                    _ResultBinding(tool_call.call_id, raw_result)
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
            if not isinstance(raw_result, _DecisionToolSkip):
                for key in {tool.name, tool_call.spec_ref.tool_id}:
                    self._base_bindings.setdefault(
                        (_result_scope(tool_call), key),
                        _ResultBinding(tool_call.call_id, raw_result),
                    )
        if tool.name in self._dependency_target_keys and not isinstance(
            raw_result, _DecisionToolSkip
        ):
            self._named_results.publish(
                tool_call,
                raw_result,
                pending_file=execution.admitted_file is None
                and (
                    isinstance(raw_result, (GeneratedFile, GeneratedFiles))
                    or declares_generated_file(tool)
                ),
            )
        execution.result_bound = True

    def finish_generated_result(self, call: ToolCall, outcome: ToolOutcomeVariant) -> None:
        """Publish an SDK file result only after intake accepts the exact upload."""
        self._named_results.finish_file(
            call, accepted=outcome.status == 'ok' and bool(outcome.artifact_refs)
        )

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
        if execution.choice_reviewed and not isinstance(exc, (_HookBlockedCall, ValidationError)):
            error_code, message = 'sdk_tool_error', 'Tool execution failed'
        else:
            error_code, message = self._tool_failure_details(execution, exc)
        message = cast('str', self._covered(message))
        if execution.started is not None and not isinstance(exc, _HookBlockedCall):
            _fire_execution_hook(
                tool.after_execute,
                tool=tool,
                tool_id=tool_call.spec_ref.tool_id,
                stage='after',
                arguments=tool_call.arguments,
                reviewed=execution.choice_reviewed,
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
        if (
            not execution.revision_requested
            or (_result_scope(tool_call), tool_call.call_id) not in self._calls
        ):
            self._record_call(tool_call, tool, execution.arguments, error_code=error_code)
        _report_outcome(tool_call, outcome, execution.on_completed)
        return outcome

    def _tool_failure_details(self, execution: _ToolExecution, exc: Exception) -> tuple[str, str]:
        tool = execution.tool
        # Saved inputs and typed answers may be real values even with no private map.
        # Remove failure details before the error goes to the hook or another tool.
        hide_details = (
            execution.saved
            or execution.choice_reviewed
            or bool(_metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR))
            or execution.private_workspace
            or self._has_unmaskable_inputs(tool)
        )
        private = hide_details or self.document_values_used
        if isinstance(exc, _HookBlockedCall):
            return TOOL_BLOCKED_BY_HOOK, (
                _BLOCKED_PRIVATE_MESSAGE
                if private
                else f'Tool call blocked by a before_execute hook: {exc}'
            )
        if isinstance(exc, ValidationError):
            logger.warning('SDK tool validation failed tool=%s', tool.name)
            return 'sdk_tool_validation_error', _validation_summary(
                exc, hide_locations=hide_details
            )
        if isinstance(exc, (SourceUnavailableError, DocumentFileRefusedError)):
            return type(exc).sdk_error_code, type(exc).message
        if isinstance(
            exc,
            (
                DocumentValueConflictError,
                DocumentValueNotAllowedError,
                DocumentValueDeclaredError,
                DependencyRevisionError,
                RetainedDependencyError,
            ),
        ):
            return exc.sdk_error_code, str(exc)
        if isinstance(exc, RunRefusedError):
            return RunRefusedError.sdk_error_code, 'Tool call refused' if private else str(exc)
        # Only a missing declared key identified before execution is safe to name.
        missing_declaration = (
            isinstance(exc, _MissingPrivateDependencyError) and execution.arguments is None
        )
        return _external_tool_failure(
            exc,
            workspace=execution.private_workspace,
            hide_details=hide_details and not missing_declaration,
        )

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
        execution: _ToolExecution,
        arguments: Mapping[str, object],
        assess_workspace: Callable[[], Awaitable[None]],
    ) -> object:
        """Keep opted-in stateful toolsets ordered before entering worker threads."""
        tool, tool_call = execution.tool, execution.call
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
                    if execution.materialized:
                        target = (
                            tool.target.call_prepared
                            if isinstance(tool.target, MCPToolTarget)
                            else tool.target
                        )
                        if (
                            not inspect.iscoroutinefunction(target)
                            and tool.metadata.get('serialize_calls') is not True
                        ):
                            return await self._execution_slots.dispatch_sync(
                                target, arguments, target_dispatch_started
                            )
                        async with self._execution_slots.available:
                            target_dispatch_started()
                            return await dispatch_decision_target(target, arguments)
                    return await _call_target(
                        tool,
                        arguments,
                        private_data={} if execution.choice_reviewed else self._private_data,
                        execution_slots=self._execution_slots,
                        on_dispatch=target_dispatch_started,
                        choice_reviewed=execution.choice_reviewed,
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

    def _selected_sources(
        self, source_call: ToolCall, tool: ToolMetadata, *, review: bool
    ) -> dict[str, object]:
        dependencies = _tool_dependencies(tool)
        retained = validated_retained_dependencies(
            source_call, dependencies, thread_id=self._thread_id, private_data=self._private_data
        )
        coordinates = source_call._dependency_sources  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        exact = review or coordinates is not None
        selected = (
            self._named_results.select(source_call, dependencies, coordinates or {}, set(retained))
            if exact
            else {}
        )
        if retained:
            if source_call.lineage.relation == 'dependency_revision':
                raise SourceUnavailableError
            selected.update(
                self._named_results.conversation(source_call, dependencies, retained, exact=exact)
            )
        return selected

    async def _resolved_arguments(
        self,
        tool: ToolMetadata,
        supplied: Mapping[str, object],
        *,
        revision: _RevisionContext | None,
        source_call: ToolCall,
        review: bool = False,
    ) -> dict[str, object]:
        selected = self._selected_sources(source_call, tool, review=review)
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
                raise _MissingPrivateDependencyError(message)
            arguments[dependency.arg_name] = self._private_data[dependency.data_key]
        for dependency in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR):
            if not isinstance(dependency, InterruptDependency):
                continue
            arguments[dependency.arg_name] = await _interrupt_argument(tool, dependency, arguments)
        # Agent dependencies are absent here on purpose: the SERVER delegates, runs the
        # sub-agent as a nested session, and binds its result into the call before the
        # tool_call event is published - so the value is already in `supplied`.
        for dependency in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR):
            if isinstance(dependency, ToolDependency):
                if dependency.arg_name in selected:
                    arguments[dependency.arg_name] = selected[dependency.arg_name]
                    continue
                arguments[dependency.arg_name] = await self._tool_dependency_result(
                    dependency,
                    scope=_result_scope(source_call),
                    root_call_id=revision.root_call_id if revision is not None else None,
                )
        return arguments

    async def _tool_dependency_result(  # noqa: C901 - base and branch lifecycle resolution.
        self,
        dependency: ToolDependency,
        *,
        scope: _ResultScope,
        root_call_id: str | None,
    ) -> object:
        if root_call_id is not None:
            for key in (dependency.tool_id, dependency.tool_name):
                binding = self._revision_bindings.get((scope, root_call_id, key))
                if binding is not None:
                    return binding.result
            for key in (dependency.tool_id, dependency.tool_name):
                binding = self._base_bindings.get((scope, key))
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
            message = f'tool dependency has not completed: {dependency.tool_name}'
            raise RuntimeError(message)
        # Never wait on a teammate. Check again after a wait in case a retry took the slot.
        if self._result_scopes.get(dependency_key) != scope:
            raise SourceUnavailableError
        completion = self._completion_events.get(dependency_key)
        if completion is not None:
            await completion.wait()
        if self._result_scopes.get(dependency_key) != scope:
            raise SourceUnavailableError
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
        *,
        claim_generation: bool = True,
    ) -> _RevisionContext:
        """Validate an explicitly opted-in reconstruction before it can execute."""
        lineage = tool_call.lineage
        root_call_id = lineage.root_call_id
        parent_call_id = lineage.parent_call_id
        scope = _result_scope(tool_call)
        if (scope, tool_call.call_id) in self._calls:
            raise DependencyRevisionError(
                _REVISION_STALE,
                'dependency revision call id has already been accepted',
            )
        if root_call_id is None or parent_call_id is None:
            raise DependencyRevisionError(
                _REVISION_INVALID_LINEAGE,
                'dependency revision requires root and parent call ids',
            )
        root = self._calls.get((scope, root_call_id))
        parent = self._calls.get((scope, parent_call_id))
        if root is None or parent is None:
            raise DependencyRevisionError(
                _REVISION_INVALID_LINEAGE,
                'dependency revision lineage does not match this invocation',
            )
        if root.error_code != 'sdk_tool_validation_error':
            raise DependencyRevisionError(
                _REVISION_ROOT_NOT_FAILED,
                'dependency revision root was not a validation failure',
            )
        if parent.tool_name != tool.name:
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
            scope,
            root_call_id,
            tool.name,
            initial_root_call_id=root_call_id if tool.name == root.tool_name else None,
        )
        if visible_call_id != parent_call_id:
            raise DependencyRevisionError(
                _REVISION_STALE,
                'dependency revision parent is not the current tool generation',
            )
        claim = (scope, root_call_id, tool.name)
        if claim in self._revision_claims:
            raise DependencyRevisionError(
                _REVISION_CONFLICT,
                'dependency revision generation is already executing',
            )
        if claim_generation:
            self._revision_claims.add(claim)
        return _RevisionContext(scope=scope, root_call_id=root_call_id)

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
        scope: _ResultScope,
        root_call_id: str,
        tool_name: str,
        *,
        initial_root_call_id: str | None = None,
    ) -> str | None:
        revision = self._revision_bindings.get((scope, root_call_id, tool_name))
        if revision is not None:
            return revision.call_id
        binding = self._base_bindings.get((scope, tool_name))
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
        root = self._calls[(revision.scope, revision.root_call_id)]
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
        self._calls[(_result_scope(tool_call), tool_call.call_id)] = _CallRecord(
            tool_name=tool.name,
            accepted_arguments=dict(arguments or {}),
            error_code=error_code,
        )


async def _ask_reviewed_choice(review: ChoiceReview, call_id: str) -> str | None:
    try:
        return await ask_reviewed_choice(
            review.dependency, review.tool.name, call_id, MappingProxyType(review.arguments())
        )
    except Exception:  # noqa: BLE001 - the failure may contain preview values.
        return None


def _copy_reviewed_result(result: object) -> object:
    try:
        return copy.deepcopy(result)
    except Exception:  # noqa: BLE001 - an opaque result must not escape by reference.
        return None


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


def _saved_input_values(
    tool: ToolMetadata, saved: Mapping[str, object]
) -> dict[str, object] | None:
    """Only the local runtime can supply the marker after a verified saved approval."""
    arguments = dict(saved)
    if _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR):
        if not LocalToolRuntime.asks_through(tool, None):
            return None
        gate = approval_question(tool)
        if gate is None or gate.arg_name in saved:
            return None
        arguments[gate.arg_name] = True
    for item in _metadata_list(tool.target, TOOL_DEPENDENCIES_ATTR):
        if isinstance(item, ToolDependency):
            return None  # The original process alone held the raw result.
        if isinstance(item, AgentDependency) and item.arg_name not in saved:
            if not optional_agent_argument(tool, item.arg_name, saved=True):
                return None
            arguments[item.arg_name] = None
    return arguments


def _review_inputs(
    tool: ToolMetadata, call: ToolCall, selection: InterruptDependency | None
) -> Mapping[str, object] | None:
    if selection is None:
        labels = registration_safety_labels(tool.metadata)
        if labels.approval_policy != 'ask' or _requires_choice_preview(tool):
            return None
        gate = approval_question(tool)
        if gate is None:
            return call.arguments
        if gate.arg_name in call.arguments:
            return None
        return {**call.arguments, gate.arg_name: True}
    if (
        approval_question(tool) is not None
        or selection is not marked_choice(tool)
        or selection.arg_name in call.arguments
        or not call._review_id  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        or any(
            getattr(edge, 'arg_name', None) == selection.arg_name
            for attr in (TOOL_DEPENDENCIES_ATTR, PRIVATE_DATA_DEPENDENCIES_ATTR)
            for edge in _metadata_list(tool.target, attr)
        )
    ):
        return None
    return {**call.arguments, selection.arg_name: selection.approval_choice}


def _requires_choice_preview(tool: ToolMetadata) -> bool:
    return any(
        isinstance(item, InterruptDependency) and item.approval_choice is not None
        for item in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
    )


def _has_missing_interrupt_argument(
    tool: ToolMetadata,
    supplied: Mapping[str, object],
    *,
    details_only: bool = False,
) -> bool:
    return any(
        isinstance(dependency, InterruptDependency)
        and not (details_only and (dependency.approval or dependency.approval_choice is not None))
        and dependency.arg_name not in supplied
        for dependency in _metadata_list(tool.target, INTERRUPT_DEPENDENCIES_ATTR)
    )


async def _interrupt_argument(
    tool: ToolMetadata, dependency: InterruptDependency, arguments: Mapping[str, object]
) -> object:
    """Use the platform's answer or ask here, then give the tool the type it declares."""
    if dependency.arg_name in arguments:
        value = arguments[dependency.arg_name]
    else:
        value = await collect_interrupt_value(dependency, tool_name=tool.name)
    # A reviewed approval compares its exact label, and only that label runs.
    if not dependency.choices or dependency.approval_choice is not None:
        return value
    return typed_choice_argument(tool.target, dependency.arg_name, value)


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
    if dependency.approval:
        raise ValueError  # Only a complete, bound action can ask for this input.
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
        value = await call_input_handler(dependency.input_handler, prompt, handler_context or {})
    if inspect.isawaitable(value):
        value = await cast('Awaitable[object]', value)
    return typed_interrupt_answer(value, dependency.input_type)


def _external_tool_failure(
    exc: Exception, *, workspace: bool, hide_details: bool
) -> tuple[str, str]:
    # External toolsets may select these two fixed recovery instructions.
    # A tool's own label cannot turn free text into an SDK refusal or validation result.
    label = getattr(type(exc), 'sdk_error_code', None)
    if label == 'sdk_composition_reference_error':
        return 'sdk_composition_reference_error', (
            'Composition reference is unavailable in this workspace. '
            'Call compose_artifact for text/tables in this toolset and workspace, '
            'or compose_artifact_image for an attached image. '
            'Retry with the returned reference.'
        )
    if label == 'sdk_workbook_range_overlap':
        return 'sdk_workbook_range_overlap', (
            'The new range overlaps an existing range. Read the workbook, '
            'update the existing range using its exact range_id and start_cell '
            'with a replacement composition, or choose unused cells.'
        )
    if workspace:
        return 'sdk_private_workspace_error', 'Private workspace operation refused'
    if hide_details or label is not None or 'sdk_error_code' in vars(exc):
        return 'sdk_tool_error', 'Tool execution failed'
    return 'sdk_tool_error', str(exc) or type(exc).__name__


# The SDK's private model adapter also defines one fixed, value-free rule.
_VALIDATION_RULES = frozenset(get_args(ErrorType)) | {'private_data_missing'}


# Return only the workbook's fixed repair instructions and known field names.
# Validation details may contain cell contents, formula text or private keys.
_WORKBOOK_REPAIR_RULES = frozenset(
    {
        'workbook_matrix_requires_rows',
        'workbook_matrix_requires_equal_length_rows',
        'workbook_row_requires_flat_values',
        'workbook_formula_requires_supported_equals_expression_or_null',
        'workbook_literals_and_formulas_require_separate_compositions',
        'workbook_print_requires_landscape_or_actual_size',
    }
)
_WORKBOOK_FIELDS: dict[tuple[str | int, ...], str] = {
    ('content', 'values'): 'content.values',
    ('content', 'formulas'): 'content.formulas',
    ('print_settings',): 'print_settings',
}


def _validation_summary(exc: ValidationError, *, hide_locations: bool) -> str:
    """Return fixed repair rules without exposing custom labels or private dictionary keys."""
    failures: list[str] = []
    for item in exc.errors(include_input=False, include_url=False, include_context=False):
        if item['type'] in _WORKBOOK_REPAIR_RULES:
            field = _WORKBOOK_FIELDS.get(item['loc'][:2])
            failures.append(f'{field}: {item["type"]}' if field else item['type'])
            continue
        rule = item['type'] if item['type'] in _VALIDATION_RULES else 'validation failed'
        if hide_locations:
            failures.append(rule)
        else:
            location = '.'.join(str(part) for part in item['loc']) or '<root>'
            failures.append(f'{location}: {rule}')
    return 'invalid arguments: ' + ('; '.join(failures) or 'validation failed')


async def _call_target(  # noqa: PLR0913 - the established dispatch context and exact-input guard.
    tool: ToolMetadata,
    arguments: Mapping[str, object],
    *,
    private_data: Mapping[str, object],
    execution_slots: _TargetExecutionSlots,
    on_dispatch: Callable[[], None],
    choice_reviewed: bool = False,
) -> object:
    target = tool.target
    reviewed_arguments = canonical_choice_arguments(arguments) if choice_reviewed else None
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

    if choice_reviewed:
        if (
            managed
            or reviewed_arguments is None
            or canonical_choice_arguments(arguments) != reviewed_arguments
        ):
            message = 'The tool requires argument preparation after choice approval.'
            raise ValueError(message)
        return await dispatch(arguments)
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
    reviewed: bool = False,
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
        # Each observer of a reviewed action gets the same original view.
        observed = payload
        if reviewed:
            observed = {
                **payload,
                'arguments': copy.deepcopy(dict(arguments)),
                'result': _copy_reviewed_result(result),
            }
        blocked, hook_error = _run_hook_callback(
            binding, observed, stage=stage, tool_name=tool.name
        )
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
        failure = safe_hook_error(exc)
    except Exception as exc:  # noqa: BLE001 - a failing hook never stops the call.
        failure = safe_hook_error(exc)
    else:
        return None, None
    # Not the message or the traceback: either may hold a private value the hook was given.
    logger.error(
        'tool execution hook failed (stage=%s tool=%s hook=%s error=%s)',
        stage,
        tool_name,
        binding.name,
        failure,
    )
    return None, failure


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
