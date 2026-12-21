"""The shared pieces of `maivn connections` refuse bad input without echoing it."""

from __future__ import annotations

import argparse
import getpass
import io
import json
import warnings
from http import HTTPStatus
from typing import Any

import pytest

from maivn._internal import connection_session_cli as cli
from maivn._internal.connection_setup_http import SetupRefusalError

PROJECT = 'de000000-0000-4000-8000-000000000020'
EXIT_THREE = 3
PASSWORD = 'password-ok-1'  # noqa: S105 - Synthetic test credential.


def _options(**overrides: Any) -> argparse.Namespace:
    values: dict[str, Any] = {
        'base_url': 'https://api.example.test/',
        'project_id': PROJECT,
        'email': 'dev@example.test',
        'connection_id': 'conn_1',
        'credentials_stdin': True,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _stage(call: Any) -> str:
    with pytest.raises(SetupRefusalError) as caught:
        call()
    return caught.value.stage


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _Session:
    """Scripted stand-in for the signed-in HTTP session."""

    def __init__(self, replies: list[dict[str, object]] | None = None) -> None:
        self.replies = list(replies or [])
        self.calls: list[tuple[str, str, str]] = []
        self.logged_in: tuple[str, str] | None = None
        self.logout_ok = True
        self.logout_calls = 0

    def request(self, method: str, path: str, *, stage: str, expected: int) -> dict[str, object]:
        assert expected == HTTPStatus.OK
        self.calls.append((method, path, stage))
        return self.replies.pop(0)

    def login(self, email: str, password: str) -> None:
        self.logged_in = (email, password)

    def logout(self) -> bool:
        self.logout_calls += 1
        return self.logout_ok


# validated_origin


def test_origin_is_returned_without_a_trailing_slash() -> None:
    """Origin is returned without a trailing slash."""
    assert cli.validated_origin(_options()) == 'https://api.example.test'


@pytest.mark.parametrize('project', ['not-a-uuid', PROJECT.upper(), PROJECT.replace('-', '')])
def test_origin_check_refuses_a_project_id_that_is_not_the_canonical_uuid(project: str) -> None:
    """Origin check refuses a project id that is not the canonical uuid."""
    assert (
        _stage(lambda: cli.validated_origin(_options(project_id=project))) == 'invalid_project_id'
    )


@pytest.mark.parametrize('email', ['ab', 'a' * 321, 'dev\n@example.test'])
def test_origin_check_refuses_an_email_of_the_wrong_size_or_with_control_characters(
    email: str,
) -> None:
    """Origin check refuses an email of the wrong size or with control characters."""
    assert _stage(lambda: cli.validated_origin(_options(email=email))) == 'invalid_public_metadata'


def test_origin_check_refuses_a_connection_id_with_unsafe_characters() -> None:
    """Origin check refuses a connection id with unsafe characters."""
    options = _options(connection_id='conn/../x')
    assert _stage(lambda: cli.validated_origin(options)) == 'invalid_connection_id'


def test_origin_check_accepts_commands_that_name_no_connection() -> None:
    """Origin check accepts commands that name no connection."""
    options = _options()
    delattr(options, 'connection_id')
    assert cli.validated_origin(options) == 'https://api.example.test'


# read_password


def test_password_comes_from_one_json_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Password comes from one json line."""
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))
    assert cli.read_password(_options()) == PASSWORD


def test_password_line_over_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Password line over the limit is refused."""
    monkeypatch.setattr('sys.stdin', io.StringIO('x' * (cli.MAX_PRIVATE_INPUT + 5)))
    assert _stage(lambda: cli.read_password(_options())) == 'private_input_too_large'


@pytest.mark.parametrize(
    'line',
    [
        '["password"]',
        json.dumps({'password': PASSWORD, 'extra': 'x'}),
        json.dumps({'password': 12345678}),
        json.dumps({}),
    ],
)
def test_password_line_must_be_exactly_one_string_field(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """Password line must be exactly one string field."""
    monkeypatch.setattr('sys.stdin', io.StringIO(line + '\n'))
    assert _stage(lambda: cli.read_password(_options())) == 'invalid_private_fields'


@pytest.mark.parametrize('password', ['short', 'p' * (cli.MAX_PASSWORD + 1)])
def test_password_length_is_bounded(monkeypatch: pytest.MonkeyPatch, password: str) -> None:
    """Password length is bounded."""
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': password}) + '\n'))
    assert _stage(lambda: cli.read_password(_options())) == 'invalid_password_length'


def test_without_a_terminal_or_stdin_flag_the_prompt_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a terminal or stdin flag the prompt is refused."""
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    stage = _stage(lambda: cli.read_password(_options(credentials_stdin=False)))
    assert stage == 'private_prompt_requires_terminal_or_credentials_stdin'


def test_a_terminal_gets_a_private_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal gets a private prompt."""
    prompts: list[str] = []

    def fake_getpass(prompt: str) -> str:
        prompts.append(prompt)
        return PASSWORD

    monkeypatch.setattr('sys.stdin', _Tty(''))
    monkeypatch.setattr(getpass, 'getpass', fake_getpass)
    assert cli.read_password(_options(credentials_stdin=False)) == PASSWORD
    assert prompts == ['Account password (private): ']


def test_an_echoing_prompt_is_an_error_not_a_silent_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An echoing prompt is an error not a silent fallback."""

    def echoing(prompt: str) -> str:
        del prompt
        warnings.warn('echo', getpass.GetPassWarning, stacklevel=1)
        return PASSWORD

    monkeypatch.setattr('sys.stdin', _Tty(''))
    monkeypatch.setattr(getpass, 'getpass', echoing)
    with pytest.raises(getpass.GetPassWarning):
        cli.read_password(_options(credentials_stdin=False))


# signed_in


def _use_session(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    def _factory(_origin: str) -> _Session:
        return session

    monkeypatch.setattr(cli, 'HumanSetupSession', _factory)
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({'password': PASSWORD}) + '\n'))


def test_signed_in_logs_in_then_always_logs_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Signed in logs in then always logs out."""
    session = _Session()
    _use_session(monkeypatch, session)
    entered: list[tuple[str, str] | None] = []

    def run_and_fail() -> None:
        with cli.signed_in(_options(), 'https://x.test'):
            entered.append(session.logged_in)
            message = 'boom'
            raise RuntimeError(message)

    with pytest.raises(RuntimeError, match='boom'):
        run_and_fail()
    assert entered == [('dev@example.test', PASSWORD)]
    assert session.logout_calls == 1


def test_an_unconfirmed_logout_is_reported_without_failing_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unconfirmed logout is reported without failing the command."""
    session = _Session()
    session.logout_ok = False
    _use_session(monkeypatch, session)
    with cli.signed_in(_options(), 'https://x.test'):
        pass
    assert 'could not be confirmed' in capsys.readouterr().err


# connection_path


def test_connection_path_names_the_collection_or_one_connection() -> None:
    """Connection path names the collection or one connection."""
    assert (
        cli.connection_path(_options(connection_id=None)) == f'/v1/projects/{PROJECT}/connections'
    )
    assert (
        cli.connection_path(_options(), '/pause')
        == f'/v1/projects/{PROJECT}/connections/conn_1/pause'
    )


# reading server replies


def test_text_and_code_accept_only_the_expected_shapes() -> None:
    """Text and code accept only the expected shapes."""
    assert cli.text('hello') == 'hello'
    assert cli.text(5) is None
    assert cli.code('active_now') == 'active_now'
    assert cli.code('Active Now') is None
    assert cli.code(None) is None


def test_a_connection_reply_must_be_an_object_naming_its_id() -> None:
    """A connection reply must be an object naming its id."""
    good: dict[str, object] = {'connection': {'connection_id': 'conn_1'}}
    assert cli.read_connection(good, 'connection') == {'connection_id': 'conn_1'}
    assert _stage(lambda: cli.read_connection({'connection': 'x'}, 'connection')) == (
        'connection_response_invalid'
    )
    assert _stage(
        lambda: cli.read_connection({'connection': {'connection_id': 7}}, 'connection')
    ) == ('connection_response_invalid')


def test_get_connection_reads_the_named_connection() -> None:
    """Get connection reads the named connection."""
    session = _Session([{'connection': {'connection_id': 'conn_1'}}])
    assert cli.get_connection(session, _options()) == {'connection_id': 'conn_1'}  # type: ignore[arg-type]
    assert session.calls == [('GET', f'/v1/projects/{PROJECT}/connections/conn_1', 'connection')]


def test_the_list_skips_rows_it_cannot_read() -> None:
    """The list skips rows it cannot read."""
    session = _Session(
        [
            {
                'items': [
                    'not-an-object',
                    {'connection_id': 5},
                    {'connection_id': 'bad id with spaces'},
                    {'connection_id': 'conn_ok', 'status': 'active'},
                ]
            }
        ]
    )
    assert cli.list_connections(session, PROJECT) == [  # type: ignore[arg-type]
        {'connection_id': 'conn_ok', 'status': 'active'}
    ]


def test_a_list_reply_without_a_list_is_refused() -> None:
    """A list reply without a list is refused."""
    session = _Session([{'items': {'connection_id': 'x'}}])
    assert _stage(lambda: cli.list_connections(session, PROJECT)) == 'list_response_invalid'  # type: ignore[arg-type]


def test_offered_email_kinds_only_counts_available_known_methods() -> None:
    """Offered email kinds only counts available known methods."""
    session = _Session(
        [
            {
                'methods': [
                    'junk',
                    {'method': 'inbox', 'available': True},
                    {'method': 'google', 'available': True},
                    {'method': 'microsoft', 'available': False},
                    {'method': 'forwarding', 'available': 'yes'},
                    {'method': 'google_mailbox', 'available': True},
                    {'method': 'carrier_pigeon', 'available': True},
                    {'method': 4, 'available': True},
                ]
            }
        ]
    )
    assert cli.offered_email_kinds(session, PROJECT) == {  # type: ignore[arg-type]
        'email_inbox',
        'google_mailbox',
    }


def test_offered_email_kinds_is_empty_when_methods_is_not_a_list() -> None:
    """Offered email kinds is empty when methods is not a list."""
    session = _Session([{'methods': 'none'}])
    assert cli.offered_email_kinds(session, PROJECT) == set()  # type: ignore[arg-type]


def test_print_json_writes_one_sorted_line(capsys: pytest.CaptureFixture[str]) -> None:
    """Print json writes one sorted line."""
    cli.print_json({'b': 1, 'a': 'x\ny'})
    assert capsys.readouterr().out == '{"a": "x\\ny", "b": 1}\n'


# refusals


def test_fail_prints_the_stage_status_and_advice_then_exits(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail prints the stage status and advice then exits."""
    with pytest.raises(SystemExit) as exit_info:
        cli.fail(SetupRefusalError('connection', 404))
    assert exit_info.value.code == 1
    lines = capsys.readouterr().err.splitlines()
    assert json.loads(lines[0]) == {'status': 'connection', 'http_status': 404}
    assert lines[1] == cli.STATUS_ADVICE[HTTPStatus.NOT_FOUND]


def test_fail_for_a_foreign_error_names_no_detail_and_honours_the_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail for a foreign error names no detail and honours the exit code."""
    with pytest.raises(SystemExit) as exit_info:
        cli.fail(OSError('secret path'), exit_code=EXIT_THREE)
    assert exit_info.value.code == EXIT_THREE
    err = capsys.readouterr().err
    assert 'secret path' not in err
    assert json.loads(err.splitlines()[0]) == {'status': 'setup_failed', 'http_status': None}


def test_fail_with_no_known_advice_prints_only_the_status_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail with no known advice prints only the status line."""
    with pytest.raises(SystemExit):
        cli.fail(SetupRefusalError('something_else', 418))
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_advice_prefers_the_command_then_status_then_stage() -> None:
    """Advice prefers the command then status then stage."""
    own = {'connection:404': 'exact', 'connection': 'by stage'}
    assert cli.failure_advice('connection', 404, own) == 'exact'
    assert cli.failure_advice('connection', 500, own) == 'by stage'
    assert cli.failure_advice('connection', 403, {}) == cli.STATUS_ADVICE[HTTPStatus.FORBIDDEN]
    assert (
        cli.failure_advice('invalid_connection_id', None, {})
        == (cli.STAGE_ADVICE['invalid_connection_id'])
    )
    assert cli.failure_advice('login', 401, own) == cli.SIGN_IN_ADVICE


def test_advice_for_unclassified_input_errors_points_to_help() -> None:
    """Advice for unclassified input errors points to help."""
    for stage in ('invalid_whatever', 'private_whatever', 'setup_failed'):
        assert 'Check the arguments' in (cli.failure_advice(stage, None, {}) or '')
    assert cli.failure_advice('list', None, {}) is None
