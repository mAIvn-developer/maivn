"""`maivn connections connect-mailbox`: connect a Google or Microsoft mailbox.

This works the way Studio does it. The platform finishes a mailbox sign-in
only in a browser that is signed in to mAIvn as the person who started it,
and this command's temporary login lives in this process, not in a browser.
So the command never opens or prints a provider's sign-in address. It names
the Developer Portal page that connects the mailbox, then reads the project's
connections until a mailbox appears that was not there when it started: of
this project, of the chosen provider, and active. Nothing else is claimed.
"""

from __future__ import annotations

import http.client
import sys
import time
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from maivn._internal.connection_session_cli import (
    COMMAND_FAILURES,
    EMAIL_METHOD_WORDS,
    code,
    command_parser,
    fail,
    list_connections,
    offered_email_kinds,
    print_json,
    signed_in,
    text,
    validated_origin,
)
from maivn._internal.connection_setup_http import SetupRefusalError, refuse, safe_origin

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from maivn._internal.connection_setup_http import HumanSetupSession

PROVIDER_KINDS = {'google': 'google_mailbox', 'microsoft': 'microsoft_mailbox'}
POLL_SECONDS = 2.0
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 3600
MAX_FAILED_READS = 3
EXIT_STOPPED = 130
# A refusal that will not pass by waiting: stop at once instead of retrying.
FINAL_STATUSES = frozenset({401, 403, 404})

# Replaced in tests so the wait is instant.
_sleep = time.sleep
_clock = time.monotonic

WAIT_ADVICE = {
    'mailbox_wait_timed_out': 'No new mailbox appeared in time. If you finished signing in, '
    'run maivn connections list to see it; otherwise run this command again.',
    'mailbox_wait_unavailable': 'The connection list could not be read. If you finished '
    'signing in, run maivn connections list to see the new mailbox.',
    'stopped': 'Stopped waiting. If you finished signing in, run maivn connections list to '
    'see the new mailbox.',
    'mailbox_list_unchecked': "The project's connections could not be read first, so a new "
    'mailbox could not be told from an old one. Nothing was opened or claimed. To look again, '
    'run this command again; if you already signed in, run maivn connections list.',
    'mailbox_list_unchecked:401': 'Your sign-in expired or was refused before the wait began. '
    'Run this command again to look again.',
    'invalid_portal_url': 'Give the Developer Portal address only, for example '
    'https://portal.example.com, with no path.',
    'invalid_timeout': f'Give --timeout in seconds, from {MIN_TIMEOUT_SECONDS} to '
    f'{MAX_TIMEOUT_SECONDS}.',
}


def _parser() -> argparse.ArgumentParser:
    parser = command_parser(
        'connect-mailbox',
        'Connect a Google or Microsoft mailbox. The sign-in happens in your browser, in the '
        'Developer Portal, because only a browser signed in to mAIvn as you can finish it. '
        'This command checks that the platform offers the mailbox, tells you which Portal '
        'page to open, and waits until the new mailbox appears in the project. Press Ctrl+C '
        'to stop waiting. mAIvn only reads new mail in the mailbox; it cannot send, change '
        'or delete anything.',
        connection=False,
    )
    _ = parser.add_argument('--provider', required=True, choices=sorted(PROVIDER_KINDS))
    _ = parser.add_argument(
        '--portal-url',
        help='Your Developer Portal address, for example https://portal.example.com. With it '
        'the command prints the exact page to open; without it, the steps to get there.',
    )
    _ = parser.add_argument(
        '--timeout',
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f'How long to wait for the new mailbox, in seconds ({MIN_TIMEOUT_SECONDS} to '
        f'{MAX_TIMEOUT_SECONDS}, default {DEFAULT_TIMEOUT_SECONDS}). One sign-in started in '
        'the Portal lasts 10 minutes.',
    )
    return parser


def _portal_page(options: argparse.Namespace, kind: str) -> str | None:
    if options.portal_url is None:
        return None
    try:
        portal = safe_origin(options.portal_url)
    except SetupRefusalError:
        refuse('invalid_portal_url')
    query = urlencode({'method': kind})
    return f'{portal}/projects/{options.project_id}/connections/email?{query}'


def run_connect_mailbox(args: Sequence[str]) -> None:
    """Hand the sign-in to the Portal and wait for the new mailbox."""
    options = _parser().parse_args(list(args))
    kind = PROVIDER_KINDS[options.provider]
    try:
        origin = validated_origin(options)
        page = _portal_page(options, kind)
        if not MIN_TIMEOUT_SECONDS <= options.timeout <= MAX_TIMEOUT_SECONDS:
            refuse('invalid_timeout')
        with signed_in(options, origin) as session:
            if kind not in offered_email_kinds(session, options.project_id):
                refuse('email_method_unavailable')
            known = _starting_list(session, options.project_id)
            _explain(options, kind, page)
            found = _wait(session, options, kind, known)
    except KeyboardInterrupt:
        fail(SetupRefusalError('stopped'), WAIT_ADVICE, exit_code=EXIT_STOPPED)
    except COMMAND_FAILURES as error:
        fail(error, WAIT_ADVICE)
    print_json(
        {
            'connection_id': found['connection_id'],
            'display_name': text(found.get('display_name')),
            'setup_kind': kind,
            'status': 'connected',
            'next_step': 'Run maivn connections folders to list its folders or labels, or '
            'create an email trigger with agent.on_email(connection_id).',
        }
    )


def _starting_list(session: HumanSetupSession, project_id: str) -> set[object]:
    """Note the connections there now; without them no new mailbox can be told apart."""
    stage = 'mailbox_list_unchecked'
    try:
        rows = list_connections(session, project_id)
    except SetupRefusalError as error:
        raise SetupRefusalError(stage, error.status) from None
    except (OSError, http.client.HTTPException):
        raise SetupRefusalError(stage) from None
    return {row['connection_id'] for row in rows}


def _explain(options: argparse.Namespace, kind: str, page: str | None) -> None:
    method = EMAIL_METHOD_WORDS[kind]
    if page is not None:
        where = (
            'Open this page in a browser where you are signed in to the Developer Portal:\n'
            f'  {page}\n'
        )
    else:
        where = (
            f'In the Developer Portal, open project {options.project_id}, then Connections, '
            f'then Connect email, and choose {method}.\n'
        )
    minutes = max(1, round(options.timeout / 60))
    sys.stderr.write(
        f'{where}Name the mailbox there, continue, and sign in with your {method.split()[0]} '
        f'account. This command waits up to {minutes} minute{"s" if minutes != 1 else ""} '
        'for the new mailbox. Press Ctrl+C to stop waiting.\n'
    )
    sys.stderr.flush()


def _wait(
    session: HumanSetupSession, options: argparse.Namespace, kind: str, known: set[object]
) -> dict[str, object]:
    deadline = _clock() + options.timeout
    failures = 0
    while _clock() < deadline:
        _sleep(POLL_SECONDS)
        try:
            rows = list_connections(session, options.project_id)
        except SetupRefusalError as error:
            if error.status in FINAL_STATUSES:
                raise
            failures += 1
            if failures >= MAX_FAILED_READS:
                refuse('mailbox_wait_unavailable', error.status)
            continue
        except (OSError, http.client.HTTPException):
            failures += 1
            if failures >= MAX_FAILED_READS:
                refuse('mailbox_wait_unavailable')
            continue
        failures = 0
        for row in rows:
            if (
                row['connection_id'] not in known
                and row.get('project_id') == options.project_id
                and code(row.get('setup_kind')) == kind
                and row.get('status') == 'active'
            ):
                return row
    stage = 'mailbox_wait_timed_out'
    raise SetupRefusalError(stage)
