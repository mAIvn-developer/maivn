"""The email trigger builder keeps its released call shape and gains optional filters."""

from __future__ import annotations

import httpx
import pytest
from maivn_contracts.scenarios import EmailAttachmentFilter, EmailToInvokeSource
from pydantic import AnyUrl, ValidationError

from maivn import Agent, Client, ClientConfig

_SENDERS = ('alerts@example.com', '*@trusted.example')


def _agent() -> Agent:
    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('https://data.example')),
        transport=httpx.MockTransport(lambda _request: httpx.Response(500, json={})),
    )
    return Agent(name='triage', client=client)


def _wire(builder: object) -> dict[str, object]:
    source = builder.source  # type: ignore[attr-defined]
    assert isinstance(source, EmailToInvokeSource)
    return source.model_dump(mode='json')


def test_on_email_legacy_call_builds_same_source() -> None:
    """The released keyword call and the new positional call give the exact old wire shape."""
    expected = {
        'kind': 'email_to_invoke',
        'phase': 'phase_2',
        'connection_id': 'email-drop-zone',
        'sender_allowlist': ['alerts@example.com', '*@trusted.example'],
    }
    agent = _agent()

    assert _wire(agent.on_email('email-drop-zone', sender_allowlist=_SENDERS)) == expected
    assert _wire(agent.on_email('email-drop-zone', _SENDERS)) == expected


def test_on_email_any_authenticated_sender() -> None:
    """Any authenticated sender needs no list, and a list together with it is refused."""
    agent = _agent()

    wire = _wire(agent.on_email('email-drop-zone', any_authenticated_sender=True))
    assert wire == {
        'kind': 'email_to_invoke',
        'phase': 'phase_2',
        'connection_id': 'email-drop-zone',
        'any_authenticated_sender': True,
    }
    with pytest.raises(ValidationError):
        agent.on_email('email-drop-zone', _SENDERS, any_authenticated_sender=True)
    with pytest.raises(ValidationError):
        agent.on_email('email-drop-zone')


def test_on_email_filters_round_trip() -> None:
    """Every filter reaches the source, a dict or a model both work for attachments."""
    agent = _agent()
    kwargs = {
        'recipients': ('sales@example.com',),
        'subject_contains': ('invoice',),
        'body_contains': ('urgent', 'overdue'),
        'folder': 'INBOX',
        'match': 'any',
    }

    from_dict = agent.on_email(
        'mailbox-1',
        _SENDERS,
        attachments={'presence': 'required', 'content_types': ['application/pdf']},
        **kwargs,  # type: ignore[arg-type]
    )
    from_model = agent.on_email(
        'mailbox-1',
        _SENDERS,
        attachments=EmailAttachmentFilter(presence='required', content_types=('application/pdf',)),
        **kwargs,  # type: ignore[arg-type]
    )

    wire = _wire(from_dict)
    assert wire == {
        'kind': 'email_to_invoke',
        'phase': 'phase_2',
        'connection_id': 'mailbox-1',
        'sender_allowlist': ['alerts@example.com', '*@trusted.example'],
        'recipients': ['sales@example.com'],
        'subject_contains': ['invoice'],
        'body_contains': ['urgent', 'overdue'],
        'attachments': {'presence': 'required', 'content_types': ['application/pdf']},
        'folder': 'INBOX',
        'match': 'any',
    }
    assert _wire(from_model) == wire
    assert EmailToInvokeSource.model_validate(wire) == from_dict.source
    payload = from_dict.key('mail').declaration_payload('Handle the email.')
    assert payload['trigger_source'] == wire


def test_on_email_refuses_a_forbidden_attachment_rule_with_constraints() -> None:
    """The contract's attachment rules apply to the builder arguments."""
    with pytest.raises(ValidationError):
        _agent().on_email(
            'mailbox-1',
            _SENDERS,
            attachments={'presence': 'forbidden', 'min_bytes': 1},
        )
