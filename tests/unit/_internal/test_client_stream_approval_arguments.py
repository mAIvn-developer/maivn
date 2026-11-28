# pyright: reportPrivateUsage=false
"""Approval arguments the server delivers for the SDK never reach the visible stream."""

from __future__ import annotations

from maivn._internal.client_stream import (
    SDK_APPROVAL_ARGUMENTS_KEY,
    _without_sdk_approval_arguments,
)
from maivn._internal.models import StreamEvent


def _event(payload: object) -> StreamEvent:
    return StreamEvent(
        position=1,
        event_type='interrupt_required',
        data={'event_id': 'evt-1', 'type': 'interrupt_required', 'payload': payload},
    )


def test_event_without_payload_or_arguments_passes_through_unchanged() -> None:
    """Nothing is stripped or delivered when the payload carries no approval arguments."""
    for payload in ('not a mapping', {'tool_name': 'refund'}):
        event = _event(payload)
        assert _without_sdk_approval_arguments(event) == (event, None)


def test_delivered_arguments_are_returned_and_hidden_from_the_event() -> None:
    """The handler gets the arguments; the yielded event no longer carries them."""
    event = _event({'tool_name': 'refund', SDK_APPROVAL_ARGUMENTS_KEY: {'amount': 10}})

    stripped, delivered = _without_sdk_approval_arguments(event)

    assert delivered == {'amount': 10}
    assert stripped.data['payload'] == {'tool_name': 'refund'}
    assert stripped.data['event_id'] == 'evt-1'


def test_malformed_delivered_arguments_are_still_hidden_but_not_used() -> None:
    """A non-mapping value is dropped from the event and never handed to a handler."""
    event = _event({'tool_name': 'refund', SDK_APPROVAL_ARGUMENTS_KEY: ['amount', 10]})

    stripped, delivered = _without_sdk_approval_arguments(event)

    assert delivered is None
    assert stripped.data['payload'] == {'tool_name': 'refund'}
