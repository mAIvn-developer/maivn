"""Normalize known bridge packets while retaining their pass-through fields."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from maivn._internal.reporting.app_event_payloads import (
    build_agent_assignment_payload,
    build_assistant_chunk_payload,
    build_enrichment_payload,
    build_error_payload,
    build_final_payload,
    build_interrupt_required_payload,
    build_status_message_payload,
    build_system_tool_chunk_payload,
    build_system_tool_complete_payload,
    build_system_tool_start_payload,
    build_tool_event_payload,
)

from .helpers import (
    build_fallback_id,
    coerce_mapping,
    coerce_text,
    merge_extra_fields,
    normalize_key_part,
    normalize_text,
    read_tool_duration_ms,
)
from .identity import AssignmentAndScopeResolver, ToolIdentityResolver

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import ClassVar

    from pydantic import JsonValue

    from maivn.events._normalize.context import ParticipantKwargs

    from .identity import BridgeIdentityState


EventPayload = dict[str, object]
JsonObject = dict[str, 'JsonValue']


class _PayloadFields:
    """Read the flat and nested representations used by a known packet."""

    def __init__(self, data: EventPayload, nested: str) -> None:
        self.flat = data
        self.nested = coerce_mapping(data.get(nested)) or {}

    def normalized_text(self, key: str, nested_key: str | None = None) -> str | None:
        return normalize_text(self.flat.get(key)) or normalize_text(
            self.nested.get(nested_key or key)
        )

    def text(self, key: str, nested_key: str | None = None) -> str | None:
        return coerce_text(self.flat.get(key)) or coerce_text(self.nested.get(nested_key or key))

    def mapping(self, key: str, nested_key: str | None = None) -> EventPayload | None:
        return coerce_mapping(self.flat.get(key)) or coerce_mapping(
            self.nested.get(nested_key or key)
        )

    def value(self, key: str) -> JsonValue:
        return cast('JsonValue', self.flat.get(key, self.nested.get(key)))

    def integer(self, key: str, nested_key: str) -> int | None:
        value = self.flat.get(key)
        if not isinstance(value, int):
            value = self.nested.get(nested_key)
        return value if isinstance(value, int) else None

    def choices(self) -> list[str] | None:
        value = self.flat.get('choices')
        if not isinstance(value, list):
            value = self.nested.get('choices')
        return cast('list[str]', value) if isinstance(value, list) else None


def _participant_fields(data: EventPayload) -> ParticipantKwargs:
    return {
        'participant_key': normalize_text(data.get('participant_key')),
        'participant_name': normalize_text(data.get('participant_name')),
        'participant_role': normalize_text(data.get('participant_role')),
    }


class BridgePayloadNormalizer:
    def __init__(self, identity_state: BridgeIdentityState) -> None:
        self._identity_state: BridgeIdentityState = identity_state
        self._tool_resolver: ToolIdentityResolver = ToolIdentityResolver(identity_state)
        self._assignment_scope_resolver: AssignmentAndScopeResolver = AssignmentAndScopeResolver(
            identity_state
        )

    def normalize_payload(self, event_type: str, data: EventPayload) -> EventPayload:
        normalizer = self._NORMALIZERS.get(normalize_key_part(event_type) or event_type)
        if normalizer is None:
            return data
        return merge_extra_fields(cast('EventPayload', normalizer(self, data)), data)

    def _normalize_tool_event(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'tool')
        tool_name = fields.normalized_text('tool_name', 'name')
        tool_id = fields.normalized_text('tool_id', 'id')
        status = fields.normalized_text('status') or 'executing'
        tool_type = fields.normalized_text('tool_type', 'type')
        args = fields.mapping('args')
        agent_name = normalize_text(data.get('agent_name'))
        swarm_name = normalize_text(data.get('swarm_name'))
        canonical_tool_id = self._tool_resolver.resolve_tool_id(
            tool_name=tool_name or 'tool',
            tool_id=tool_id or build_fallback_id('tool', tool_name),
            status=status,
            args=args,
            agent_name=agent_name,
            swarm_name=swarm_name,
            tool_type=tool_type,
        )
        return build_tool_event_payload(
            tool_name=tool_name or 'tool',
            tool_id=canonical_tool_id,
            status=status,
            args=args,
            result=fields.value('result'),
            error=fields.normalized_text('error'),
            agent_name=agent_name,
            swarm_name=swarm_name,
            tool_type=tool_type,
            duration_ms=read_tool_duration_ms(data, fields.nested),
            **_participant_fields(data),
        )

    def _normalize_system_tool_start(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'tool')
        tool_type = fields.normalized_text('tool_type', 'name')
        tool_id = fields.normalized_text('tool_id', 'id')
        params = fields.mapping('params', 'args')
        agent_name = normalize_text(data.get('agent_name'))
        swarm_name = normalize_text(data.get('swarm_name'))
        canonical_tool_id = self._tool_resolver.resolve_tool_id(
            tool_name=tool_type or 'system_tool',
            tool_id=tool_id or build_fallback_id('system_tool', tool_type),
            status='executing',
            args=params,
            agent_name=agent_name,
            swarm_name=swarm_name,
            tool_type='system',
        )
        return build_system_tool_start_payload(
            tool_type=tool_type or 'system_tool',
            tool_id=canonical_tool_id,
            params=params,
            agent_name=agent_name,
            swarm_name=swarm_name,
        )

    def _system_tool_id(self, fields: _PayloadFields) -> str:
        tool_id = fields.normalized_text('tool_id', 'id')
        return self._identity_state.tool_id_aliases.get(tool_id or '', tool_id or 'system_tool')

    def _normalize_system_tool_chunk(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'tool')
        progress_value = data.get('progress')
        progress = (
            cast('float', progress_value) if isinstance(progress_value, (int, float)) else None
        )
        return build_system_tool_chunk_payload(
            tool_id=self._system_tool_id(fields),
            text=coerce_text(data.get('text')) or '',
            progress=progress,
        )

    def _normalize_system_tool_complete(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'tool')
        return build_system_tool_complete_payload(
            tool_id=self._system_tool_id(fields),
            result=fields.value('result'),
            duration_ms=read_tool_duration_ms(data, fields.nested),
        )

    def _normalize_assistant_chunk(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'assistant')
        return build_assistant_chunk_payload(
            assistant_id=fields.normalized_text('assistant_id', 'id') or 'assistant',
            text=fields.text('text', 'delta') or '',
            **_participant_fields(data),
        )

    def _normalize_status_message(self, data: EventPayload) -> JsonObject:
        assistant = _PayloadFields(data, 'assistant')
        status = _PayloadFields(data, 'status')
        return build_status_message_payload(
            assistant_id=assistant.normalized_text('assistant_id', 'id') or 'assistant',
            message=status.text('message') or '',
        )

    def _normalize_interrupt_required(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'interrupt')
        return build_interrupt_required_payload(
            interrupt_id=fields.normalized_text('interrupt_id', 'id')
            or build_fallback_id('interrupt'),
            data_key=fields.normalized_text('data_key') or 'input',
            prompt=fields.text('prompt') or 'Input required.',
            tool_name=fields.normalized_text('tool_name'),
            arg_name=fields.normalized_text('arg_name'),
            checkpoint_id=fields.normalized_text('checkpoint_id'),
            assignment_id=fields.normalized_text('assignment_id'),
            interrupt_number=fields.integer('interrupt_number', 'number'),
            total_interrupts=fields.integer('total_interrupts', 'total'),
            input_type=fields.normalized_text('input_type'),
            choices=fields.choices(),
            timestamp=normalize_text(data.get('timestamp')),
        )

    def _normalize_agent_assignment(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'assignment')
        agent_name = fields.normalized_text('agent_name') or 'unknown-agent'
        swarm_name = fields.normalized_text('swarm_name')
        canonical_assignment_id = self._assignment_scope_resolver.resolve_agent_assignment_id(
            agent_name=agent_name,
            assignment_id=fields.normalized_text('assignment_id', 'id'),
            swarm_name=swarm_name,
        )
        return build_agent_assignment_payload(
            agent_name=agent_name,
            status=fields.normalized_text('status') or 'in_progress',
            assignment_id=canonical_assignment_id,
            swarm_name=swarm_name,
            is_subagent=data.get('is_subagent') is True or fields.nested.get('is_subagent') is True,
            task=fields.normalized_text('task'),
            error=fields.normalized_text('error'),
            result=fields.value('result'),
            **_participant_fields(data),
        )

    def _normalize_enrichment(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'enrichment')
        scope_name = normalize_text(data.get('scope_name'))
        scope_type = normalize_text(data.get('scope_type'))
        scope_id = self._assignment_scope_resolver.resolve_scope_id(
            scope_id=normalize_text(data.get('scope_id')),
            scope_name=scope_name,
            scope_type=scope_type,
        )
        return build_enrichment_payload(
            phase=fields.normalized_text('phase') or 'enrichment',
            message=fields.normalized_text('message') or 'Enrichment update',
            scope_id=scope_id,
            scope_name=scope_name,
            scope_type=scope_type,
            memory=cast('JsonObject | None', fields.mapping('memory')),
            redaction=cast('JsonObject | None', fields.mapping('redaction')),
            **_participant_fields(data),
        )

    def _normalize_final(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'output')
        response = fields.text('response')
        responses = data.get('responses')
        if response is None and isinstance(responses, list) and responses:
            response = coerce_text(cast('list[object]', responses)[0])
        return build_final_payload(
            response=response or '',
            result=fields.value('result'),
            token_usage=cast('JsonObject | None', fields.mapping('token_usage')),
        )

    def _normalize_error(self, data: EventPayload) -> JsonObject:
        fields = _PayloadFields(data, 'error_info')
        return build_error_payload(
            error=fields.normalized_text('error', 'message') or 'Unknown error',
            details=cast('JsonObject | None', fields.mapping('details')),
        )

    _NORMALIZERS: ClassVar[
        dict[str, Callable[[BridgePayloadNormalizer, EventPayload], JsonObject]]
    ] = {
        'agent_assignment': _normalize_agent_assignment,
        'assistant_chunk': _normalize_assistant_chunk,
        'enrichment': _normalize_enrichment,
        'error': _normalize_error,
        'final': _normalize_final,
        'interrupt_required': _normalize_interrupt_required,
        'status_message': _normalize_status_message,
        'system_tool_chunk': _normalize_system_tool_chunk,
        'system_tool_complete': _normalize_system_tool_complete,
        'system_tool_start': _normalize_system_tool_start,
        'tool_event': _normalize_tool_event,
    }
