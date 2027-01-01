"""Stream helpers behind Client: local tool execution, hydration and interrupt resolution.

Split out of client.py, which re-exports the names other modules import from it.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from maivn_contracts.runtime import (
    BooleanInterruptResponse,
    FreeTextInterruptResponse,
    InterruptResponse,
    MultipleChoiceInterruptResponse,
    SingleChoiceInterruptResponse,
    StructuredInterruptResponse,
)
from maivn_contracts.tools import ToolCall
from pydantic import ValidationError

from maivn._internal.api.async_stream import (
    close_async_iterator,
)
from maivn._internal.approval_groups import ActionReply, group_decision
from maivn._internal.artifact_image_context import InvocationArtifactImages
from maivn._internal.artifacts import ArtifactsClient
from maivn._internal.choice_stream import CheckpointReply, InterruptFrame
from maivn._internal.compat.decorators import (
    INTERRUPT_DEPENDENCIES_ATTR,
    InputHandler,
    InterruptDependency,
)
from maivn._internal.decisions.session import current_tool_session
from maivn._internal.error_diagnostics import attach_error_diagnostics, diagnostic_facts
from maivn._internal.errors import MaivnHTTPError
from maivn._internal.live_choice import LiveChoice, approval_question, marked_choice
from maivn._internal.local_action_review import LocalAction, accepts_review
from maivn._internal.models import (
    JsonObject,
    RunOptions,
    StreamEvent,
    tool_card_id,
)
from maivn._internal.own_vault import current_run_documents
from maivn._internal.private_placeholders import (
    rebase_private_restorations,
    resolve_private_placeholders_with_restorations,
)
from maivn._internal.reporting.context import get_current_reporter
from maivn._internal.stream_delivery import StreamDelivery
from maivn._internal.tool_authority import (
    APPROVAL_PROMPT,
    nobody_can_approve,
    registration_safety_labels,
)
from maivn._internal.tool_files import intake_generated_file_outcome
from maivn._internal.tool_runtime import HookFiring, LocalToolRuntime, collect_interrupt_value
from maivn._internal.tracing import sdk_operation
from maivn._internal.transport.http import review_outcome
from maivn._internal.wire import (
    TOOL_RESULT_BATCH_PATH,
)
from maivn.messages import SdkMessagesInput, to_contract_messages
from maivn.telemetry._registry import publish_stream_event

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    from maivn_contracts.artifacts import ArtifactRef
    from maivn_contracts.tools import ToolOutcomeVariant

    from maivn._internal.models import ToolMetadata
    from maivn._internal.own_vault import RunDocuments
    from maivn._internal.private_artifacts import PrivateArtifactsClient
    from maivn._internal.transport.http import HttpJsonClient

if TYPE_CHECKING:
    from maivn._internal.client import Client


# Logged under client.py's name so log records and filters keep working unchanged.
logger = logging.getLogger('maivn._internal.client')

# Rejections of a tool-result post that only mean "the run no longer waits for
# this result" (the run ended, or the call was already resolved by a timeout).
_LATE_TOOL_RESULT_REJECTIONS = frozenset(
    {
        (HTTPStatus.CONFLICT, 'invoke_not_running'),
        (HTTPStatus.NOT_FOUND, 'unknown_tool_call'),
    }
)
# During an update the old server may get a result for a run that the new one continues.
# It took nothing, so the same result can go out again until it reaches the right server.
# The limit outlasts the 30 seconds in which both servers get requests.
_MOVED_RUN = (HTTPStatus.SERVICE_UNAVAILABLE, 'run_on_another_server')
_MOVED_RUN_DELAY_SECONDS = 0.5
_MOVED_RUN_LIMIT_SECONDS = 45.0
# The most results the platform takes in one request.
_MAX_RESULTS_PER_POST = 256
_ORCHESTRATOR_ASSISTANT_ID = 'orchestrator_agent'


def interrupt_response(answer: object) -> InterruptResponse:
    """Wrap ordinary Python answers while preserving explicitly typed choice envelopes."""
    if isinstance(
        answer,
        (
            FreeTextInterruptResponse,
            BooleanInterruptResponse,
            SingleChoiceInterruptResponse,
            MultipleChoiceInterruptResponse,
            StructuredInterruptResponse,
        ),
    ):
        return answer
    if isinstance(answer, bool):
        return BooleanInterruptResponse(kind='boolean', value=answer)
    if isinstance(answer, str):
        return FreeTextInterruptResponse(kind='free_text', value=answer)
    if isinstance(answer, list):
        items = cast('list[object]', answer)
        if all(isinstance(item, str) for item in items):
            return MultipleChoiceInterruptResponse(
                kind='multiple_choice',
                value=cast('list[str]', items),
            )
    if isinstance(answer, dict):
        return StructuredInterruptResponse(
            kind='structured',
            value=cast('dict[str, Any]', answer),
        )
    message = 'interrupt answer must be text, boolean, string list, object, or typed response'
    raise TypeError(message)


def single_thread_message(message: SdkMessagesInput) -> JsonObject:
    """Encode a one-message endpoint without silently discarding conversation input."""
    messages = to_contract_messages(message)
    if len(messages) != 1:
        error = (
            'Thread continuation requires exactly one message; '
            'pass a string or a single message object. '
            'Use start_thread(...) to supply an initial conversation.'
        )
        raise ValueError(error)
    return messages[0].model_dump(mode='json', exclude_none=True)


def report_invoke_accepted(session_id: str) -> None:
    """Publish the canonical session id at the earliest authoritative boundary."""
    reporter = get_current_reporter()
    if reporter is None:
        return
    report_start = getattr(reporter, 'report_session_start', None)
    if callable(report_start):
        cast('Callable[[str, str], None]', report_start)(
            session_id,
            _ORCHESTRATOR_ASSISTANT_ID,
        )


def _local_started_event(event: StreamEvent, private_data_keys: Sequence[str]) -> StreamEvent:
    """Project the start with any private-data custody markers."""
    if not private_data_keys:
        return event
    enriched_payload = {
        **event.payload,
        'private_data_keys': list(private_data_keys),
    }
    enriched_data = {
        **event.data,
        'payload': enriched_payload,
    }
    return event.model_copy(
        update={
            'data': enriched_data,
            'compat_payload': enriched_payload,
        }
    )


def _local_completion_event(
    start_event: StreamEvent,
    outcome: ToolOutcomeVariant,
) -> StreamEvent:
    """Project actual local completion without exposing an unredacted result."""
    start_payload = dict(start_event.payload)
    tool_name = start_payload.get('tool_name')
    outcome_payload = outcome.model_dump(mode='json', exclude_none=True)
    outcome_payload.pop('result', None)
    completion_payload: dict[str, object] = {
        **start_payload,
        'stage': 'tool_complete' if outcome.status == 'ok' else 'tool_error',
        'outcome': outcome_payload,
    }
    completion_payload.pop('tool_call', None)
    completion_data = dict(start_event.data)
    completion_type = 'system_tool_complete' if outcome.status == 'ok' else 'system_tool_error'
    completion_data.update(
        {
            'event_id': f'{completion_data.get("event_id", outcome.call_id)}:local',
            'type': completion_type,
            'ts': datetime.now(UTC).isoformat(),
            'payload': completion_payload,
        }
    )
    if isinstance(tool_name, str):
        completion_payload['tool_name'] = tool_name
    return StreamEvent(
        position=start_event.position,
        event_type=completion_type,
        data=completion_data,
    )


def _local_hook_event(
    start_event: StreamEvent,
    firing: HookFiring,
    *,
    card_id: str | None,
    ordinal: int,
) -> StreamEvent:
    """Project one developer hook firing onto the run's own event stream.

    Hooks run in this process, so nothing on the wire ever describes them.
    Without this projection a run that fired six callbacks is indis-
    tinguishable from one that registered none - which is exactly what the
    tool-execution-hooks demo reported. Names and outcome only; the payload
    the callback received stays in the developer's process.
    """
    hook_payload: dict[str, object] = {
        'name': firing.name,
        'stage': firing.stage,
        'status': firing.status,
        'source': firing.source,
        'target_type': firing.target_type,
        # A tool firing has to name the same card the tool event creates,
        # or a UI looks up a card that does not exist. Scope firings key on
        # their own display name.
        'target_id': card_id if firing.target_type == 'tool' else firing.target_name,
        'target_name': firing.target_name,
        'error': firing.error,
        'elapsed_ms': firing.elapsed_ms,
    }
    hook_data = dict(start_event.data)
    hook_data.update(
        {
            'event_id': f'{hook_data.get("event_id", card_id)}:hook:{ordinal}',
            'type': 'hook_fired',
            'payload': hook_payload,
        }
    )
    return StreamEvent(
        position=start_event.position,
        event_type='hook_fired',
        data=hook_data,
    )


class _LocalToolCalls:
    """Resolve SDK-local tool starts and submit their outcomes for one invocation."""

    def __init__(
        self,
        *,
        tool_runtime: LocalToolRuntime,
        http: HttpJsonClient,
        session_id: str,
        private_publisher: PrivateArtifactsClient | None,
        images: InvocationArtifactImages,
    ) -> None:
        self._tool_runtime = tool_runtime
        self._http = http
        self._session_id = session_id
        self._private_publisher = private_publisher
        self._images = images
        self._seen: dict[str, ToolCall] = {}

    def is_replay(self, event: StreamEvent) -> bool:
        """Reserve a local call identity or recognize a duplicate delivery."""
        raw_call = event.payload.get('tool_call')
        if not isinstance(raw_call, Mapping):
            return False
        call = ToolCall.model_validate(raw_call)
        if call.spec_ref.namespace != 'sdk' or self._tool_runtime.is_deferred_call(call):
            return False
        previous = self._seen.get(call.call_id)
        if previous is not None:
            if previous != call:
                message = 'Conflicting SDK tool call identity'
                raise ValueError(message)
            return True
        # Reserve before scheduling, including while the first delivery is still
        # executing or uploading. New call IDs remain independent operations.
        self._seen[call.call_id] = call
        return False

    async def execute(
        self,
        event: StreamEvent,
        emit: Callable[[StreamEvent], None],
    ) -> ToolOutcomeVariant | None:
        """Run one local tool and emit its callbacks and completion in order."""
        started = False
        completed_call: ToolCall | None = None
        document_file_handled = False
        card_id = tool_card_id(event.payload)
        hook_ordinal = itertools.count()

        def report_hook(firing: HookFiring) -> None:
            emit(
                _local_hook_event(
                    event,
                    firing,
                    card_id=card_id,
                    ordinal=next(hook_ordinal),
                )
            )

        async def admit_document_file(
            call: ToolCall, local: ToolOutcomeVariant
        ) -> ToolOutcomeVariant:
            nonlocal document_file_handled
            # The runtime admits only document-origin inputs here. Other private
            # sources stay ineligible even when the customer has enabled this feature.
            result = await intake_generated_file_outcome(
                session_id=self._session_id,
                tool_call=call,
                tool=self._tool_runtime.metadata_for_call(call),
                private_data_keys=(),
                local_sources=self._tool_runtime.take_generated_file_sources(call),
                outcome=local,
                http=self._http,
                document_values_used=True,
                run_documents=self._tool_runtime.documents,
            )
            document_file_handled = True
            return result

        def report_started(tool_call: object) -> None:
            nonlocal started
            started = True
            private_data_keys = self._tool_runtime.private_data_keys_for_call(
                cast('ToolCall', tool_call)
            )
            emit(_local_started_event(event, private_data_keys))

        def report_completed(
            tool_call: object,
            _outcome: ToolOutcomeVariant,
        ) -> None:
            nonlocal completed_call
            completed_call = cast('ToolCall', tool_call)
            if not started:
                emit(event)

        raw_tool_call = event.payload.get('tool_call')
        tool_call_id = (
            cast('Mapping[str, object]', raw_tool_call).get('call_id')
            if isinstance(raw_tool_call, Mapping)
            else None
        )
        with (
            sdk_operation(
                'tool.call',
                attributes={
                    'maivn.tool.name': (
                        event.payload.get('tool_name')
                        if isinstance(event.payload.get('tool_name'), str)
                        else None
                    ),
                    'maivn.tool.kind': 'sdk',
                    'maivn.tool.call.id': (tool_call_id if isinstance(tool_call_id, str) else None),
                },
            ),
            self._images.activate(),
        ):
            tool_session = current_tool_session.set(self._session_id)
            run_documents = current_run_documents.set(self._tool_runtime.documents)
            try:
                outcome = await self._tool_runtime.outcome_for_event(
                    event,
                    on_started=report_started,
                    on_completed=report_completed,
                    on_hook=report_hook,
                    admit_document_file=admit_document_file,
                )
            finally:
                current_run_documents.reset(run_documents)
                current_tool_session.reset(tool_session)
        if outcome is None:
            emit(event)
            return None
        if completed_call is not None and not document_file_handled:
            outcome = await intake_generated_file_outcome(
                session_id=self._session_id,
                tool_call=completed_call,
                tool=self._tool_runtime.metadata_for_call(completed_call),
                private_data_keys=self._tool_runtime.private_data_keys_for_call(completed_call),
                local_sources=self._tool_runtime.take_generated_file_sources(completed_call),
                outcome=outcome,
                http=self._http,
                private_publisher=self._private_publisher,
                document_values_used=self._tool_runtime.document_values_used,
                run_documents=self._tool_runtime.documents,
            )
            self._tool_runtime.finish_generated_result(completed_call, outcome)
        self._images.register(outcome.artifact_refs or ())
        emit(_local_completion_event(event, outcome))
        return outcome

    async def submit(self, tasks: Sequence[asyncio.Task[ToolOutcomeVariant | None]]) -> None:
        """Submit resolved outcomes for a transport-delivered tool layer."""
        started = time.perf_counter()
        resolved = await asyncio.gather(*tasks)
        outcomes = [outcome for outcome in resolved if outcome is not None]
        if not outcomes:
            logger.debug(
                'Skipped SDK tool result batch: task_count=%d outcome_count=0 duration_ms=%d',
                len(tasks),
                round((time.perf_counter() - started) * 1000),
            )
            return
        for start in range(0, len(outcomes), _MAX_RESULTS_PER_POST):
            await self._post(outcomes[start : start + _MAX_RESULTS_PER_POST])
        logger.debug(
            'Submitted SDK tool result batch: session_id=%s task_count=%d '
            'outcome_count=%d duration_ms=%d',
            self._session_id,
            len(tasks),
            len(outcomes),
            round((time.perf_counter() - started) * 1000),
        )

    async def _post(self, outcomes: Sequence[ToolOutcomeVariant]) -> None:
        """Send one group. A late one is dropped; any other refusal ends the stream."""
        try:
            await self._send(outcomes)
        except MaivnHTTPError as exc:
            if (exc.status_code, exc.code) not in _LATE_TOOL_RESULT_REJECTIONS:
                raise
            # A late reply does not tell us which other results were accepted.
            logger.warning(
                'The run stopped waiting for one or more SDK tool results. '
                'Continuing the event stream. session_id=%s code=%s batch_size=%d',
                self._session_id,
                exc.code,
                len(outcomes),
            )

    async def _send(self, outcomes: Sequence[ToolOutcomeVariant]) -> None:
        """Post the results, asking again while another server has the run."""
        path = TOOL_RESULT_BATCH_PATH.format(session_id=self._session_id)
        body: JsonObject = {
            'outcomes': [outcome.model_dump(mode='json', exclude_none=True) for outcome in outcomes]
        }
        give_up = time.monotonic() + _MOVED_RUN_LIMIT_SECONDS
        while True:
            try:
                await self._http.post(path, body)
            except MaivnHTTPError as exc:
                if (exc.status_code, exc.code) != _MOVED_RUN or time.monotonic() >= give_up:
                    raise
                await asyncio.sleep(_MOVED_RUN_DELAY_SECONDS)
            else:
                return


async def stream_with_local_tools(  # noqa: C901, PLR0913, PLR0915 - coordinated lifecycle pump.
    *,
    events: AsyncIterator[StreamEvent],
    tool_runtime: LocalToolRuntime,
    tool_http: HttpJsonClient,
    session_id: str,
    private_publisher: PrivateArtifactsClient | None = None,
    image_refs: Sequence[ArtifactRef] = (),
) -> AsyncIterator[StreamEvent]:
    """Pump transport and local tools independently of event rendering.

    Delivery keeps up to 4,096 pending events or an estimated 8 MiB per
    stream. On overflow, it yields the queued prefix and raises a
    MaivnSDKError with error_code='stream_buffer_capacity_exceeded'.
    Tool layers already read from the transport finish submitting separately.
    """
    images = InvocationArtifactImages(
        ordinary=ArtifactsClient(lambda: tool_http),
        private=private_publisher,
        session_id=session_id,
    )
    images.register(image_refs)
    tools = _LocalToolCalls(
        tool_runtime=tool_runtime,
        http=tool_http,
        session_id=session_id,
        private_publisher=private_publisher,
        images=images,
    )
    pending_outcomes: list[asyncio.Task[ToolOutcomeVariant | None]] = []
    active_outcomes: set[asyncio.Task[ToolOutcomeVariant | None]] = set()
    pending_batches: set[asyncio.Task[None]] = set()
    delivery = StreamDelivery()
    transport_reader: asyncio.Task[None] | None = None
    reader_started = False
    reader_closing = False
    reader_stopped = False
    closing = False

    def fail_delivery(failure: BaseException) -> None:
        if not closing:
            delivery.fail(failure)

    def queue_event(event: StreamEvent) -> None:
        if delivery.overflowed or delivery.offer(event):
            return
        # A local callback can fill the buffer while the transport is waiting
        # for the next frame.
        stop_reader()

    def stop_reader() -> None:
        """Interrupt only the read, never a tool batch."""
        nonlocal reader_stopped
        if (
            transport_reader is not None
            and not reader_closing
            and transport_reader is not asyncio.current_task()
        ):
            reader_stopped = transport_reader.cancel()

    def settle_batch(task: asyncio.Task[None]) -> None:
        pending_batches.discard(task)
        try:
            failure = task.exception()
        except asyncio.CancelledError as exc:
            failure = exc
        if failure is not None:
            fail_delivery(failure)
            # The run waits for these results, so its stream has nothing more to give.
            stop_reader()

    def flush_layer() -> None:
        if not pending_outcomes:
            return
        layer = tuple(pending_outcomes)
        pending_outcomes.clear()
        batch = asyncio.create_task(tools.submit(layer))
        pending_batches.add(batch)
        batch.add_done_callback(settle_batch)

    async def close_transport() -> None:
        try:
            await close_async_iterator(events)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - preserve the first failure.
            fail_delivery(exc)

    async def read_events() -> None:
        async for event in events:
            if closing or delivery.overflowed:
                break
            images.observe(event)
            if event.event_type == 'system_tool_start':
                if not tools.is_replay(event):
                    task = asyncio.create_task(tools.execute(event, queue_event))
                    pending_outcomes.append(task)
                    active_outcomes.add(task)
                    task.add_done_callback(active_outcomes.discard)
                # Do not schedule local starts ahead of a layer marker that
                # already arrived in the same transport read.
                continue
            if event.event_type == 'system_tool_chunk' and event.payload.get('phase') == 'started':
                flush_layer()
            queue_event(event)
            if delivery.overflowed:
                break
            if delivery.needs_reader_turn():
                await asyncio.sleep(0)

    async def read_transport() -> None:
        nonlocal reader_started, reader_closing
        reader_started = True
        try:
            try:
                await read_events()
            except asyncio.CancelledError as exc:
                fail_delivery(exc)
                if not reader_stopped:
                    raise
            except Exception as exc:  # noqa: BLE001 - preserve read failures.
                fail_delivery(exc)
            if not closing:
                flush_layer()
        finally:
            reader_closing = True
            # The iterator can hold context-local resources across a yield.
            await close_transport()

    async def cancel_pending_tools() -> None:
        remaining = {*active_outcomes, *pending_outcomes, *pending_batches}
        for task in remaining:
            if not task.done():
                task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)

    async def produce_events() -> None:
        nonlocal transport_reader
        try:
            async with tool_http:
                reader = transport_reader = asyncio.create_task(read_transport())
                try:
                    await asyncio.shield(reader)
                    if pending_batches:
                        await asyncio.gather(*pending_batches, return_exceptions=True)
                finally:
                    transport_reader = None
                    if not (reader.done() or reader_stopped or reader_closing):
                        reader.cancel()
                    try:
                        await cancel_pending_tools()
                    finally:
                        await asyncio.gather(reader, return_exceptions=True)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - forward producer failures.
            fail_delivery(exc)
        finally:
            try:
                if not reader_started:
                    await close_transport()
            finally:
                delivery.finish()

    producer = asyncio.create_task(produce_events())
    try:
        while (queued := await delivery.receive()) is not None:
            yield queued
    finally:
        closing = True
        if not producer.done():
            producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)


def _canonical_interrupt(event: StreamEvent, *, kind: str) -> Mapping[str, object] | None:
    candidates: list[object] = [event.data.get('interrupt'), event.payload.get('interrupt')]
    stream_part = event.payload.get('stream_part')
    if isinstance(stream_part, Mapping):
        typed_stream_part = cast('Mapping[str, object]', stream_part)
        part_data = typed_stream_part.get('data')
        if isinstance(part_data, Mapping):
            typed_part_data = cast('Mapping[str, object]', part_data)
            candidates.append(typed_part_data.get('interrupt'))
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        typed_candidate = cast('Mapping[str, object]', candidate)
        if typed_candidate.get('kind') == kind:
            return typed_candidate
    return None


def _interrupt_dependency_for(
    tools: Sequence[ToolMetadata],
    *,
    tool_name: str,
    arg_name: str,
) -> InterruptDependency | None:
    for tool in tools:
        if tool.name != tool_name:
            continue
        raw = getattr(tool.target, INTERRUPT_DEPENDENCIES_ATTR, None)
        if not isinstance(raw, list):
            return None
        for candidate in cast('list[object]', raw):
            if isinstance(candidate, InterruptDependency) and candidate.arg_name == arg_name:
                if candidate.approval:
                    return None
                # The server declares choices as a string enum. Keep the local tool's
                # scalar annotation intact when collecting a response for the wire.
                return replace(candidate, input_type='choice') if candidate.choices else candidate
    return None


def _caller_named_private_values(messages: SdkMessagesInput) -> dict[str, str]:
    """Return the values the caller named in `known_pii_values`, keyed by that name.

    A named known-PII value is the caller's own, supplied by the caller, and the
    server hands it back inside tool calls under `user_<name>`. Only this process can
    turn that key into the value again, so the names travel into the same resolution
    map the declared `private_data` uses. They go UNDER it: an explicit `private_data`
    entry is the caller speaking for this turn and always wins.

    Unnamed entries are skipped. The server keys those positionally, by discovery
    order within one run, so nothing here could match them without guessing.
    """
    named: dict[str, str] = {}
    for message in to_contract_messages(messages):
        redaction = message.redaction
        if redaction is None:
            continue
        for entry in redaction.known_pii_values or ():
            if isinstance(entry, str):
                continue
            if entry.name:
                named.setdefault(entry.name, entry.value)
    return named


def local_resolution_data(
    messages: SdkMessagesInput,
    private_data: Mapping[object, object] | None,
) -> dict[object, object]:
    """Return everything this process may substitute back into its own results.

    The caller's explicit `private_data` sits on top of the values it named in
    `known_pii_values`: an explicit entry is the caller speaking for this turn and
    must win over a name attached to a message.
    """
    resolution: dict[object, object] = {}
    resolution.update(_caller_named_private_values(messages))
    if private_data:
        resolution.update(private_data)
    return resolution


async def hydrated_client_events(
    events: AsyncIterator[StreamEvent],
    *,
    private_data: Mapping[object, object] | None,
    session_id: str | None = None,
    documents: RunDocuments | None = None,
) -> AsyncIterator[StreamEvent]:
    """Restore private values in what the caller reads, never in what the server keeps.

    The API redacts every durable event payload, because the event log IS the
    persistence layer - and the same log is what the SSE stream replays. So a caller
    who supplied `serial_number` got `{_{serial_number}_}` back where v1 returned the
    serial itself: in Studio output, in terminal output and in `InvokeResponse.result`
    alike. This process holds the private map and is the vault boundary, so resolution
    belongs here, on the way out. Nothing hydrated is written down or sent back: local
    tool execution and tool-result upload both happen upstream of this generator.

    A key the caller never declared is left as a placeholder rather than blanked, so a
    value this process genuinely cannot resolve stays a visible failure.
    """
    values = {str(key): value for key, value in (private_data or {}).items()}
    identity: dict[str, object] = {'session_id': session_id}
    try:
        async for event in events:
            if not event.data.get('parent_session_id'):
                facts = diagnostic_facts(event.payload, event.data)
                facts.pop('error_code', None)
                identity.update(facts)
                identity['session_id'] = session_id
            known = (
                {**documents.values, **values}
                if documents is not None and await documents.open_for(event_content(event))
                else values
            )
            yield hydrated_client_event(event, known) if known else event
    except (Exception, asyncio.CancelledError) as exc:
        if session_id is not None:
            attach_error_diagnostics(
                exc,
                identity,
                {'error_code': 'cancelled' if isinstance(exc, asyncio.CancelledError) else None},
            )
        raise
    finally:
        await close_async_iterator(events)


async def telemetry_client_events(
    events: AsyncIterator[StreamEvent],
) -> AsyncIterator[StreamEvent]:
    """Publish the metadata-only public projection before caller hydration."""
    try:
        async for event in events:
            # PRIVACY INVARIANT: listeners receive only the closed metadata allowlist.
            # Never pass the StreamEvent or payload through the public listener surface;
            # arrival-form content may already contain server-resolved values.
            publish_stream_event(event)
            yield event
    finally:
        await close_async_iterator(events)


def event_content(event: StreamEvent) -> list[object]:
    """Return everything of an event that hydration fills in."""
    return [event.data, event.compat_payload]


def hydrated_client_event(
    event: StreamEvent,
    private_data: Mapping[str, object],
) -> StreamEvent:
    """Return one stream event with the caller's own private values restored."""
    data, restorations = resolve_private_placeholders_with_restorations(
        dict(event.data),
        private_data,
    )
    hydrated_data = cast('JsonObject', data)
    payload = hydrated_data.get('payload')
    if isinstance(payload, dict):
        payload['private_value_restorations'] = cast(
            'Any',
            rebase_private_restorations(
                cast('Mapping[str, object]', event.data['payload']), private_data
            )
            + [
                {**span, 'path': span['path'].removeprefix('/payload')}
                for span in restorations
                if span['path'].startswith('/payload/')
            ],
        )
    elif restorations:
        hydrated_data['private_value_restorations'] = cast(
            'Any',
            rebase_private_restorations(event.data, private_data) + restorations,
        )
    update: dict[str, Any] = {'data': hydrated_data}
    if event.compat_payload is not None:
        compat, compat_restorations = resolve_private_placeholders_with_restorations(
            dict(event.compat_payload),
            private_data,
        )
        compat_payload = cast('JsonObject', compat)
        compat_payload['private_value_restorations'] = cast(
            'Any',
            rebase_private_restorations(event.compat_payload, private_data) + compat_restorations,
        )
        update['compat_payload'] = compat_payload
    return event.model_copy(update=update)


# The arguments of a privileged call awaiting approval, which the platform adds to this
# process's own copy of the `interrupt_required` frame and to no other surface (owner
# ruling 2026-11-27; the platform spells the same name in
# `maivn_data_plane.invoke.private_egress`). Private values arrive as placeholders. The
# approval resolver takes them off the frame before any other reader sees it.
SDK_APPROVAL_ARGUMENTS_KEY = 'sdk_approval_arguments'


def _without_sdk_approval_arguments(
    event: StreamEvent,
) -> tuple[StreamEvent, dict[str, object] | None]:
    """Return the frame without its SDK-only approval arguments, and those arguments.

    ``None`` means the platform delivered none, as an older platform never does.
    """
    raw_payload = event.data.get('payload')
    if not isinstance(raw_payload, dict):
        return event, None
    payload = cast('dict[str, object]', raw_payload)
    private_keys = {SDK_APPROVAL_ARGUMENTS_KEY, 'sdk_approval_sources'}
    if private_keys.isdisjoint(payload):
        return event, None
    visible = {key: value for key, value in payload.items() if key not in private_keys}
    delivered = payload.get(SDK_APPROVAL_ARGUMENTS_KEY)
    stripped = event.model_copy(update={'data': {**event.data, 'payload': visible}})
    if not isinstance(delivered, dict):
        return stripped, None
    return stripped, cast('dict[str, object]', delivered)


@dataclass(frozen=True, slots=True, repr=False)
class StudioDecision:
    """A local receipt, consumed inside this SDK. Never serialized with the answer."""

    review_id: str
    choice: str | None = None

    def resolve(
        self, pending: PendingToolApproval | None, surface: str
    ) -> bool | SingleChoiceInterruptResponse:
        """Only the process which presented this review may apply the decision."""
        if surface != 'studio' or pending is None:
            raise ValueError(_UNAVAILABLE)
        return pending.decision(self)


@dataclass(slots=True, repr=False)
class PendingToolApproval:
    """A live view of one prepared call. No values or receipt enter event history."""

    tool_runtime: LocalToolRuntime
    call: ToolCall
    arguments_delivered: bool
    choice: LiveChoice | None = None
    submitted: int = 0
    _action: LocalAction | None = None
    _receipt: str | None = None
    _closed: bool = False
    _loading: bool = False

    async def open_review(self) -> dict[str, object]:
        """Return a detached view. A reload must not resolve the inputs again."""
        if self._closed or self._loading or self.submitted:
            raise ValueError(_UNAVAILABLE)
        if self._action is None:
            self._loading = True
            try:
                action = await self.tool_runtime.review_action(
                    self.call, selection=self.choice.question if self.choice is not None else None
                )
                if (
                    action is None
                    or self._closed
                    or self.tool_runtime.begin_action(action, conditional=False) is None
                ):
                    raise ValueError(_UNAVAILABLE)
                self._action = action
                self._receipt = uuid4().hex
            finally:
                self._loading = False
        action = self._action
        view: dict[str, object] = {
            'review_id': self._receipt,
            'tool': action.tool.name,
            'arguments': dict(action.shown()),
        }
        if self.choice is not None:
            question = self.choice.question
            view['choice'] = {'labels': list(question.choices), 'approve': question.approval_choice}
        return view

    def decision(self, response: StudioDecision) -> bool | SingleChoiceInterruptResponse:
        """Exchange the exact local caption for a one-use platform reply, or refuse."""
        if (
            self._action is None
            or self._closed
            or self._loading
            or self.submitted
            or not self._receipt
            or self._receipt != response.review_id
        ):
            raise ValueError(_UNAVAILABLE)
        if self.choice is None:
            if response.choice is not None:
                raise ValueError(_UNAVAILABLE)
            return True
        question = self.choice.question
        if (
            type(response.choice) is not str
            or response.choice not in question.choices
            or marked_choice(self._action.tool) is not question
            or self._action.shown().get(question.arg_name) != question.approval_choice
        ):
            raise ValueError(_UNAVAILABLE)
        if response.choice != question.approval_choice:
            return False
        return SingleChoiceInterruptResponse(kind='single_choice', value=self.choice.receipt)

    def record_answer(
        self, decision: StudioDecision | None, answer: InterruptResponse, covered: InterruptResponse
    ) -> str | None:
        """Keep a plain refusal available without granting anything to an unrelated reply."""
        if isinstance(answer, BooleanInterruptResponse) and not answer.value:
            return None
        if self.choice is not None:
            if decision is None or not isinstance(answer, SingleChoiceInterruptResponse):
                raise ValueError(_UNAVAILABLE)
        elif not isinstance(answer, BooleanInterruptResponse):
            return None
        if covered != answer:
            raise ValueError(_UNAVAILABLE)
        return self.record(decision.review_id if decision else None)

    def record(self, receipt: str | None = None) -> str:
        """Register before sending the answer because dispatch may start first."""
        if self._closed or self._loading:
            raise ValueError(_UNAVAILABLE)
        if self._action is not None:
            if not receipt or self._receipt != receipt or self.submitted:
                raise ValueError(_UNAVAILABLE)
            key = self.tool_runtime.answer_action(self._action, approved=True)
            if not key:
                raise ValueError(_UNAVAILABLE)
        else:
            # The old Studio question is sufficient only for a literal no-input call.
            if receipt is not None or self.call._review_id or self.arguments_delivered:  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
                raise ValueError(_UNAVAILABLE)
            key = self.tool_runtime.record_tool_approval(self.call)
            if not key:
                raise ValueError(_UNAVAILABLE)
        self.submitted += 1
        return key

    def withdraw(self, key: str) -> None:
        """Allow a refused submission to be retried with the same displayed inputs."""
        self.submitted -= 1
        if self.submitted == 0:
            self.tool_runtime.withdraw_tool_approval(key)
            if self._action is not None:
                self.tool_runtime.close_action(self._action)
                if (
                    not self._closed
                    and self.tool_runtime.begin_action(self._action, conditional=False) is None
                ):
                    self._closed = True

    def close(self, *, declined: bool = False) -> None:
        """Drop the local preview and release an unspent reservation."""
        self._closed = True
        if self._action is not None:
            if declined:
                self.tool_runtime.answer_action(self._action, approved=False)
            self.tool_runtime.close_action(self._action)
        self._receipt = None


_UNAVAILABLE = 'This action needs a current local review.'


def _is_tool_approval(interrupt: Mapping[str, object]) -> bool:
    return interrupt.get('argument_name', interrupt.get('arg_name')) == (
        '__tool_approval__'
    ) and str(interrupt.get('checkpoint_id')).startswith('tool-approval-')


def _read_review_id(interrupt: Mapping[str, object], call: ToolCall) -> bool:
    """Bind each answer to the specific attempt being reviewed."""
    identity = interrupt.get('checkpoint_id')
    prior = f'tool-approval-{call.lineage.session_id}-{call.call_id}'
    if identity == prior:
        return True
    if not isinstance(identity, str) or not identity.startswith(prior + '-review-'):
        return False
    suffix = identity.removeprefix(prior + '-review-')
    if not re.fullmatch(r'[0-9a-f]{32}', suffix):
        return False
    call._review_id = suffix  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    return True


def _approval_request(
    interrupt: Mapping[str, object],
    tools: Sequence[ToolMetadata],
    arguments: Mapping[str, object] | None,
) -> tuple[ToolMetadata, ToolCall] | None:
    """Return the local tool and the exact call an approval is about.

    ``None`` when the request does not name one local tool set to ask, so an answer to
    it can never authorize a different callable.
    """
    tool = next((tool for tool in tools if tool.name == interrupt.get('tool_name')), None)
    if tool is None or (
        registration_safety_labels(tool.metadata).approval_policy != 'ask'
        and marked_choice(tool) is None
    ):
        return None
    raw_call = interrupt.get('tool_call')
    try:
        call = ToolCall.model_validate(
            {**cast('Mapping[str, object]', raw_call), 'arguments': arguments}
            if arguments is not None and isinstance(raw_call, Mapping)
            else raw_call
        )
    except ValidationError:
        return None
    if (
        call.spec_ref.namespace != 'sdk'
        or call.spec_ref.tool_id != tool.name
        or call.spec_ref.version != 'v1'
        or call.lineage.session_id != interrupt.get('session_id')
        or not _read_review_id(interrupt, call)
    ):
        return None
    return tool, call


def _warn_nobody_can_approve(tool: ToolMetadata) -> None:
    logger.warning(
        "Refused a call to tool '%s': it has approval_policy='ask' but no approval_handler, "
        'so nobody can approve it. Add an approval_handler to its metadata.',
        tool.name,
    )


def _remember_studio_approval(
    client: Client,
    frame: InterruptFrame | None,
    tools: Sequence[ToolMetadata],
    tool_runtime: LocalToolRuntime | None,
) -> tuple[tuple[str, str], PendingToolApproval] | None:
    """Keep routing data in this process while Studio can still open the question."""
    if frame is None or tool_runtime is None or not _is_tool_approval(frame.question):
        return None
    interrupt = frame.question
    request = _approval_request(interrupt, tools, frame.private)
    if request is None:
        return None
    tool, original = request
    routing = frame.routing
    choice = None
    if (question := marked_choice(tool)) is not None:
        offer = _live_offer(frame, question)
        if offer is None or not original._review_id:  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            return None
        choice, routing = offer
    call = _review_call(original, routing)
    if call is None or (call._review_id and (frame.private is None or frame.routing is None)):  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        return None
    key = (str(interrupt.get('thread_id')), str(interrupt.get('checkpoint_id')))
    pending = PendingToolApproval(
        tool_runtime, call, arguments_delivered=frame.private is not None, choice=choice
    )
    owners = client._pending_tool_approvals  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    if key in owners:
        return None
    owners[key] = pending
    return key, pending


def _forget_studio_approvals(
    client: Client, owned: Sequence[tuple[tuple[str, str], PendingToolApproval]]
) -> None:
    for key, pending in owned:
        owners = client._pending_tool_approvals  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        if owners.get(key) is pending:
            owners.pop(key).close()


def _note_question(
    tool_runtime: LocalToolRuntime | None, interrupt: Mapping[str, object] | None
) -> None:
    if tool_runtime is not None and tool_runtime.documents is not None:
        tool_runtime.documents.note_question(interrupt)


async def _answer_detail(
    frame: InterruptFrame,
    client: Client,
    tools: Sequence[ToolMetadata],
    options: RunOptions,
    dependency: InterruptDependency | None,
) -> None:
    if dependency is None or not frame.accepts_detail(options, tools):
        return
    question = frame.question
    value = await collect_interrupt_value(dependency, tool_name=str(question['tool_name']))
    accepted = await client.asubmit_interrupt_response(
        str(question['thread_id']),
        str(question['checkpoint_id']),
        answer=CheckpointReply(interrupt_response(value), options.user_id),
        responded_by=options.user_id,
        surface='sdk',
    )
    if accepted.thread_id != question['thread_id'] or accepted.session_id != question['session_id']:
        message = 'The answer did not resume the requested run.'
        raise ValueError(message)


def _review_call(call: ToolCall, routing: object) -> ToolCall | None:
    """Only the local review may read these references or prior values."""
    if routing is None:
        return call
    if not isinstance(routing, dict):
        return None
    parts = cast('dict[str,object]', routing)
    if set(parts) not in ({'sources', 'retained'}, {'sources', 'retained', 'conditional'}):
        return None
    sources = parts['sources']
    if sources is not None and not isinstance(sources, dict):
        return None
    try:
        bound = ToolCall.model_validate(
            {**call.model_dump(mode='json'), 'retained_dependencies': parts['retained']}
        )
    except ValidationError:
        return None
    bound._review_id = call._review_id  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    bound._dependency_sources = cast('dict[str,dict[str,str|None]]|None', sources)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    return bound


async def _present_action(
    action: LocalAction,
    runtime: LocalToolRuntime,
    call: ToolCall,
    *,
    conditional: bool,
    choice: LiveChoice | None,
) -> tuple[str | None, Literal['no_answer', 'not_shown'] | None]:
    """Reserve once and distinguish an explicit refusal from a failed or unanswered prompt."""
    automatic = runtime.begin_action(action, conditional=conditional)
    if automatic is None:
        return None, 'not_shown'
    try:
        if choice is not None:
            value = await choice.choose(action, call.call_id)
            if value is None:
                return None, 'not_shown'
        elif automatic:
            value = True
        else:
            tool = action.tool
            question = approval_question(tool)
            prompt = (
                question.prompt if question is not None and question.prompt else APPROVAL_PROMPT
            )
            dependency = InterruptDependency(
                arg_name='__tool_approval__',
                input_handler=cast('InputHandler', tool.metadata.get('approval_handler')),
                prompt=prompt,
                input_type='boolean',
            )
            value = await collect_interrupt_value(
                dependency,
                tool_name=tool.name,
                prompt_override=prompt,
                handler_context={
                    'tool_name': tool.name,
                    'arguments': action.shown(),
                    'call_id': call.call_id,
                },
            )
    except (EOFError, TimeoutError):
        return None, 'no_answer'
    except Exception:  # noqa: BLE001 - a failed presentation is never a human decision.
        return None, 'not_shown'
    else:
        key = runtime.answer_action(action, approved=value is True)
        if (value is True and key is not None) or value is False:
            return key, None
        return None, 'not_shown'
    finally:
        runtime.close_action(action)


def _live_offer(
    frame: InterruptFrame, question: InterruptDependency
) -> tuple[LiveChoice, dict[str, object]] | None:
    if not isinstance(frame.routing, dict) or not accepts_review(question.input_handler):
        return None
    terms = dict(cast('dict[str,object]', frame.routing))
    choice = LiveChoice.read(question, terms.pop('selection', None))
    if (
        choice is None
        or set(terms) != {'retained', 'sources'}
        or frame.question.get('response_schema')
        != {'anyOf': [{'const': False}, {'type': 'string', 'format': 'uuid'}]}
    ):
        return None
    return choice, terms


async def _local_decision(
    frame: InterruptFrame,
    request: tuple[ToolMetadata, ToolCall],
    runtime: LocalToolRuntime,
    *,
    attached: bool,
) -> ActionReply:
    tool, approval_call = request
    routing = frame.routing
    versioned = approval_call._review_id is not None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    if versioned and (routing is None or frame.private is None):
        return ActionReply()
    if isinstance(routing, dict) and 'group' in routing:
        if not attached or not versioned:
            return ActionReply()
        return await group_decision(frame, approval_call, runtime)
    return await _individual_decision(
        frame, tool, approval_call, runtime, negotiated=attached and versioned
    )


async def _individual_decision(
    frame: InterruptFrame,
    tool: ToolMetadata,
    approval_call: ToolCall,
    runtime: LocalToolRuntime,
    *,
    negotiated: bool,
) -> ActionReply:
    routing = frame.routing
    question = marked_choice(tool)
    choice = None
    if question is not None:
        offer = _live_offer(frame, question) if negotiated else None
        if offer is None:
            return ActionReply()
        choice, routing = offer
    elif nobody_can_approve(tool.metadata):
        _warn_nobody_can_approve(tool)
        return ActionReply()
    elif not accepts_review(tool.metadata.get('approval_handler')):
        return ActionReply()
    call = _review_call(approval_call, routing)
    action = await runtime.review_action(call, selection=question) if call is not None else None
    if action is None:
        return ActionReply()
    conditional = (
        negotiated
        and choice is None
        and isinstance(routing, dict)
        and cast('dict[str,object]', routing).get('conditional') is True
    )
    key, reason = await _present_action(
        action,
        runtime,
        approval_call,
        conditional=conditional,
        choice=choice,
    )
    result: object = key is not None
    if key is not None and choice is not None:
        result = SingleChoiceInterruptResponse(kind='single_choice', value=choice.receipt)
    return ActionReply((key,) if key is not None else (), reason, result)


async def _answer_approval(
    frame: InterruptFrame,
    client: Client,
    tools: Sequence[ToolMetadata],
    options: RunOptions,
    tool_runtime: LocalToolRuntime | None,
) -> None:
    """Submit a local decision, withdrawing its grant if delivery fails."""
    request = _approval_request(frame.question, tools, frame.private)
    if request is None:
        return
    runtime = tool_runtime or LocalToolRuntime(tools, private_data=None)
    decision = await _local_decision(frame, request, runtime, attached=tool_runtime is not None)
    token = review_outcome.set(decision.reason)
    try:
        await client.asubmit_interrupt_response(
            str(frame.question['thread_id']),
            str(frame.question['checkpoint_id']),
            answer=decision.answer,
            responded_by=options.user_id,
            surface='sdk',
        )
    except BaseException:
        for key in decision.keys:
            runtime.withdraw_tool_approval(key)
        raise
    finally:
        review_outcome.reset(token)


async def _resolve_question(
    frame: InterruptFrame,
    client: Client,
    tools: Sequence[ToolMetadata],
    options: RunOptions,
    tool_runtime: LocalToolRuntime | None,
) -> None:
    interrupt = frame.question
    tool_name = interrupt.get('tool_name')
    arg_name = interrupt.get('argument_name', interrupt.get('arg_name'))
    thread_id = interrupt.get('thread_id')
    checkpoint_id = interrupt.get('checkpoint_id')
    if not all(
        isinstance(value, str) and value
        for value in (tool_name, arg_name, thread_id, checkpoint_id)
    ):
        return
    approval = _is_tool_approval(interrupt)
    dependency = _interrupt_dependency_for(
        tools,
        tool_name=cast('str', tool_name),
        arg_name=cast('str', arg_name),
    )
    if (dependency is not None and dependency.approval_choice is not None) or str(
        checkpoint_id
    ).startswith('tool-choice-'):
        await frame.review(dependency, client, options, tool_runtime)
        return
    if frame.scoped:
        await _answer_detail(frame, client, tools, options, dependency)
        return
    if approval:
        await _answer_approval(frame, client, tools, options, tool_runtime)
        return
    if dependency is None:
        return
    raw_question = interrupt.get('question')
    question = raw_question if isinstance(raw_question, str) and raw_question else None
    response = await collect_interrupt_value(
        dependency, tool_name=cast('str', tool_name), prompt_override=question
    )
    await client.asubmit_interrupt_response(
        cast('str', thread_id),
        cast('str', checkpoint_id),
        answer=response,
        responded_by=options.user_id,
        surface='sdk',
    )


async def resolve_canonical_tool_interrupts(
    events: AsyncIterator[StreamEvent],
    *,
    client: Client,
    tools: Sequence[ToolMetadata],
    options: RunOptions,
    tool_runtime: LocalToolRuntime | None = None,
) -> AsyncIterator[StreamEvent]:
    """Resolve canonical tool-argument checkpoints while retaining the invoke stream."""
    in_studio = (options.origin or '').casefold() == 'studio'
    awaited_in_studio: list[tuple[tuple[str, str], PendingToolApproval]] = []
    try:
        async for arrived in events:
            event, approval_arguments = _without_sdk_approval_arguments(arrived)
            interrupt = _canonical_interrupt(event, kind='tool_argument')
            frame = (
                None
                if interrupt is None
                else InterruptFrame(
                    copy.deepcopy(interrupt),
                    copy.deepcopy(approval_arguments),
                    event.event_type,
                    copy.deepcopy(arrived.payload.get('sdk_approval_sources')),
                )
            )
            if frame is not None and not frame.can_publish():
                continue
            # Before the event is yielded: Studio may answer as soon as it sees the question.
            # Before hydration, while the choices still read as the platform wrote them.
            _note_question(tool_runtime, interrupt)
            if in_studio and (key := _remember_studio_approval(client, frame, tools, tool_runtime)):
                awaited_in_studio.append(key)
            yield event
            if frame is not None and not in_studio:
                await _resolve_question(frame, client, tools, options, tool_runtime)
    finally:
        _forget_studio_approvals(client, awaited_in_studio)
        await close_async_iterator(events)


__all__ = [
    'SDK_APPROVAL_ARGUMENTS_KEY',
    '_caller_named_private_values',
    '_canonical_interrupt',
    '_interrupt_dependency_for',
    'hydrated_client_event',
    'hydrated_client_events',
    'interrupt_response',
    'local_resolution_data',
    'report_invoke_accepted',
    'resolve_canonical_tool_interrupts',
    'single_thread_message',
    'stream_with_local_tools',
    'telemetry_client_events',
]
