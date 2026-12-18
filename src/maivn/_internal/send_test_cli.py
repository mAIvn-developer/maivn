"""`maivn connections send-test`: sign one sample delivery and post it to a platform receiver.

A hosted account's receivers are public and verify each delivery's signature,
and ``maivn serve`` pointed at the same platform claims the fires they admit.
So the quickest end-to-end check of a trigger, before any real provider is
wired, is to send the receiver a correctly signed sample: the platform admits
it exactly as it would a provider's, and the run happens on this machine.

The command signs locally with a secret you already hold (a connection's
webhook secret, or an ``on_webhook`` secret from ``maivn connections
webhook-secret``) and never sends the secret itself. ``--body-file`` resends a
saved body byte for byte with a fresh signature, so a replay can also show the
receiver's duplicate handling.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import http.client
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, cast
from urllib.parse import quote, urlsplit
from uuid import uuid4

from maivn._internal.config import LOCAL_BASE_URL, local_tool_base_url
from maivn._internal.connection_setup_http import SetupRefusalError, refuse, safe_origin
from maivn._internal.slack_setup import add_slack_options, slack_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

KINDS = ('incoming_webhook', 'stripe_webhook', 'github_app', 'slack_app', 'email_inbox')
STRIPE_EVENTS = {
    'payment_intent.succeeded': ('payment_intent', 'succeeded'),
    'payment_intent.payment_failed': ('payment_intent', 'requires_payment_method'),
    'invoice.paid': ('invoice', 'paid'),
    'invoice.payment_failed': ('invoice', 'open'),
    'customer.subscription.created': ('subscription', 'active'),
    'customer.subscription.updated': ('subscription', 'active'),
    'customer.subscription.deleted': ('subscription', 'canceled'),
    'customer.subscription.trial_will_end': ('subscription', 'trialing'),
}
GITHUB_ACTIONS = {
    'pull_request': ('opened', 'reopened', 'synchronize', 'closed'),
    'issues': ('opened', 'reopened', 'closed', 'labeled'),
}
DEFAULT_EVENTS = {
    'trigger': 'maivn.test',
    'incoming_webhook': 'maivn.test',
    'stripe_webhook': 'payment_intent.succeeded',
    'github_app': 'pull_request.opened',
    'slack_app': 'app_mention',
    'email_inbox': 'email.received',
}
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}')
EVENT_TYPE = re.compile(r'[a-z][a-z0-9_.-]{0,127}')
DROPZONE = re.compile(r'p-[0-9a-f]{32}')
MAILBOX = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,63}@[A-Za-z0-9][A-Za-z0-9.-]{0,252}')
REPOSITORY = re.compile(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}')
MAX_SECRET = 4096
MAX_BODY = 262144
TIMEOUT_SECONDS = 15


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        del message
        self.exit(2, 'Invalid arguments; run maivn connections send-test --help.\n')


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog='maivn connections send-test',
        description=(
            'Sign one sample delivery locally and post it to a platform receiver, as the '
            'provider would. With a hosted platform (an HTTPS --base-url or MAIVN_BASE_URL), '
            'the hosted receiver verifies it and queues the fire, and maivn serve pointed '
            'at the same platform runs it on this machine. The secret is read from '
            '--secret-file, --secret-env, a private prompt, or one stdin line; it is never '
            'sent or printed. An accepted delivery means it was admitted, not that a run '
            'finished: check the trigger history.'
        ),
    )
    _ = parser.add_argument(
        '--base-url',
        default=None,
        help=(
            'The platform origin. Defaults to MAIVN_BASE_URL, or to '
            f'{LOCAL_BASE_URL} (a platform on this machine) when unset.'
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    _ = target.add_argument('--trigger-id', help='An on_webhook trigger to deliver to.')
    _ = target.add_argument('--connection-id', help='A saved connection to deliver to.')
    _ = parser.add_argument(
        '--kind', choices=KINDS, help='The connection kind; required with --connection-id.'
    )
    _ = parser.add_argument(
        '--event',
        default=None,
        help=(
            'Event type. incoming_webhook and triggers: any lowercase type (default '
            'maivn.test). stripe_webhook: a supported Stripe type (default '
            'payment_intent.succeeded). github_app: pull_request.<action>, '
            'issues.<action> or push (default pull_request.opened). '
            'slack_app: app_mention (default) or message.'
        ),
    )
    _ = parser.add_argument(
        '--stripe-mode',
        choices=('test', 'live'),
        default='test',
        help='Must match the Stripe connection mode (default test).',
    )
    _ = parser.add_argument(
        '--repository', default='example/repository', help='GitHub owner/repository.'
    )
    _ = parser.add_argument('--branch', default='main', help='GitHub base or pushed branch.')
    _ = parser.add_argument(
        '--dropzone', default=None, help='email_inbox: the p-... inbox identity from setup.'
    )
    _ = parser.add_argument(
        '--sender',
        default='alerts@example.com',
        help='email_inbox: the From mailbox; use one your trigger allows.',
    )
    _ = parser.add_argument(
        '--inbox-domain',
        default=None,
        help='For signed email samples, use the inbox domain in your setup receipt.',
    )
    _ = parser.add_argument('--subject', default='Sample message from maivn connections send-test')
    _ = parser.add_argument(
        '--body-file',
        default=None,
        help='Send this saved JSON body unchanged instead of the built-in sample.',
    )
    secret = parser.add_mutually_exclusive_group()
    _ = secret.add_argument(
        '--secret-file',
        default=None,
        help='A private JSON file holding one_time_secret, as setup commands write it.',
    )
    _ = secret.add_argument(
        '--secret-env', default=None, help='Name of an environment variable holding the secret.'
    )
    add_slack_options(parser)
    return parser


def _secret(options: argparse.Namespace) -> bytes:
    if options.secret_file:
        try:
            document: object = json.loads(Path(options.secret_file).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            refuse('secret_file_unreadable')
        value = (
            cast('dict[str, object]', document).get('one_time_secret')
            if isinstance(document, dict)
            else None
        )
    elif options.secret_env:
        value = os.environ.get(options.secret_env)
    elif sys.stdin.isatty():
        value = getpass.getpass('Signing secret (private): ')
    else:
        value = sys.stdin.readline(MAX_SECRET + 2).rstrip('\r\n')
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_SECRET:
        refuse('signing_secret_missing')
    return value.encode('utf-8')


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _event_type(options: argparse.Namespace, route: str) -> str:
    event = cast('str | None', options.event) or DEFAULT_EVENTS[route]
    if route == 'stripe_webhook':
        if event not in STRIPE_EVENTS:
            refuse('unsupported_stripe_event')
    elif route == 'github_app':
        name, _, action = event.partition('.')
        if not (event == 'push' or action in GITHUB_ACTIONS.get(name, ())):
            refuse('unsupported_github_event')
    elif route == 'slack_app' and event not in {'app_mention', 'message'}:
        refuse('unsupported_slack_event')
    elif route != 'email_inbox' and EVENT_TYPE.fullmatch(event) is None:
        refuse('invalid_event_type')
    return event


def _trigger_sample(event: str) -> bytes:
    return _json(
        {
            'event_id': f'send-test-{uuid4().hex}',
            'event_type': event,
            'data': {'message': 'Sample delivery from maivn connections send-test'},
        }
    )


def _stripe_sample(event: str, *, live: bool, now: int) -> bytes:
    kind, status = STRIPE_EVENTS[event]
    suffix = uuid4().hex[:24]
    obj: dict[str, object] = {
        'id': {'payment_intent': 'pi_', 'invoice': 'in_', 'subscription': 'sub_'}[kind]
        + f'test{suffix}',
        'object': kind,
        'status': status,
        'customer': 'cus_test_send_test',
        'metadata': {'source': 'maivn-send-test'},
    }
    if kind == 'payment_intent':
        obj.update({'amount': 1000, 'amount_received': 1000, 'currency': 'usd'})
    elif kind == 'invoice':
        paid = event == 'invoice.paid'
        obj.update({'amount_due': 1000, 'amount_paid': 1000 if paid else 0, 'currency': 'usd'})
        obj.update({'paid': paid, 'subscription': 'sub_test_send_test'})
    else:
        obj.update(
            {
                'current_period_start': now,
                'current_period_end': now + 30 * 86400,
                'cancel_at_period_end': False,
            }
        )
    return _json(
        {
            'id': f'evt_test{suffix}',
            'object': 'event',
            'type': event,
            'created': now,
            'api_version': '2024-06-20',
            'livemode': live,
            'data': {'object': obj},
        }
    )


def _github_sample(event: str, *, repository: str, branch: str) -> bytes:
    name, _, action = event.partition('.')
    repo = {'full_name': repository, 'name': repository.split('/', 1)[1]}
    sender = {'login': 'maivn-send-test'}
    if name == 'push':
        return _json(
            {
                'ref': f'refs/heads/{branch}',
                'after': '0' * 40,
                'repository': repo,
                'sender': sender,
            }
        )
    if name == 'pull_request':
        item = {
            'number': 1,
            'title': 'Sample pull request from maivn connections send-test',
            'state': 'closed' if action == 'closed' else 'open',
            'merged': False,
            'base': {'ref': branch},
            'head': {'ref': 'send-test'},
            'user': sender,
        }
        return _json(
            {
                'action': action,
                'number': 1,
                'pull_request': item,
                'repository': repo,
                'sender': sender,
            }
        )
    item = {
        'number': 1,
        'title': 'Sample issue from maivn connections send-test',
        'state': 'closed' if action == 'closed' else 'open',
        'labels': [{'name': 'send-test'}] if action == 'labeled' else [],
        'user': sender,
    }
    return _json({'action': action, 'issue': item, 'repository': repo, 'sender': sender})


def _email_sample(options: argparse.Namespace) -> bytes:
    """Build the signed gateway envelope a mail gateway sends for one message."""
    dropzone = cast('str | None', options.dropzone) or ''
    if DROPZONE.fullmatch(dropzone) is None:
        refuse('invalid_dropzone')
    if MAILBOX.fullmatch(options.sender) is None or '..' in options.sender:
        refuse('invalid_sender')
    if len(options.subject) > 200 or any(ord(char) < 32 for char in options.subject):  # noqa: PLR2004 - one short header line.
        refuse('invalid_subject')
    message_id = f'<send-test-{uuid4().hex}@send-test.invalid>'
    mime = EmailMessage(policy=policy.SMTP)
    mime['Message-ID'] = message_id
    mime['From'] = options.sender
    domain = cast('str | None', options.inbox_domain) or ''
    if not domain:
        refuse('inbox_domain_required')
    recipient = f'{dropzone}@{domain}'
    if MAILBOX.fullmatch(recipient) is None or '..' in domain:
        refuse('invalid_inbox_domain')
    mime['To'] = recipient
    mime['Subject'] = options.subject
    mime.set_content('Sample message from maivn connections send-test. No mail was sent.\n')
    return _json(
        {
            'schema_version': '1',
            'message_id': message_id,
            'received_at': datetime.now(UTC).isoformat().replace('+00:00', 'Z'),
            # The gateway vouches for sender authentication; the sample passes.
            'authentication': {
                'spf': 'pass',
                'spf_aligned': True,
                'dkim': 'pass',
                'dkim_aligned': True,
                'dmarc': 'pass',
            },
            'raw_message': base64.b64encode(mime.as_bytes()).decode('ascii'),
        }
    )


def _hmac_hex(secret: bytes, message: bytes) -> str:
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _signer(
    route: str, path: str, event: str, now: int
) -> Callable[[bytes, bytes], dict[str, str]]:
    """Return the headers each receiver verifies, for a given secret and body."""
    stamp = str(now)

    def trigger(secret: bytes, body: bytes) -> dict[str, str]:
        return {
            'X-Webhook-Timestamp': stamp,
            'X-Webhook-Signature': 'v1=' + _hmac_hex(secret, stamp.encode() + b'.' + body),
        }

    def maivn(secret: bytes, body: bytes) -> dict[str, str]:
        signed = b'POST.' + path.encode() + b'.' + stamp.encode() + b'.' + body
        return {
            'X-Maivn-Signature': f't={stamp},v1={_hmac_hex(secret, signed)}',
            'X-Maivn-Event-Type': event,
            'X-Maivn-Delivery-Id': f'send-test-{uuid4().hex}',
        }

    def stripe(secret: bytes, body: bytes) -> dict[str, str]:
        return {
            'Stripe-Signature': f't={stamp},v1={_hmac_hex(secret, stamp.encode() + b"." + body)}'
        }

    def github(secret: bytes, body: bytes) -> dict[str, str]:
        return {
            'X-Hub-Signature-256': 'sha256=' + _hmac_hex(secret, body),
            'X-GitHub-Event': event.partition('.')[0],
            'X-GitHub-Delivery': str(uuid4()),
        }

    def slack(secret: bytes, body: bytes) -> dict[str, str]:
        signed = b'v0:' + stamp.encode() + b':' + body
        return {
            'X-Slack-Request-Timestamp': stamp,
            'X-Slack-Signature': 'v0=' + _hmac_hex(secret, signed),
        }

    def mail(secret: bytes, body: bytes) -> dict[str, str]:
        try:
            envelope: object = json.loads(body)
        except ValueError:
            envelope = {}
        message_id = (
            cast('dict[str, object]', envelope).get('message_id')
            if isinstance(envelope, dict)
            else None
        )
        if not isinstance(message_id, str):
            refuse('email_message_id_missing')
        return {
            'X-Maivn-Email-Message-ID': message_id,
            'X-Maivn-Email-Signature': 'sha256=' + _hmac_hex(secret, body),
        }

    signers = {
        'trigger': trigger,
        'email_inbox': mail,
        'incoming_webhook': maivn,
        'stripe_webhook': stripe,
        'github_app': github,
        'slack_app': slack,
    }
    return signers[route]


def _body(options: argparse.Namespace, route: str, event: str, now: int) -> bytes:
    if options.body_file:
        try:
            body = Path(options.body_file).read_bytes()
        except OSError:
            refuse('body_file_unreadable')
        if not 1 <= len(body) <= MAX_BODY:
            refuse('body_file_size')
        return body
    if route == 'email_inbox':
        return _email_sample(options)
    if route == 'stripe_webhook':
        return _stripe_sample(event, live=options.stripe_mode == 'live', now=now)
    if route == 'github_app':
        if REPOSITORY.fullmatch(options.repository) is None:
            refuse('invalid_repository')
        return _github_sample(event, repository=options.repository, branch=options.branch)
    if route == 'slack_app':
        fields = slack_fields(options)
        return _json(
            {
                'type': 'event_callback',
                'event_id': 'Ev' + uuid4().hex,
                'event_time': now,
                'team_id': fields['slack_team_id'],
                'api_app_id': fields['slack_app_id'],
                'event': {
                    'type': event,
                    'channel': fields['slack_channel_id'],
                    'user': 'UEXAMPLE',
                    'text': 'Sample for review',
                    'ts': f'{now}.000001',
                },
            }
        )
    return _trigger_sample(event)


def _post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, object]]:
    parsed = urlsplit(url)
    connection_type = (
        http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    )
    connection = connection_type(parsed.hostname or '', parsed.port, timeout=TIMEOUT_SECONDS)
    try:
        connection.request(
            'POST', parsed.path, body, {'Content-Type': 'application/json', **headers}
        )
        response = connection.getresponse()
        raw = response.read(4096)
    finally:
        connection.close()
    try:
        answer: object = json.loads(raw)
    except ValueError:
        answer = {}
    # Keep only the receipt flags; never echo arbitrary receiver text.
    fields = cast('dict[str, object]', answer) if isinstance(answer, dict) else {}
    flags: dict[str, object] = {
        key: fields[key] for key in ('duplicate', 'suppressed') if isinstance(fields.get(key), bool)
    }
    return response.status, flags


def run_send_test(args: Sequence[str]) -> None:
    """Sign one sample delivery, post it, and report only the receipt."""
    parser = _parser()
    if not args or args[0] in {'-h', '--help'}:
        parser.print_help()
        return
    options = parser.parse_args(list(args))
    if options.connection_id is not None and options.kind is None:
        parser.error('--kind is required with --connection-id')
    route = 'trigger' if options.trigger_id is not None else cast('str', options.kind)
    identifier = cast('str', options.trigger_id or options.connection_id)
    try:
        origin = safe_origin(cast('str | None', options.base_url) or local_tool_base_url())
        if IDENTIFIER.fullmatch(identifier) is None:
            refuse('invalid_target_id')
        path = (
            f'/v1/triggers/{quote(identifier, safe="")}/invoke'
            if route == 'trigger'
            else f'/v1/connections/{quote(identifier, safe="")}/events'
        )
        event = _event_type(options, route)
        now = int(time.time())
        body = _body(options, route, event, now)
        headers = _signer(route, path, event, now)(_secret(options), body)
        url = f'{origin}{path}'
        status, flags = _post(url, body, headers)
    except (OSError, http.client.HTTPException, SetupRefusalError, EOFError) as error:
        stage = error.stage if isinstance(error, SetupRefusalError) else 'delivery_failed'
        sys.stderr.write(json.dumps({'status': stage}) + '\n')
        raise SystemExit(1) from None
    receipt = {'accepted': 200 <= status < 300, 'http_status': status, 'url': url, **flags}  # noqa: PLR2004 - HTTP success range.
    if not receipt['accepted']:
        sys.stderr.write(json.dumps(receipt, sort_keys=True) + '\n')
        raise SystemExit(1)
    sys.stdout.write(json.dumps(receipt, sort_keys=True) + '\n')
