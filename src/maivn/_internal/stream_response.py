"""Incremental reduction of SDK streams to the existing invoke response contract."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, cast

from maivn_contracts.messages import Message
from pydantic import ValidationError

from maivn._internal.api.async_stream import close_async_iterator
from maivn._internal.error_diagnostics import (
    attach_error_diagnostics,
    budget_message,
    provider_safety_message,
)
from maivn._internal.errors import DurableBoundaryRefusedError, MaivnSDKError
from maivn._internal.event_message import message_from_event
from maivn._internal.models import (
    OUTPUT_WITHHELD_REASON,
    InvokeResponse,
    JsonObject,
    RefusedTool,
    StreamEvent,
)
from maivn._internal.private_placeholders import project_private_restorations

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


_DURABLE_BOUNDARY_REFUSED_CODE = 'durable_event_refused'


class StreamResponse:
    """Retain positions and one response candidate, releasing intermediate event bodies."""

    def __init__(self) -> None:
        """Begin without a root terminal or fallback event."""
        self._positions: list[int] = []
        self._candidate: StreamEvent | None = None
        self._tool_failure: str | None = None
        self.has_terminal = False

    def add(self, event: StreamEvent) -> None:
        """Keep the latest root terminal, falling back to the last event for legacy streams."""
        self._positions.append(event.position)
        if is_root_terminal(event):
            self._candidate = event
            self.has_terminal = True
        elif not self.has_terminal:
            self._candidate = event
        if event.event_type == 'system_tool_error' and not _is_child_event(event):
            self._tool_failure = _tool_failure_code(event) or self._tool_failure

    def finish(self) -> InvokeResponse:
        """Project the response after the source has drained, including any late errors."""
        if self._candidate is None:
            message = 'events invocation produced no events'
            raise ValueError(message)
        return _project_response(self._candidate, self._positions, self._tool_failure)


async def response_from_async_events(events: AsyncIterator[StreamEvent]) -> InvokeResponse:
    """Drain and close a result-only async invocation without buffering its event bodies."""
    response = StreamResponse()
    try:
        async for event in events:
            response.add(event)
    finally:
        await close_async_iterator(events)
    return response.finish()


def response_with_thread_id(response: InvokeResponse, thread_id: str | None) -> InvokeResponse:
    """Stamp the resolved thread id onto a response that did not carry one."""
    if response.thread_id is not None or thread_id is None:
        return response
    return response.model_copy(update={'thread_id': thread_id})


def _project_response(
    terminal: StreamEvent, positions: list[int], tool_failure: str | None
) -> InvokeResponse:
    data = terminal.data
    payload = mapping_value(data.get('payload')) or {}
    raise_for_terminal_error(terminal, data, payload, tool_failure=tool_failure)
    final_message, restorations = _final_message(data, payload, terminal)
    content = final_message.content if isinstance(final_message.content, str) else ''
    usage = mapping_value(payload.get('usage')) or mapping_value(data.get('usage')) or {}
    result = payload.get('result', data.get('result'))
    tool_calls = mapping_value(payload.get('tool_calls')) or {}
    run_config = (
        mapping_value(payload.get('run_config')) or mapping_value(data.get('run_config')) or {}
    )

    response = InvokeResponse(
        final_message=final_message,
        organization_id=_first_string(payload.get('organization_id')),
        project_id=_first_string(payload.get('project_id')),
        session_id=_first_string(payload.get('session_id'), data.get('session_id')) or 'ses-events',
        thread_id=_first_string(
            payload.get('thread_id'),
            data.get('thread_id'),
            run_config.get('thread_id'),
        ),
        root_event_id=(
            _first_string(
                payload.get('root_event_id'),
                data.get('root_event_id'),
                data.get('event_id'),
            )
            or 'evt-events-root'
        ),
        event_positions=positions,
        usage=cast('JsonObject', usage),
        stop_reason=_first_string(payload.get('stop_reason'), data.get('stop_reason')),
        tool_call_count=_int_value(
            tool_calls.get('count'),
            payload.get('tool_call_count'),
            data.get('tool_call_count'),
        ),
        tool_names=_string_list(
            tool_calls.get('names') or payload.get('tool_names') or data.get('tool_names'),
        ),
        response=content,
        private_value_restorations=restorations,
        privacy_guidance=_object_list(payload.get('privacy_guidance')),
        result=result,
        assistant_id=_first_string(payload.get('assistant_id'), data.get('assistant_id')),
        artifacts=tuple(final_message.artifact_refs or ()),
    )
    if payload.get('reason') == OUTPUT_WITHHELD_REASON:
        response._output_withheld = True  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        response._refused_tools = _refused_tools(payload.get('refused_tools'))  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    return response


def _refused_tools(value: object) -> tuple[RefusedTool, ...]:
    """Read the named refusals, leaving out an entry this version cannot read."""
    refused: list[RefusedTool] = []
    for entry in _object_list(value):
        with suppress(ValidationError):
            refused.append(RefusedTool.model_validate(entry))
    return tuple(refused)


def is_root_terminal(event: StreamEvent) -> bool:
    """Recognize root completions without treating a delegated session as the caller."""
    return event.event_type in {'final', 'session.completed', 'error'} and not _is_child_event(
        event
    )


def _is_child_event(event: StreamEvent) -> bool:
    parent_session_id = event.data.get('parent_session_id')
    return isinstance(parent_session_id, str) and bool(parent_session_id)


def raise_for_terminal_error(
    terminal: StreamEvent,
    data: Mapping[str, object],
    payload: Mapping[str, object],
    *,
    tool_failure: str | None = None,
) -> None:
    """Prefer durable error codes and redaction guidance when wire messages are absent."""
    if terminal.event_type != 'error':
        return
    error_type = _first_string(payload.get('error_type'), data.get('error_type'))
    error_code = _first_string(payload.get('error_code'), data.get('error_code'))
    guidance = provider_safety_message(
        error_code, _first_string(payload.get('detail'), data.get('detail'))
    ) or budget_message(error_code, payload.get('budget', data.get('budget')))
    if guidance is not None:
        error = MaivnSDKError(guidance)
        attach_error_diagnostics(error, payload, data)
        raise error
    refusal_reason = tool_failure if error_code == 'tool_repeated_failure' else None
    if error_code == 'redacted_message_attachment_unshieldable':
        refusal_reason = (
            'This attachment cannot be redacted in the message path and will not be sent '
            'to a model. For video or audio, provide a transcript produced in your private '
            'environment and send it as a text attachment in a redacted message.'
        )
    if error_code == 'thread_user_mismatch':
        refusal_reason = (
            'thread_user_mismatch: this thread belongs to another user. Continue it with '
            "the owner's user_id, or start a new thread."
        )
    message = (
        _first_string(payload.get('message'), data.get('message'))
        or refusal_reason
        or error_code
        or _first_string(payload.get('termination_reason'), data.get('termination_reason'))
        or 'invoke failed'
    )
    # The refused path is a value-free, structural diagnostic.
    refused_path = _first_string(payload.get('refused_path'), data.get('refused_path'))
    if refused_path is not None:
        message = f'{message} at {refused_path}'
    detail = f'{error_type}: {message}' if error_type is not None else message
    error = (
        DurableBoundaryRefusedError(detail, refused_path=refused_path)
        if error_code == _DURABLE_BOUNDARY_REFUSED_CODE
        else MaivnSDKError(detail)
    )
    error.session_id = _first_string(payload.get('session_id'), data.get('session_id'))
    error.root_event_id = _first_string(payload.get('root_event_id'), data.get('root_event_id'))
    attach_error_diagnostics(error, payload, data)
    raise error


def _tool_failure_code(event: StreamEvent) -> str | None:
    """Retain only the latest usable tool error code for retry diagnostics."""
    event_payload = mapping_value(event.data.get('payload')) or event.data
    outcome = mapping_value(event_payload.get('outcome')) or {}
    error = mapping_value(outcome.get('error')) or {}
    return _first_string(error.get('error_code'), error.get('code'))


def _final_message(
    data: Mapping[str, object],
    payload: Mapping[str, object],
    event: StreamEvent,
) -> tuple[Message, list[JsonObject]]:
    for source, path in (
        (payload, '/message'),
        (payload, '/final_message'),
        (data, '/final_message'),
    ):
        message_payload = source.get(path[1:])
        if not message_payload:
            continue
        if isinstance(message_payload, Mapping):
            message = message_from_event(cast('Mapping[str, object]', message_payload), data)
            spans = project_private_restorations(
                source.get('private_value_restorations'),
                f'{path}/content',
                '/response',
                length=len(message.content) if isinstance(message.content, str) else 0,
            )
            return message, cast('list[JsonObject]', spans)
        break
    content = ''
    restorations: list[JsonObject] = []
    for source, path in ((payload, '/content'), (payload, '/response'), (data, '/content')):
        candidate = source.get(path[1:])
        if isinstance(candidate, str) and candidate:
            content = candidate
            restorations = cast(
                'list[JsonObject]',
                project_private_restorations(
                    source.get('private_value_restorations'),
                    path,
                    '/response',
                    length=len(content),
                ),
            )
            break
    message = Message(
        message_id=_first_string(payload.get('message_id'), data.get('message_id'))
        or f'msg-event-{event.position}',
        role='assistant',
        content=content,
        ts=_first_string(payload.get('ts'), data.get('ts')) or '1970-01-01T00:00:00Z',
    )
    return message, restorations


def mapping_value(value: object) -> dict[str, object] | None:
    """Copy a wire mapping before projecting compatibility values."""
    if isinstance(value, Mapping):
        return dict(cast('Mapping[str, object]', value))
    return None


def _object_list(value: object) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    return [
        dict(cast('JsonObject', item))
        for item in cast('list[object]', value)
        if isinstance(item, dict)
    ]


def _first_string(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return None


def _int_value(*values: object) -> int:
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
    return 0


def _string_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in cast('list[object]', value)]
    return []
