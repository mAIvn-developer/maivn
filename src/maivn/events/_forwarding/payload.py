"""Payload extraction and coercion helpers for normalized event forwarding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias, cast

from maivn.events._bridge.runtime.helpers import read_tool_duration_ms

if TYPE_CHECKING:
    from maivn.events._models import AppEvent, ToolDescriptor

# MARK: Types


EventPayload: TypeAlias = dict[str, object]
ToolArguments: TypeAlias = dict[str, object]


# MARK: Tool Payload


@dataclass(frozen=True)
class ToolPayload:
    tool_id: str | None
    tool_name: str | None
    tool_type: str | None
    status: str | None
    args: ToolArguments | None
    result: object
    error: str | None
    agent_name: str | None
    swarm_name: str | None
    duration_ms: int | None
    private_data_keys: list[str] | None


# MARK: Payload Extraction


def extract_tool_payload(
    event: AppEvent,
    *,
    payload: EventPayload,
) -> ToolPayload:
    tool = event.tool
    tool_id = (
        normalized_text(payload.get('tool_id'))
        or normalized_text(payload.get('event_id'))
        or normalized_text(tool.id if tool is not None else None)
    )
    tool_name = (
        normalized_text(payload.get('tool_name'))
        or normalized_text(payload.get('tool_type'))
        or normalized_text(tool.name if tool is not None else None)
    )
    tool_type = normalized_text(payload.get('tool_type')) or normalized_text(
        tool.type if tool is not None else None
    )
    status = normalized_text(payload.get('status')) or normalized_text(
        tool.status if tool is not None else None
    )
    args = coerce_mapping(payload.get('args')) or coerce_mapping(payload.get('params'))
    if args is None and tool is not None:
        args = coerce_mapping(cast('object', tool.args))
    result = payload.get('result', cast('object', tool.result) if tool is not None else None)
    error = normalized_text(payload.get('error')) or normalized_text(
        tool.error if tool is not None else None
    )
    agent_name = normalized_text(payload.get('agent_name'))
    swarm_name = normalized_text(payload.get('swarm_name'))
    agent_name, swarm_name = _tool_scope_names(event, agent_name, swarm_name)
    return ToolPayload(
        tool_id=tool_id,
        tool_name=tool_name,
        tool_type=tool_type,
        status=status,
        args=args,
        result=result,
        error=error,
        agent_name=agent_name,
        swarm_name=swarm_name,
        duration_ms=tool_duration_ms(payload, tool),
        private_data_keys=_tool_private_data_keys(event, payload),
    )


def _tool_scope_names(
    event: AppEvent, agent_name: str | None, swarm_name: str | None
) -> tuple[str | None, str | None]:
    scope = event.scope
    if agent_name is None and scope is not None and scope.type == 'agent':
        agent_name = normalized_text(scope.name)
    if swarm_name is None and scope is not None and scope.type == 'swarm':
        swarm_name = normalized_text(scope.name)
    return agent_name, swarm_name


def _tool_private_data_keys(event: AppEvent, payload: EventPayload) -> list[str] | None:
    tool = event.tool
    for fields in (payload, event.model_extra, tool.model_extra if tool is not None else None):
        if fields is not None:
            keys = string_list(fields.get('private_data_keys'))
            if keys is not None:
                return keys
    return None


def tool_duration_ms(payload: EventPayload, tool: ToolDescriptor | None) -> int | None:
    return read_tool_duration_ms(payload, tool.model_extra if tool is not None else None)


def system_tool_id(payload: EventPayload, tool: ToolDescriptor | None) -> str | None:
    return normalized_text(payload.get('tool_id')) or normalized_text(
        tool.id if tool is not None else None
    )


@dataclass(frozen=True)
class AssignmentPayload:
    agent_name: str
    status: str
    assignment_id: str | None
    swarm_name: str | None
    task: str | None
    error: str | None
    result: object
    use_as_final_output: bool
    is_subagent: bool


def extract_assignment_payload(
    event: AppEvent, *, payload: EventPayload
) -> AssignmentPayload | None:
    assignment = event.assignment
    agent_name = normalized_text(payload.get('agent_name')) or normalized_text(
        assignment.agent_name if assignment is not None else None
    )
    status = normalized_text(payload.get('status')) or normalized_text(
        assignment.status if assignment is not None else None
    )
    if not agent_name or not status:
        return None
    return AssignmentPayload(
        agent_name=agent_name,
        status=status,
        assignment_id=normalized_text(payload.get('assignment_id'))
        or normalized_text(assignment.id if assignment is not None else None),
        swarm_name=normalized_text(payload.get('swarm_name'))
        or normalized_text(assignment.swarm_name if assignment is not None else None),
        task=normalized_text(payload.get('task'))
        or normalized_text(assignment.task if assignment is not None else None),
        error=normalized_text(payload.get('error'))
        or normalized_text(assignment.error if assignment is not None else None),
        result=payload.get(
            'result', cast('object', assignment.result) if assignment is not None else None
        ),
        use_as_final_output=payload.get('use_as_final_output') is True,
        is_subagent=payload.get('is_subagent') is True,
    )


@dataclass(frozen=True)
class EnrichmentPayload:
    phase: str
    message: str
    scope_id: str | None
    scope_name: str | None
    scope_type: str | None
    memory: EventPayload | None
    redaction: EventPayload | None


def extract_enrichment_payload(
    event: AppEvent, *, payload: EventPayload
) -> EnrichmentPayload | None:
    enrichment = event.enrichment
    scope = event.scope
    phase = normalized_text(payload.get('phase')) or normalized_text(
        enrichment.phase if enrichment is not None else None
    )
    if not phase:
        return None
    message = normalized_text(payload.get('message')) or normalized_text(
        enrichment.message if enrichment is not None else None
    )
    return EnrichmentPayload(
        phase=phase,
        message=message or phase,
        scope_id=normalized_text(payload.get('scope_id'))
        or normalized_text(scope.id if scope is not None else None),
        scope_name=normalized_text(payload.get('scope_name'))
        or normalized_text(scope.name if scope is not None else None),
        scope_type=normalized_text(payload.get('scope_type'))
        or normalized_text(scope.type if scope is not None else None),
        memory=coerce_mapping(payload.get('memory'))
        or coerce_mapping(cast('object', enrichment.memory) if enrichment is not None else None),
        redaction=coerce_mapping(payload.get('redaction'))
        or coerce_mapping(cast('object', enrichment.redaction) if enrichment is not None else None),
    )


# MARK: Coercion


def normalized_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def string_value(value: object) -> str | None:
    return value if isinstance(value, str) else None


def coerce_mapping(value: object) -> ToolArguments | None:
    if not isinstance(value, dict):
        return None
    mapping = cast('dict[object, object]', value)
    return {cast('str', key): item for key, item in mapping.items()}


def mapping_value(value: object, key: str) -> object | None:
    if isinstance(value, dict):
        return cast('ToolArguments', value).get(key)
    return None


def string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    items = cast('list[object]', value)
    return [str(item) for item in items]


def integer_value(value: object) -> int | None:
    return value if isinstance(value, int) else None


def float_value(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


# MARK: Tool Normalization


def normalize_tool_type(tool_type: str | None) -> str:
    return (normalized_text(tool_type) or 'func').lower()


def normalize_tool_status(status: str | None) -> str:
    normalized = (normalized_text(status) or 'executing').lower()
    if normalized in {'started', 'running', 'in_progress', 'pending'}:
        return 'executing'
    if normalized in {'completed', 'success'}:
        return 'completed'
    if normalized in {'failed', 'error'}:
        return 'failed'
    return normalized


__all__ = [
    'EventPayload',
    'ToolArguments',
    'ToolPayload',
    'coerce_mapping',
    'extract_assignment_payload',
    'extract_enrichment_payload',
    'extract_tool_payload',
    'float_value',
    'integer_value',
    'mapping_value',
    'normalize_tool_status',
    'normalize_tool_type',
    'normalized_text',
    'string_list',
    'string_value',
    'system_tool_id',
    'tool_duration_ms',
]
