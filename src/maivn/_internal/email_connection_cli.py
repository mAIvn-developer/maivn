"""`maivn connections status|emails|folders`: read an email connection in plain words.

The words are the Developer Portal's and Studio's, so a person reads the same
sentence wherever they look. The platform may add health values, reasons and
fields later: an unknown health falls back to the older connection state, an
unknown reason is named generically, and unknown fields are ignored.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from maivn._internal.connection_session_cli import (
    COMMAND_FAILURES,
    CONNECTION_ID,
    EMAIL_METHOD_WORDS,
    MAILBOX_KINDS,
    code,
    command_parser,
    connection_path,
    fail,
    get_connection,
    print_json,
    signed_in,
    text,
    validated_origin,
)
from maivn._internal.connection_setup_http import refuse

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from maivn._internal.connection_setup_http import HumanSetupSession

MAX_DELIVERY_LIMIT = 200
DEFAULT_DELIVERY_LIMIT = 50
# An accepted email younger than this may still be on its way through the
# triggers, so no run yet does not yet mean that nothing matched.
CHECKING_SECONDS = 60

# health -> (label, detail). The Portal's and Studio's words.
HEALTH_WORDS: dict[str, tuple[str, str | None]] = {
    'receiving': ('Receiving', None),
    'setting_up': (
        'Setting up',
        'Signed in. mAIvn is still setting up this mailbox. Mail that arrives meanwhile is '
        'read once setup finishes.',
    ),
    'failing': (
        'Trouble reading',
        'mAIvn could not read this mailbox the last few times it tried. It keeps trying.',
    ),
    'needs_reconnect': (
        'Needs reconnecting',
        'Sign in to the mailbox again: in the Developer Portal, press Reconnect on this '
        'connection.',
    ),
    'paused': ('Paused', None),
    'stopped': ('Stopped', None),
    'unavailable': (
        'Not available',
        'This way of receiving email is not available right now, so no new email can arrive.',
    ),
}
# What a platform that sends no health (or one this SDK does not know) is read
# as: its subscription state or connection status, as before health existed.
OLDER_STATE_WORDS: dict[str, str] = {
    'active': 'Receiving',
    'pending': 'Waiting for sign-in',
    'needs_reconnect': 'Needs reconnecting',
    'stopped': 'Stopped',
    'paused': 'Paused',
    'revoked': 'Disconnected',
}
REASON_WORDS: dict[str, str] = {
    'sender_authentication': 'The sender could not be verified',
    'sender_not_allowed': 'The sender is not on the allowed list',
    'automated': 'This was an automatic reply or another automated email',
    'bulk': 'This was bulk email',
    'mailing_list': 'This came from a mailing list',
    'bounce': 'This was a delivery failure notice',
    'loop': 'This email looked like a mail loop',
    'no_active_trigger': 'No trigger was switched on for this connection',
    'setup_message': 'Kept as a setup message; it did not start a run',
    'connection_paused': 'This connection was paused when the email arrived',
}
# Why a mailbox is not being read (health_reason). An unknown value reads as no reason.
HEALTH_REASON_WORDS: dict[str, str] = {
    'reader_not_running': 'mAIvn is not reading {provider} mailboxes right now, so no new '
    'email can arrive. Nothing is lost on your side; mail is read again once reading resumes.',
    'not_being_read': 'mAIvn has not reached this mailbox for a while. It keeps trying; if '
    'this lasts, contact support.',
}
# Why one trigger did not start a run for an email (trigger_misses[].condition).
MISS_WORDS: dict[str, str] = {
    'sender': 'The sender is not one this trigger accepts.',
    'folder': "The email is not in this trigger's folder.",
    'recipient': "None of the trigger's recipient addresses received it.",
    'subject': "The subject has none of the trigger's words.",
    'body': "The message has none of the trigger's words.",
    'attachment': "The attachments do not fit the trigger's attachment rule.",
    'none_matched': 'The trigger runs when any of its conditions holds, and none did.',
}
UNKNOWN_MISS = "The email did not meet this trigger's conditions."
# Why-not details are kept this long; an older email that started nothing says so.
MISS_RETENTION_DAYS = 30
UNKNOWN_REASON = 'Not started for another reason'
# An accepted email that started nothing: no run is recorded for it. The cause
# is not claimed here; the trigger misses, when recorded, say which trigger
# failed which condition.
NO_RUN = 'No run recorded for this email'
CHECKING = 'Being checked against your triggers'
# A setup message's subject and text can hold a confirmation code or link, so
# they are printed only on request; sender and time say one is waiting.
SETUP_MESSAGES_HIDDEN = (
    'Setup messages can hold a confirmation code or link, so their subject and text are '
    'hidden. Run this again with --show-setup-messages to see them.'
)


def _email_connection(
    session: HumanSetupSession, options: argparse.Namespace, *, mailbox: bool = False
) -> dict[str, object]:
    connection = get_connection(session, options)
    kind = code(connection.get('setup_kind')) or ''
    if mailbox and kind not in MAILBOX_KINDS:
        refuse('not_a_mailbox_connection')
    if kind not in EMAIL_METHOD_WORDS:
        refuse('not_an_email_connection')
    return connection


def run_status(args: Sequence[str]) -> None:
    """Print whether an email connection can receive mail now, and its address."""
    parser = command_parser(
        'status',
        'Show an email connection: its method, its address, whether it is receiving mail '
        "now, and for a forwarding address the setup messages (such as a provider's "
        'confirmation email) that arrived while you set forwarding up.',
    )
    _ = parser.add_argument(
        '--show-setup-messages',
        action='store_true',
        help='Also print the subject and text of each setup message. They can hold a '
        'confirmation code or link, so they are hidden unless you ask.',
    )
    options = parser.parse_args(list(args))
    try:
        origin = validated_origin(options)
        with signed_in(options, origin) as session:
            connection = _email_connection(session, options)
            status = session.request(
                'GET', connection_path(options, '/email-status'), stage='status', expected=200
            )
    except COMMAND_FAILURES as error:
        fail(error)
    kind = cast('str', connection['setup_kind'])
    label, detail = health_words(
        status,
        paused=connection.get('status') == 'paused',
        provider='Microsoft' if kind == 'microsoft_mailbox' else 'Google',
    )
    shown: dict[str, object] = {
        'connection_id': options.connection_id,
        'display_name': text(connection.get('display_name')),
        'method': EMAIL_METHOD_WORDS[cast('str', connection['setup_kind'])],
        'address': text(status.get('address')),
        'health': label,
        'detail': detail,
        'health_reason': code(status.get('health_reason')),
        'needs_reconnect': status.get('needs_reconnect') is True,
        'last_received_at': text(status.get('last_received_at')),
    }
    if connection['setup_kind'] in MAILBOX_KINDS:
        shown['last_synced_at'] = text(status.get('last_synced_at'))
    messages = status.get('setup_messages')
    if isinstance(messages, list):
        keys = ('sender', 'received_at')
        if options.show_setup_messages:
            keys = ('sender', 'subject', 'text_excerpt', 'received_at')
        shown['setup_messages'] = [
            {key: text(cast('dict[str, object]', item).get(key)) for key in keys}
            for item in cast('list[object]', messages)
            if isinstance(item, dict)
        ]
        if shown['setup_messages'] and not options.show_setup_messages:
            shown['next_step'] = SETUP_MESSAGES_HIDDEN
    print_json(shown)


def health_words(
    status: dict[str, object], *, paused: bool, provider: str = 'Google'
) -> tuple[str, str | None]:
    """Return the one label for an email connection, with a sentence when it needs one."""
    if paused:
        return 'Paused', None
    health = code(status.get('health'))
    known = HEALTH_WORDS.get(health or '')
    if known is None:
        state = 'needs_reconnect' if status.get('needs_reconnect') is True else status.get('state')
        older = OLDER_STATE_WORDS.get(code(state) or '')
        return (older, None) if older else ('Status unavailable', None)
    label, detail = known
    reason = HEALTH_REASON_WORDS.get(code(status.get('health_reason')) or '')
    if reason is not None:
        return 'Not being read', reason.format(provider=provider)
    synced = text(status.get('last_synced_at'))
    if health == 'failing' and synced:
        detail = f'{detail} Last read without a problem at {synced}.'
    return label, detail


def run_emails(args: Sequence[str]) -> None:
    """Print the newest emails a connection received: outcome, reason and runs."""
    parser = command_parser(
        'emails',
        'Show the newest emails an email connection received: when, whether it was '
        'received or not started and why, and how many runs it started. Never the '
        'message itself.',
    )
    _ = parser.add_argument(
        '--limit',
        type=int,
        default=DEFAULT_DELIVERY_LIMIT,
        help=f'How many emails to show, 1 to {MAX_DELIVERY_LIMIT} (default '
        f'{DEFAULT_DELIVERY_LIMIT}).',
    )
    options = parser.parse_args(list(args))
    try:
        origin = validated_origin(options)
        if not 1 <= options.limit <= MAX_DELIVERY_LIMIT:
            refuse('invalid_limit')
        with signed_in(options, origin) as session:
            _ = _email_connection(session, options)
            body = session.request(
                'GET',
                connection_path(options, f'/email-deliveries?limit={options.limit}'),
                stage='emails',
                expected=200,
            )
    except COMMAND_FAILURES as error:
        fail(error)
    items = body.get('items')
    rows = cast('list[object]', items) if isinstance(items, list) else []
    now = datetime.now(UTC)
    print_json(
        {
            'emails': [
                delivery_words(cast('dict[str, object]', item), now)
                for item in rows
                if isinstance(item, dict)
            ]
        }
    )


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def delivery_words(item: dict[str, object], now: datetime) -> dict[str, object]:
    """One received email in the Portal's words; a reason code is never shown as written."""
    received_at = text(item.get('received_at'))
    received = item.get('outcome') == 'accepted'
    started = _count(item.get('fire_count'))
    waiting = _count(item.get('waiting_fire_count'))
    not_started = _count(item.get('not_started_fire_count'))
    reason_code = text(item.get('reason'))
    if reason_code:
        reason: str | None = REASON_WORDS.get(reason_code, UNKNOWN_REASON)
    elif received and started + waiting + not_started == 0:
        reason = CHECKING if _younger_than(received_at, CHECKING_SECONDS, now) else NO_RUN
        retention = MISS_RETENTION_DAYS * 86_400
        if reason == NO_RUN and not _younger_than(received_at, retention, now) and received_at:
            reason = f'{NO_RUN}. Details are kept for {MISS_RETENTION_DAYS} days.'
    else:
        reason = None
    parts: list[str] = []
    if started:
        parts.append('Started 1 run' if started == 1 else f'Started {started} runs')
    if waiting:
        parts.append(f'{_runs(waiting)} waiting to start')
    if not_started:
        parts.append(f'{_runs(not_started)} could not start')
    return {
        'received_at': received_at,
        'outcome': 'Received' if received else 'Not started',
        'reason': reason,
        'runs': ' · '.join(parts) or None,
        'started_runs': started,
        'waiting_runs': waiting,
        'not_started_runs': not_started,
        'trigger_misses': _misses(item.get('trigger_misses')),
    }


def _misses(value: object) -> list[dict[str, str]]:
    """Each trigger that did not match, with its code kept and read in words."""
    misses: list[dict[str, str]] = []
    for entry in cast('list[object]', value) if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        miss = cast('dict[str, object]', entry)
        trigger, condition = text(miss.get('trigger_id')), code(miss.get('condition'))
        if trigger and CONNECTION_ID.fullmatch(trigger) and condition:
            words = MISS_WORDS.get(condition, UNKNOWN_MISS)
            misses.append({'trigger_id': trigger, 'condition': condition, 'words': words})
    return misses


def _runs(count: int) -> str:
    return f'{count} {"run" if count == 1 else "runs"}'


def _younger_than(stamp: str | None, seconds: int, now: datetime) -> bool:
    if stamp is None:
        return False
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (now - moment).total_seconds() < seconds


def run_folders(args: Sequence[str]) -> None:
    """Print a mailbox's folders or labels, whose IDs fill in the folder filter."""
    options = command_parser(
        'folders',
        'List the folders (Microsoft) or labels (Google) of a mailbox connection. Pass an '
        'ID as folder= to agent.on_email(...) so only email in that folder starts the agent.',
    ).parse_args(list(args))
    try:
        origin = validated_origin(options)
        with signed_in(options, origin) as session:
            _ = _email_connection(session, options, mailbox=True)
            body = session.request(
                'GET', connection_path(options, '/mail-folders'), stage='folders', expected=200
            )
    except COMMAND_FAILURES as error:
        fail(error)
    items = body.get('folders')
    rows = cast('list[object]', items) if isinstance(items, list) else []
    folders: list[dict[str, str]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        entry = cast('dict[str, object]', item)
        identifier, name = text(entry.get('id')), text(entry.get('name'))
        if identifier and name is not None:
            folders.append({'id': identifier, 'name': name})
    print_json(
        {
            'folders': folders,
            'next_step': 'Pass an id as folder= to agent.on_email(...) so only email in '
            'that folder or label starts the agent.',
        }
    )
