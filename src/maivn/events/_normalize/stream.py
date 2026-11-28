"""Stream normalization entry points for AppEvent payloads."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from pydantic import ValidationError

from maivn._internal.models import StreamEvent, is_local_tool_outcome
from maivn._internal.reporting.app_event_payloads import APP_EVENT_CONTRACT_VERSION
from maivn.events._models import (
    AppEvent,
    JsonObject,
    NormalizedStreamState,
    PositionedTaskList,
    RawSSEEvent,
)
from maivn.events._vocabulary import (
    SYSTEM_TOOL_COMPLETE_EVENT_NAME,
    TASK_LIST_UPDATED_EVENT_NAME,
)

from .context import NormalizationOptions
from .handlers import EVENT_HANDLERS
from .helpers import clean_text, coerce_mapping, validate_payload
from .subagents import attribute_to_subagent, child_session_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from pydantic import JsonValue

# MARK: Public API


def normalize_stream_event(
    event: RawSSEEvent | StreamEvent,
    *,
    state: NormalizedStreamState | None = None,
    default_agent_name: str | None = None,
    default_swarm_name: str | None = None,
    default_participant_key: str | None = None,
    default_participant_name: str | None = None,
    default_participant_role: str | None = None,
    assignment_name_map: dict[str, str] | None = None,
    tool_name_map: dict[str, str] | None = None,
    tool_metadata_map: dict[str, JsonObject] | None = None,
) -> list[AppEvent]:
    """Normalize a single raw SSE event into zero or more AppEvents.

    Inputs that already carry the v1 contract version are validated and
    returned unchanged. Older / raw shapes are dispatched through
    :data:`EVENT_HANDLERS` and emit any number of normalized AppEvents
    (often one, sometimes zero, occasionally a small batch).

    Events from a delegated child run (a swarm member or delegated agent,
    stamped with ``parent_session_id``) are attributed to a named sub-agent:
    the child's ``assignment_received`` / ``assignment_completed`` become an
    ``agent_assignment`` whose id is the child session id, and the child's
    ``assistant_chunk`` text is keyed to that id rather than to the run's
    answer.

    Args:
        event: Raw SSE event from the server stream.
        state: Per-stream state carried across calls (assistant text
            accumulation, tool-context cache, etc.); pass the same instance
            for every event in a stream. Defaults to a fresh state.
        default_agent_name / default_swarm_name: Names to attach when the
            event itself doesn't carry them (single-agent runs commonly
            omit them).
        default_participant_*: Participant metadata defaults.
        assignment_name_map: ``action_id -> agent_name`` lookups for events
            that reference assignments by id.
        tool_name_map: ``tool_id -> display_name`` overrides used to surface
            human-readable names for dynamic invocation tools.
        tool_metadata_map: ``tool_id -> {tool_type, agent_name, ...}`` to
            enrich tool events with canonical metadata.

    Returns:
        Zero or more normalized AppEvents. Empty list means the input event
        had no normalization handler and is intentionally dropped.

    """
    active_state = state or NormalizedStreamState()
    payload = coerce_mapping(getattr(event, 'payload', {}))
    name = clean_text(getattr(event, 'name', '')) or ''
    if name == TASK_LIST_UPDATED_EVENT_NAME:
        return _normalize_task_list(event)

    if payload.get('contract_version') == APP_EVENT_CONTRACT_VERSION and payload.get('event_name'):
        return [
            validate_payload(
                _enrich_contract_tool_private_data(
                    payload,
                    tool_metadata_map=tool_metadata_map,
                )
            )
        ]

    options = NormalizationOptions(
        default_agent_name,
        default_swarm_name,
        default_participant_key,
        default_participant_name,
        default_participant_role,
        assignment_name_map,
        tool_name_map,
        tool_metadata_map,
    )
    if name == SYSTEM_TOOL_COMPLETE_EVENT_NAME and is_local_tool_outcome(event):
        # The SDK's own local completion carries no result; the server's echo for
        # the same call is authoritative and carries it. Emitting both reported
        # every local tool as completing twice.
        return []
    handler = EVENT_HANDLERS.get(name)
    normalized_payloads: list[JsonObject] = (
        handler(payload, active_state, options) if handler is not None else []
    )
    child = child_session_id(event, payload)
    if child is not None:
        normalized_payloads = attribute_to_subagent(
            name, payload, child, normalized_payloads, active_state
        )
    return [validate_payload(item) for item in normalized_payloads]


def _normalize_task_list(event: RawSSEEvent | StreamEvent) -> list[AppEvent]:
    if not isinstance(event, StreamEvent) or event.event_type != TASK_LIST_UPDATED_EVENT_NAME:
        return []
    try:
        canonical = event.event
        if canonical.type != TASK_LIST_UPDATED_EVENT_NAME:
            return []
        snapshot = PositionedTaskList.model_validate(
            {
                **canonical.payload,
                'session_id': canonical.session_id,
                'position': event.position,
            }
        )
    except ValidationError:
        return []
    return [AppEvent(event_name=TASK_LIST_UPDATED_EVENT_NAME, task_list=snapshot)]


def _enrich_contract_tool_private_data(
    payload: JsonObject,
    *,
    tool_metadata_map: dict[str, JsonObject] | None,
) -> JsonObject:
    """Attach safe private field names to an already-normalized tool event."""
    if payload.get('event_name') != 'tool_event' or not tool_metadata_map:
        return payload
    existing_keys = payload.get('private_data_keys')
    if isinstance(existing_keys, list) and existing_keys:
        return payload

    tool = coerce_mapping(payload.get('tool'))
    candidates = (
        clean_text(payload.get('tool_id')),
        clean_text(payload.get('tool_name')),
        clean_text(tool.get('id')),
        clean_text(tool.get('name')),
    )
    metadata = next(
        (
            tool_metadata_map[candidate]
            for candidate in candidates
            if candidate and candidate in tool_metadata_map
        ),
        None,
    )
    if not isinstance(metadata, dict):
        return payload
    raw_keys = metadata.get('private_data_keys')
    if not isinstance(raw_keys, list):
        return payload
    keys = cast(
        'list[JsonValue]',
        [key for key in raw_keys if isinstance(key, str) and key],
    )
    if not keys:
        return payload

    enriched_tool: JsonObject = {**tool, 'private_data_keys': keys}
    return {
        **payload,
        'private_data_keys': keys,
        'tool': enriched_tool,
    }


def normalize_stream(
    events: Iterable[RawSSEEvent | StreamEvent],
    *,
    default_agent_name: str | None = None,
    default_swarm_name: str | None = None,
    default_participant_key: str | None = None,
    default_participant_name: str | None = None,
    default_participant_role: str | None = None,
    assignment_name_map: dict[str, str] | None = None,
    tool_name_map: dict[str, str] | None = None,
    tool_metadata_map: dict[str, JsonObject] | None = None,
) -> Iterator[AppEvent]:
    """Normalize an entire raw SSE stream into a flat AppEvent iterator.

    Convenience wrapper over :func:`normalize_stream_event` that allocates
    one :class:`NormalizedStreamState` for the whole stream so per-call
    state (accumulated assistant text, tool context) is preserved across
    events. Yields each normalized AppEvent eagerly so consumers can render
    incrementally.

    All keyword arguments are forwarded to :func:`normalize_stream_event` —
    see that function for parameter semantics.
    """
    state = NormalizedStreamState()
    for event in events:
        yield from normalize_stream_event(
            event,
            state=state,
            default_agent_name=default_agent_name,
            default_swarm_name=default_swarm_name,
            default_participant_key=default_participant_key,
            default_participant_name=default_participant_name,
            default_participant_role=default_participant_role,
            assignment_name_map=assignment_name_map,
            tool_name_map=tool_name_map,
            tool_metadata_map=tool_metadata_map,
        )


__all__ = ['normalize_stream', 'normalize_stream_event']
