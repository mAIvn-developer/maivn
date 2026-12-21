"""`maivn connections list|pause|resume|disconnect` sign in once, act once and sign out.

The platform stand-in is a real loopback HTTP server reached through native curl,
as in development. It checks the session cookie and the rotated CSRF token on
every change, and puts a sentinel in every error body so a test can prove the
command never repeats what the server said.
"""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, TypeAlias

import pytest

from maivn import cli

if TYPE_CHECKING:
    from collections.abc import Generator

PROJECT = 'de000000-0000-4000-8000-000000000031'
OTHER_PROJECT = 'de000000-0000-4000-8000-000000000032'
CONNECTION = 'conn_manage_fixture'
PASSWORD = 'password-NEVER-PRINTED'  # noqa: S105 - synthetic credential.
LEAK = 'server-text-NEVER-PRINTED'
COLLECTION = f'/v1/projects/{PROJECT}/connections'
DETAIL = f'{COLLECTION}/{CONNECTION}'

Answer: TypeAlias = tuple[int, object]
Routes: TypeAlias = dict[tuple[str, str], Answer | list[Answer]]


def saved(**fields: object) -> dict[str, object]:
    """One saved connection as the platform lists it."""
    return {
        'connection_id': CONNECTION,
        'project_id': PROJECT,
        'display_name': 'Work mail',
        'provider': 'email',
        'connection_kind': 'email',
        'status': 'active',
        'capabilities': ['receive'],
        'setup_kind': 'google_mailbox',
        'created_at': '2026-12-18T10:00:00Z',
        'updated_at': '2026-12-18T10:00:00Z',
        **fields,
    }


@contextmanager
def email_platform(  # noqa: C901 - one stand-in for sign-in, CSRF and scripted answers.
    routes: Routes, *, login_status: int = 200
) -> Generator[tuple[str, list[dict[str, Any]]]]:
    """Answer each (method, path) from `routes`; a list is used in order, its last kept."""
    requests: list[dict[str, Any]] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib override.
            del format, args

        def do_GET(self) -> None:
            self.handle_any('GET')

        def do_POST(self) -> None:
            self.handle_any('POST')

        def do_PATCH(self) -> None:
            self.handle_any('PATCH')

        def do_DELETE(self) -> None:
            self.handle_any('DELETE')

        def handle_any(self, method: str) -> None:
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length) if length else b''
            cookie = self.headers.get('Cookie', '')
            signed_in = 'session=human' in cookie
            if method == 'GET' and self.path == '/v1/auth/csrf':
                token = 'rotated' if signed_in else 'bootstrap'
                self.reply(200, {'csrf_token': token, 'csrf_header_name': 'x-csrf-token'}, token)
                return
            with lock:
                requests.append(
                    {
                        'method': method,
                        'path': self.path,
                        'body': json.loads(raw) if raw else None,
                    }
                )
            if method != 'GET':
                # Login, and a logout after a refused login, carry the bootstrap token.
                first = self.path == '/v1/auth/login' or not signed_in
                expected = 'bootstrap' if first else 'rotated'
                if self.headers.get('x-csrf-token') != expected or f'csrf={expected}' not in cookie:
                    self.reply(403, {'detail': LEAK})
                    return
            if self.path == '/v1/auth/login':
                ok = login_status == HTTPStatus.OK
                self.reply(login_status, {'detail': LEAK}, 'rotated' if ok else None, login=ok)
                return
            if self.path == '/v1/auth/logout':
                self.reply(200, {'success': True})
                return
            if not signed_in:
                self.reply(401, {'detail': LEAK})
                return
            with lock:
                answer = routes.get((method, self.path))
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
            if answer is None:
                self.reply(404, {'code': 'not_found', 'detail': LEAK})
                return
            self.reply(*answer)

        def reply(
            self, status: int, body: object, csrf: str | None = None, *, login: bool = False
        ) -> None:
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            if csrf:
                self.send_header('Set-Cookie', f'csrf={csrf}; Path=/')
            if login:
                self.send_header('Set-Cookie', 'session=human; Path=/; HttpOnly')
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://localhost:{server.server_port}', requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def run(
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    operation: str,
    *extra: str,
    stdin: str | None = None,
) -> int | str | None:
    """Run one `maivn connections` operation; return its exit code (None on success)."""
    argv = [
        'maivn',
        'connections',
        operation,
        '--base-url',
        origin,
        '--project-id',
        PROJECT,
        '--email',
        'developer@example.test',
        '--credentials-stdin',
        *extra,
    ]
    monkeypatch.setattr('sys.argv', argv)
    monkeypatch.setattr(
        'sys.stdin',
        io.StringIO(json.dumps({'password': PASSWORD}) + '\n' if stdin is None else stdin),
    )
    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code
    return None


def refusal(stage: str, status: int | None = None) -> str:
    """Return the machine-readable refusal line every failure starts with."""
    return json.dumps({'status': stage, 'http_status': status}) + '\n'


def paths(requests: list[dict[str, Any]]) -> list[str]:
    """Return method and path of every recorded request (CSRF reads are not recorded)."""
    return [f'{item["method"]} {item["path"]}' for item in requests]


# --- list -------------------------------------------------------------------------------------


def test_list_names_each_connection_and_its_email_method(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One read, then sign out; the method is named the way the Portal names it."""
    items = [
        saved(),
        saved(
            connection_id='conn_forward',
            setup_kind='email_forwarding',
            email_address='p-0123456789abcdef0123456789abcdef@inbound.example.test',
        ),
        saved(connection_id='conn_hook', setup_kind='incoming_webhook', connection_kind='webhook'),
    ]
    with email_platform({('GET', COLLECTION): (200, {'items': items})}) as (origin, requests):
        assert run(monkeypatch, origin, 'list') is None
    assert paths(requests) == ['POST /v1/auth/login', f'GET {COLLECTION}', 'POST /v1/auth/logout']
    captured = capsys.readouterr()
    listed = json.loads(captured.out)['connections']
    assert [item['connection_id'] for item in listed] == [CONNECTION, 'conn_forward', 'conn_hook']
    assert [item['method'] for item in listed] == [
        'Google mailbox',
        'Forward from your own address',
        None,
    ]
    assert listed[1]['email_address'].startswith('p-0123')
    assert PASSWORD not in captured.out + captured.err
    assert captured.err == ''


def test_list_reads_what_it_knows_and_skips_what_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A newer server may add fields and values; an unreadable row is left out, not fatal."""
    items = [
        saved(status='archived_later', setup_kind='carrier_pigeon', new_field={'x': 1}),
        {'display_name': 'no id'},
        'not an object',
        saved(connection_id='bad id with spaces'),
    ]
    with email_platform({('GET', COLLECTION): (200, {'items': items, 'next': None})}) as (
        origin,
        _,
    ):
        assert run(monkeypatch, origin, 'list') is None
    listed = json.loads(capsys.readouterr().out)['connections']
    assert listed == [
        {
            'connection_id': CONNECTION,
            'display_name': 'Work mail',
            'setup_kind': 'carrier_pigeon',
            'method': None,
            'status': 'archived_later',
            'email_address': None,
        }
    ]


# --- pause and resume -------------------------------------------------------------------------


@pytest.mark.parametrize(('operation', 'status'), [('pause', 'paused'), ('resume', 'active')])
def test_pause_and_resume_send_the_status_the_portal_sends(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    operation: str,
    status: str,
) -> None:
    """Pause and resume are one PATCH with the current CSRF token, nothing else."""
    routes: Routes = {('PATCH', DETAIL): (200, {'connection': saved(status=status)})}
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, operation, '--connection-id', CONNECTION) is None
    assert paths(requests) == ['POST /v1/auth/login', f'PATCH {DETAIL}', 'POST /v1/auth/logout']
    assert requests[1]['body'] == {'status': status}
    assert json.loads(capsys.readouterr().out) == {'connection_id': CONNECTION, 'status': status}


def test_pausing_a_disconnected_connection_says_why_without_server_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The platform refuses to change a revoked connection with 422."""
    routes: Routes = {('PATCH', DETAIL): (422, {'code': 'validation_failed', 'detail': LEAK})}
    with email_platform(routes) as (origin, requests):
        assert run(monkeypatch, origin, 'pause', '--connection-id', CONNECTION) == 1
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith(refusal('pause', 422))
    assert 'A disconnected connection cannot be paused or resumed' in captured.err
    assert LEAK not in captured.err
    assert requests[-1]['path'] == '/v1/auth/logout'


# --- disconnect --------------------------------------------------------------------------------


def test_disconnect_with_yes_revokes_once_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--yes` is the deliberate confirmation for scripts."""
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved()}),
        ('DELETE', DETAIL): (200, {'connection': saved(status='revoked')}),
    }
    with email_platform(routes) as (origin, requests):
        assert (
            run(monkeypatch, origin, 'disconnect', '--connection-id', CONNECTION, '--yes') is None
        )
    assert paths(requests) == [
        'POST /v1/auth/login',
        f'GET {DETAIL}',
        f'DELETE {DETAIL}',
        'POST /v1/auth/logout',
    ]
    assert json.loads(capsys.readouterr().out) == {
        'connection_id': CONNECTION,
        'status': 'revoked',
    }


@pytest.mark.parametrize(('answer', 'revoked'), [('yes\n', True), ('no\n', False), ('', False)])
def test_disconnect_asks_first_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
    revoked: bool,  # noqa: FBT001 - pytest parameter.
) -> None:
    """Only a typed `yes` disconnects; anything else changes nothing."""
    routes: Routes = {
        ('GET', DETAIL): (200, {'connection': saved(display_name='Work\x1b[31m mail')}),
        ('DELETE', DETAIL): (200, {'connection': saved(status='revoked')}),
    }
    monkeypatch.setattr('maivn._internal.connection_manage_cli._stdin_is_terminal', lambda: True)
    with email_platform(routes) as (origin, requests):
        stdin = json.dumps({'password': PASSWORD}) + '\n' + answer
        code = run(monkeypatch, origin, 'disconnect', '--connection-id', CONNECTION, stdin=stdin)
    captured = capsys.readouterr()
    assert 'This is final' in captured.err
    assert '\x1b' not in captured.err
    assert any(item['method'] == 'DELETE' for item in requests) == revoked
    assert requests[-1]['path'] == '/v1/auth/logout'
    if revoked:
        assert code is None
    else:
        assert code == 1
        assert refusal('disconnect_not_confirmed') in captured.err
        assert 'Nothing was changed' in captured.err


def test_disconnect_without_a_terminal_or_yes_refuses_before_signing_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A script must say `--yes`; nothing is sent when it does not."""
    with email_platform({}) as (origin, requests):
        code = run(monkeypatch, origin, 'disconnect', '--connection-id', CONNECTION)
    assert code == 1
    assert requests == []
    assert capsys.readouterr().err.startswith(refusal('confirmation_required'))


# --- errors every signed-in command can meet ---------------------------------------------------


def test_refused_sign_in_sends_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Wrong password (or no account): the list is never asked for; cookies are cleared."""
    with email_platform({}, login_status=401) as (origin, requests):
        assert run(monkeypatch, origin, 'list') == 1
    assert [item['path'] for item in requests] == ['/v1/auth/login', '/v1/auth/logout']
    captured = capsys.readouterr()
    assert captured.err.startswith(refusal('login', 401))
    assert 'Sign-in was refused' in captured.err
    assert LEAK not in captured.err
    assert PASSWORD not in captured.err


@pytest.mark.parametrize(
    ('status', 'advice'),
    [
        (401, 'Your sign-in expired or was refused'),
        (403, 'You do not have permission'),
        (404, 'was not found, or your account cannot see it'),
        (501, 'Email connections are not set up on this platform'),
        (503, 'The platform is unavailable right now'),
    ],
)
def test_each_refusal_reads_as_plain_advice_and_still_signs_out(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    advice: str,
) -> None:
    """Expired sign-in, no access to the project, a missing connection, an unset platform."""
    with email_platform({('GET', COLLECTION): (status, {'detail': LEAK})}) as (origin, requests):
        assert run(monkeypatch, origin, 'list') == 1
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err.startswith(refusal('list', status))
    assert advice in captured.err
    assert LEAK not in captured.err
    assert requests[-1]['path'] == '/v1/auth/logout'


@pytest.mark.parametrize(
    'extra',
    [
        ['--connection-id', 'has spaces'],
        ['--connection-id', 'x' * 201],
    ],
)
def test_a_malformed_connection_id_is_refused_before_signing_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    """Never build a request path from an id the platform could not have issued."""
    with email_platform({}) as (origin, requests):
        assert run(monkeypatch, origin, 'pause', *extra) == 1
    assert requests == []
    assert capsys.readouterr().err.startswith(refusal('invalid_connection_id'))


def test_unknown_arguments_never_echo_a_pasted_secret(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Argument errors print one fixed line naming the command's help."""
    with email_platform({}) as (origin, requests):
        code = run(monkeypatch, origin, 'list', '--password', PASSWORD)
    assert code == 2  # noqa: PLR2004 - argparse usage status.
    assert requests == []
    assert capsys.readouterr() == ('', 'Invalid arguments; run maivn connections list --help.\n')


def test_connections_help_names_every_new_operation(capsys: pytest.CaptureFixture[str]) -> None:
    """`maivn connections --help` lists what can be done after create."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr('sys.argv', ['maivn', 'connections', '--help'])
        cli.main()
    out = capsys.readouterr().out
    for operation in (
        'list',
        'status',
        'emails',
        'folders',
        'pause',
        'resume',
        'disconnect',
        'connect-mailbox',
    ):
        assert f'maivn connections {operation}' in out
    assert 'an mAIvn' not in out
