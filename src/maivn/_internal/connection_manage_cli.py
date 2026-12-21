"""`maivn connections list|pause|resume|disconnect`: the Portal's connection controls.

The same requests the Developer Portal sends: the project's connection list,
a status change to pause or resume, and a revoke to disconnect. Disconnecting
is final, so it asks first unless ``--yes`` is given.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, cast

from maivn._internal.connection_session_cli import (
    COMMAND_FAILURES,
    EMAIL_METHOD_WORDS,
    code,
    command_parser,
    connection_path,
    fail,
    get_connection,
    list_connections,
    print_json,
    read_connection,
    signed_in,
    text,
    validated_origin,
)
from maivn._internal.connection_setup_http import refuse

if TYPE_CHECKING:
    from collections.abc import Sequence

PAUSE_ADVICE = {
    'pause:422': 'A disconnected connection cannot be paused or resumed.',
    'resume:422': 'A disconnected connection cannot be paused or resumed.',
}
DISCONNECT_ADVICE = {
    'confirmation_required': 'Disconnecting is final. Run it in a terminal to confirm, '
    'or add --yes.',
    'disconnect_not_confirmed': 'Nothing was changed.',
}


def _stdin_is_terminal() -> bool:
    return sys.stdin.isatty()


def run_list(args: Sequence[str]) -> None:
    """Print the project's connections with each email connection's method named."""
    parser = command_parser(
        'list',
        'List the connections of a project: ID, name, kind, status and, for a mAIvn inbox '
        'or a forwarding address, the email address.',
        connection=False,
    )
    options = parser.parse_args(list(args))
    try:
        origin = validated_origin(options)
        with signed_in(options, origin) as session:
            rows = list_connections(session, options.project_id)
    except COMMAND_FAILURES as error:
        fail(error)
    listed: list[dict[str, object]] = []
    for row in rows:
        kind = code(row.get('setup_kind'))
        listed.append(
            {
                'connection_id': row['connection_id'],
                'display_name': text(row.get('display_name')),
                'setup_kind': kind,
                'method': EMAIL_METHOD_WORDS.get(kind or ''),
                'status': code(row.get('status')),
                'email_address': text(row.get('email_address')),
            }
        )
    print_json({'connections': listed})


def run_pause(args: Sequence[str]) -> None:
    """Stop a connection's deliveries without removing it."""
    _change_status(
        args,
        'pause',
        'paused',
        'Pause a connection: it keeps its address and settings but receives nothing until it '
        'is resumed. A paused mailbox reads only mail that arrives after it is resumed.',
    )


def run_resume(args: Sequence[str]) -> None:
    """Start a paused connection's deliveries again."""
    _change_status(
        args,
        'resume',
        'active',
        'Resume a paused connection. Only what arrives from now on is received.',
    )


def _change_status(args: Sequence[str], operation: str, status: str, description: str) -> None:
    options = command_parser(operation, description).parse_args(list(args))
    try:
        origin = validated_origin(options)
        with signed_in(options, origin) as session:
            body = session.request(
                'PATCH',
                connection_path(options),
                stage=operation,
                expected=200,
                body={'status': status},
                csrf=session.csrf(),
            )
            connection = read_connection(body, operation)
    except COMMAND_FAILURES as error:
        fail(error, PAUSE_ADVICE)
    print_json(
        {
            'connection_id': options.connection_id,
            'status': code(connection.get('status')) or status,
        }
    )


def run_disconnect(args: Sequence[str]) -> None:
    """Revoke a connection after a typed confirmation or --yes."""
    parser = command_parser(
        'disconnect',
        'Disconnect a connection. This is final: it stops everything the connection '
        "receives, a mailbox loses mAIvn's access, and a disconnected connection cannot be "
        'turned back on. Asks you to type yes first unless --yes is given.',
    )
    _ = parser.add_argument(
        '--yes', action='store_true', help='Disconnect without asking (for scripts).'
    )
    options = parser.parse_args(list(args))
    try:
        origin = validated_origin(options)
        if not options.yes and not _stdin_is_terminal():
            refuse('confirmation_required')
        with signed_in(options, origin) as session:
            current = get_connection(session, options)
            if not options.yes:
                _confirm(current)
            body = session.request(
                'DELETE',
                connection_path(options),
                stage='disconnect',
                expected=200,
                csrf=session.csrf(),
            )
            connection = read_connection(body, 'disconnect')
    except COMMAND_FAILURES as error:
        fail(error, DISCONNECT_ADVICE)
    print_json(
        {
            'connection_id': options.connection_id,
            'status': code(connection.get('status')) or 'revoked',
        }
    )


def _confirm(connection: dict[str, object]) -> None:
    # The name is the customer's own text: quote it as JSON so control
    # characters cannot reach the terminal raw.
    name = json.dumps(text(connection.get('display_name')) or str(connection['connection_id']))
    kind = EMAIL_METHOD_WORDS.get(code(connection.get('setup_kind')) or '')
    label = f'{name} ({kind})' if kind else name
    sys.stderr.write(
        f'Disconnect {label}? This is final: it stops everything this connection receives '
        'and cannot be undone. Type yes to disconnect: '
    )
    sys.stderr.flush()
    answer = cast('str', sys.stdin.readline(16))
    if answer.strip().lower() != 'yes':
        refuse('disconnect_not_confirmed')
