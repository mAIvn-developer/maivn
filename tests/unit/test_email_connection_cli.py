"""`maivn connections status|emails|folders` read an email connection in plain words."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from tests.unit.test_connection_manage_cli import (
    CONNECTION,
    DETAIL,
    LEAK,
    email_platform,
    paths,
    refusal,
    run,
    saved,
)

if TYPE_CHECKING:
    from tests.unit.test_connection_manage_cli import Routes

STATUS = f'{DETAIL}/email-status'
FOLDERS = f'{DETAIL}/mail-folders'
DELIVERIES = f'{DETAIL}/email-deliveries'
ADDRESS = 'p-0123456789abcdef0123456789abcdef@inbound.example.test'


def _status(**fields: object) -> dict[str, object]:
    return {
        'method': 'google',
        'address': 'me@example.test',
        'state': 'active',
        'last_received_at': None,
        'needs_reconnect': False,
        'setup_messages': None,
        **fields,
    }


def _read_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: dict[str, object],
    connection: dict[str, object] | None = None,
    *extra: str,
) -> dict[str, object]:
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': connection or saved()}),
        ('GET', STATUS): (200, status),
    }
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, 'status', '--connection-id', CONNECTION, *extra) is None
    assert paths(requests) == [
        'POST /v1/auth/login',
        f'GET {DETAIL}',
        f'GET {STATUS}',
        'POST /v1/auth/logout',
    ]
    captured = capsys.readouterr()
    assert captured.err == ''
    return json.loads(captured.out)


# --- status -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('health', 'label', 'detail_part'),
    [
        ('receiving', 'Receiving', None),
        ('setting_up', 'Setting up', 'still setting up this mailbox'),
        ('failing', 'Trouble reading', 'It keeps trying.'),
        ('needs_reconnect', 'Needs reconnecting', 'press Reconnect'),
        ('paused', 'Paused', None),
        ('stopped', 'Stopped', None),
        ('unavailable', 'Not available', 'no new email can arrive'),
    ],
)
def test_status_reads_health_in_the_portal_words(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    health: str,
    label: str,
    detail_part: str | None,
) -> None:
    """Every health value the platform sends today has its own plain sentence."""
    shown = _read_status(monkeypatch, capsys, _status(health=health))
    assert shown['health'] == label
    assert shown['method'] == 'Google mailbox'
    assert shown['address'] == 'me@example.test'
    if detail_part is None:
        assert shown['detail'] is None
    else:
        assert detail_part in str(shown['detail'])


@pytest.mark.parametrize(
    ('status', 'label'),
    [
        ({'state': 'active'}, 'Receiving'),
        ({'state': 'pending'}, 'Waiting for sign-in'),
        ({'state': 'active', 'needs_reconnect': True}, 'Needs reconnecting'),
        ({'state': 'revoked'}, 'Disconnected'),
        ({'state': 'something_new'}, 'Status unavailable'),
        ({'state': 'pending', 'health': 'brand_new_health'}, 'Waiting for sign-in'),
        ({'state': None, 'health': None}, 'Status unavailable'),
    ],
)
def test_status_falls_back_when_the_platform_sends_no_health_it_knows(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: dict[str, object],
    label: str,
) -> None:
    """An older platform sends no health; a newer one may send a value this SDK lacks."""
    assert _read_status(monkeypatch, capsys, _status(**status))['health'] == label


def test_a_paused_connection_reads_paused_whatever_its_health(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The connection's own pause wins, as on the Portal and in Studio."""
    shown = _read_status(monkeypatch, capsys, _status(health='receiving'), saved(status='paused'))
    assert shown['health'] == 'Paused'


def test_forwarding_status_shows_setup_messages_as_escaped_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A provider's confirmation message is how forwarding is finished; show it as text."""
    message = {
        'sender': 'forwarding-noreply@example.test',
        'subject': 'Confirm forwarding\x1b]0;evil\x07',
        'text_excerpt': 'Confirmation code: 123456',
        'received_at': '2026-12-18T10:00:00Z',
        'later_field': True,
    }
    shown = _read_status(
        monkeypatch,
        capsys,
        _status(method='forwarding', address=ADDRESS, setup_messages=[message, 'junk']),
        saved(setup_kind='email_forwarding'),
        '--show-setup-messages',
    )
    assert shown['method'] == 'Forward from your own address'
    assert shown['setup_messages'] == [
        {
            'sender': 'forwarding-noreply@example.test',
            'subject': 'Confirm forwarding\x1b]0;evil\x07',
            'text_excerpt': 'Confirmation code: 123456',
            'received_at': '2026-12-18T10:00:00Z',
        }
    ]
    assert 'next_step' not in shown


def test_setup_message_content_is_shown_only_on_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """By default a setup message's subject and text, which can hold a code, stay hidden."""
    message = {
        'sender': 'forwarding-noreply@example.test',
        'subject': '(#123456) Forwarding confirmation',
        'text_excerpt': 'Confirmation code: 123456 https://mail.example.test/confirm?k=1',
        'received_at': '2026-12-18T10:00:00Z',
    }
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='email_forwarding')}),
        ('GET', STATUS): (200, _status(method='forwarding', setup_messages=[message])),
    }
    with email_platform(routes) as (origin, _):
        assert run(monkeypatch, origin, 'status', '--connection-id', CONNECTION) is None
    out = capsys.readouterr().out
    assert '123456' not in out
    assert 'confirm?k=1' not in out
    shown = json.loads(out)
    assert shown['setup_messages'] == [
        {'sender': 'forwarding-noreply@example.test', 'received_at': '2026-12-18T10:00:00Z'}
    ]
    assert '--show-setup-messages' in shown['next_step']
    nothing: tuple[list[object] | None, ...] = ([], None)
    for empty in nothing:
        routes[('GET', STATUS)] = (200, _status(method='forwarding', setup_messages=empty))
        with email_platform(routes) as (origin, _):
            assert run(monkeypatch, origin, 'status', '--connection-id', CONNECTION) is None
        assert 'next_step' not in json.loads(capsys.readouterr().out)


def test_status_of_a_connection_of_another_kind_is_refused_without_reading_email(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A webhook connection has no email status; say so instead of a server error."""
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='incoming_webhook')}),
    }
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, 'status', '--connection-id', CONNECTION) == 1
    assert f'GET {STATUS}' not in paths(requests)
    err = capsys.readouterr().err
    assert err.startswith(refusal('not_an_email_connection'))
    assert 'not an email connection' in err


def test_escape_sequences_never_reach_the_terminal_raw(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Text from outside senders is printed as JSON, which escapes control characters."""
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='email_forwarding')}),
        (
            'GET',
            STATUS,
        ): (
            200,
            _status(
                setup_messages=[
                    {
                        'sender': 'a@example.test',
                        'subject': '\x1b[2J',
                        'text_excerpt': '',
                        'received_at': '2026-12-18T10:00:00Z',
                    }
                ]
            ),
        ),
    }
    with email_platform(routes) as (origin, _):
        assert (
            run(
                monkeypatch,
                origin,
                'status',
                '--connection-id',
                CONNECTION,
                '--show-setup-messages',
            )
            is None
        )
    out = capsys.readouterr().out
    assert '\x1b' not in out
    assert '\\u001b[2J' in out


# --- recent emails ----------------------------------------------------------------------------


def test_emails_show_outcome_reason_and_the_three_run_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reasons are words, never codes; an unknown reason is named generically."""
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    items = [
        {
            'received_at': old,
            'outcome': 'accepted',
            'reason': None,
            'fire_count': 2,
            'waiting_fire_count': 1,
            'not_started_fire_count': 1,
        },
        {
            'received_at': old,
            'outcome': 'suppressed',
            'reason': 'sender_not_allowed',
            'fire_count': 0,
        },
        {
            'received_at': old,
            'outcome': 'suppressed',
            'reason': 'a_reason_from_later',
            'fire_count': 0,
        },
        {'received_at': old, 'outcome': 'accepted', 'reason': None, 'fire_count': 0},
        {'received_at': fresh, 'outcome': 'accepted', 'reason': None, 'fire_count': 0},
        {'received_at': old, 'outcome': 'accepted', 'fire_count': 1, 'extra': 'ignored'},
        'not an object',
    ]
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='email_inbox')}),
        ('GET', f'{DELIVERIES}?limit=7'): (200, {'items': items}),
    }
    with email_platform(routes) as (origin, requests):
        code = run(monkeypatch, origin, 'emails', '--connection-id', CONNECTION, '--limit', '7')
    assert code is None
    assert f'GET {DELIVERIES}?limit=7' in paths(requests)
    emails = json.loads(capsys.readouterr().out)['emails']
    assert len(emails) == 6  # noqa: PLR2004 - the six readable rows.
    assert emails[0] == {
        'received_at': old,
        'outcome': 'Received',
        'reason': None,
        'runs': 'Started 2 runs · 1 run waiting to start · 1 run could not start',
        'started_runs': 2,
        'waiting_runs': 1,
        'not_started_runs': 1,
        'trigger_misses': [],
    }
    assert emails[1]['outcome'] == 'Not started'
    assert emails[1]['reason'] == 'The sender is not on the allowed list'
    assert emails[2]['reason'] == 'Not started for another reason'
    assert 'a_reason_from_later' not in json.dumps(emails)
    assert emails[3]['reason'] == 'No run recorded for this email'
    assert emails[4]['reason'] == 'Being checked against your triggers'
    assert emails[5]['runs'] == 'Started 1 run'
    assert emails[5]['waiting_runs'] == 0


@pytest.mark.parametrize('limit', ['0', '201', 'many'])
def test_an_out_of_range_limit_is_refused_before_signing_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    """The platform reads at most 200 recent emails."""
    with email_platform({}) as (origin, requests):
        code = run(monkeypatch, origin, 'emails', '--connection-id', CONNECTION, '--limit', limit)
    assert code in {1, 2}
    assert requests == []
    assert LEAK not in capsys.readouterr().err


# --- folders ----------------------------------------------------------------------------------


def test_folders_list_ids_to_use_as_the_folder_filter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ids are what `agent.on_email(..., folder=...)` takes."""
    folders = [
        {'id': 'Label_12', 'name': 'Invoices'},
        {'id': 'INBOX', 'name': 'Inbox', 'unread': 4},
        {'id': 7, 'name': 'not readable'},
    ]
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved()}),
        ('GET', FOLDERS): (200, {'folders': folders}),
    }
    with email_platform(routes) as (origin, _):
        assert run(monkeypatch, origin, 'folders', '--connection-id', CONNECTION) is None
    shown = json.loads(capsys.readouterr().out)
    assert shown['folders'] == [
        {'id': 'Label_12', 'name': 'Invoices'},
        {'id': 'INBOX', 'name': 'Inbox'},
    ]
    assert 'folder=' in shown['next_step']


@pytest.mark.parametrize('kind', ['email_inbox', 'email_forwarding', 'incoming_webhook'])
def test_folders_apply_only_to_a_google_or_microsoft_mailbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """An inbox or forwarding address has no folders; nothing is asked of the mailbox."""
    routes: Routes = {('GET', DETAIL): (200, {'connection': saved(setup_kind=kind)})}
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, 'folders', '--connection-id', CONNECTION) == 1
    assert f'GET {FOLDERS}' not in paths(requests)
    err = capsys.readouterr().err
    assert err.startswith(refusal('not_a_mailbox_connection'))
    assert 'Google or Microsoft mailbox' in err


def test_a_mailbox_that_cannot_be_read_now_says_try_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The provider being unreachable is a 503 with the platform's own wording kept out."""
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='microsoft_mailbox')}),
        ('GET', FOLDERS): (503, {'code': 'mailbox_unavailable', 'detail': LEAK}),
    }
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, 'folders', '--connection-id', CONNECTION) == 1
    err = capsys.readouterr().err
    assert err.startswith(refusal('folders', 503))
    assert 'Try again shortly' in err
    assert LEAK not in err
    assert requests[-1]['path'] == '/v1/auth/logout'


# --- diagnostics added later: health_reason, trigger_misses, connection_paused --------------


@pytest.mark.parametrize(
    ('health', 'reason', 'expected'),
    [
        ('unavailable', 'reader_not_running', ('Not being read', 'not reading Google')),
        ('failing', 'not_being_read', ('Not being read', 'contact support')),
        ('failing', 'a_reason_from_later', ('Trouble reading', 'It keeps trying.')),
        ('receiving', None, ('Receiving', None)),
    ],
)
def test_status_reads_the_health_reason_and_passes_it_through(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    health: str,
    reason: str | None,
    expected: tuple[str, str | None],
) -> None:
    """A known reason has its own words; an unknown one is kept as sent and read as none."""
    shown = _read_status(
        monkeypatch, capsys, _status(health=health, health_reason=reason, method_available=False)
    )
    label, detail_part = expected
    assert shown['health_reason'] == reason
    assert shown['health'] == label
    if detail_part is None:
        assert shown['detail'] is None
    else:
        assert detail_part in str(shown['detail'])


def test_status_without_a_health_reason_field_reads_as_before(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An older platform sends no health_reason: it reads as null."""
    shown = _read_status(monkeypatch, capsys, _status(health='failing'))
    assert shown['health_reason'] is None
    assert shown['health'] == 'Trouble reading'


def test_emails_show_trigger_misses_and_the_paused_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each miss keeps its trigger id and code; unknown codes get general words."""
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    ancient = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    misses: list[object] = [
        {'trigger_id': 'trg_a', 'condition': 'sender'},
        {'trigger_id': 'trg_b', 'condition': 'none_matched'},
        {'trigger_id': 'trg_c', 'condition': 'a_condition_from_later', 'extra': 1},
        {'trigger_id': 7, 'condition': 'folder'},
        'junk',
    ]
    items: list[dict[str, object]] = [
        {'received_at': old, 'outcome': 'accepted', 'fire_count': 0, 'trigger_misses': misses},
        {
            'received_at': old,
            'outcome': 'suppressed',
            'reason': 'connection_paused',
            'fire_count': 0,
        },
        {'received_at': ancient, 'outcome': 'accepted', 'fire_count': 0, 'trigger_misses': []},
        {'received_at': old, 'outcome': 'accepted', 'fire_count': 1},
    ]
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(setup_kind='email_forwarding')}),
        ('GET', f'{DELIVERIES}?limit=50'): (200, {'items': items}),
    }
    with email_platform(routes) as (origin, _):
        assert run(monkeypatch, origin, 'emails', '--connection-id', CONNECTION) is None
    emails = json.loads(capsys.readouterr().out)['emails']
    assert emails[0]['trigger_misses'] == [
        {
            'trigger_id': 'trg_a',
            'condition': 'sender',
            'words': 'The sender is not one this trigger accepts.',
        },
        {
            'trigger_id': 'trg_b',
            'condition': 'none_matched',
            'words': 'The trigger runs when any of its conditions holds, and none did.',
        },
        {
            'trigger_id': 'trg_c',
            'condition': 'a_condition_from_later',
            'words': "The email did not meet this trigger's conditions.",
        },
    ]
    assert emails[1]['outcome'] == 'Not started'
    assert emails[1]['reason'] == 'This connection was paused when the email arrived'
    kept = 'No run recorded for this email. Details are kept for 30 days.'
    assert emails[2]['reason'] == kept
    assert emails[2]['trigger_misses'] == []
    assert emails[3]['trigger_misses'] == []
