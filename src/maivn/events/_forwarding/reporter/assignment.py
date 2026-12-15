"""Forwarders for agent assignment and enrichment events."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Protocol, cast

from maivn.events._forwarding.payload import (
    EventPayload,
    extract_assignment_payload,
    extract_enrichment_payload,
)

if TYPE_CHECKING:
    from maivn.events._forwarding.state import NormalizedEventForwardingState
    from maivn.events._models import AppEvent

# MARK: Callback Protocols


class AgentAssignmentCallback(Protocol):
    def __call__(
        self,
        *,
        agent_name: str,
        status: str,
        assignment_id: str,
        swarm_name: str | None = None,
        error: str | None = None,
        result: object | None = None,
        use_as_final_output: bool = False,
    ) -> None: ...


class EnrichmentCallback(Protocol):
    def __call__(self, **kwargs: object) -> None: ...


class PhaseChangeCallback(Protocol):
    def __call__(self, phase: str) -> None: ...


# MARK: Assignment Forwarding


def forward_agent_assignment(
    event: AppEvent,
    *,
    payload: EventPayload,
    reporter: object,
    state: NormalizedEventForwardingState,
) -> None:
    _ = state
    callback = getattr(reporter, 'report_agent_assignment', None)
    if not callable(callback):
        return
    report_agent_assignment = cast('AgentAssignmentCallback', callback)

    assignment = extract_assignment_payload(event, payload=payload)
    if assignment is None:
        return

    kwargs: dict[str, object] = {
        'agent_name': assignment.agent_name,
        'status': assignment.status,
        'assignment_id': assignment.assignment_id or f'agent:{assignment.agent_name}',
        'swarm_name': assignment.swarm_name,
        'error': assignment.error,
        'result': assignment.result,
    }
    if _supports_assignment_final_output(reporter, state=state):
        kwargs['use_as_final_output'] = assignment.use_as_final_output
    if assignment.is_subagent and _supports_assignment_keyword(reporter, 'is_subagent'):
        kwargs['is_subagent'] = True
    cast('EnrichmentCallback', report_agent_assignment)(**kwargs)


def _supports_assignment_final_output(
    reporter: object,
    *,
    state: NormalizedEventForwardingState,
) -> bool:
    """Return whether an assignment callback accepts the canonical final-output flag."""
    reporter_type = type(reporter)
    cached = state.assignment_final_output_support_by_reporter_type.get(reporter_type)
    if cached is not None:
        return cached

    supported = _supports_assignment_keyword(reporter, 'use_as_final_output')
    state.assignment_final_output_support_by_reporter_type[reporter_type] = supported
    return supported


def _supports_assignment_keyword(reporter: object, keyword: str) -> bool:
    callback = getattr(reporter, 'report_agent_assignment', None)
    if not callable(callback):
        return False
    try:
        params = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return False
    return keyword in params or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in params.values()
    )


# MARK: Enrichment Forwarding


def forward_enrichment(
    event: AppEvent,
    *,
    payload: EventPayload,
    reporter: object,
    state: NormalizedEventForwardingState,
) -> None:
    enrichment = extract_enrichment_payload(event, payload=payload)
    if enrichment is None:
        return

    enrichment_callback = getattr(reporter, 'report_enrichment', None)
    if not callable(enrichment_callback):
        phase_change_callback = getattr(reporter, 'report_phase_change', None)
        if callable(phase_change_callback):
            cast('PhaseChangeCallback', phase_change_callback)(enrichment.phase)
        return
    report_enrichment = cast('EnrichmentCallback', enrichment_callback)

    supports_scope, supports_memory, supports_redaction = _enrichment_support(
        reporter,
        state=state,
    )
    kwargs: dict[str, object] = {
        'phase': enrichment.phase,
        'message': enrichment.message,
    }
    if supports_scope:
        kwargs['scope_id'] = enrichment.scope_id
        kwargs['scope_name'] = enrichment.scope_name
        kwargs['scope_type'] = enrichment.scope_type
    if supports_memory and enrichment.memory is not None:
        kwargs['memory'] = enrichment.memory
    if supports_redaction and enrichment.redaction is not None:
        kwargs['redaction'] = enrichment.redaction
    report_enrichment(**kwargs)


def _enrichment_support(
    reporter: object,
    *,
    state: NormalizedEventForwardingState,
) -> tuple[bool, bool, bool]:
    """Cache and return a reporter's enrichment-kwarg support flags.

    Old reporters that don't accept ``scope_id``/``memory``/``redaction`` keep
    working because we only pass the kwargs they declare.
    """
    reporter_type = type(reporter)
    cached = state.enrichment_support_by_reporter_type.get(reporter_type)
    if cached is not None:
        return cached

    report_enrichment = getattr(reporter, 'report_enrichment', None)
    if not callable(report_enrichment):
        cached = (False, False, False)
        state.enrichment_support_by_reporter_type[reporter_type] = cached
        return cached

    try:
        params = inspect.signature(report_enrichment).parameters
    except (TypeError, ValueError):
        cached = (False, False, False)
    else:
        accepts_var_kwargs = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in params.values()
        )
        cached = (
            accepts_var_kwargs or 'scope_id' in params,
            accepts_var_kwargs or 'memory' in params,
            accepts_var_kwargs or 'redaction' in params,
        )

    state.enrichment_support_by_reporter_type[reporter_type] = cached
    return cached


__all__ = [
    'forward_agent_assignment',
    'forward_enrichment',
]
