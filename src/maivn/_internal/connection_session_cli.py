"""What the `maivn connections` commands that read or change a connection share.

Each command signs in with a temporary human login, does its one job and
signs out, exactly like ``maivn connections create``: no API key and no
stored login. A refusal prints one JSON line with a safe stage name and the
HTTP status, then a sentence of plain advice. Nothing the server wrote in an
error, and no password, is ever printed.
"""

from __future__ import annotations

import argparse
import getpass
import http.client
import json
import re
import sys
import warnings
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING, NoReturn, cast
from uuid import UUID

from maivn._internal.config import LOCAL_BASE_URL, local_tool_base_url
from maivn._internal.connection_setup_http import (
    HumanSetupSession,
    SetupRefusalError,
    refuse,
    safe_origin,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

CONNECTION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}')
STATUS_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')
MIN_EMAIL = 3
MAX_EMAIL = 320
MIN_PASSWORD = 8
MAX_PASSWORD = 256
MAX_PRIVATE_INPUT = 8192

# The four ways to receive email, named as the Developer Portal and Studio name them.
EMAIL_METHOD_WORDS: dict[str, str] = {
    'email_inbox': 'mAIvn inbox',
    'email_forwarding': 'Forward from your own address',
    'google_mailbox': 'Google mailbox',
    'microsoft_mailbox': 'Microsoft mailbox',
}
MAILBOX_KINDS = frozenset({'google_mailbox', 'microsoft_mailbox'})

# The errors a one-shot command turns into its refusal line instead of a traceback.
COMMAND_FAILURES = (
    OSError,
    ValueError,
    RuntimeError,
    http.client.HTTPException,
    EOFError,
    getpass.GetPassWarning,
)

SIGN_IN_ADVICE = 'Sign-in was refused. Check the email address and password you use for the Portal.'
STATUS_ADVICE: dict[int, str] = {
    HTTPStatus.UNAUTHORIZED: 'Your sign-in expired or was refused. Run the command again.',
    HTTPStatus.FORBIDDEN: 'You do not have permission for this in the project. Changing '
    'connections needs a project owner or admin.',
    HTTPStatus.NOT_FOUND: 'The project or connection was not found, or your account cannot '
    'see it. Check the IDs with maivn connections list.',
    HTTPStatus.UNPROCESSABLE_ENTITY: 'The platform refused this request. Check the values '
    'and run the command again.',
    HTTPStatus.TOO_MANY_REQUESTS: 'The platform rate limit was reached. Try again later.',
    HTTPStatus.NOT_IMPLEMENTED: 'Email connections are not set up on this platform.',
    HTTPStatus.SERVICE_UNAVAILABLE: 'The platform is unavailable right now. Try again shortly.',
}
STAGE_ADVICE: dict[str, str] = {
    'local_curl_required': 'Local HTTP requires native curl on PATH. '
    'Install curl or use an HTTPS platform URL.',
    'private_prompt_requires_terminal_or_credentials_stdin': 'Run this in a terminal so the '
    'password can be typed privately, or pass --credentials-stdin.',
    'invalid_connection_id': 'Check the connection ID with maivn connections list.',
    'not_an_email_connection': 'This is not an email connection. Check the ID with '
    'maivn connections list.',
    'not_a_mailbox_connection': 'Folders and labels apply only to a Google or Microsoft '
    'mailbox, not to a mAIvn inbox or a forwarding address.',
    'email_method_unavailable': 'This platform does not offer this way of receiving email '
    'right now. Run maivn connections create --help for the other ways.',
}


class CommandParser(argparse.ArgumentParser):
    """Argument errors print one fixed line, never the arguments themselves."""

    def error(self, message: str) -> NoReturn:
        """Refuse without repeating input that might be a pasted secret."""
        del message
        self.exit(2, f'Invalid arguments; run {self.prog} --help.\n')


def command_parser(
    operation: str, description: str, *, connection: bool = True
) -> argparse.ArgumentParser:
    """Build a parser with the sign-in options every connection command takes."""
    parser = CommandParser(prog=f'maivn connections {operation}', description=description)
    _ = parser.add_argument(
        '--base-url',
        default=None,
        help=(
            'The mAIvn API origin. Defaults to MAIVN_BASE_URL, or to '
            f'{LOCAL_BASE_URL} (a platform running on this machine) when unset.'
        ),
    )
    _ = parser.add_argument('--project-id', required=True)
    _ = parser.add_argument('--email', required=True, help='The email address you sign in with.')
    if connection:
        _ = parser.add_argument('--connection-id', required=True)
    _ = parser.add_argument(
        '--credentials-stdin',
        action='store_true',
        help='Read one JSON line {"password": ...} from stdin instead of a private prompt.',
    )
    return parser


def validated_origin(options: argparse.Namespace) -> str:
    """Check every public argument before any file, prompt or socket is used."""
    origin = safe_origin(cast('str | None', options.base_url) or local_tool_base_url())
    try:
        project = str(UUID(options.project_id))
    except ValueError:
        refuse('invalid_project_id')
    if project != options.project_id:
        refuse('invalid_project_id')
    if not MIN_EMAIL <= len(options.email) <= MAX_EMAIL or any(
        ord(char) < ord(' ') for char in options.email
    ):
        refuse('invalid_public_metadata')
    connection = cast('str | None', getattr(options, 'connection_id', None))
    if connection is not None and CONNECTION_ID.fullmatch(connection) is None:
        refuse('invalid_connection_id')
    return origin


def read_password(options: argparse.Namespace) -> str:
    """Read the password privately: a hidden prompt, or one deliberate JSON line."""
    if options.credentials_stdin:
        raw = sys.stdin.readline(MAX_PRIVATE_INPUT + 1)
        if len(raw) > MAX_PRIVATE_INPUT:
            refuse('private_input_too_large')
        values: object = json.loads(raw)
        if not isinstance(values, dict):
            refuse('invalid_private_fields')
        source = cast('dict[str, object]', values)
        password = source.get('password')
        if set(source) != {'password'} or not isinstance(password, str):
            refuse('invalid_private_fields')
    else:
        if not sys.stdin.isatty():
            refuse('private_prompt_requires_terminal_or_credentials_stdin')
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            password = getpass.getpass('Account password (private): ')
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        refuse('invalid_password_length')
    return password


@contextmanager
def signed_in(options: argparse.Namespace, origin: str) -> Generator[HumanSetupSession]:
    """Sign in once for the command and always try to sign out afterwards."""
    session = HumanSetupSession(origin)
    try:
        session.login(options.email, read_password(options))
        yield session
    finally:
        if not session.logout():
            sys.stderr.write('Logout or temporary cookie cleanup could not be confirmed.\n')


def connection_path(options: argparse.Namespace, suffix: str = '') -> str:
    """Return the connection collection path, or one connection's when an ID was given."""
    path = f'/v1/projects/{options.project_id}/connections'
    connection = cast('str | None', getattr(options, 'connection_id', None))
    if connection is not None:
        path += f'/{connection}'
    return path + suffix


def text(value: object) -> str | None:
    """Return a string the server sent, or None for anything else."""
    return value if isinstance(value, str) else None


def code(value: object) -> str | None:
    """Return a short lowercase code the server sent (a status or kind), or None."""
    return value if isinstance(value, str) and STATUS_CODE.fullmatch(value) else None


def read_connection(body: dict[str, object], stage: str) -> dict[str, object]:
    """Return the `connection` object of a single-connection reply; it must name its ID."""
    value = body.get('connection')
    if not isinstance(value, dict):
        refuse(f'{stage}_response_invalid', HTTPStatus.OK)
    connection = cast('dict[str, object]', value)
    if not isinstance(connection.get('connection_id'), str):
        refuse(f'{stage}_response_invalid', HTTPStatus.OK)
    return connection


def get_connection(session: HumanSetupSession, options: argparse.Namespace) -> dict[str, object]:
    """Read the one connection named by --connection-id."""
    body = session.request('GET', connection_path(options), stage='connection', expected=200)
    return read_connection(body, 'connection')


def list_connections(session: HumanSetupSession, project_id: str) -> list[dict[str, object]]:
    """Read the project's connections, leaving out any row that cannot be read."""
    body = session.request(
        'GET', f'/v1/projects/{project_id}/connections', stage='list', expected=200
    )
    items = body.get('items')
    if not isinstance(items, list):
        refuse('list_response_invalid', HTTPStatus.OK)
    rows: list[dict[str, object]] = []
    for item in cast('list[object]', items):
        if not isinstance(item, dict):
            continue
        row = cast('dict[str, object]', item)
        identifier = row.get('connection_id')
        if isinstance(identifier, str) and CONNECTION_ID.fullmatch(identifier):
            rows.append(row)
    return rows


def offered_email_kinds(session: HumanSetupSession, project_id: str) -> set[str]:
    """Return the email setup kinds this platform offers now, read as Studio reads them."""
    body = session.request(
        'GET',
        f'/v1/projects/{project_id}/connections/email/methods',
        stage='methods',
        expected=200,
    )
    short = {
        'inbox': 'email_inbox',
        'forwarding': 'email_forwarding',
        'google': 'google_mailbox',
        'microsoft': 'microsoft_mailbox',
    }
    methods = body.get('methods')
    offered: set[str] = set()
    for item in cast('list[object]', methods) if isinstance(methods, list) else []:
        if not isinstance(item, dict):
            continue
        entry = cast('dict[str, object]', item)
        name = entry.get('method')
        kind = short.get(name, name) if isinstance(name, str) else None
        if kind in EMAIL_METHOD_WORDS and entry.get('available') is True:
            offered.add(kind)
    return offered


def print_json(value: object) -> None:
    """Write one JSON document; JSON escapes every control character in sent text."""
    sys.stdout.write(json.dumps(value, sort_keys=True) + '\n')


def fail(
    error: BaseException, advice: Mapping[str, str] | None = None, *, exit_code: int = 1
) -> NoReturn:
    """Print the refusal line and its advice, then exit."""
    stage = error.stage if isinstance(error, SetupRefusalError) else 'setup_failed'
    status = error.status if isinstance(error, SetupRefusalError) else None
    sys.stderr.write(json.dumps({'status': stage, 'http_status': status}) + '\n')
    sentence = failure_advice(stage, status, advice or {})
    if sentence is not None:
        sys.stderr.write(sentence + '\n')
    raise SystemExit(exit_code) from None


def failure_advice(stage: str, status: int | None, advice: Mapping[str, str]) -> str | None:
    """One plain sentence for the refusal: the command's own first, then the shared ones."""
    if stage == 'login' and status in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        return SIGN_IN_ADVICE
    specific = advice.get(f'{stage}:{status}') or advice.get(stage)
    if specific is not None:
        return specific
    if status is not None and status in STATUS_ADVICE:
        return STATUS_ADVICE[status]
    if stage in STAGE_ADVICE:
        return STAGE_ADVICE[stage]
    if status is None and (stage.startswith(('invalid_', 'private_')) or stage == 'setup_failed'):
        return 'Check the arguments and input. Run the command with --help for its options.'
    return None
