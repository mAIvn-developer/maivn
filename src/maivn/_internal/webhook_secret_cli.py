"""`maivn connections webhook-secret`: mint or rotate the secret an on_webhook trigger verifies.

``agent.on_webhook(secret_ref)`` needs a ``vault://`` reference to an HMAC
secret the platform holds. This command asks the platform to create that
secret for a project, or to replace its value when it already exists, using
the same temporary human sign-in as ``maivn connections create``. The value
is written once to a new owner-private file; the terminal shows only the
reference, which never changes across rotations.
"""

from __future__ import annotations

import argparse
import getpass
import http.client
import json
import re
import sys
from http import HTTPStatus
from typing import TYPE_CHECKING, NoReturn, cast
from uuid import UUID

from maivn._internal.config import LOCAL_BASE_URL, local_tool_base_url
from maivn._internal.connection_setup_file import PrivateSetupFile
from maivn._internal.connection_setup_http import (
    HumanSetupSession,
    SetupRefusalError,
    refuse,
    safe_origin,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

NAME_PATTERN = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
MIN_EMAIL = 3
MAX_EMAIL = 320
MIN_PASSWORD = 8
MAX_PASSWORD = 256
MAX_PRIVATE_INPUT = 8192
MAX_SECRET = 4096


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        self.exit(2, 'Invalid arguments; run maivn connections webhook-secret --help.\n')


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog='maivn connections webhook-secret',
        description=(
            'Create the signing secret an on_webhook trigger verifies, or rotate it when the '
            'name already exists, using a temporary human login (project owner or admin). '
            'The new value is written once to a new owner-private file. The printed '
            'vault:// reference is what agent.on_webhook(...) takes; it stays the same '
            'when the secret is rotated, so registered triggers keep working.'
        ),
    )
    _ = parser.add_argument(
        '--base-url',
        default=None,
        help=(
            'The mAIvn API origin. Defaults to MAIVN_BASE_URL, or to '
            f'{LOCAL_BASE_URL} (a platform running on this machine) when unset.'
        ),
    )
    _ = parser.add_argument('--project-id', required=True)
    _ = parser.add_argument('--email', required=True)
    _ = parser.add_argument(
        '--name',
        required=True,
        help='Secret name: 1-64 lowercase letters, digits, hyphens or underscores.',
    )
    _ = parser.add_argument(
        '--secret-file',
        required=True,
        help='New file in an owner-private directory; never overwritten.',
    )
    _ = parser.add_argument(
        '--credentials-stdin',
        action='store_true',
        help='Deliberately read one JSON line {"password": ...} from stdin.',
    )
    return parser


def _validate(options: argparse.Namespace) -> str:
    origin = safe_origin(cast('str | None', options.base_url) or local_tool_base_url())
    if str(UUID(options.project_id)) != options.project_id:
        refuse('invalid_project_id')
    if NAME_PATTERN.fullmatch(options.name) is None:
        refuse('invalid_secret_name')
    if not MIN_EMAIL <= len(options.email) <= MAX_EMAIL or any(
        ord(char) < ord(' ') for char in options.email
    ):
        refuse('invalid_public_metadata')
    return origin


def _password(options: argparse.Namespace) -> str:
    if options.credentials_stdin:
        raw = sys.stdin.readline(MAX_PRIVATE_INPUT + 1)
        if len(raw) > MAX_PRIVATE_INPUT:
            refuse('private_input_too_large')
        values: object = json.loads(raw)
        if (
            not isinstance(values, dict)
            or set(cast('dict[str, object]', values)) != {'password'}
            or not isinstance(cast('dict[str, object]', values)['password'], str)
        ):
            refuse('invalid_private_fields')
        password = cast('str', cast('dict[str, object]', values)['password'])
    else:
        if not sys.stdin.isatty():
            refuse('private_prompt_requires_terminal_or_credentials_stdin')
        password = getpass.getpass('Account password (private): ')
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        refuse('invalid_password_length')
    return password


def _issued(body: dict[str, object], name: str) -> tuple[str, str, bool]:
    summary = body.get('webhook_secret')
    value = body.get('one_time_secret')
    rotated = body.get('rotated')
    if not isinstance(summary, dict):
        refuse('issue_response_invalid', HTTPStatus.OK)
    reference = cast('dict[str, object]', summary).get('secret_ref')
    if (
        cast('dict[str, object]', summary).get('name') != name
        or not isinstance(reference, str)
        or not reference.startswith('vault://')
        or not isinstance(value, str)
        or not 1 <= len(value) <= MAX_SECRET
        or not isinstance(rotated, bool)
    ):
        refuse('issue_response_invalid', HTTPStatus.OK)
    return reference, value, rotated


def run_webhook_secret(args: Sequence[str]) -> None:
    """Issue once, save the value privately, and always attempt logout."""
    parser = _parser()
    if not args or args[0] in {'-h', '--help'}:
        parser.print_help()
        return
    options = parser.parse_args(list(args))
    destination: PrivateSetupFile | None = None
    session: HumanSetupSession | None = None
    secret: str | None = None
    try:
        origin = _validate(options)
        destination = PrivateSetupFile(options.secret_file)
        session = HumanSetupSession(origin)
        session.login(options.email, _password(options))
        csrf = session.csrf()
        path = f'/v1/projects/{options.project_id}/connections/webhook-secrets'
        body = session.request(
            'POST',
            path,
            stage='issue',
            expected=(HTTPStatus.CREATED, HTTPStatus.OK),
            body={'name': options.name},
            csrf=csrf,
        )
        reference, secret, rotated = _issued(body, options.name)
        receipt: dict[str, object] = {
            'name': options.name,
            'secret_ref': reference,
            'status': 'rotated' if rotated else 'created',
        }
        destination.write(
            {**receipt, 'project_id': options.project_id, 'one_time_secret': secret},
        )
    except (
        OSError,
        ValueError,
        RuntimeError,
        http.client.HTTPException,
        EOFError,
        getpass.GetPassWarning,
    ) as error:
        stage = error.stage if isinstance(error, SetupRefusalError) else 'setup_failed'
        status = error.status if isinstance(error, SetupRefusalError) else None
        sys.stderr.write(json.dumps({'status': stage, 'http_status': status}) + '\n')
        if secret is not None:
            sys.stderr.write(
                'The secret was issued but could not be saved. Its old value no longer '
                'works; run this command again to rotate it once more.\n'
            )
        raise SystemExit(1) from None
    finally:
        if session is not None and not session.logout():
            sys.stderr.write('Logout or temporary cookie cleanup could not be confirmed.\n')
        if destination is not None:
            destination.close(remove_empty=True)
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + '\n')
