"""Connect each email method from the terminal: forwarding, a mAIvn inbox, and a mailbox."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import maivn
from maivn import cli
from tests.unit.test_connection_manage_cli import (
    COLLECTION,
    LEAK,
    OTHER_PROJECT,
    PASSWORD,
    PROJECT,
    email_platform,
    paths,
    refusal,
    run,
    saved,
)

if TYPE_CHECKING:
    from tests.unit.test_connection_manage_cli import Routes

METHODS = f'{COLLECTION}/email/methods'
LOCAL_PART = 'p-0123456789abcdef0123456789abcdef'
ADDRESS = f'{LOCAL_PART}@inbound.example.test'
SECRET = 'minted-NEVER-PRINTED'  # noqa: S105 - synthetic signing secret.
PORTAL = 'https://portal.example.test'


def _offered(*available: str) -> tuple[int, dict[str, object]]:
    return (
        200,
        {
            'methods': [
                {'method': method, 'available': method in available}
                for method in ('inbox', 'forwarding', 'google', 'microsoft', 'pigeon')
            ]
        },
    )


def _issued(kind: str, *, secret: str | None = None) -> tuple[int, dict[str, object]]:
    return (
        201,
        {
            'connection': saved(
                connection_id='conn_new',
                setup_kind=kind,
                dropzone_local_part=LOCAL_PART,
                email_address=ADDRESS,
            ),
            'callback_path': '/v1/connections/conn_new/events' if kind == 'email_inbox' else None,
            'one_time_secret': secret,
        },
    )


def _create(
    monkeypatch: pytest.MonkeyPatch, origin: str, kind: str, *extra: str
) -> int | str | None:
    return run(monkeypatch, origin, 'create', '--name', 'Support', '--kind', kind, *extra)


# --- create: forwarding and the mAIvn inbox ---------------------------------------------------


def test_forwarding_prints_the_address_and_the_next_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No secret, no private file: the address is the whole result."""
    routes: Routes = {
        ('GET', METHODS): _offered('forwarding'),
        ('POST', COLLECTION): _issued('email_forwarding'),
    }
    with email_platform(routes) as (origin, requests):
        assert _create(monkeypatch, origin, 'email_forwarding') is None
    assert paths(requests) == [
        'POST /v1/auth/login',
        f'GET {METHODS}',
        f'POST {COLLECTION}',
        'POST /v1/auth/logout',
    ]
    assert requests[2]['body'] == {'display_name': 'Support', 'setup_kind': 'email_forwarding'}
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt['email_address'] == ADDRESS
    assert receipt['connection_id'] == 'conn_new'
    assert 'forwarding rule' in receipt['next_step']
    assert captured.err == ''


def test_platform_inbox_asks_for_delivery_by_mAIvn_and_prints_no_secret(  # noqa: N802 - brand.
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Even if a server returned a secret, the command neither needs nor shows it."""
    routes: Routes = {
        ('GET', METHODS): _offered('inbox'),
        ('POST', COLLECTION): _issued('email_inbox', secret=SECRET),
    }
    with email_platform(routes) as (origin, requests):
        assert _create(monkeypatch, origin, 'email_inbox', '--delivery', 'platform') is None
    assert requests[2]['body'] == {
        'display_name': 'Support',
        'setup_kind': 'email_inbox',
        'delivery': 'platform',
    }
    captured = capsys.readouterr()
    receipt = json.loads(captured.out)
    assert receipt['email_address'] == ADDRESS
    assert 'Send or forward' in receipt['next_step']
    assert SECRET not in captured.out + captured.err


def test_own_gateway_inbox_is_unchanged_when_delivery_is_not_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The released form still makes the own-gateway inbox, with no method check first."""
    routes: Routes = {('POST', COLLECTION): _issued('email_inbox', secret=SECRET)}
    target = tmp_path / 'private' / 'inbox.json'
    with email_platform(routes) as (origin, requests):
        code = _create(monkeypatch, origin, 'email_inbox', '--secret-file', str(target))
    assert code is None
    assert paths(requests) == [
        'POST /v1/auth/login',
        f'POST {COLLECTION}',
        'POST /v1/auth/logout',
    ]
    assert requests[1]['body'] == {'display_name': 'Support', 'setup_kind': 'email_inbox'}
    receipt = json.loads(capsys.readouterr().out)
    assert 'next_step' not in receipt
    assert json.loads(target.read_text())['one_time_secret'] == SECRET


@pytest.mark.parametrize(
    ('kind', 'extra', 'method'),
    [
        ('email_forwarding', [], 'forwarding'),
        ('email_inbox', ['--delivery', 'platform'], 'inbox'),
    ],
)
def test_a_method_the_platform_does_not_offer_is_refused_before_create(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    extra: list[str],
    method: str,
) -> None:
    """The same rule as Studio: an unavailable method is never attempted."""
    routes: Routes = {('GET', METHODS): _offered(*({'inbox', 'forwarding'} - {method}))}
    with email_platform(routes) as (origin, requests):
        assert _create(monkeypatch, origin, kind, *extra) == 1
    assert f'POST {COLLECTION}' not in paths(requests)
    err = capsys.readouterr().err
    assert err.startswith(refusal('email_method_unavailable'))
    assert 'does not offer this way of receiving email' in err


@pytest.mark.parametrize(
    ('extra', 'stage'),
    [
        (['--kind', 'form_webhook', '--delivery', 'platform'], 'delivery_requires_email_inbox'),
        (
            ['--kind', 'email_forwarding', '--secret-file', 'x.json'],
            'minted_secret_requires_new_private_file',
        ),
        (
            ['--kind', 'email_inbox', '--delivery', 'platform', '--secret-file', 'x.json'],
            'minted_secret_requires_new_private_file',
        ),
        (['--kind', 'google_mailbox'], 'mailbox_needs_sign_in'),
        (['--kind', 'microsoft_mailbox'], 'mailbox_needs_sign_in'),
    ],
)
def test_create_refusals_happen_before_signing_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    stage: str,
) -> None:
    """Options that would have no effect, or a mailbox that needs a sign-in, are refused."""
    monkeypatch.chdir(tmp_path)
    with email_platform({}) as (origin, requests):
        assert run(monkeypatch, origin, 'create', '--name', 'Support', *extra) == 1
    assert requests == []
    err = capsys.readouterr().err
    assert err.startswith(refusal(stage))
    if stage == 'mailbox_needs_sign_in':
        assert 'maivn connections connect-mailbox' in err
    assert list(tmp_path.iterdir()) == []


# --- connect-mailbox: the Portal hand-off -----------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make waiting instant: each sleep moves a fake clock forward."""
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr('maivn._internal.email_mailbox_cli._sleep', sleep)
    monkeypatch.setattr('maivn._internal.email_mailbox_cli._clock', lambda: now[0])
    return now


def _connect(
    monkeypatch: pytest.MonkeyPatch, origin: str, *extra: str, provider: str = 'google'
) -> int | str | None:
    return run(monkeypatch, origin, 'connect-mailbox', '--provider', provider, *extra)


def _rows(*rows: dict[str, Any]) -> tuple[int, dict[str, object]]:
    return 200, {'items': list(rows)}


@pytest.mark.usefixtures('clock')
def test_connect_mailbox_opens_the_portal_page_and_claims_only_a_new_mailbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Older mailboxes, another provider, another project and a pending row never count."""
    old = saved(connection_id='conn_old')
    routes: Routes = {
        ('GET', METHODS): _offered('google'),
        ('GET', COLLECTION): [
            _rows(old),
            _rows(old, saved(connection_id='conn_ms', setup_kind='microsoft_mailbox')),
            _rows(old, saved(connection_id='conn_elsewhere', project_id=OTHER_PROJECT)),
            _rows(old, saved(connection_id='conn_pending', status='pending')),
            _rows(old, saved(connection_id='conn_pending'), saved(connection_id='conn_new_ok')),
        ],
    }
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin, '--portal-url', PORTAL) is None
    assert paths(requests)[:3] == ['POST /v1/auth/login', f'GET {METHODS}', f'GET {COLLECTION}']
    assert paths(requests)[-1] == 'POST /v1/auth/logout'
    assert not any('mailbox-oauth' in item['path'] for item in requests)
    captured = capsys.readouterr()
    assert f'{PORTAL}/projects/{PROJECT}/connections/email?method=google_mailbox' in captured.err
    assert 'Ctrl+C' in captured.err
    result = json.loads(captured.out)
    assert result['connection_id'] == 'conn_pending'
    assert result['status'] == 'connected'
    assert result['setup_kind'] == 'google_mailbox'
    assert PASSWORD not in captured.out + captured.err


@pytest.mark.usefixtures('clock')
def test_without_a_portal_address_it_names_the_steps_instead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No address is guessed; the person is told where to click."""
    routes: Routes = {
        ('GET', METHODS): _offered('microsoft'),
        ('GET', COLLECTION): [
            _rows(),
            _rows(saved(connection_id='conn_new', setup_kind='microsoft_mailbox')),
        ],
    }
    with email_platform(routes) as (origin, _):
        assert _connect(monkeypatch, origin, provider='microsoft') is None
    captured = capsys.readouterr()
    assert 'Connect email' in captured.err
    assert 'Microsoft mailbox' in captured.err
    assert json.loads(captured.out)['connection_id'] == 'conn_new'


def test_waiting_ends_with_a_clear_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], clock: list[float]
) -> None:
    """Nothing new appears: stop at --timeout and say how to look again."""
    routes: Routes = {('GET', METHODS): _offered('google'), ('GET', COLLECTION): _rows()}
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin, '--timeout', '30') == 1
    assert clock[0] >= 30  # noqa: PLR2004 - the timeout given.
    reads = [item for item in requests if item['path'] == COLLECTION]
    assert 10 <= len(reads) <= 20  # noqa: PLR2004 - one read every two seconds.
    assert not any('mailbox-oauth' in item['path'] for item in requests)
    err = capsys.readouterr().err
    assert refusal('mailbox_wait_timed_out') in err
    assert 'maivn connections list' in err
    assert requests[-1]['path'] == '/v1/auth/logout'


@pytest.mark.usefixtures('clock')
def test_a_mailbox_method_the_platform_does_not_offer_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Studio hides an unavailable method; the terminal says so and opens nothing."""
    routes: Routes = {('GET', METHODS): _offered('inbox', 'forwarding')}
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin, '--portal-url', PORTAL) == 1
    assert f'GET {COLLECTION}' not in paths(requests)
    captured = capsys.readouterr()
    assert captured.err.startswith(refusal('email_method_unavailable'))
    assert PORTAL not in captured.err


@pytest.mark.usefixtures('clock')
def test_an_expired_sign_in_while_waiting_stops_at_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 401 is not a passing hiccup: stop, and claim nothing."""
    routes: Routes = {
        ('GET', METHODS): _offered('google'),
        ('GET', COLLECTION): [_rows(), (401, {'detail': LEAK})],
    }
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin) == 1
    assert len([item for item in requests if item['path'] == COLLECTION]) == 2  # noqa: PLR2004
    captured = capsys.readouterr()
    assert captured.out == ''
    assert refusal('list', 401) in captured.err
    assert 'Your sign-in expired or was refused' in captured.err
    assert LEAK not in captured.err


@pytest.mark.usefixtures('clock')
def test_three_failed_reads_in_a_row_stop_the_wait(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Like Studio: a short outage is ridden out, a long one ends the wait."""
    routes: Routes = {
        ('GET', METHODS): _offered('google'),
        ('GET', COLLECTION): [
            _rows(),
            (503, {'detail': LEAK}),
            _rows(),
            (503, {'detail': LEAK}),
            (503, {'detail': LEAK}),
            (503, {'detail': LEAK}),
        ],
    }
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin) == 1
    assert len([item for item in requests if item['path'] == COLLECTION]) == 6  # noqa: PLR2004
    err = capsys.readouterr().err
    assert refusal('mailbox_wait_unavailable', 503) in err
    assert 'If you finished signing in' in err


@pytest.mark.usefixtures('clock')
def test_an_unreadable_starting_list_claims_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the starting list no new mailbox can be told from an old one."""
    routes: Routes = {
        ('GET', METHODS): _offered('google'),
        ('GET', COLLECTION): (403, {'detail': LEAK}),
    }
    with email_platform(routes) as (origin, _):
        assert _connect(monkeypatch, origin, '--portal-url', PORTAL) == 1
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith(refusal('mailbox_list_unchecked', 403))
    assert 'To look again, run this command again' in captured.err
    assert PORTAL not in captured.err
    assert LEAK not in captured.err


def test_ctrl_c_stops_waiting_and_still_signs_out(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The way to stop is Ctrl+C; it exits 130 like the rest of the command line."""

    def interrupted(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr('maivn._internal.email_mailbox_cli._sleep', interrupted)
    routes: Routes = {('GET', METHODS): _offered('google'), ('GET', COLLECTION): _rows()}
    with email_platform(routes) as (origin, requests):
        assert _connect(monkeypatch, origin) == 130  # noqa: PLR2004 - SIGINT exit status.
    assert requests[-1]['path'] == '/v1/auth/logout'
    err = capsys.readouterr().err
    assert refusal('stopped') in err
    assert 'Stopped waiting' in err


@pytest.mark.parametrize(
    ('extra', 'stage'),
    [
        (['--portal-url', 'https://portal.example.test/projects'], 'invalid_portal_url'),
        (['--portal-url', 'http://portal.example.test'], 'invalid_portal_url'),
        (['--timeout', '5'], 'invalid_timeout'),
        (['--timeout', '3601'], 'invalid_timeout'),
    ],
)
def test_connect_mailbox_arguments_are_checked_before_signing_in(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    stage: str,
) -> None:
    """A Portal address is an origin only, and the wait is between 10 s and an hour."""
    with email_platform({}) as (origin, requests):
        assert _connect(monkeypatch, origin, *extra) == 1
    assert requests == []
    assert capsys.readouterr().err.startswith(refusal(stage))


def test_connect_mailbox_help_explains_the_browser_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Help is plain language and says why the browser is needed."""
    monkeypatch.setattr('sys.argv', ['maivn', 'connections', 'connect-mailbox', '--help'])
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert 'browser' in out
    assert '--portal-url' in out
    assert 'an mAIvn' not in out


def test_the_sdk_never_starts_or_reads_a_mailbox_sign_in_itself() -> None:
    """A sign-in is bound to the browser session that starts it, so the Portal starts it.

    An attempt started from this command's own session would be refused when the
    provider sends the person's browser back, so no SDK source names those routes.
    """
    source = Path(maivn.__file__).parent
    offenders = [
        str(path.relative_to(source))
        for path in source.rglob('*.py')
        if 'mailbox-oauth' in path.read_text(encoding='utf-8')
    ]
    assert offenders == []
