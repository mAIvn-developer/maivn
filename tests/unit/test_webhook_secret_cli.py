"""`maivn connections webhook-secret`: mint or rotate the vault:// secret on_webhook needs."""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from maivn import cli

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

PROJECT = 'de000000-0000-4000-8000-000000000020'
PASSWORD = 'password-DO-NOT-PRINT'  # noqa: S105 - Synthetic test credential.
SECRET = 'webhook-secret-DO-NOT-PRINT-0123456789abcdef'  # noqa: S105 - Synthetic secret.
REF = f'vault://project-webhook-secret:{PROJECT}:billing-events'
HTTP_OK = 200


@contextmanager
def platform(
    *,
    rotated: bool = False,
    issue_status: int | None = None,
    issue_body: object = None,
    logout_status: int = 200,
) -> Generator[tuple[str, list[dict[str, Any]]]]:
    """Serve a human-session platform: login, CSRF rotation, the issue route, logout."""
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib override.
            del format, args

        def do_GET(self) -> None:
            signed_in = 'session=human' in self.headers.get('Cookie', '')
            token = 'rotated' if signed_in else 'bootstrap'
            self.reply(200, {'csrf_token': token, 'csrf_header_name': 'x-csrf-token'}, token)

        def do_POST(self) -> None:
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length) or b'{}')
            requests.append({'path': self.path, 'body': body, 'headers': dict(self.headers)})
            if self.path.endswith('/login'):
                self.reply(200, {}, 'rotated', login=True)
                return
            if self.path.endswith('/logout'):
                self.reply(logout_status, {'success': logout_status == HTTP_OK})
                return
            if self.headers.get('x-csrf-token') != 'rotated':
                self.reply(403, {'error': SECRET})
                return
            status = issue_status or (200 if rotated else 201)
            self.reply(
                status,
                issue_body
                if issue_body is not None
                else {
                    'webhook_secret': {
                        'name': body.get('name'),
                        'secret_ref': REF,
                        'created_at': '2026-11-27T12:00:00Z',
                        'updated_at': '2026-11-27T12:00:00Z',
                    },
                    'one_time_secret': SECRET,
                    'rotated': rotated,
                },
            )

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


def _argv(origin: str, destination: Path, name: str = 'billing-events') -> list[str]:
    return [
        'maivn',
        'connections',
        'webhook-secret',
        '--base-url',
        origin,
        '--project-id',
        PROJECT,
        '--email',
        'developer@example.test',
        '--name',
        name,
        '--secret-file',
        str(destination),
        '--credentials-stdin',
    ]


@pytest.mark.parametrize(('rotated', 'status'), [(False, 'created'), (True, 'rotated')])
def test_issue_saves_the_secret_privately_and_prints_only_its_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    rotated: bool,  # noqa: FBT001 - pytest parameter.
    status: str,
) -> None:
    """The value goes only to the private file; the terminal shows the vault:// reference."""
    target = tmp_path / 'private' / 'billing-events.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform(rotated=rotated) as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        cli.main()

    assert [item['path'] for item in requests] == [
        '/v1/auth/login',
        f'/v1/projects/{PROJECT}/connections/webhook-secrets',
        '/v1/auth/logout',
    ]
    assert requests[1]['body'] == {'name': 'billing-events'}
    saved = json.loads(target.read_text(encoding='utf-8'))
    assert saved['one_time_secret'] == SECRET
    assert saved['secret_ref'] == REF
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert PASSWORD not in captured.out + captured.err
    printed = json.loads(captured.out)
    assert printed == {'name': 'billing-events', 'secret_ref': REF, 'status': status}


def test_invalid_name_is_refused_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name outside the Vault-safe alphabet never reaches sign-in."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target, name='Not Valid'))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests == []
    assert not target.exists()


def test_refusal_logs_out_and_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused issue still logs out and removes the empty private file."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform(issue_status=403) as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests[-1]['path'] == '/v1/auth/logout'
    assert not target.exists()
    captured = capsys.readouterr()
    assert '403' in captured.err
    assert SECRET not in captured.out + captured.err


def _with(argv: list[str], flag: str, value: str) -> list[str]:
    changed = list(argv)
    changed[changed.index(flag) + 1] = value
    return changed


def _failure(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert PASSWORD not in captured.out + captured.err
    assert captured.out == ''
    return json.loads(captured.err.strip().splitlines()[0])


@pytest.mark.parametrize(
    ('flag', 'value', 'stage'),
    [
        ('--project-id', PROJECT.upper(), 'invalid_project_id'),
        ('--email', 'x\x01y@example.test', 'invalid_public_metadata'),
        ('--email', 'x@', 'invalid_public_metadata'),
    ],
)
def test_non_canonical_project_or_bad_email_is_refused_before_any_request(  # noqa: PLR0913 - pytest parameters.
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    value: str,
    stage: str,
) -> None:
    """Public metadata is validated locally, so a bad value never reaches sign-in."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _with(_argv(origin, target), flag, value))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests == []
    assert not target.exists()
    assert _failure(capsys) == {'status': stage, 'http_status': None}


@pytest.mark.parametrize(
    ('line', 'stage'),
    [
        ('x' * 8193, 'private_input_too_large'),
        ('[]', 'invalid_private_fields'),
        ('{"password": 12345678}', 'invalid_private_fields'),
        (json.dumps({'password': PASSWORD, 'email': 'x'}), 'invalid_private_fields'),
        ('{"password": "short"}', 'invalid_password_length'),
    ],
)
def test_unusable_stdin_credentials_are_refused_before_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    line: str,
    stage: str,
) -> None:
    """Only one bounded {"password": ...} line of a valid length is accepted."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(line + '\n'))
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests == []
    assert not target.exists()
    assert _failure(capsys)['status'] == stage


def test_without_credentials_stdin_a_pipe_is_not_a_password_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Piped input is read only when --credentials-stdin says so deliberately."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target)[:-1])
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests == []
    assert _failure(capsys)['status'] == 'private_prompt_requires_terminal_or_credentials_stdin'


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_terminal_password_comes_from_a_private_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a terminal the password is read with getpass and the issue proceeds."""
    target = tmp_path / 'private' / 'billing-events.json'
    prompts: list[str] = []

    def fake_getpass(prompt: str = '') -> str:
        prompts.append(prompt)
        return PASSWORD

    monkeypatch.setattr('getpass.getpass', fake_getpass)
    monkeypatch.setattr('sys.stdin', _Terminal())
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target)[:-1])
        cli.main()

    assert prompts == ['Account password (private): ']
    assert requests[0]['body']['password'] == PASSWORD
    assert json.loads(target.read_text(encoding='utf-8'))['one_time_secret'] == SECRET
    assert json.loads(capsys.readouterr().out)['status'] == 'created'


@pytest.mark.parametrize(
    'issue_body',
    [
        {'webhook_secret': 'billing-events', 'one_time_secret': SECRET, 'rotated': False},
        {
            'webhook_secret': {'name': 'billing-events', 'secret_ref': 'https://example.test/x'},
            'one_time_secret': SECRET,
            'rotated': False,
        },
        {
            'webhook_secret': {'name': 'other-name', 'secret_ref': REF},
            'one_time_secret': SECRET,
            'rotated': False,
        },
        {
            'webhook_secret': {'name': 'billing-events', 'secret_ref': REF},
            'one_time_secret': SECRET,
            'rotated': 'no',
        },
    ],
)
def test_malformed_issue_response_is_refused_and_nothing_is_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    issue_body: dict[str, object],
) -> None:
    """A response without a matching vault:// reference, value and flag is not trusted."""
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform(issue_body=issue_body) as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests[-1]['path'] == '/v1/auth/logout'
    assert not target.exists()
    assert _failure(capsys) == {'status': 'issue_response_invalid', 'http_status': 200}


def test_issued_secret_that_cannot_be_saved_says_to_rotate_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the platform replaced the value, a failed save must tell the user to rotate."""

    def failing_write(self: object, receipt: dict[str, object]) -> None:
        del self, receipt
        raise OSError

    monkeypatch.setattr('maivn._internal.webhook_secret_cli.PrivateSetupFile.write', failing_write)
    target = tmp_path / 'private' / 'x.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform() as (origin, requests):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        with pytest.raises(SystemExit, match='1'):
            cli.main()
    assert requests[-1]['path'] == '/v1/auth/logout'
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert json.loads(captured.err.splitlines()[0]) == {
        'status': 'setup_failed',
        'http_status': None,
    }
    assert 'run this command again to rotate it once more' in captured.err


def test_unconfirmed_logout_is_reported_after_a_successful_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The secret is still saved, but a refused logout is not hidden from the user."""
    target = tmp_path / 'private' / 'billing-events.json'
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    with platform(logout_status=500) as (origin, _):
        monkeypatch.setattr('sys.argv', _argv(origin, target))
        cli.main()
    assert json.loads(target.read_text(encoding='utf-8'))['one_time_secret'] == SECRET
    captured = capsys.readouterr()
    assert json.loads(captured.out)['secret_ref'] == REF
    assert 'Logout or temporary cookie cleanup could not be confirmed' in captured.err


def test_bare_webhook_secret_prints_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no arguments the command explains itself instead of failing."""
    monkeypatch.setattr('sys.argv', ['maivn', 'connections', 'webhook-secret'])
    cli.main()
    assert 'maivn connections webhook-secret' in capsys.readouterr().out
