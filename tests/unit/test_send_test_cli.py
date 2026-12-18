"""`maivn connections send-test`: sign one sample delivery and post it to a platform receiver."""

from __future__ import annotations

import base64
import email
import hashlib
import hmac
import io
import json
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from maivn import cli

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

SECRET = 'send-test-secret-DO-NOT-PRINT-0123456789'  # noqa: S105 - Synthetic secret.
CONNECTION = 'conn_send_test'
FIRST_REFUSAL = 300
USAGE_EXIT = 2
TRIGGER = 'trg_send_test'


@contextmanager
def receiver(status: int = 202) -> Generator[tuple[str, list[dict[str, Any]]]]:
    """Record every POST exactly as received and answer with a fixed status."""
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib override.
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length)
            headers = {key.lower(): value for key, value in self.headers.items()}
            requests.append({'path': self.path, 'headers': headers, 'body': raw})
            encoded = json.dumps(
                {'accepted': status < FIRST_REFUSAL, 'detail': SECRET}
                if status >= FIRST_REFUSAL
                else {'accepted': True}
            ).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _run(monkeypatch: pytest.MonkeyPatch, *args: str, stdin: str = '') -> None:
    monkeypatch.setattr('sys.stdin', io.StringIO(stdin))
    monkeypatch.setattr('sys.argv', ['maivn', 'connections', 'send-test', *args])
    cli.main()


def _hex(message: bytes) -> str:
    return hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()


def _receipt(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    return json.loads(captured.out.strip().splitlines()[-1])


def test_trigger_delivery_carries_the_v1_signature_on_webhook_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The secret file `maivn connections webhook-secret` writes signs timestamp.body."""
    secret_file = tmp_path / 'billing-events.json'
    secret_file.write_text(json.dumps({'one_time_secret': SECRET}), encoding='utf-8')
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--secret-file',
            str(secret_file),
        )
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--secret-file',
            str(secret_file),
        )

    first, second = requests
    assert first['path'] == f'/v1/triggers/{TRIGGER}/invoke'
    timestamp = first['headers']['x-webhook-timestamp']
    assert timestamp.isdigit()
    assert first['headers']['x-webhook-signature'] == 'v1=' + _hex(
        timestamp.encode() + b'.' + first['body']
    )
    assert first['headers']['content-type'] == 'application/json'
    body = json.loads(first['body'])
    assert body['event_type'] == 'maivn.test'
    # Each run is a new event, so a second send-test fires again instead of deduplicating.
    assert body['event_id'] != json.loads(second['body'])['event_id']
    assert _receipt(capsys) == {
        'accepted': True,
        'http_status': 202,
        'url': f'{origin}/v1/triggers/{TRIGGER}/invoke',
    }


def test_incoming_webhook_uses_the_platform_hmac_over_method_path_timestamp_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An incoming_webhook connection verifies X-Maivn-Signature and reads the event type."""
    monkeypatch.setenv('SEND_TEST_SECRET', SECRET)
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'incoming_webhook',
            '--event',
            'order.created',
            '--secret-env',
            'SEND_TEST_SECRET',
        )

    (request,) = requests
    path = f'/v1/connections/{CONNECTION}/events'
    assert request['path'] == path
    header = request['headers']['x-maivn-signature']
    timestamp = header.split(',')[0].removeprefix('t=')
    signed = b'POST.' + path.encode() + b'.' + timestamp.encode() + b'.' + request['body']
    assert header == f't={timestamp},v1={_hex(signed)}'
    assert request['headers']['x-maivn-event-type'] == 'order.created'
    assert request['headers']['x-maivn-delivery-id']
    assert json.loads(request['body'])['event_type'] == 'order.created'
    assert _receipt(capsys)['accepted'] is True


def test_slack_sample_requires_the_connection_route(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Do not report a successful sample for a made-up team, app and channel."""
    with receiver() as (origin, requests), pytest.raises(SystemExit):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'slack_app',
            stdin=SECRET + '\n',
        )
    assert requests == []
    assert _refusal(capsys) == 'slack_team_app_and_channel_ids_required'


def test_slack_delivery_signs_the_actual_event_callback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same bytes verified by the receiver identify a distinct test delivery."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'slack_app',
            '--slack-team-id',
            'T123',
            '--slack-app-id',
            'A456',
            '--slack-channel-id',
            'C789',
            stdin=SECRET + '\n',
        )
    (request,) = requests
    headers = request['headers']
    stamp = headers['x-slack-request-timestamp'].encode()
    assert headers['x-slack-signature'] == 'v0=' + _hex(b'v0:' + stamp + b':' + request['body'])
    payload = json.loads(request['body'])
    assert payload['type'] == 'event_callback'
    assert payload['team_id'] == 'T123'
    assert payload['api_app_id'] == 'A456'
    assert payload['event']['channel'] == 'C789'
    assert payload['event']['type'] == 'app_mention'
    assert payload['event_id'].startswith('Ev')
    assert _receipt(capsys)['accepted'] is True


@pytest.mark.parametrize(('mode', 'livemode'), [('test', False), ('live', True)])
def test_stripe_delivery_is_a_signed_event_in_the_connection_mode(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    livemode: bool,  # noqa: FBT001 - pytest parameter.
) -> None:
    """Stripe-Signature signs t.body; the event shape is what a Stripe connection projects."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'stripe_webhook',
            '--stripe-mode',
            mode,
            stdin=SECRET + '\n',
        )

    (request,) = requests
    header = request['headers']['stripe-signature']
    timestamp = header.split(',')[0].removeprefix('t=')
    assert header == f't={timestamp},v1={_hex(timestamp.encode() + b"." + request["body"])}'
    event = json.loads(request['body'])
    assert event['object'] == 'event'
    assert event['type'] == 'payment_intent.succeeded'
    assert event['id'].startswith('evt_')
    assert event['livemode'] is livemode
    assert 'api_version' in event
    assert event['data']['object']['object'] == 'payment_intent'
    assert event['data']['object']['status'] == 'succeeded'
    assert _receipt(capsys)['accepted'] is True


def test_github_delivery_matches_repository_and_branch_selectors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """X-Hub-Signature-256 signs the body; the event and delivery headers are present."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'github_app',
            '--event',
            'pull_request.opened',
            '--repository',
            'acme/widgets',
            '--branch',
            'release',
            stdin=SECRET + '\n',
        )

    (request,) = requests
    assert request['headers']['x-hub-signature-256'] == 'sha256=' + _hex(request['body'])
    assert request['headers']['x-github-event'] == 'pull_request'
    assert request['headers']['x-github-delivery']
    payload = json.loads(request['body'])
    assert payload['action'] == 'opened'
    assert payload['repository']['full_name'] == 'acme/widgets'
    assert payload['pull_request']['base']['ref'] == 'release'
    assert _receipt(capsys)['accepted'] is True


def test_body_file_replays_saved_bytes_with_a_fresh_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A captured delivery is resent byte for byte, so the receiver can show it as a duplicate."""
    saved = tmp_path / 'delivery.json'
    saved.write_bytes(b'{"event_id": "evt-fixed", "data": {"n": 1}}')
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--body-file',
            str(saved),
            stdin=SECRET + '\n',
        )

    (request,) = requests
    assert request['body'] == saved.read_bytes()
    timestamp = request['headers']['x-webhook-timestamp']
    assert request['headers']['x-webhook-signature'] == 'v1=' + _hex(
        timestamp.encode() + b'.' + request['body']
    )
    assert _receipt(capsys)['accepted'] is True


def test_refusal_reports_only_the_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused delivery exits 1 and never echoes the receiver's body or the secret."""
    with receiver(status=404) as (origin, _), pytest.raises(SystemExit) as exited:
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            stdin=SECRET + '\n',
        )

    assert exited.value.code == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert json.loads(captured.err.strip().splitlines()[0]) == {
        'accepted': False,
        'http_status': 404,
        'url': f'{origin}/v1/triggers/{TRIGGER}/invoke',
    }


def test_plain_http_to_another_machine_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only HTTPS, or HTTP on this machine, may carry a signed delivery."""
    with pytest.raises(SystemExit) as exited:
        _run(
            monkeypatch,
            '--base-url',
            'http://api.example.test',
            '--trigger-id',
            TRIGGER,
            stdin=SECRET + '\n',
        )

    assert exited.value.code == 1
    assert 'invalid_platform_origin' in capsys.readouterr().err


def test_a_connection_needs_its_kind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The signing scheme follows the connection kind, so it must be named."""
    with pytest.raises(SystemExit) as exited:
        _run(monkeypatch, '--connection-id', CONNECTION, stdin=SECRET + '\n')

    assert exited.value.code == USAGE_EXIT
    assert SECRET not in capsys.readouterr().err


def test_connections_help_names_send_test(capsys: pytest.CaptureFixture[str]) -> None:
    """`maivn connections --help` points to the new operation."""
    argv = sys.argv
    sys.argv = ['maivn', 'connections', '--help']
    try:
        cli.main()
    finally:
        sys.argv = argv
    assert 'maivn connections send-test' in capsys.readouterr().out


def test_email_delivery_is_a_signed_gateway_envelope_for_the_inbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An email_inbox connection gets the signed gateway envelope a mail gateway sends."""
    dropzone = 'p-' + '0123456789abcdef' * 2
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'email_inbox',
            '--dropzone',
            dropzone,
            '--inbox-domain',
            'inbound.example.org',
            '--sender',
            'alerts@example.com',
            '--subject',
            'Disk almost full',
            stdin=SECRET + '\n',
        )

    (request,) = requests
    assert request['path'] == f'/v1/connections/{CONNECTION}/events'
    assert request['headers']['x-maivn-email-signature'] == 'sha256=' + _hex(request['body'])
    envelope = json.loads(request['body'])
    assert request['headers']['x-maivn-email-message-id'] == envelope['message_id']
    assert envelope['schema_version'] == '1'
    assert envelope['authentication']['dmarc'] == 'pass'
    message = email.message_from_bytes(base64.b64decode(envelope['raw_message']))
    assert message['From'] == 'alerts@example.com'
    assert message['To'] == dropzone + '@inbound.example.org'
    assert message['Subject'] == 'Disk almost full'
    assert message['Message-ID'] == envelope['message_id']
    assert _receipt(capsys)['accepted'] is True


def test_email_needs_the_inbox_dropzone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The inbox identity is part of the signed message, so it must be given."""
    with pytest.raises(SystemExit) as exited:
        _run(
            monkeypatch,
            '--connection-id',
            CONNECTION,
            '--kind',
            'email_inbox',
            stdin=SECRET + '\n',
        )

    assert exited.value.code == 1
    assert 'invalid_dropzone' in capsys.readouterr().err


def _refusal(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    return json.loads(captured.err.strip().splitlines()[-1])['status']


DROPZONE = 'p-' + '0' * 32
EMAIL_INBOX = ('--connection-id', CONNECTION, '--kind', 'email_inbox', '--dropzone', DROPZONE)


@pytest.mark.parametrize(
    ('args', 'stage'),
    [
        (('--trigger-id', 'not a valid id!'), 'invalid_target_id'),
        (('--trigger-id', TRIGGER, '--event', 'Not.Lowercase'), 'invalid_event_type'),
        (
            ('--connection-id', CONNECTION, '--kind', 'stripe_webhook', '--event', 'charge.made'),
            'unsupported_stripe_event',
        ),
        (
            ('--connection-id', CONNECTION, '--kind', 'github_app', '--event', 'issues.deleted'),
            'unsupported_github_event',
        ),
        (
            ('--connection-id', CONNECTION, '--kind', 'github_app', '--repository', 'no-slash'),
            'invalid_repository',
        ),
        (EMAIL_INBOX, 'inbox_domain_required'),
        ((*EMAIL_INBOX, '--inbox-domain', 'a..invalid'), 'invalid_inbox_domain'),
        ((*EMAIL_INBOX, '--sender', 'a..b@example.com'), 'invalid_sender'),
        ((*EMAIL_INBOX, '--subject', 'line one\nline two'), 'invalid_subject'),
    ],
)
def test_invalid_targets_and_samples_are_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    stage: str,
) -> None:
    """Each malformed id, event or sample field names its own refusal and sends nothing."""
    with receiver() as (origin, requests), pytest.raises(SystemExit) as exited:
        _run(monkeypatch, '--base-url', origin, *args, stdin=SECRET + '\n')

    assert exited.value.code == 1
    assert requests == []
    assert _refusal(capsys) == stage


@pytest.mark.parametrize(
    ('content', 'stage'),
    [
        (None, 'secret_file_unreadable'),
        ('not json', 'secret_file_unreadable'),
        ('["one_time_secret"]', 'signing_secret_missing'),
        ('{"one_time_secret": ""}', 'signing_secret_missing'),
    ],
)
def test_unusable_secret_file_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
    stage: str,
) -> None:
    """A missing, malformed or empty secret file never produces a signed delivery."""
    secret_file = tmp_path / 'secret.json'
    if content is not None:
        secret_file.write_text(content, encoding='utf-8')
    with receiver() as (origin, requests), pytest.raises(SystemExit) as exited:
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--secret-file',
            str(secret_file),
        )

    assert exited.value.code == 1
    assert requests == []
    assert _refusal(capsys) == stage


def test_unset_secret_env_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Naming an environment variable that is not set is a missing secret."""
    monkeypatch.delenv('SEND_TEST_SECRET_UNSET', raising=False)
    with receiver() as (origin, requests), pytest.raises(SystemExit):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--secret-env',
            'SEND_TEST_SECRET_UNSET',
        )

    assert requests == []
    assert _refusal(capsys) == 'signing_secret_missing'


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_terminal_reads_the_secret_from_a_private_prompt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On a terminal the secret comes from getpass, never an echoed stdin line."""
    prompts: list[str] = []

    def fake_getpass(prompt: str = '') -> str:
        prompts.append(prompt)
        return SECRET

    monkeypatch.setattr('getpass.getpass', fake_getpass)
    monkeypatch.setattr('sys.stdin', _Terminal())
    with receiver() as (origin, requests):
        monkeypatch.setattr(
            'sys.argv',
            ['maivn', 'connections', 'send-test', '--base-url', origin, '--trigger-id', TRIGGER],
        )
        cli.main()

    assert prompts == ['Signing secret (private): ']
    (request,) = requests
    timestamp = request['headers']['x-webhook-timestamp']
    assert request['headers']['x-webhook-signature'] == 'v1=' + _hex(
        timestamp.encode() + b'.' + request['body']
    )
    assert _receipt(capsys)['accepted'] is True


@pytest.mark.parametrize(
    ('event', 'kind', 'status', 'paid'),
    [
        ('invoice.paid', 'invoice', 'paid', True),
        ('invoice.payment_failed', 'invoice', 'open', False),
        ('customer.subscription.deleted', 'subscription', 'canceled', None),
    ],
)
def test_stripe_invoice_and_subscription_samples_have_their_object_shape(  # noqa: PLR0913 - pytest parameters.
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
    kind: str,
    status: str,
    paid: bool | None,  # noqa: FBT001 - pytest parameter.
) -> None:
    """Invoices carry paid amounts; subscriptions carry their billing period."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'stripe_webhook',
            '--event',
            event,
            stdin=SECRET + '\n',
        )

    (request,) = requests
    payload = json.loads(request['body'])
    obj = payload['data']['object']
    assert payload['type'] == event
    assert obj['object'] == kind
    assert obj['status'] == status
    if kind == 'invoice':
        assert obj['paid'] is paid
        assert obj['amount_paid'] == (1000 if paid else 0)
        assert obj['id'].startswith('in_')
    else:
        assert obj['id'].startswith('sub_')
        assert obj['current_period_end'] - obj['current_period_start'] == 30 * 86400
        assert obj['cancel_at_period_end'] is False
    assert _receipt(capsys)['accepted'] is True


def test_github_push_names_the_pushed_branch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A push sample has a ref for the branch and no action."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'github_app',
            '--event',
            'push',
            '--branch',
            'release',
            stdin=SECRET + '\n',
        )

    (request,) = requests
    assert request['headers']['x-github-event'] == 'push'
    payload = json.loads(request['body'])
    assert payload['ref'] == 'refs/heads/release'
    assert 'action' not in payload
    assert payload['repository']['name'] == 'repository'
    assert _receipt(capsys)['accepted'] is True


@pytest.mark.parametrize(
    ('action', 'state', 'labels'), [('labeled', 'open', 1), ('closed', 'closed', 0)]
)
def test_github_issue_samples_follow_the_action(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    state: str,
    labels: int,
) -> None:
    """An issues event carries an issue whose state and labels match the action."""
    with receiver() as (origin, requests):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'github_app',
            '--event',
            f'issues.{action}',
            stdin=SECRET + '\n',
        )

    (request,) = requests
    assert request['headers']['x-github-event'] == 'issues'
    payload = json.loads(request['body'])
    assert payload['action'] == action
    assert payload['issue']['state'] == state
    assert len(payload['issue']['labels']) == labels
    assert 'pull_request' not in payload
    assert _receipt(capsys)['accepted'] is True


@pytest.mark.parametrize(
    ('content', 'stage'),
    [(None, 'body_file_unreadable'), (b'', 'body_file_size')],
)
def test_unusable_body_file_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: bytes | None,
    stage: str,
) -> None:
    """A missing or empty saved body is refused rather than sent."""
    saved = tmp_path / 'delivery.json'
    if content is not None:
        saved.write_bytes(content)
    with receiver() as (origin, requests), pytest.raises(SystemExit):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--trigger-id',
            TRIGGER,
            '--body-file',
            str(saved),
            stdin=SECRET + '\n',
        )

    assert requests == []
    assert _refusal(capsys) == stage


@pytest.mark.parametrize('content', [b'not json', b'{"schema_version": "1"}'])
def test_email_replay_needs_a_message_id_in_the_saved_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: bytes,
) -> None:
    """The email signature header names the message id, so a body without one is refused."""
    saved = tmp_path / 'envelope.json'
    saved.write_bytes(content)
    with receiver() as (origin, requests), pytest.raises(SystemExit):
        _run(
            monkeypatch,
            '--base-url',
            origin,
            '--connection-id',
            CONNECTION,
            '--kind',
            'email_inbox',
            '--body-file',
            str(saved),
            stdin=SECRET + '\n',
        )

    assert requests == []
    assert _refusal(capsys) == 'email_message_id_missing'


def test_bare_send_test_prints_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no arguments the command explains itself instead of failing."""
    _run(monkeypatch)

    assert 'maivn connections send-test' in capsys.readouterr().out
