"""V2 public platform HTTP client."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from importlib import import_module
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import httpx
from maivn_contracts.messages.redaction_preview import (
    RedactionPreviewApprovalRequest,
    RedactionPreviewEditRequest,
)
from maivn_contracts.runtime import BooleanInterruptResponse

from maivn._internal.action_review import ActionReview, load_action, pending_id, scope_request
from maivn._internal.api.async_stream import (
    close_async_iterator,
    run_blocking,
    stream_async_iterator,
)
from maivn._internal.artifacts import ArtifactsClient
from maivn._internal.automatic_vault import AUTO_VAULT, AutomaticVault, AutoVault, LocalVaultConfig
from maivn._internal.choice_stream import CheckpointReply, checkpoint_id_kind
from maivn._internal.client_stream import StudioDecision
from maivn._internal.client_stream import (
    hydrated_client_event as _hydrated_client_event,
)
from maivn._internal.client_stream import (
    hydrated_client_events as _hydrated_client_events,
)
from maivn._internal.client_stream import (
    interrupt_response as _interrupt_response,
)
from maivn._internal.client_stream import (
    local_resolution_data as _local_resolution_data,
)
from maivn._internal.client_stream import (
    report_invoke_accepted as _report_invoke_accepted,
)
from maivn._internal.client_stream import (
    resolve_canonical_tool_interrupts as _resolve_canonical_tool_interrupts,
)
from maivn._internal.client_stream import (
    single_thread_message as _single_thread_message,
)
from maivn._internal.client_stream import (
    stream_with_local_tools as _stream_with_local_tools,
)
from maivn._internal.client_stream import (
    telemetry_client_events as _telemetry_client_events,
)
from maivn._internal.compat.privacy import (
    CoverRegion,
    DocumentAdjustmentRequest,
    DocumentAdjustmentResponse,
    PIIWhitelist,
    PrivateData,
    RedactedMessage,
    RedactionPreviewRequest,
    RedactionPreviewResponse,
    validate_approved_messages,
)
from maivn._internal.config import ClientConfig
from maivn._internal.error_diagnostics import attach_error_diagnostics, diagnostic_facts
from maivn._internal.errors import MaivnHTTPError
from maivn._internal.hosted_jobs import HostedJobsClient
from maivn._internal.inspection import capture_invoke_inspection
from maivn._internal.memory import MemoryClient
from maivn._internal.models import (
    ApprovalDecision,
    InvokeAccepted,
    InvokeResponse,
    JsonObject,
    ProviderUsage,
    RunOptions,
    StreamEvent,
    ThreadAccepted,
    ThreadState,
)
from maivn._internal.own_vault import OwnVault
from maivn._internal.private_artifacts import PrivateArtifactsClient
from maivn._internal.private_data_store import (
    CALLER_HELD_PRIVATE_DATA_KEY,
    PrivateDataStore,
    merged_private_data,
    persistable_pairs,
)
from maivn._internal.removed_settings import REMOVED_CLIENT_SETTINGS, refuse_removed_keywords
from maivn._internal.reporting.stream_events import StreamEventProjector
from maivn._internal.resources import ResourcesClient
from maivn._internal.skills import SkillsClient
from maivn._internal.stream_response import (
    is_root_terminal,
    response_from_async_events,
    response_with_thread_id,
)
from maivn._internal.thread import BoundThread
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn._internal.tracing import sdk_operation
from maivn._internal.transport.http import HttpJsonClient, close_stream_response
from maivn._internal.transport.leases import LoopLocalTransport
from maivn._internal.transport.sse_client import iter_sse_response
from maivn._internal.wire import (
    INVOKE_PATH,
    SESSION_CANCEL_PATH,
    SESSION_EVENTS_PATH,
    SESSION_USAGE_PATH,
    THREAD_APPROVALS_PATH,
    THREAD_EVENTS_PATH,
    THREAD_INTERRUPT_CANCEL_PATH,
    THREAD_INTERRUPT_RESPONSES_PATH,
    THREAD_MESSAGES_PATH,
    THREAD_STATE_PATH,
    THREAD_TIME_TRAVEL_PATH,
    THREADS_PATH,
    invocation_options,
    invocation_tools,
    message_payloads,
    optional_run_options,
    resume_params,
    run_config_payload,
    skill_selection_payload,
    swarm_roster_payload,
)
from maivn.messages import (
    AttachmentInput,
    SdkMessagesInput,
    coerce_attachment_input,
    to_contract_messages,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Callable,
        Generator,
    )
    from pathlib import Path

    from maivn_contracts.messages import Attachment, Message

    from maivn._internal.client_stream import PendingToolApproval
    from maivn._internal.inspection import LocalInspectionInvoke
    from maivn._internal.models import ToolMetadata


logger = logging.getLogger(__name__)
_STREAM_CANCEL_TIMEOUT_SECONDS = 2.0


_REDACTION_UNAVAILABLE_HINT = (
    'redaction previews are unavailable on this mAIvn deployment. This is deployment '
    'configuration, not a problem with your request: the private-data vault is off, the '
    "tenant's encryption keys are missing, or key custody is set to 'ordinary'. Ask the "
    'platform operator to enable the vault with tenant keys and non-ordinary custody.'
)


async def _redaction_post(http: HttpJsonClient, path: str, body: JsonObject) -> JsonObject:
    """POST to a redaction-preview endpoint, explaining a bare 503 as deployment config."""
    try:
        return await http.post(path, body)
    except MaivnHTTPError as exc:
        if exc.status_code != HTTPStatus.SERVICE_UNAVAILABLE or exc.code is not None:
            raise
        raise MaivnHTTPError(
            status_code=exc.status_code,
            reason=f'{exc.reason} - {_REDACTION_UNAVAILABLE_HINT}',
            code=exc.code,
            detail=exc.detail,
            fields=exc.fields,
            retry_after=exc.retry_after,
        ) from exc


class Client:
    """HTTP client for the v2 mAIvn API surface."""

    def preview_redaction(  # noqa: PLR0913 - mirrors preview contract.
        self,
        prompt: str | RedactedMessage | list[RedactedMessage],
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        attachments: list[AttachmentInput] | None = None,
        resources: list[str] | None = None,
        pii_whitelist: PIIWhitelist | None = None,
        known_pii_values: Sequence[str | PrivateData] | None = None,
        cover_regions: list[CoverRegion] | None = None,
        auto_adjust_documents: bool = True,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Preview the shielded copy without starting a run."""
        return run_blocking(
            lambda: self.apreview_redaction(
                prompt,
                thread_id=thread_id,
                user_id=user_id,
                attachments=attachments,
                resources=resources,
                pii_whitelist=pii_whitelist,
                known_pii_values=known_pii_values,
                cover_regions=cover_regions,
                auto_adjust_documents=auto_adjust_documents,
                timeout_seconds=timeout_seconds,
            )
        )

    async def apreview_redaction(  # noqa: PLR0913 - mirrors preview contract.
        self,
        prompt: str | RedactedMessage | list[RedactedMessage],
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        attachments: list[AttachmentInput] | None = None,
        resources: list[str] | None = None,
        pii_whitelist: PIIWhitelist | None = None,
        known_pii_values: Sequence[str | PrivateData] | None = None,
        cover_regions: list[CoverRegion] | None = None,
        auto_adjust_documents: bool = True,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Preview the shielded copy asynchronously."""
        messages = to_contract_messages(prompt)
        if user_id is None:
            user_id = self.config.default_user_id or 'sdk-user'
        self._own_vault.refuse_declared(
            messages, {'known_pii_values': known_pii_values, 'pii_whitelist': pii_whitelist}
        )
        messages, extra_attachments = self._covered_input(
            messages, attachments, user_id=user_id, thread_id=thread_id
        )
        wire_prompt = (
            messages[0].content
            if isinstance(prompt, str)
            else (
                messages
                if isinstance(prompt, Sequence)
                and not isinstance(prompt, bytes | bytearray | Mapping)
                else messages[0]
            )
        )
        request = RedactionPreviewRequest.model_validate(
            {
                'prompt': wire_prompt,
                'thread_id': thread_id,
                'user_id': user_id,
                'attachments': extra_attachments,
                'resources': resources or [],
                'cover_regions': cover_regions,
                'auto_adjust_documents': bool(auto_adjust_documents),
                'pii_whitelist': pii_whitelist.model_dump(mode='json') if pii_whitelist else None,
                'known_pii_values': [
                    {**value.model_dump(mode='json', exclude_none=True), 'value': str(value.value)}
                    if isinstance(value, PrivateData)
                    else value
                    for value in known_pii_values
                ]
                if known_pii_values
                else None,
            }
        )
        return RedactionPreviewResponse.model_validate(
            await _redaction_post(
                self._http(timeout_seconds=timeout_seconds),
                '/v1/redaction-previews',
                request.model_dump(mode='json', exclude_none=True),
            ),
            context={'messages': messages, 'attachments': extra_attachments},
        )

    def adjust_documents(
        self,
        prompt: SdkMessagesInput | None = None,
        *,
        attachments: list[AttachmentInput] | None = None,
        enabled: bool = True,
        timeout_seconds: float = 300.0,
    ) -> DocumentAdjustmentResponse:
        """Pre-run document outline, skew, and tilt adjustment without starting a run."""
        return run_blocking(
            lambda: self.aadjust_documents(
                prompt,
                attachments=attachments,
                enabled=enabled,
                timeout_seconds=timeout_seconds,
            )
        )

    async def aadjust_documents(
        self,
        prompt: SdkMessagesInput | None = None,
        *,
        attachments: list[AttachmentInput] | None = None,
        enabled: bool = True,
        timeout_seconds: float = 300.0,
    ) -> DocumentAdjustmentResponse:
        """Asynchronously adjust document outline, skew, and tilt before invocation."""
        wire_prompt: object = None
        messages = [] if prompt is None else to_contract_messages(prompt)
        self._own_vault.refuse_declared(messages, None)
        messages, extra_attachments = self._covered_input(messages, attachments, everyone=True)
        if prompt is not None:
            wire_prompt = (
                messages[0].content
                if isinstance(prompt, str)
                else (
                    messages
                    if isinstance(prompt, Sequence)
                    and not isinstance(prompt, bytes | bytearray | Mapping)
                    else messages[0]
                )
            )
        request = DocumentAdjustmentRequest.model_validate(
            {
                'prompt': wire_prompt,
                'attachments': extra_attachments,
                'enabled': enabled,
            }
        )
        return DocumentAdjustmentResponse.model_validate(
            await self._http(timeout_seconds=timeout_seconds).post(
                '/v1/document-adjustments',
                request.model_dump(mode='json', exclude_none=True),
            )
        )

    def review_redaction(
        self,
        preview: RedactionPreviewResponse,
        *,
        merge_keys: list[list[str]] | None = None,
        released_keys: list[str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Replace key-only review edits; [] undoes and None preserves earlier edits."""
        return run_blocking(
            lambda: self.areview_redaction(
                preview,
                merge_keys=merge_keys,
                released_keys=released_keys,
                timeout_seconds=timeout_seconds,
            )
        )

    async def areview_redaction(
        self,
        preview: RedactionPreviewResponse,
        *,
        merge_keys: list[list[str]] | None = None,
        released_keys: list[str] | None = None,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Review the same encrypted baseline without resending input files or values."""
        request = RedactionPreviewEditRequest.model_validate(
            {
                'preview_id': preview.preview_id,
                'thread_id': preview.thread_id,
                'user_id': preview.user_id,
                'merge_keys': merge_keys,
                'released_keys': released_keys,
            }
        )
        return RedactionPreviewResponse.model_validate(
            await _redaction_post(
                self._http(timeout_seconds=timeout_seconds),
                '/v1/redaction-previews/review',
                request.model_dump(mode='json', exclude_none=True),
            ),
            context={'preview': preview},
        )

    def approve_redaction(
        self,
        preview: RedactionPreviewResponse,
        *,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Retain this reviewed copy in the configured vault for its exact thread inputs."""
        return run_blocking(
            lambda: self.aapprove_redaction(preview, timeout_seconds=timeout_seconds)
        )

    async def aapprove_redaction(
        self,
        preview: RedactionPreviewResponse,
        *,
        timeout_seconds: float = 300.0,
    ) -> RedactionPreviewResponse:
        """Approve a reviewed copy asynchronously, without starting a model run."""
        request = RedactionPreviewApprovalRequest.model_validate(
            {
                'preview_id': preview.preview_id,
                'thread_id': preview.thread_id,
                'user_id': preview.user_id,
            }
        )
        return RedactionPreviewResponse.model_validate(
            await _redaction_post(
                self._http(timeout_seconds=timeout_seconds),
                '/v1/redaction-previews/approve',
                request.model_dump(mode='json'),
            ),
            context={'preview': preview},
        )

    @refuse_removed_keywords('Client()', REMOVED_CLIENT_SETTINGS)
    def __init__(  # noqa: PLR0913 - v1-compatible constructor accepts public options.
        self,
        api_key: str | None = None,
        *,
        env_file: str | Path | None = None,
        api_key_file: str | Path | None = None,
        client_timezone: str | None = None,
        auto_detect_timezone: bool = True,
        base_url: str | None = None,
        config: ClientConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        vault_transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float | None = None,
        timeout: float | None = None,
        thread_id: str | None = None,
        tool_execution_timeout: float | None = None,
        concurrent_jobs_wait_seconds: float | None = None,
        default_user_id: str | None = None,
        private_data_store: PrivateDataStore | AutoVault | None = AUTO_VAULT,
        local_vault: LocalVaultConfig | None = None,
        restore_private_values: bool = True,
        own_vault_generated_files: bool = False,
        # Undocumented, underscore-prefixed test seam: lets internal tests give
        # the SDK's own internal request groupings distinct mock transports.
        # Never read from a public env var and never part of the documented
        # public surface -- every real request still targets one `base_url`.
        _internal_transport_overrides: tuple[
            httpx.AsyncBaseTransport | None, httpx.AsyncBaseTransport | None
        ] = (None, None),
    ) -> None:
        """Create a client from explicit config or SDK env-backed sources.

        ``timeout`` is the v1 spelling of ``timeout_seconds``. When both spellings
        are supplied they must agree.

        ``tool_execution_timeout`` is how many seconds each SDK tool may run before
        the platform ends it with a timeout (default 600, which is also the most a
        tool can be given). It also bounds how long a human-approval tool waits.
        ``RunOptions.tool_execution_timeout`` overrides it for one run.

        ``concurrent_jobs_wait_seconds`` is how long, in total, a run start or an
        answer that resumes a paused run (an approval or interrupt response) may
        wait when the platform refuses it because the organization already has
        as many runs in progress as its plan allows (default 60, at most 600).
        The SDK waits the time the platform asks for and sends the same request
        again; when the budget is spent it raises ``ConcurrentJobsLimitError``.
        ``0`` raises at once.

        Set ``restore_private_values=False`` to receive placeholder-only final
        text and structured results. The API still resolves SDK tool-call
        arguments needed for local execution. The default keeps restored output.

        ``default_user_id`` (env ``MAIVN_DEFAULT_USER_ID``) is the customer id for runs
        that do not set ``RunOptions.user_id``. Use it only on a trusted backend that
        acts for one customer; an explicit per-call ``user_id`` always wins. It does
        not apply to ``.for_user()`` management facades, which stay explicit.
        """
        if timeout is not None and timeout_seconds is not None and timeout != timeout_seconds:
            message = 'timeout and timeout_seconds must match when both are provided'
            raise ValueError(message)
        resolved_timeout = timeout_seconds if timeout_seconds is not None else timeout
        self._pending_tool_approvals: dict[tuple[str, str], PendingToolApproval] = {}
        self._client_timezone = client_timezone
        if self._client_timezone is None and auto_detect_timezone:
            self._client_timezone = self._detect_system_timezone()
        if config is None:
            self.config = ClientConfig.from_sources(
                api_key=api_key,
                env_file=env_file,
                api_key_file=api_key_file,
                base_url=base_url,
                timeout_seconds=resolved_timeout,
                thread_id=thread_id,
                tool_execution_timeout=tool_execution_timeout,
                concurrent_jobs_wait_seconds=concurrent_jobs_wait_seconds,
                default_user_id=default_user_id,
            )
        else:
            updates = {
                name: value
                for name, value in (
                    ('timeout_seconds', resolved_timeout),
                    ('thread_id', thread_id),
                    ('tool_execution_timeout', tool_execution_timeout),
                    ('concurrent_jobs_wait_seconds', concurrent_jobs_wait_seconds),
                    ('default_user_id', default_user_id),
                )
                if value is not None
            }
            payload: dict[str, object] = config.model_dump()
            payload.update(updates)
            self.config = ClientConfig.model_validate(payload)
        # A bare AsyncClient() with no transport builds its own default
        # transport -- and therefore a fresh SSLContext plus a fresh TLS
        # handshake -- on every construction. `_http()`/`control_http()`/
        # `event_http()` build a new `HttpJsonClient` per call, so leaving
        # this `None` by default paid that cost on every single request.
        # Building one default transport here, reused by every plane unless
        # the caller injects its own, pays it once per event loop instead. It
        # keeps one pool per loop (see `LoopLocalTransport`): a shared pool made
        # a mid-run interrupt answer wait for the run's own open stream.
        # Only pools this client built are its to release; an injected transport is
        # the caller's.
        self._owned_transport: LoopLocalTransport | None = None
        if transport is None:
            self._owned_transport = default_transport = LoopLocalTransport()
        else:
            default_transport = transport
        self._transport = default_transport
        _control_transport, _event_transport = _internal_transport_overrides
        self._control_transport = (
            _control_transport if _control_transport is not None else default_transport
        )
        self._event_transport = (
            _event_transport if _event_transport is not None else default_transport
        )
        # `_http()` is not cached like `control_http()`/`event_http()` below:
        # some callers (e.g. the invoke stream's tool-result poster) enter its
        # result as `async with tool_http:` to get one connection pool for the
        # run's own lifetime, and `HttpJsonClient.__aenter__` refuses to be
        # entered twice at once -- sharing one cached instance across
        # concurrent runs on this `Client` would collide on that guard.
        self._control_http_client: HttpJsonClient | None = None
        self._event_http_client: HttpJsonClient | None = None
        self._automatic_vault = (
            AutomaticVault(self.control_http, local_vault)
            if isinstance(private_data_store, AutoVault)
            else None
        )
        self._private_data_store = (
            None if isinstance(private_data_store, AutoVault) else private_data_store
        )
        self._restore_private_values = restore_private_values
        self._own_vault = OwnVault(
            self.control_http,
            local_vault,
            generated_files_enabled=own_vault_generated_files,
            generated_http=self._http,
        )
        self.own_generated_files = self._own_vault.generated_files
        self.jobs = HostedJobsClient(
            self._http,
            self._options,
            lambda: self.config.api_key,
            lambda: self.config.thread_id,
            self._own_vault,
        )
        self.memory = MemoryClient(self._http)
        self.artifacts = ArtifactsClient(self._http)
        self.resources = ResourcesClient(self._http, own_vault=self._own_vault)
        self.skills = SkillsClient(self._http)
        self.private_artifacts = PrivateArtifactsClient(
            self._http,
            own_generated_files=self.own_generated_files,
            vault_origin=self.config.base_url_text,
            vault_transport=vault_transport,
            timeout_seconds=self.config.timeout_seconds,
        )

    @property
    def client_timezone(self) -> str | None:
        """Return the v1 client timezone hint when provided."""
        return self._client_timezone

    @property
    def timeout(self) -> float:
        """Return the effective HTTP timeout in seconds."""
        return self.config.timeout_seconds

    @property
    def timeout_seconds(self) -> float:
        """Return the effective HTTP timeout using the v2 spelling."""
        return self.config.timeout_seconds

    @property
    def thread_id(self) -> str | None:
        """Return the default thread id used when an invoke omits one."""
        return self.config.thread_id

    @property
    def tool_execution_timeout(self) -> float:
        """Return the seconds each SDK tool may run before the platform ends it."""
        return self.config.tool_execution_timeout

    @property
    def concurrent_jobs_wait_seconds(self) -> float:
        """Return how long a run start or resume may wait out concurrent-job refusals."""
        return self.config.concurrent_jobs_wait_seconds

    def _release_transports(self) -> None:
        """Let go of the connection pools this client built; its scope's close() calls it.

        Each pool already closes its connections when its last request ends, so
        this drops the pools themselves. A later request builds a fresh one. A
        transport the caller injected is never touched.
        """
        if self._owned_transport is not None:
            self._owned_transport.release_pools()

    def cancel(self, session_id: str) -> None:
        """Cancel one active server-owned invocation."""
        run_blocking(lambda: self.acancel(session_id))

    async def acancel(self, session_id: str) -> None:
        """Cancel one active server-owned invocation asynchronously."""
        path = SESSION_CANCEL_PATH.format(session_id=session_id)
        await self._http().post(path, {})

    async def _cancel_closed_invoke(self, session_id: str) -> None:
        """Attempt bounded cancellation without hiding the original stream failure."""
        try:
            await asyncio.wait_for(self.acancel(session_id), timeout=_STREAM_CANCEL_TIMEOUT_SECONDS)
        except MaivnHTTPError as exc:
            if exc.status_code == HTTPStatus.CONFLICT and exc.code == 'invoke_not_running':
                logger.debug('Stream close cancellation raced with invocation completion')
            else:
                logger.warning('Stream close cancellation failed: http_status=%d', exc.status_code)
        except (TimeoutError, httpx.HTTPError, asyncio.CancelledError, ValueError) as exc:
            logger.warning('Stream close cancellation failed: failure_type=%s', type(exc).__name__)

    def thread(
        self,
        thread_id: str | None = None,
        *,
        options: RunOptions | None = None,
    ) -> BoundThread:
        """Return a fixed-identity handle for repeated operations on one thread."""
        return BoundThread(
            self,
            thread_id,
            options=options,
            session_events=lambda session_id, replay_options: self.stream_session(
                session_id, options=replay_options
            ),
        )

    def forget_private_data(self, thread_id: str) -> None:
        """Delete this thread's locally kept private values; the platform keeps none."""
        run_blocking(lambda: self.aforget_private_data(thread_id))

    async def aforget_private_data(self, thread_id: str) -> None:
        """Delete remembered local values without creating a new vault."""
        if not thread_id.strip():
            message = 'thread_id must be a non-empty string.'
            raise ValueError(message)
        store = self._private_data_store
        if self._automatic_vault is not None:
            await self._automatic_vault.forget(thread_id)
            return
        if store is not None:
            await store.forget(thread_id)

    async def _thread_private_data(
        self,
        thread_id: str | None,
        supplied: Mapping[object, object] | None,
        messages: SdkMessagesInput | None = None,
    ) -> Mapping[object, object] | None:
        """Merge the thread's persisted private_data under the caller's map.

        Without a configured store -- or without a thread to scope it to --
        the caller's map passes through untouched, which is exactly the
        pre-store behavior. With one, the pairs supplied this turn are
        remembered for the thread and every previously remembered pair is
        resolved into the call, the caller's explicit values winning.

        The keys the shield allocates mid-run (``pii_email_1``) reach the same
        store from the run's final frame (``_keep_caller_held_private_data``), so
        they ride back here too. Once remembered, a thread's pairs ride along on
        every later call on that thread including ones supplying nothing;
        ``store.forget(thread_id)`` ends it.

        A value a tool took from a document of the customer's own vault is refused first.
        """
        self._own_vault.refuse_declared(
            [] if messages is None else to_contract_messages(messages), supplied
        )
        store = self._private_data_store
        if thread_id is not None and self._automatic_vault is not None:
            return await self._automatic_vault.merge(thread_id, supplied)
        if store is None or thread_id is None:
            return supplied
        pairs = persistable_pairs(supplied)
        if pairs:
            await store.remember(thread_id, pairs)
        stored = await store.resolve(thread_id, ())
        if not stored and not supplied:
            return supplied
        return merged_private_data(stored, supplied)

    @staticmethod
    def _detect_system_timezone() -> str | None:
        """Return a detected IANA timezone when an optional detector is installed."""
        try:
            module = import_module('tzlocal')
            detector = module.__dict__.get('get_localzone_name')
            if not callable(detector):
                return None
            value = cast('Callable[[], object]', detector)()
        except Exception:  # noqa: BLE001 - optional detector can fail on minimal systems.
            return None
        if isinstance(value, str) and value.strip():
            return value
        return None

    def invoke(  # noqa: PLR0913 - the invoke surface mirrors the wire contract.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> InvokeResponse:
        """Invoke the agent and wait for the final result."""
        return run_blocking(
            lambda: self.ainvoke(
                messages,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            )
        )

    async def ainvoke(  # noqa: PLR0913 - the invoke surface mirrors the wire contract.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> InvokeResponse:
        """Invoke the agent asynchronously and wait for the final result."""
        resolved_options = self._options(options)
        # A result-only invoke never renders live text, so let the server skip
        # persisting the delta stream unless the caller explicitly asked for it.
        if resolved_options.stream_deltas is None and not resolved_options.stream_response:
            resolved_options = resolved_options.model_copy(update={'stream_deltas': False})
        response = await response_from_async_events(
            self.astream(
                messages,
                options=resolved_options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            )
        )
        return response_with_thread_id(response, resolved_options.thread_id)

    def stream(  # noqa: PLR0913 - the invoke surface mirrors the wire contract.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> Generator[StreamEvent, None, None]:
        """Stream events for a new invoke."""
        return stream_async_iterator(
            lambda: self.astream(
                messages,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            )
        )

    async def astream(  # noqa: PLR0913 - the invoke surface mirrors the wire contract.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
        cancel_on_close: bool = False,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream a new invoke and optionally cancel its root on early close.

        By default closing only disconnects SSE, retaining the invocation for replay.
        ``cancel_on_close`` is local policy and is never sent in the invoke payload.
        An interrupt awaiting input remains nonterminal and is cancelled on opt-in close.

        Drain events promptly. If local delivery exceeds 4,096 queued events or an
        estimated 8 MiB, the admitted events precede a ``MaivnSDKError`` with code
        ``stream_buffer_capacity_exceeded``.
        """
        resolved_options = self._options(options)
        messages = to_contract_messages(messages)
        validate_approved_messages(
            messages, preview_id=resolved_options.redaction_preview_id, private_data=private_data
        )
        if resolved_options.redaction_preview_id is None:
            private_data = await self._thread_private_data(
                resolved_options.thread_id,
                private_data,
                messages,
            )
        messages, inspection_context = capture_invoke_inspection(
            messages,
            private_data=private_data,
            thread_id=resolved_options.thread_id,
            project_id=resolved_options.project_id,
            complete_history=(
                self.config.thread_id is None and (options is None or options.thread_id is None)
            ),
        )
        accepted = await self._start_invoke(
            messages,
            options=resolved_options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )
        terminal = False
        events: AsyncIterator[StreamEvent] | None = None
        try:
            events = self._accepted_stream(
                accepted.session_id,
                messages,
                options=resolved_options,
                tools=tools,
                swarm_members=swarm_members,
                private_data=private_data,
                inspection_context=inspection_context,
            )
            async for event in events:
                if (
                    is_root_terminal(event)
                    and event.data.get('session_id', accepted.session_id) == accepted.session_id
                ):
                    terminal = True
                yield event
        finally:
            try:
                if cancel_on_close and not terminal:
                    await self._cancel_closed_invoke(accepted.session_id)
            finally:
                if events is not None:
                    await close_async_iterator(events)

    def _covered_input(
        self,
        messages: list[Message],
        attachments: list[AttachmentInput] | None,
        *,
        user_id: str | None = None,
        thread_id: str | None = None,
        everyone: bool = False,
    ) -> tuple[list[Message], list[Attachment]]:
        """Cover private values from the customer's own vault in what a preview sends."""
        files = [coerce_attachment_input(item) for item in attachments or []]
        # The files that come beside the messages take the same way as those in them.
        sent = [
            *(message.model_dump(mode='json') for message in messages),
            {'attachments': [file.model_dump(mode='json') for file in files]},
        ]
        covered = self._own_vault.cover_messages(
            sent, user_id=user_id, thread_id=thread_id, everyone=everyone
        )
        if covered == sent:
            return messages, files
        return (
            [
                type(message).model_validate(item)
                for message, item in zip(messages, covered, strict=False)
            ],
            [
                type(file).model_validate(item)
                for file, item in zip(files, covered[-1]['attachments'], strict=True)
            ],
        )

    def _outgoing(self, messages: list[JsonObject], options: RunOptions) -> list[JsonObject]:
        """Cover private values from documents of the customer's own vault."""
        return self._own_vault.cover_messages(
            messages, user_id=options.user_id, thread_id=options.thread_id
        )

    def _accepted_stream(  # noqa: PLR0913 - shared local state for both invoke paths.
        self,
        session_id: str,
        messages: list[Message],
        *,
        options: RunOptions,
        tools: Sequence[ToolMetadata],
        swarm_members: Sequence[object],
        private_data: Mapping[object, object] | None,
        inspection_context: LocalInspectionInvoke | None,
    ) -> AsyncIterator[StreamEvent]:
        """Attach the same local tools, approvals, diagnostics and privacy policy after dispatch."""
        _report_invoke_accepted(session_id)
        all_tools = invocation_tools(tools, swarm_members)
        # Known private values are for local resolution only. Construct this
        # map after dispatch so it never changes the server's input.
        resolution_data = _local_resolution_data(messages, private_data)
        documents = self._own_vault.run(options.user_id, thread_id=options.thread_id)
        runtime = LocalToolRuntime(
            all_tools,
            private_data=resolution_data,
            canonical_interrupts=True,
            thread_id=options.thread_id,
            inspection_context=(
                inspection_context.accepted(session_id) if inspection_context is not None else None
            ),
            documents=documents,
        )
        # Tool execution continues independently while the caller drains the
        # bounded FIFO. Capacity errors are surfaced after the admitted events.
        events = _stream_with_local_tools(
            events=self._stream_session_unobserved(session_id, options=options),
            tool_runtime=runtime,
            tool_http=self._http(timeout_seconds=options.timeout),
            session_id=session_id,
            private_publisher=self.private_artifacts,
            image_refs=tuple(ref for item in messages for ref in (item.artifact_refs or ())),
        )
        resolved = _resolve_canonical_tool_interrupts(
            events, client=self, tools=all_tools, options=options, tool_runtime=runtime
        )
        return _hydrated_client_events(
            _telemetry_client_events(resolved),
            private_data=resolution_data if self._restore_private_values else None,
            session_id=session_id,
            documents=documents if self._restore_private_values else None,
        )

    async def stream_session(
        self,
        session_id: str,
        *,
        options: RunOptions | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream events asynchronously for an existing invoke session."""
        events = _telemetry_client_events(
            self._stream_session_unobserved(session_id, options=options)
        )
        try:
            async for event in events:
                yield event
        finally:
            await close_async_iterator(events)

    async def _stream_session_unobserved(
        self,
        session_id: str,
        *,
        options: RunOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream a session without publishing for composed public run paths."""
        path = SESSION_EVENTS_PATH.format(session_id=session_id)
        identity: dict[str, object] = {'session_id': session_id}
        events = self._stream_path(
            path,
            options=self._options(options),
            redacted_output=not self._restore_private_values,
        )
        try:
            async for event in events:
                if not event.data.get('parent_session_id'):
                    facts = diagnostic_facts(event.payload, event.data)
                    facts.pop('error_code', None)
                    identity.update(facts)
                    identity['session_id'] = session_id
                yield event
        except (Exception, asyncio.CancelledError) as exc:
            code = (
                'cancelled'
                if isinstance(exc, asyncio.CancelledError)
                else 'stream_transport_error'
                if isinstance(exc, (httpx.TransportError, OSError))
                else None
            )
            attach_error_diagnostics(exc, identity, {'error_code': code})
            raise
        finally:
            await close_async_iterator(events)

    def start_thread(  # noqa: PLR0913 - mirrors invocation runtime options.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Start a thread session."""
        return run_blocking(
            lambda: self.astart_thread(
                messages,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            )
        )

    async def astart_thread(  # noqa: PLR0913 - mirrors invocation runtime options.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Start a thread session asynchronously."""
        resolved_options = self._options(options)
        private_data = await self._thread_private_data(
            resolved_options.thread_id,
            private_data,
            messages,
        )
        invocation_payload = _thread_invocation_payload(
            resolved_options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )
        payload: dict[str, object] = {
            'messages': self._outgoing(message_payloads(messages), resolved_options),
            'run_config': run_config_payload(resolved_options),
            **optional_run_options(resolved_options),
            **invocation_payload,
        }
        return ThreadAccepted.model_validate(
            await self._http(timeout_seconds=resolved_options.timeout).post_run_start(
                THREADS_PATH, payload
            ),
        )

    def post_thread_message(  # noqa: PLR0913 - mirrors invocation runtime options.
        self,
        thread_id: str,
        message: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Continue a thread with a new message."""
        return run_blocking(
            lambda: self.apost_thread_message(
                thread_id,
                message,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            ),
        )

    async def apost_thread_message(  # noqa: PLR0913 - mirrors invocation runtime options.
        self,
        thread_id: str,
        message: SdkMessagesInput,
        *,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Continue a thread asynchronously with a new message."""
        resolved_options = self._options(options).model_copy(update={'thread_id': thread_id})
        private_data = await self._thread_private_data(thread_id, private_data, message)
        invocation_payload = _thread_invocation_payload(
            resolved_options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )
        payload = {
            'message': self._outgoing([_single_thread_message(message)], resolved_options)[0],
            'run_config': run_config_payload(resolved_options),
            **optional_run_options(resolved_options),
            **invocation_payload,
        }
        path = THREAD_MESSAGES_PATH.format(thread_id=thread_id)
        with sdk_operation(
            'turn',
            attributes={
                'maivn.thread.id': thread_id,
                'maivn.project.id': resolved_options.project_id,
            },
        ):
            return ThreadAccepted.model_validate(
                await self._http(timeout_seconds=resolved_options.timeout).post_run_start(
                    path, payload
                ),
            )

    def time_travel_thread(  # noqa: PLR0913 - mirrors invocation runtime options.
        self,
        thread_id: str,
        *,
        checkpoint_id: str,
        message: SdkMessagesInput,
        branch_from_message_id: str | None = None,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Create a new active path from a prior checkpoint in the same thread."""
        return run_blocking(
            lambda: self.atime_travel_thread(
                thread_id,
                checkpoint_id=checkpoint_id,
                message=message,
                branch_from_message_id=branch_from_message_id,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            ),
        )

    async def atime_travel_thread(  # noqa: PLR0913 - carries invocation runtime options.
        self,
        thread_id: str,
        *,
        checkpoint_id: str,
        message: SdkMessagesInput,
        branch_from_message_id: str | None = None,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> ThreadAccepted:
        """Asynchronously create a same-thread path from a prior checkpoint."""
        resolved_options = self._options(options).model_copy(update={'thread_id': thread_id})
        private_data = await self._thread_private_data(thread_id, private_data, message)
        return await self._dispatch_time_travel_thread(
            thread_id,
            checkpoint_id=checkpoint_id,
            message=message,
            branch_from_message_id=branch_from_message_id,
            options=resolved_options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )

    async def _dispatch_time_travel_thread(  # noqa: PLR0913 - shared wire dispatch.
        self,
        thread_id: str,
        *,
        checkpoint_id: str,
        message: SdkMessagesInput,
        branch_from_message_id: str | None,
        options: RunOptions,
        tools: Sequence[ToolMetadata],
        private_data: Mapping[object, object] | None,
        force_final_tool: bool,
        swarm_members: Sequence[object],
    ) -> ThreadAccepted:
        """Dispatch one time-travel request with already-resolved local custody."""
        invocation_payload = _thread_invocation_payload(
            options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )
        payload: dict[str, object] = {
            'checkpoint_id': checkpoint_id,
            'message': self._outgoing([_single_thread_message(message)], options)[0],
            'run_config': run_config_payload(options),
            **optional_run_options(options),
            **invocation_payload,
        }
        if branch_from_message_id is not None:
            payload['branch_from_message_id'] = branch_from_message_id
        path = THREAD_TIME_TRAVEL_PATH.format(thread_id=thread_id)
        return ThreadAccepted.model_validate(
            await self._http(timeout_seconds=options.timeout).post_run_start(path, payload),
        )

    def time_travel_thread_stream(  # noqa: PLR0913 - mirrors the invoke stream contract.
        self,
        thread_id: str,
        *,
        checkpoint_id: str,
        message: SdkMessagesInput,
        branch_from_message_id: str | None = None,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> Generator[StreamEvent, None, None]:
        """Rewind a thread and stream the replacement path to completion."""
        return stream_async_iterator(
            lambda: self.atime_travel_thread_stream(
                thread_id,
                checkpoint_id=checkpoint_id,
                message=message,
                branch_from_message_id=branch_from_message_id,
                options=options,
                tools=tools,
                private_data=private_data,
                force_final_tool=force_final_tool,
                swarm_members=swarm_members,
            ),
        )

    async def atime_travel_thread_stream(  # noqa: PLR0913 - mirrors the invoke stream contract.
        self,
        thread_id: str,
        *,
        checkpoint_id: str,
        message: SdkMessagesInput,
        branch_from_message_id: str | None = None,
        options: RunOptions | None = None,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> AsyncGenerator[StreamEvent, None]:
        """Asynchronously rewind a thread and stream the accepted session."""
        resolved_options = self._options(options).model_copy(update={'thread_id': thread_id})
        private_data = await self._thread_private_data(thread_id, private_data, message)
        message, inspection_context = capture_invoke_inspection(
            message,
            private_data=private_data,
            thread_id=thread_id,
            project_id=resolved_options.project_id,
        )
        accepted = await self._dispatch_time_travel_thread(
            thread_id,
            checkpoint_id=checkpoint_id,
            message=message,
            branch_from_message_id=branch_from_message_id,
            options=resolved_options,
            tools=tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
        )
        events = self._accepted_stream(
            accepted.session_id,
            message,
            options=resolved_options,
            tools=tools,
            swarm_members=swarm_members,
            private_data=private_data,
            inspection_context=inspection_context,
        )
        try:
            async for event in events:
                yield event
        finally:
            await close_async_iterator(events)

    def submit_approval(
        self,
        thread_id: str,
        interrupt_id: str,
        *,
        decision: ApprovalDecision,
    ) -> ThreadAccepted:
        """Submit a thread approval decision."""
        return run_blocking(
            lambda: self.asubmit_approval(
                thread_id,
                interrupt_id,
                decision=decision,
            ),
        )

    async def asubmit_approval(
        self,
        thread_id: str,
        interrupt_id: str,
        *,
        decision: ApprovalDecision,
    ) -> ThreadAccepted:
        """Submit a thread approval decision asynchronously."""
        reason = self._own_vault.cover_text(decision.reason, thread_id=thread_id)
        payload = decision.model_copy(update={'reason': reason}).model_dump(
            mode='json', exclude_none=True
        )
        path = THREAD_APPROVALS_PATH.format(thread_id=thread_id, interrupt_id=interrupt_id)
        # Answering resumes a paused run, so it waits out the concurrent-job limit too.
        return ThreadAccepted.model_validate(await self._http().post_run_start(path, payload))

    async def _open_studio_action(self, thread_id: str, interrupt_id: str) -> dict[str, object]:
        """Display a live review only while this process owns the waiting run."""
        pending = self._pending_tool_approvals.get((thread_id, interrupt_id))
        if pending is None:
            message = 'No active local review for that question.'
            raise ValueError(message)
        return await pending.open_review()

    async def _answer_studio_action(
        self, thread_id: str, interrupt_id: str, *, review_id: str, choice: str | None = None
    ) -> ThreadAccepted:
        """Keep the local receipt and chosen caption out of the platform's answer."""
        return await self.asubmit_interrupt_response(
            thread_id,
            interrupt_id,
            answer=StudioDecision(review_id, choice),
            responded_by='studio-user',
            surface='studio',
        )

    def submit_interrupt_response(
        self,
        thread_id: str,
        interrupt_id: str,
        *,
        answer: object,
        responded_by: str,
        surface: str = 'sdk',
    ) -> ThreadAccepted:
        """Submit a typed non-approval interrupt answer."""
        return run_blocking(
            lambda: self.asubmit_interrupt_response(
                thread_id,
                interrupt_id,
                answer=answer,
                responded_by=responded_by,
                surface=surface,
            ),
        )

    async def asubmit_interrupt_response(
        self,
        thread_id: str,
        interrupt_id: str,
        *,
        answer: object,
        responded_by: str,
        surface: str = 'sdk',
    ) -> ThreadAccepted:
        """Asynchronously submit a typed non-approval interrupt answer."""
        pending = self._pending_tool_approvals.get((thread_id, interrupt_id))
        decision = answer if isinstance(answer, StudioDecision) else None
        if decision is not None:
            answer = decision.resolve(pending, surface)
        checkpoint = checkpoint_id_kind(interrupt_id)
        followup = checkpoint == 'followup'
        if followup and not isinstance(answer, CheckpointReply):
            # A client restored by a trusted backend can serve its configured user.
            # The display name in responded_by is never an access assertion.
            answer = CheckpointReply(
                _interrupt_response(answer), self.config.default_user_id or 'sdk-user'
            )
        typed_answer = (
            answer.answer if isinstance(answer, CheckpointReply) else _interrupt_response(answer)
        )
        covered = self._own_vault.cover_answer(
            typed_answer, thread_id=thread_id, interrupt_id=interrupt_id
        )
        payload = {
            'answer': covered.model_dump(mode='json'),
            'responded_by': responded_by,
            'surface': surface,
        }
        if isinstance(answer, CheckpointReply) and answer.preview_id is not None:
            if covered != typed_answer:
                message = 'The reviewed choice cannot be sent unchanged.'
                raise ValueError(message)
            payload['preview_id'] = str(answer.preview_id)
        path = THREAD_INTERRUPT_RESPONSES_PATH.format(
            thread_id=thread_id,
            interrupt_id=interrupt_id,
        )
        if followup and (pending is not None or 'preview_id' in payload):
            message = 'A follow-up cannot be answered as an action.'
            raise ValueError(message)
        # Recorded first: the platform may start the call before this request returns.
        consent = (
            pending.record_answer(decision, typed_answer, covered) if pending is not None else None
        )
        try:
            # Answering resumes a paused run, so it waits out the concurrent-job limit too.
            http = self._http()
            if isinstance(answer, CheckpointReply):
                http, path = scope_request(http, path, answer.user_id)
            accepted = await http.post_run_start(
                path,
                payload,
                saved_answer=checkpoint is not None and isinstance(answer, CheckpointReply),
            )
        except BaseException:
            if pending is not None and consent is not None:
                pending.withdraw(consent)
            raise
        if (
            pending is not None
            and self._pending_tool_approvals.get((thread_id, interrupt_id)) is pending
        ):
            self._pending_tool_approvals.pop((thread_id, interrupt_id))
            pending.close(
                declined=isinstance(typed_answer, BooleanInterruptResponse)
                and not typed_answer.value
            )
        return ThreadAccepted.model_validate(accepted)

    def session_usage(self, session_id: str) -> ProviderUsage:
        """Fetch provider-reported usage for a session and the work it started."""
        return run_blocking(lambda: self.asession_usage(session_id))

    async def asession_usage(self, session_id: str) -> ProviderUsage:
        """Fetch provider-reported usage for a session asynchronously.

        The session id it answers for is the one asked for, so the response echo
        is dropped rather than carried twice.
        """
        path = SESSION_USAGE_PATH.format(session_id=session_id)
        payload = dict(await self._http().get(path))
        _ = payload.pop('session_id', None)
        return ProviderUsage.model_validate(payload)

    def review_action(self, thread: ThreadState, *, user_id: str) -> ActionReview:
        """Open a pending hosted action for this customer without answering it."""
        return run_blocking(lambda: self.areview_action(thread, user_id=user_id))

    async def areview_action(self, thread: ThreadState, *, user_id: str) -> ActionReview:
        """Open a pending hosted action asynchronously without resuming the run."""
        return await load_action(self, self._http(), thread, user_id)

    def cancel_question(self, thread: ThreadState, *, user_id: str) -> None:
        """Cancel this exact pending question without approving or resuming the action."""
        run_blocking(lambda: self.acancel_question(thread, user_id=user_id))

    async def acancel_question(self, thread: ThreadState, *, user_id: str) -> None:
        """Cancel this pending question even if its private arguments cannot be opened."""
        path = THREAD_INTERRUPT_CANCEL_PATH.format(
            thread_id=thread.thread_id, interrupt_id=pending_id(thread)
        )
        http, path = scope_request(self._http(), path, user_id)
        await http.post(path, {})

    def get_thread(self, thread_id: str, *, user_id: str | None = None) -> ThreadState:
        """Fetch thread state and history, optionally scoped to a customer."""
        return run_blocking(lambda: self.aget_thread(thread_id, user_id=user_id))

    async def aget_thread(self, thread_id: str, *, user_id: str | None = None) -> ThreadState:
        """Fetch thread state and history asynchronously, optionally scoped to a customer."""
        path = THREAD_STATE_PATH.format(thread_id=thread_id)
        http = self._http()
        if user_id is not None:
            http, path = scope_request(http, path, user_id)
        result = ThreadState.from_payload(await http.get(path))
        if result.thread_id != thread_id:
            message = 'The service returned a different conversation.'
            raise ValueError(message)
        return result

    def thread_events(
        self,
        thread_id: str,
        *,
        options: RunOptions | None = None,
    ) -> Generator[StreamEvent, None, None]:
        """Stream events for an existing thread."""
        return stream_async_iterator(lambda: self.athread_events(thread_id, options=options))

    async def athread_events(
        self,
        thread_id: str,
        *,
        options: RunOptions | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream events asynchronously for an existing thread."""
        path = THREAD_EVENTS_PATH.format(thread_id=thread_id)
        resolved = self._options(options).model_copy(update={'thread_id': thread_id})
        events = _telemetry_client_events(self._stream_path(path, options=resolved))
        try:
            async for event in events:
                yield event
        finally:
            await close_async_iterator(events)

    async def _start_invoke(  # noqa: PLR0913 - the invoke surface mirrors the wire contract.
        self,
        messages: SdkMessagesInput,
        *,
        options: RunOptions,
        tools: Sequence[ToolMetadata] = (),
        private_data: Mapping[object, object] | None = None,
        force_final_tool: bool = False,
        swarm_members: Sequence[object] = (),
    ) -> InvokeAccepted:
        messages = to_contract_messages(messages)
        validate_approved_messages(
            messages, preview_id=options.redaction_preview_id, private_data=private_data
        )
        invocation_payload = invocation_options(
            tools,
            private_data=private_data,
            force_final_tool=force_final_tool,
            swarm_members=swarm_members,
            tool_timeout_seconds=options.tool_execution_timeout,
        )
        payload: dict[str, object] = {
            # A person approved exactly this text, and it was checked above to be that text.
            'messages': message_payloads(messages)
            if options.redaction_preview_id is not None
            else self._outgoing(message_payloads(messages), options),
            'run_config': run_config_payload(options),
            **optional_run_options(options),
            **skill_selection_payload(options),
            **invocation_payload,
        }
        _log_invocation_contract(invocation_payload)
        # Reject conflicting broker targets before any invoke is dispatched.
        invocation_tools(tools, swarm_members)
        _merge_swarm_roster(payload, swarm_members, options.tool_execution_timeout)
        with sdk_operation(
            'run.start',
            attributes={
                'maivn.project.id': options.project_id,
                'maivn.thread.id': options.thread_id,
            },
        ):
            return InvokeAccepted.model_validate(
                await self._http(timeout_seconds=options.timeout).post_run_start(
                    INVOKE_PATH, payload
                ),
            )

    async def _stream_path(
        self,
        path: str,
        *,
        options: RunOptions,
        redacted_output: bool = False,
    ) -> AsyncIterator[StreamEvent]:
        params: dict[str, int | str] = dict(resume_params(options) or {})
        if redacted_output:
            params['redacted_output'] = 'true'
        http = self._http(timeout_seconds=options.timeout)
        if 'user_id' in options.model_fields_set:
            # Keep unscoped legacy reads available. Explicit choices, including a
            # configured single customer, also bind session replay after a handoff.
            if options.user_id == 'sdk-user':
                params['user_id'] = options.user_id
            else:
                http = http.for_user(options.user_id)
        response = await http.stream(path, params=params)
        projector = StreamEventProjector()
        try:
            async for event in iter_sse_response(response):
                kept = await self._keep_caller_held_private_data(event, thread_id=options.thread_id)
                yield projector.project(kept)
        finally:
            await close_stream_response(response)

    async def _keep_caller_held_private_data(
        self,
        event: StreamEvent,
        *,
        thread_id: str | None,
    ) -> StreamEvent:
        """Keep the pairs a run's final frame hands back, then drop them from the frame.

        The platform keeps no conversation's private values once a run ends (owner
        ruling 2026-11-18), so the values its shield discovered come back here to
        rest in this thread's local store, and the next call on the thread sends
        them back. Stripped before projection, so no reader of the stream ever sees
        them. A store that cannot keep them must not cost the caller this turn's
        answer: only the next turn loses resolution, and it shows a placeholder.
        """
        raw_payload = event.data.get('payload')
        if not isinstance(raw_payload, dict):
            return event
        payload = cast('JsonObject', raw_payload)
        if CALLER_HELD_PRIVATE_DATA_KEY not in payload:
            return event
        visible: JsonObject = {
            key: value for key, value in payload.items() if key != CALLER_HELD_PRIVATE_DATA_KEY
        }
        held: object = payload[CALLER_HELD_PRIVATE_DATA_KEY]
        pairs = (
            persistable_pairs(cast('Mapping[object, object]', held))
            if isinstance(held, dict)
            else {}
        )
        # An explicit thread only, as for declared values: a call that named none
        # asked for nothing to persist.
        if pairs and thread_id is not None:
            try:
                await self._remember_thread_private_data(thread_id, pairs)
            except Exception:  # noqa: BLE001 - this turn's answer outranks the next turn's map.
                logger.warning(
                    'Private values from this run could not be kept for its thread; '
                    'the next turn will show placeholders for them.'
                )
        return event.model_copy(update={'data': {**event.data, 'payload': visible}})

    async def _remember_thread_private_data(self, thread_id: str, pairs: Mapping[str, str]) -> None:
        """Keep pairs in this thread's local store, when the client has one."""
        if self._automatic_vault is not None:
            await self._automatic_vault.remember(thread_id, pairs)
        elif self._private_data_store is not None:
            await self._private_data_store.remember(thread_id, pairs)

    def _http(self, *, timeout_seconds: float | None = None) -> HttpJsonClient:
        """Return a fresh API client wrapper for one call or one run.

        Not cached (see the note on `self._control_http_client` in
        `__init__`): a caller may hold this wrapper open for a whole run via
        `async with`, so a new run must never be handed one another concurrent
        run already has open. It still builds a fresh `httpx.AsyncClient` per
        request underneath (safe across event loops and sync/async mixing --
        see `test_transport_leases`), but every wrapper shares this `Client`'s
        one lease-managed transport (see `self._transport` above) instead of
        each request paying to build and TLS-handshake its own.
        """
        return HttpJsonClient(
            base_url=self.config.base_url_text,
            api_key=self.config.api_key,
            timeout_seconds=(
                self.config.timeout_seconds if timeout_seconds is None else timeout_seconds
            ),
            transport=self._transport,
            run_start_wait_seconds=self.config.concurrent_jobs_wait_seconds,
        )

    def control_http(self) -> HttpJsonClient:
        """Return a long-lived, authenticated client for the single public entry point."""
        if self._control_http_client is None:
            self._control_http_client = HttpJsonClient(
                base_url=self.config.base_url_text,
                api_key=self.config.api_key,
                timeout_seconds=self.config.timeout_seconds,
                transport=self._control_transport,
            )
        return self._control_http_client

    def event_http(self) -> HttpJsonClient:
        """Return a long-lived, authenticated client for the single public entry point."""
        if self._event_http_client is None:
            self._event_http_client = HttpJsonClient(
                base_url=self.config.base_url_text,
                api_key=self.config.api_key,
                timeout_seconds=self.config.timeout_seconds,
                transport=self._event_transport,
            )
        return self._event_http_client

    def _options(self, options: RunOptions | None) -> RunOptions:
        """Resolve client defaults without overriding explicit per-call options."""
        resolved = options if options is not None else RunOptions()
        if resolved.thread_id is None and self.config.thread_id is not None:
            thread_update: dict[str, object] = {'thread_id': self.config.thread_id}
        else:
            thread_update = {}
        defaults = {
            'timeout': self.config.timeout_seconds,
            'tool_execution_timeout': self.config.tool_execution_timeout,
            'client_timezone': self._client_timezone,
            'sdk_deployment_timezone': os.getenv('MAIVN_DEPLOYMENT_TIMEZONE'),
        }
        updates = {
            **thread_update,
            **{
                name: value
                for name, value in defaults.items()
                if getattr(resolved, name) is None and value is not None
            },
        }
        if updates:
            resolved = resolved.model_copy(update=updates)
        if self.config.default_user_id is not None and 'user_id' not in resolved.model_fields_set:
            resolved = resolved.model_copy(update={'user_id': self.config.default_user_id})
        if resolved.thread_id is not None:
            return resolved
        return resolved.model_copy(update={'thread_id': f'thr-{uuid4().hex}'})


def _log_invocation_contract(invocation_payload: Mapping[str, object]) -> None:
    """Log the executable contract without prompts, arguments, or private values."""
    raw_tools = invocation_payload.get('tools')
    tools = cast('list[object]', raw_tools) if isinstance(raw_tools, list) else []
    dependency_summary: dict[str, list[str]] = {}
    for raw_tool in tools:
        if not isinstance(raw_tool, dict):
            continue
        tool = cast('dict[str, object]', raw_tool)
        name = tool.get('name')
        raw_edges = tool.get('tool_dependencies')
        if not isinstance(name, str) or not isinstance(raw_edges, list):
            continue
        dependency_summary[name] = [
            dependency_name
            for raw_edge in cast('list[object]', raw_edges)
            if isinstance(raw_edge, dict)
            and isinstance(
                dependency_name := cast('dict[str, object]', raw_edge).get('tool_name'),
                str,
            )
        ]
    logger.info(
        'Prepared invocation contract: tool_count=%d final_tool_ids=%s '
        'force_final_tool=%s tool_dependencies=%s',
        len(tools),
        invocation_payload.get('final_tool_ids', []),
        invocation_payload.get('force_final_tool') is True,
        dependency_summary,
    )


def _thread_invocation_payload(
    options: RunOptions,
    *,
    tools: Sequence[ToolMetadata],
    private_data: Mapping[object, object] | None,
    force_final_tool: bool,
    swarm_members: Sequence[object],
) -> JsonObject:
    """Build executable fields shared by every explicit thread dispatch."""
    invocation_payload = invocation_options(
        tools,
        private_data=private_data,
        force_final_tool=force_final_tool,
        swarm_members=swarm_members,
        tool_timeout_seconds=options.tool_execution_timeout,
    )
    payload = {
        **skill_selection_payload(options),
        **invocation_payload,
    }
    _log_invocation_contract(invocation_payload)
    # Reject conflicting broker targets before any invoke is dispatched.
    invocation_tools(tools, swarm_members)
    _merge_swarm_roster(payload, swarm_members, options.tool_execution_timeout)
    return payload


def _merge_swarm_roster(
    payload: dict[str, object],
    swarm_members: Sequence[object],
    tool_timeout_seconds: float | None = None,
) -> None:
    """Fold the swarm roster into the invoke body, merging with any delegate agents.

    Tool-level delegation and a swarm roster can name the same agent; the roster's spec
    wins because it carries the fuller declaration (final-output flag, peer edges).
    """
    roster = swarm_roster_payload(swarm_members, tool_timeout_seconds=tool_timeout_seconds)
    if not roster:
        return
    existing = payload.get('agents')
    existing_specs = cast('list[object]', existing) if isinstance(existing, list) else []
    roster_specs = cast('list[object]', roster['agents'])
    merged: dict[str, object] = {}
    for spec in [*existing_specs, *roster_specs]:
        if not isinstance(spec, dict):
            continue
        name = cast('dict[str, object]', spec).get('name')
        if isinstance(name, str):
            merged[name] = spec
    payload['agents'] = list(merged.values())
    payload['swarm_roster'] = True
    roster_log: list[dict[str, object]] = []
    for name, spec in merged.items():
        if not isinstance(spec, dict):
            continue
        typed_spec = cast('dict[str, object]', spec)
        roster_log.append(
            {
                'name': name,
                'use_as_final_output': typed_spec.get('use_as_final_output') is True,
            },
        )
    logger.debug(
        'Prepared swarm roster for transport: %s',
        roster_log,
    )


__all__ = [
    'Client',
    # Re-exported for callers that import these helpers from client.py.
    '_hydrated_client_event',
    '_hydrated_client_events',
    '_local_resolution_data',
    '_stream_with_local_tools',
    '_telemetry_client_events',
]
