"""Drive the terminal commands that connect and manage email and other connections.

`maivn connections create` for a forwarding address and a mAIvn inbox, then
`connect-mailbox`, `list`, `status`, `emails`, `folders`, `pause`, `resume` and
`disconnect`. Like the other terminal drivers, the standard library's HTTPS
connection is swapped for one that hands each request to the recording fake API.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
from unittest import mock

from maivn._internal.connection_setup_cli import run_connections
from tests.contract.api_calls.drivers_control import UUID_PROJECT, _routed_through
from tests.contract.api_calls.recording import BASE_URL, FakeApi, Reply

COLLECTION = f'/v1/projects/{UUID_PROJECT}/connections'
DETAIL = f'{COLLECTION}/conn_1'
LOCAL_PART = 'p-' + '0123456789abcdef' * 2
PASSWORD_LINE = json.dumps({'password': 'a-long-test-password'}) + '\n'


def _sign_in(api: FakeApi) -> None:
    api.answer(
        'GET',
        '/v1/auth/csrf',
        Reply(
            json={'csrf_header_name': 'x-csrf-token', 'csrf_token': 'csrf_1'},
            headers={'set-cookie': 'session=human; Path=/; Secure'},
        ),
    )
    api.answer('POST', '/v1/auth/login', Reply(json={'csrf_header_name': 'x-csrf-token'}))
    api.answer('POST', '/v1/auth/logout', Reply(json={'success': True}))


def _saved(**fields: object) -> dict[str, object]:
    return {
        'connection_id': 'conn_1',
        'project_id': UUID_PROJECT,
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


def _methods() -> Reply:
    return Reply(
        json={
            'methods': [
                {'method': method, 'available': True}
                for method in ('inbox', 'forwarding', 'google', 'microsoft')
            ]
        }
    )


async def _run(api: FakeApi, *arguments: str) -> None:
    common = [
        '--base-url',
        BASE_URL,
        '--project-id',
        UUID_PROJECT,
        '--email',
        'developer@example.test',
        '--credentials-stdin',
    ]
    with _routed_through(api, PASSWORD_LINE):
        await asyncio.to_thread(run_connections, [arguments[0], *common, *arguments[1:]])


async def email_connection_create_cli(api: FakeApi) -> None:
    """Create a forwarding address and a mAIvn inbox that mAIvn receives for."""
    _sign_in(api)
    api.answer('GET', f'{COLLECTION}/email/methods', _methods())
    for kind in ('email_forwarding', 'email_inbox'):
        api.answer(
            'POST',
            COLLECTION,
            Reply(
                status=201,
                json={
                    'connection': _saved(
                        setup_kind=kind,
                        dropzone_local_part=LOCAL_PART,
                        email_address=f'{LOCAL_PART}@inbound.example.test',
                    ),
                    'callback_path': '/v1/connections/conn_1/events'
                    if kind == 'email_inbox'
                    else None,
                    'one_time_secret': None,
                },
            ),
        )
        delivery = ['--delivery', 'platform'] if kind == 'email_inbox' else []
        await _run(api, 'create', '--name', 'Support', '--kind', kind, *delivery)


async def email_connection_manage_cli(api: FakeApi) -> None:
    """List, read, pause, resume and disconnect connections; list mailbox folders."""
    _sign_in(api)
    api.answer('GET', COLLECTION, Reply(json={'items': [_saved()]}))
    api.answer('GET', DETAIL, Reply(json={'connection': _saved()}))
    api.answer(
        'GET',
        f'{DETAIL}/email-status',
        Reply(
            json={
                'method': 'google',
                'address': 'me@example.test',
                'state': 'active',
                'last_received_at': None,
                'needs_reconnect': False,
                'setup_messages': None,
                'health': 'receiving',
                'last_synced_at': None,
            }
        ),
    )
    api.answer(
        'GET',
        f'{DETAIL}/email-deliveries',
        Reply(
            json={
                'items': [
                    {
                        'received_at': '2026-12-18T10:00:00Z',
                        'outcome': 'accepted',
                        'reason': None,
                        'fire_count': 1,
                        'waiting_fire_count': 0,
                        'not_started_fire_count': 0,
                    }
                ]
            }
        ),
    )
    api.answer(
        'GET', f'{DETAIL}/mail-folders', Reply(json={'folders': [{'id': 'INBOX', 'name': 'Inbox'}]})
    )
    api.answer(
        'PATCH',
        DETAIL,
        Reply(json={'connection': _saved(status='paused')}),
        Reply(json={'connection': _saved()}),
    )
    api.answer('DELETE', DETAIL, Reply(json={'connection': _saved(status='revoked')}))
    await _run(api, 'list')
    for operation in ('status', 'emails', 'folders', 'pause', 'resume'):
        await _run(api, operation, '--connection-id', 'conn_1')
    await _run(api, 'disconnect', '--connection-id', 'conn_1', '--yes')


async def email_connect_mailbox_cli(api: FakeApi) -> None:
    """Check the method, note the connections, and wait for the new mailbox."""
    _sign_in(api)
    api.answer('GET', f'{COLLECTION}/email/methods', _methods())
    api.answer(
        'GET',
        COLLECTION,
        Reply(json={'items': []}),
        Reply(json={'items': [_saved(connection_id='conn_2')]}),
    )
    with (
        mock.patch('maivn._internal.email_mailbox_cli._sleep', return_value=None),
        mock.patch('maivn._internal.email_mailbox_cli._clock', return_value=0.0),
    ):
        await _run(api, 'connect-mailbox', '--provider', 'google')


DRIVERS = (
    email_connection_create_cli,
    email_connection_manage_cli,
    email_connect_mailbox_cli,
)
