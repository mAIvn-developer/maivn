"""Project existing value-free error facts without changing failure semantics."""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import suppress
from decimal import Decimal
from typing import cast

from maivn._internal.sanitize import sanitize_user_facing_error_message

# Match maivn_observability.attributes.MAX_EXCEPTION_MESSAGE_CHARS without
# importing the server observability package into the dependency-light SDK.
_MAX_MESSAGE_CHARS = 512
_TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,160}\Z')
_IDENTITIES = (
    'session_id',
    'root_event_id',
    'run_id',
    'model_call_id',
    'call_id',
    'attempt_id',
    'tool_call_id',
    'final_output_id',
    'event_id',
)


def diagnostic_facts(*sources: Mapping[str, object]) -> dict[str, str | int]:
    """Keep only bounded structural facts; never copy free-text error details."""
    facts: dict[str, str | int] = {}
    for source in sources:
        for key in ('error_code', *_IDENTITIES):
            value = source.get(key)
            if key not in facts and isinstance(value, str) and _TOKEN.fullmatch(value):
                facts[key] = value
        index = source.get('attempt_index')
        if (
            'attempt_index' not in facts
            and isinstance(index, int)
            and not isinstance(index, bool)
            and index >= 0
        ):
            facts['attempt_index'] = index
    return facts


def attach_error_diagnostics(error: BaseException, *sources: Mapping[str, object]) -> None:
    """Attach optional identity without letting diagnostics replace the original failure."""
    # Third-party exceptions may expose read-only attributes or custom accessors.
    with suppress(Exception):
        existing = {
            key: getattr(error, key, None) for key in ('error_code', 'session_id', 'root_event_id')
        }
        facts = diagnostic_facts(existing, *sources)
        for key in ('error_code', 'session_id', 'root_event_id'):
            if getattr(error, key, None) is None and key in facts:
                setattr(error, key, facts[key])
        prior_correlation = getattr(error, 'correlation', None)
        if prior_correlation is not None and not isinstance(prior_correlation, Mapping):
            return
        correlation = diagnostic_facts(cast('Mapping[str, object]', prior_correlation or {}), facts)
        correlation.pop('error_code', None)
        if correlation:
            setattr(error, 'correlation', correlation)  # noqa: B010 - additive third-party exception metadata.


_SAFETY_GUIDANCE = {
    'provider_safety_warn': (
        'A safety check stopped this request. Review the acceptable use policy before trying again.'
    ),
    'provider_safety_pause': (
        'AI access is temporarily paused. Stop automatic retries and contact your project admin.'
    ),
    'provider_safety_hold': (
        'AI access is on hold for review. Contact support if you believe this is a mistake.'
    ),
    'provider_safety_refusal': (
        'A safety check stopped this response. Review the request before trying again.'
    ),
    'provider_safety_unavailable': 'We could not check AI access. Please try again later.',
}
_SUPPORT_REFERENCE = re.compile(
    r'\bSupport reference ([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.\Z'
)


def provider_safety_message(code: str | None, detail: str | None = None) -> str | None:
    """Never copy free-form upstream words into a user-facing safety decision."""
    message = _SAFETY_GUIDANCE.get(code or '')
    if (
        message
        and detail
        and code in {'provider_safety_warn', 'provider_safety_pause', 'provider_safety_hold'}
    ):
        match = _SUPPORT_REFERENCE.search(detail[-_MAX_MESSAGE_CHARS:])
        if match:
            return f'{message} Support reference {match.group(1)}.'
    return message


_USD = re.compile(r'(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?')
_MAX_PENDING = 1_000_000
_NO_QUOTE = (
    'The next step could not fit within the spending limit. '
    'Try a smaller task or a less expensive model.'
)


def _usd(value: object) -> str | None:
    return value if isinstance(value, str) and _USD.fullmatch(value) else None


def budget_message(code: str | None, source: object = None) -> str | None:
    """Explain an observed reservation without trusting free text on the wire."""
    if code != 'request_budget_exhausted':
        return None
    if not isinstance(source, Mapping):
        return _NO_QUOTE
    facts = cast('Mapping[str, object]', source)
    limit = _usd(facts.get('max_expense_usd'))
    needed = _usd(facts.get('reservation_usd'))
    if not limit or not needed or Decimal(limit) <= 0 or Decimal(needed) <= 0:
        return _NO_QUOTE
    message = (
        f'This run has a ${limit} limit. The next step needed a ${needed} reservation. '
        'That step was not charged.'
    )
    available = _usd(facts.get('available_usd'))
    if available and Decimal(available) <= Decimal(limit):
        message += f' The next balance check showed ${available} available.'
    pending = _usd(facts.get('pending_usd'))
    count = facts.get('pending_calls')
    held = False
    if pending and Decimal(pending) > 0 and type(count) is int and 0 < count <= _MAX_PENDING:
        noun = 'call' if count == 1 else 'calls'
        message += f' ${pending} was held for {count} other {noun}.'
        held = bool(
            available
            and Decimal(available) < Decimal(needed) <= Decimal(available) + Decimal(pending)
        )
    if Decimal(needed) > Decimal(limit):
        return message + ' Choose a less expensive model or reduce the output limit.'
    if held:
        return message + ' Try fewer parallel calls or a smaller task.'
    return message + ' Try a smaller task or a less expensive model.'


_ACTION_HINTS: tuple[tuple[frozenset[str], str], ...] = (
    (
        frozenset({'durable_event_refused', 'private_placeholder_unresolvable'}),
        'Check private-data declarations and the refused field before submitting more work.',
    ),
    (
        frozenset(
            {
                'contract_validation_failed',
                'validation_failed',
                'invalid_arguments',
                'structured_output_invalid_json',
            }
        ),
        'Check arguments and the expected output schema.',
    ),
    (
        frozenset({'permission_denied', 'unauthorized', 'forbidden', 'configuration_error'}),
        'Check configuration and permissions.',
    ),
    (
        frozenset({'usage_pending', 'accounting_incomplete', 'settlement_pending'}),
        'Wait for settlement and query session usage again.',
    ),
    (
        frozenset({'thread_user_mismatch'}),
        "The thread belongs to another user: use the owner's user_id or a new thread.",
    ),
    (
        frozenset({'cancelled', 'session_cancelled'}),
        'Inspect the session for work completed before cancellation.',
    ),
)


def error_action_hint(code: str | None) -> str:
    """Suggest inspection or correction without authorizing replay of executed work."""
    if guidance := provider_safety_message(code) or budget_message(code):
        return guidance
    for codes, hint in _ACTION_HINTS:
        if code in codes:
            return hint
    return 'Inspect the failed session before submitting more work.'


def safe_error_message(message: str) -> str:
    """Apply the existing consumer sanitizer and shared observability message bound."""
    safe = ' '.join(sanitize_user_facing_error_message(message).split())
    if len(safe) > _MAX_MESSAGE_CHARS:
        return f'{safe[: _MAX_MESSAGE_CHARS - 3]}...'
    return safe


__all__ = [
    'attach_error_diagnostics',
    'budget_message',
    'diagnostic_facts',
    'error_action_hint',
    'provider_safety_message',
    'safe_error_message',
]
