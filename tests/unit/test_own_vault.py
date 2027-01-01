"""Documents whose originals stay in the customer's own vault, against the real vault."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import PurePath
from threading import Barrier
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from maivn_contracts.jobs import HostedJobOptions
from pydantic import AnyUrl, TypeAdapter

from maivn import Agent, Client, ClientConfig, LocalVaultConfig, RunOptions, VaultSetupError
from maivn._internal import own_vault
from maivn._internal.compat.mcp import MCPServer
from maivn._internal.compat.privacy import PIIWhitelist, PIIWhitelistEntry
from maivn._internal.decisions.models import DecisionChoice, DecisionRequest
from maivn._internal.decisions.platform import PlatformDecisions
from maivn._internal.errors import MaivnHTTPError
from maivn._internal.own_vault import DocumentNotInVaultError, current_run_documents
from maivn._internal.resources import ResourceScopeRequest, ResourceUploadOptions
from maivn.files import GeneratedFile
from maivn.messages import PrivateData, RedactedMessage
from tests.unit.test_own_generated_lifecycle import _Plane

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

JsonObject = dict[str, Any]

_NAME = 'Ada Lovelace'
_ORIGINAL = b'Invoice for Ada Lovelace, 12500 EUR'
_SESSION = 'ses-docs'
_KEY = b'k' * 32


def _token(key: str) -> str:
    return '{_{' + key + '}_}'


class _Platform:
    """The platform as far as the SDK sees it. It remembers all it was sent."""

    def __init__(self) -> None:
        self.location: str | None = 'own_vault'
        self.project = 'project-1'
        self.requests: list[tuple[str, str, JsonObject]] = []
        self.stored: dict[str, JsonObject] = {}
        self.deleted = 0
        self.held = False
        self.events: list[tuple[str, JsonObject]] = []
        self.fail: dict[str, list[httpx.Response]] = {}

    def paths(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.requests]

    def bodies(self, path: str) -> list[JsonObject]:
        return [body for _, seen, body in self.requests if seen == path]

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901, PLR0911
        path = request.url.path
        body = cast('JsonObject', json.loads(request.content)) if request.content else {}
        self.requests.append((request.method, path, body))
        if self.fail.get(path):
            return self.fail[path].pop(0)
        if path == '/v1/resources/own-vault/location':
            return httpx.Response(
                HTTPStatus.OK,
                json={
                    'project_id': self.project,
                    'organization_id': 'org-1',
                    'custody_mode': 'managed',
                    'location': self.location,
                },
            )
        if path == '/v1/resources/own-vault/prepare':
            return httpx.Response(HTTPStatus.OK, json=self.prepare(body))
        if path == '/v1/resources/own-vault/publish':
            resource_id = body['publication']
            if resource_id.rsplit('-', 1)[1] != str(self.deleted):
                code = 'private_document_deleted_meanwhile'
                return httpx.Response(HTTPStatus.CONFLICT, json={'detail': 'x', 'code': code})
            self.stored[resource_id] = _record(resource_id)
            return httpx.Response(HTTPStatus.OK, json=self.stored[resource_id])
        if path == '/v1/resources' and request.method == 'POST':
            return httpx.Response(HTTPStatus.OK, json=_record('usual'))
        if request.method == 'GET' and path.startswith('/v1/resources/resource-private-'):
            return self.read_document(path)
        if request.method == 'DELETE' and self.held:
            return httpx.Response(HTTPStatus.OK, json={'success': True, 'pending': True})
        if request.method == 'DELETE':
            if self.stored.pop(path.rsplit('/', 1)[1], None) is not None:
                self.deleted += 1
            return httpx.Response(HTTPStatus.OK, json={'success': True})
        if path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': _SESSION, 'stream_position': 0}
            )
        if path.endswith('/events'):
            return self.stream()
        return httpx.Response(
            HTTPStatus.OK,
            json={'thread_id': 'thread', 'session_id': _SESSION, 'stream_position': 0},
        )

    def read_document(self, path: str) -> httpx.Response:
        live = self.stored.get(path.rsplit('/', 1)[1])
        if live is None:
            return httpx.Response(HTTPStatus.NOT_FOUND, json={'detail': 'gone'})
        return httpx.Response(HTTPStatus.OK, json=live)

    def prepare(self, body: JsonObject) -> JsonObject:
        original = base64.b64decode(body['content_base64'])
        key_space = key_space_of(original)
        resource_id = f'resource-private-{key_space}-{self.deleted}'
        values = {f'pii_{key_space}_person_1': _NAME, f'pii_{key_space}_amount_1': '12500'}
        text = original.decode()
        for key, value in values.items():
            text = text.replace(value, _token(key))
        return {
            'resource_id': resource_id,
            'key_space': key_space,
            'media_type': 'text/plain',
            'content_base64': base64.b64encode(text.encode()).decode(),
            'values_base64': base64.b64encode(json.dumps(values).encode()).decode(),
            'publication': resource_id,
            'existing': self.stored.get(resource_id),
        }

    def stream(self) -> httpx.Response:
        frames: list[str] = []
        for position, (kind, payload) in enumerate(self.events, start=1):
            event = {
                'event_id': f'evt-{position}',
                'ordinal': f'ord-{position}',
                'type': kind,
                'session_id': _SESSION,
                'root_event_id': 'evt-root',
                'payload': payload,
                'ts': '2026-07-04T12:00:00Z',
            }
            frames.append(f'id: {position}\nevent: {kind}\ndata: {json.dumps(event)}\n\n')
        return httpx.Response(
            HTTPStatus.OK,
            headers={'content-type': 'text/event-stream'},
            content=''.join(frames),
        )

    def outcomes(self) -> list[JsonObject]:
        batches = self.bodies(f'/v1/sessions/{_SESSION}/tools/results')
        return [outcome for batch in batches for outcome in batch['outcomes']]


def key_space_of(original: bytes) -> str:
    """Derive a document's key space the way the platform does: from the original."""
    return 'doc' + hashlib.sha256(original).hexdigest()[:16]


_PERSON = _token(f'pii_{key_space_of(_ORIGINAL)}_person_1')
_AMOUNT = _token(f'pii_{key_space_of(_ORIGINAL)}_amount_1')


def _location(location: str | None) -> httpx.Response:
    return httpx.Response(
        HTTPStatus.OK,
        json={
            'project_id': 'project-1',
            'organization_id': 'org-1',
            'custody_mode': 'managed',
            'location': location,
        },
    )


def _record(resource_id: str) -> JsonObject:
    return {
        'memory_id': resource_id,
        'resource_id': resource_id,
        'resource_thread_id': 'rth-0123456789abcdef0123456789abcdef',
        'scope': {
            'project_id': 'project-1',
            'organization_id': 'org-1',
            'agent_id': None,
            'swarm_id': None,
            'sharing_scope': 'project',
        },
        'name': 'invoice.txt',
        'description': None,
        'media_type': 'text/plain',
        'content_hash': '0' * 64,
        'size_bytes': 5,
        'status': 'registered',
        'processing_status': 'pending',
        'tags': [],
        'metadata': {},
        'binding_type': 'portal',
        'deduplicated': False,
        'created_at': '2026-07-13T12:00:00Z',
        'updated_at': '2026-07-13T12:00:00Z',
    }


def _start(tool: str, arguments: JsonObject, call_id: str = 'call-1') -> tuple[str, JsonObject]:
    return (
        'system_tool_start',
        {
            'tool_name': tool,
            'tool_call': {
                'call_id': call_id,
                'spec_ref': {'tool_id': tool, 'namespace': 'sdk', 'version': 'v1'},
                'arguments': arguments,
                'lineage': {'session_id': _SESSION, 'invocation_id': 'inv-1'},
            },
        },
    )


def _final(content: str) -> tuple[str, JsonObject]:
    return (
        'final',
        {
            'message': {
                'message_id': 'msg-final',
                'role': 'assistant',
                'content': content,
                'ts': '2026-07-04T12:00:00Z',
            },
            'usage': {},
            'tool_calls': {'count': 0, 'names': []},
        },
    )


@pytest.fixture
def platform() -> _Platform:
    """Return one platform whose project keeps documents in the customer's vault."""
    return _Platform()


@pytest.fixture
def new_client(platform: _Platform, tmp_path: Path) -> Callable[..., Client]:
    """Make clients that share the platform and the customer's folder and key."""

    def make(**overrides: Any) -> Client:
        settings: dict[str, Any] = {
            'private_data_store': None,
            'local_vault': LocalVaultConfig(tmp_path / 'documents', lambda: _KEY),
            **overrides,
        }
        return Client(
            config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
            transport=httpx.MockTransport(platform.handle),
            **settings,
        )

    return make


def _upload(client: Client, *, user: str | None = None, shared: bool = False) -> str:
    resources = client.resources if user is None else client.resources.for_user(user)
    return resources.upload(
        _ORIGINAL,
        media_type='text/plain',
        name='invoice.txt',
        options=ResourceUploadOptions(scope=ResourceScopeRequest(shared=shared)),
    ).resource_id


def test_upload_seals_before_it_publishes_and_opens_the_exact_original(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """The original comes back from the folder in another process, and is not in plain text."""
    resource_id = _upload(new_client())

    assert platform.paths() == [
        ('GET', '/v1/resources/own-vault/location'),
        ('POST', '/v1/resources/own-vault/prepare'),
        ('POST', '/v1/resources/own-vault/publish'),
    ]
    published = platform.bodies('/v1/resources/own-vault/publish')[0]
    assert _NAME.encode() not in base64.b64decode(published['content_base64'])
    assert new_client().resources.open_original(resource_id) == _ORIGINAL
    for file in (tmp_path / 'documents').rglob('*'):
        if file.is_file():
            assert _NAME.encode() not in file.read_bytes()


def test_nothing_is_sent_without_a_key_the_customer_can_back_up(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """The error says how to set a folder and a key."""
    for config in (None, LocalVaultConfig(tmp_path)):
        with pytest.raises(VaultSetupError, match=r'MAIVN_VAULT_KEY.*Nothing was uploaded'):
            _upload(new_client(local_vault=config))
    assert {path for _, path in platform.paths()} == {'/v1/resources/own-vault/location'}


def test_a_folder_or_key_that_does_not_work_stops_before_anything_is_sent(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """A relative folder, a wrong key length and another key are all refused."""
    _upload(new_client())
    platform.requests.clear()
    for config in (
        LocalVaultConfig('relative', lambda: _KEY),
        LocalVaultConfig(tmp_path / 'documents', lambda: b'short'),
        LocalVaultConfig(tmp_path / 'documents', lambda: b'x' * 32),
    ):
        with pytest.raises(VaultSetupError, match='Nothing was uploaded'):
            _upload(new_client(local_vault=config))
    assert {path for _, path in platform.paths()} == {'/v1/resources/own-vault/location'}


@pytest.mark.parametrize('location', [None, 'hosted_vault'])
def test_other_projects_use_the_usual_upload(
    platform: _Platform, new_client: Callable[..., Client], location: str | None
) -> None:
    """No folder or key is needed there."""
    platform.location = location
    assert _upload(new_client(local_vault=None)) == 'usual'


def test_an_unreadable_location_is_never_taken_as_permission(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The original stays here when the platform can't say where documents go."""
    platform.fail['/v1/resources/own-vault/location'] = [
        httpx.Response(503, json={'detail': 'x', 'code': 'resource_policy_unavailable'})
    ]
    with pytest.raises(MaivnHTTPError):
        _upload(new_client())
    assert platform.paths() == [('GET', '/v1/resources/own-vault/location')]


def test_a_changed_location_is_followed_in_both_directions(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """A long-running client asks again when it is refused."""
    client = new_client()
    platform.location = 'hosted_vault'
    assert _upload(client) == 'usual'
    platform.location = 'own_vault'
    platform.fail['/v1/resources'] = [
        httpx.Response(409, json={'detail': 'x', 'code': 'private_documents_in_own_vault'})
    ]
    assert _upload(client).startswith('resource-private-doc')
    platform.fail['/v1/resources/own-vault/prepare'] = [
        httpx.Response(403, json={'detail': 'x', 'code': 'private_documents_not_in_own_vault'})
    ]
    platform.location = 'hosted_vault'
    platform.requests.clear()
    with pytest.raises(MaivnHTTPError):
        _upload(client)
    # Meant for the customer's own vault, so only a new upload goes the other way.
    assert platform.bodies('/v1/resources') == []
    assert _upload(client) == 'usual'


@pytest.mark.parametrize('step', ['prepare', 'publish'])
def test_a_refusal_about_the_location_never_sends_the_file_again(
    platform: _Platform, new_client: Callable[..., Client], step: str
) -> None:
    """Nobody has chosen, or the choice changed after the original was sealed here."""
    code = {
        'prepare': 'private_document_location_not_chosen',
        'publish': 'private_documents_not_in_own_vault',
    }[step]
    platform.fail[f'/v1/resources/own-vault/{step}'] = [
        httpx.Response(403, json={'detail': 'x', 'code': code})
    ]
    client = new_client()
    with pytest.raises(MaivnHTTPError):
        _upload(client)
    assert platform.bodies('/v1/resources') == []
    platform.location = 'hosted_vault'
    assert _upload(client) == 'usual'


def test_documents_stay_usable_after_the_project_changes_its_setting(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Only new uploads follow the new choice."""
    resource_id = _upload(new_client())
    platform.location = 'hosted_vault'
    client = new_client()
    platform.events = [_final(_PERSON)]
    assert Agent(name='clerk', client=client).invoke('go').response == _NAME
    assert client.resources.open_original(resource_id) == _ORIGINAL
    client.resources.delete(resource_id)
    with pytest.raises(DocumentNotInVaultError):
        client.resources.open_original(resource_id)


def test_a_failed_publish_repeats_the_same_publication(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The original is sent once, and the wait the platform asks for is kept."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(own_vault, '_sleep', sleep)
    platform.fail['/v1/resources/own-vault/publish'] = [
        httpx.Response(503, json={'detail': 'x'}),
        httpx.Response(429, json={'detail': 'x', 'code': 'rate_limited', 'retry_after': 7}),
    ]
    _upload(new_client())
    assert waits == [1, 7]
    assert len(platform.bodies('/v1/resources/own-vault/prepare')) == 1
    publications = platform.bodies('/v1/resources/own-vault/publish')
    assert publications[0] == publications[1] == publications[2]


@pytest.mark.parametrize('receipt_lost', [False, True], ids=['explicit-refusal', 'lost-receipt'])
def test_a_failed_publication_retains_only_uncertain_originals(
    platform: _Platform,
    new_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    receipt_lost: bool,
) -> None:
    """A first definitive location refusal has no claim on a new isolated record."""
    publish_path = '/v1/resources/own-vault/publish'
    expected: type[Exception]
    if receipt_lost:
        handle = platform.handle

        def lose_receipt(request: httpx.Request) -> httpx.Response:
            response = handle(request)
            if request.url.path == publish_path:
                message = 'synthetic lost publication response'
                raise httpx.ReadTimeout(message)
            return response

        monkeypatch.setattr(platform, 'handle', lose_receipt)
        monkeypatch.setattr(own_vault, '_sleep', AsyncMock())
        expected = httpx.ReadTimeout
    else:
        platform.fail[publish_path] = [
            httpx.Response(403, json={'code': 'private_documents_not_in_own_vault', 'detail': 'x'})
        ]
        expected = MaivnHTTPError

    client = new_client()
    with pytest.raises(expected):
        _upload(client)

    publications = platform.bodies(publish_path)
    resource_id = publications[0]['publication']
    assert all(body == publications[0] for body in publications)
    assert len(platform.bodies('/v1/resources/own-vault/prepare')) == 1
    assert (resource_id in platform.stored) == receipt_lost
    if receipt_lost:
        assert client.resources.open_original(resource_id) == _ORIGINAL
        assert 'Its original remains encrypted in your vault' in caplog.text
    else:
        with pytest.raises(DocumentNotInVaultError):
            client.resources.open_original(resource_id)
        assert 'Its original remains encrypted in your vault' not in caplog.text
    assert _NAME not in caplog.text


def test_a_rejected_duplicate_never_removes_the_other_upload(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two folders may share an identity. A refusal affects only the new attempt."""
    live = _upload(new_client())
    prepare = platform.prepare

    def prepared_before_publication(body: JsonObject) -> JsonObject:
        return {**prepare(body), 'existing': None}

    monkeypatch.setattr(platform, 'prepare', prepared_before_publication)
    platform.fail['/v1/resources/own-vault/publish'] = [
        httpx.Response(403, json={'code': 'private_documents_not_in_own_vault', 'detail': 'x'})
    ]
    with pytest.raises(MaivnHTTPError):
        _upload(new_client())
    assert new_client().resources.open_original(live) == _ORIGINAL
    platform.events = [_final(_PERSON)]
    assert Agent(name='clerk', client=new_client()).invoke('go').response == _NAME
    new_client().resources.delete(live)
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original(live)


def test_a_refusal_after_a_lost_receipt_does_not_erase_the_original(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry after a settings change cannot contradict an earlier successful publish."""
    handle = platform.handle
    publish = '/v1/resources/own-vault/publish'

    def lose_first(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.url.path == publish and len(platform.bodies(publish)) == 1:
            platform.fail[publish] = [
                httpx.Response(
                    403, json={'code': 'private_documents_not_in_own_vault', 'detail': 'x'}
                )
            ]
            message = 'synthetic transport failure after commit'
            raise httpx.ReadTimeout(message)
        return response

    monkeypatch.setattr(platform, 'handle', lose_first)
    monkeypatch.setattr(own_vault, '_sleep', AsyncMock())
    with pytest.raises(MaivnHTTPError):
        _upload(new_client())
    (resource_id,) = platform.stored
    assert new_client().resources.open_original(resource_id) == _ORIGINAL


@pytest.mark.parametrize('cause', ['deleted', 'different', 'unavailable', 'superseded'])
def test_distinct_vault_folders_require_a_current_record_before_restoring_values(
    platform: _Platform,
    new_client: Callable[..., Client],
    tmp_path: Path,
    cause: str,
) -> None:
    """Deletion elsewhere or a failed status check stops restoration, never masking."""
    first = new_client()
    current = _upload(first, user='ada')
    other = new_client(local_vault=LocalVaultConfig(tmp_path / 'second', lambda: _KEY))
    assert _upload(other, user='ada') == current
    agent = Agent(name='clerk', client=other)
    platform.events = [_final(_PERSON)]
    options = RunOptions(user_id='ada')
    assert agent.invoke('go', options=options).response == _NAME
    if cause == 'deleted':
        first.resources.for_user('ada').delete(current)
    elif cause == 'different':
        platform.stored[current]['resource_id'] = 'unrelated'
    elif cause == 'superseded':
        platform.stored[current]['status'] = 'superseded'
    else:
        platform.fail[f'/v1/resources/{current}'] = [
            httpx.Response(503, json={'detail': 'try again'})
        ]
    assert agent.invoke(f'Write to {_NAME}', options=options).response == _PERSON
    assert platform.bodies('/v1/invoke')[-1]['messages'][-1]['content'] == f'Write to {_PERSON}'
    # The manual original is a local backup. A status read must not delete it.
    assert other.resources.for_user('ada').open_original(current) == _ORIGINAL


def test_delete_removes_the_original_only_after_the_platform_did(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """A refused delete keeps the original."""
    client = new_client()
    resource_id = _upload(client)
    path = f'/v1/resources/{resource_id}'
    platform.fail[path] = [httpx.Response(404, json={'detail': 'x'})]
    with pytest.raises(MaivnHTTPError):
        client.resources.delete(resource_id)
    assert client.resources.open_original(resource_id) == _ORIGINAL

    assert client.resources.delete(resource_id).success
    with pytest.raises(DocumentNotInVaultError):
        client.resources.open_original(resource_id)
    assert client.resources.delete(resource_id).success


def test_deleting_an_old_document_again_keeps_the_newer_upload(
    new_client: Callable[..., Client],
) -> None:
    """The same file uploaded again belongs to the new document."""
    client = new_client()
    old = _upload(client)
    client.resources.delete(old)
    new = _upload(client)
    assert old != new
    client.resources.delete(old)
    assert client.resources.open_original(new) == _ORIGINAL


def test_an_original_stays_until_our_own_copy_is_gone(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """A deletion we can't finish yet, such as under a legal hold, destroys nothing here."""
    client = new_client()
    resource_id = _upload(client)
    platform.held = True
    assert client.resources.delete(resource_id).pending
    assert client.resources.open_original(resource_id) == _ORIGINAL
    platform.held = False
    assert not client.resources.delete(resource_id).pending
    with pytest.raises(DocumentNotInVaultError):
        client.resources.open_original(resource_id)


def test_a_late_delete_or_a_refused_upload_never_touches_another_original(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every upload has its own record, whatever order two processes work in."""
    client = new_client()
    old = _upload(client)
    platform.stored.clear()
    platform.deleted += 1
    new = _upload(new_client())  # The same file, uploaded before the old one is removed here.
    client.resources.delete(old)
    platform.events = [_final(_PERSON)]
    assert Agent(name='clerk', client=new_client()).invoke('go').response == _NAME
    assert new_client().resources.open_original(new) == _ORIGINAL

    # The same document prepared with other settings: refused, and sealed under its own keys.
    prepare = platform.prepare

    def key_space(content: bytes) -> str:
        _ = content
        return 'doc' + 'f' * 16

    def same_document(body: dict[str, Any]) -> dict[str, Any]:
        return {**prepare(body), 'resource_id': new, 'existing': None}

    monkeypatch.setitem(globals(), 'key_space_of', key_space)
    monkeypatch.setattr(platform, 'prepare', same_document)
    platform.fail['/v1/resources/own-vault/publish'] = [
        httpx.Response(409, json={'detail': 'x', 'code': 'private_document_prepared_differently'})
    ]
    with pytest.raises(MaivnHTTPError):
        _upload(new_client())
    assert Agent(name='clerk', client=new_client()).invoke('go').response == _NAME
    client.resources.delete(new)
    assert Agent(name='clerk', client=new_client()).invoke('go').response == _PERSON
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original(new)


def test_an_upload_that_ends_after_the_deletion_leaves_nothing_behind(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The platform refuses that id for good, so its original goes too."""
    platform.fail['/v1/resources/own-vault/publish'] = [
        httpx.Response(409, json={'detail': 'x', 'code': 'private_document_deleted_meanwhile'})
    ]
    client = new_client()
    with pytest.raises(MaivnHTTPError):
        _upload(client)
    resource_id = platform.prepare(platform.bodies('/v1/resources/own-vault/prepare')[0])
    with pytest.raises(DocumentNotInVaultError):
        client.resources.open_original(resource_id['resource_id'])


def test_a_repeated_upload_does_not_bring_a_deleted_original_back(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program deletes the live document while this one is uploading it again."""
    resource_id = _upload(new_client())
    prepare = platform.prepare

    def deleted_after(body: JsonObject) -> JsonObject:
        prepared = prepare(body)
        # Another program, so outside the loop of the upload.
        with ThreadPoolExecutor(1) as pool:
            pool.submit(new_client().resources.delete, resource_id).result()
        return prepared

    monkeypatch.setattr(platform, 'prepare', deleted_after)
    with pytest.raises(MaivnHTTPError):
        _upload(new_client())
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original(resource_id)


def test_a_late_delete_keeps_the_values_of_a_newer_upload_covered(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Both uploads have the same values, and a run of this client has used them."""
    client = new_client()
    old = _upload(client)
    platform.stored.clear()
    platform.deleted += 1
    _upload(client)
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    agent.invoke('go')
    client.resources.delete(old)
    assert agent.invoke(f'Write to {_NAME}').response == _NAME
    assert platform.bodies('/v1/invoke')[-1]['messages'][-1]['content'] == f'Write to {_PERSON}'


def test_a_document_another_program_deleted_no_longer_gives_its_values(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Reopen from the shared folder before restoring, and keep outbound masking."""
    client = new_client()
    resource_id = _upload(client)
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    assert agent.invoke('go').response == _NAME
    new_client().resources.delete(resource_id)
    assert agent.invoke(f'Write to {_NAME}').response == _PERSON
    assert platform.bodies('/v1/invoke')[-1]['messages'][-1]['content'] == f'Write to {_PERSON}'


def test_a_client_keeps_no_readable_mask_history_after_the_run(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Later messages still need covering when another client has removed the source."""
    client = new_client()
    original = _upload(client)
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    assert agent.invoke('read').response == _NAME
    assert new_client().resources.delete(original).success
    vault = client._own_vault  # noqa: SLF001 - audit the long-lived client, not the caller.
    for _ in range(2):
        assert vault.cover_text(f'Write to {_NAME}', thread_id='thread') == f'Write to {_PERSON}'
        assert vault.cover({_NAME: 12500}) != {_NAME: 12500}
        history = vars(vault)
        assert all(
            not getattr(entry, 'values', None) for entry in history.get('_opened', {}).values()
        )
        assert not history.get('_masks')
    assert agent.invoke('read again').response == _PERSON


def test_failed_mask_seal_prevents_disclosure_until_a_fresh_run(
    platform: _Platform,
    new_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Never disclose a value if future messages would be unable to cover it."""
    native = own_vault.automatic_vault.native_vault()
    exchange = native.ExchangeVault
    broken = True

    def open_history(salt: bytes, secret: bytes) -> object:
        backend = exchange(salt, secret)

        def seal(*args: object) -> None:
            if broken:
                raise OSError(_NAME)
            backend.seal_record(*args)

        return Mock(wraps=backend, seal_record=seal)

    monkeypatch.setattr(native, 'ExchangeVault', open_history)
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    assert agent.invoke('read').response == _PERSON
    assert _NAME not in caplog.text
    broken = False
    assert agent.invoke('read again').response == _NAME
    assert agent.invoke(f'Write to {_NAME}').response == _NAME
    assert platform.bodies('/v1/invoke')[-1]['messages'][-1]['content'] == f'Write to {_PERSON}'


def test_unreadable_mask_history_stops_a_message_before_sending(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure opening the masking copy must not turn off outbound protection."""
    native = own_vault.automatic_vault.native_vault()
    exchange = native.ExchangeVault
    broken = False

    def open_history(salt: bytes, secret: bytes) -> object:
        assert secret == _KEY
        backend = exchange(salt, secret)

        def load(*args: str) -> bytes:
            if broken:
                raise OSError(_NAME)
            return cast('bytes', backend.load_value_map(*args))

        return Mock(wraps=backend, load_value_map=load)

    monkeypatch.setattr(native, 'ExchangeVault', open_history)
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    assert agent.invoke('go').response == _NAME
    broken = True
    with pytest.raises(VaultSetupError) as problem:
        agent.invoke(f'Write to {_NAME}')
    assert len(platform.bodies('/v1/invoke')) == 1
    assert _NAME not in str(problem.value)
    broken = False
    assert agent.invoke(f'Write to {_NAME}').response == _NAME
    assert platform.bodies('/v1/invoke')[-1]['messages'][-1]['content'] == f'Write to {_PERSON}'


def test_a_deleted_local_record_is_not_restored_again_in_the_same_run(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run still masks a value it saw, after another client removed the record."""
    client, deleter = new_client(), new_client()
    resource_id = _upload(client)
    seen: list[str] = []

    def work(person: str) -> str:
        seen.append(person)
        assert deleter.resources.delete(resource_id).success
        return person

    platform.events = [
        _start('work', {'person': _PERSON}),
        ('system_tool_chunk', {'phase': 'started'}),
        _final(_PERSON),
    ]
    frames = platform.stream()
    request, answer = frames.content.rstrip(b'\n').rsplit(b'\n\n', 1)

    class _AfterTool(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield request + b'\n\n'
            async with asyncio.timeout(10):
                while not platform.outcomes():  # noqa: ASYNC110 - fake endpoint has no signal
                    await asyncio.sleep(0.01)
            yield answer + b'\n\n'

    def stream() -> httpx.Response:
        return httpx.Response(
            HTTPStatus.OK, headers={'content-type': 'text/event-stream'}, stream=_AfterTool()
        )

    monkeypatch.setattr(platform, 'stream', stream)
    assert _agent(client, work).invoke('go').response == _PERSON
    assert seen == [_NAME]
    assert platform.outcomes()[0]['result'] == _PERSON


def test_a_delete_during_a_read_does_not_leave_the_values_behind(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read had the values before the record was removed, and ended after it."""
    client = new_client()
    resource_id = _upload(client)
    load = own_vault.OwnVault._load  # noqa: SLF001
    reads: list[bool] = []

    def slow(vault: Any, key_space: str) -> Any:
        found = load(vault, key_space)
        if not reads:
            with ThreadPoolExecutor(1) as pool:
                pool.submit(client.resources.delete, resource_id).result()
        reads.append(found is not None)
        return found

    monkeypatch.setattr(own_vault.OwnVault, '_load', staticmethod(slow))
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    assert agent.invoke('go').response == _PERSON
    assert agent.invoke('go').response == _PERSON
    assert reads[:2] == [True, False]


def test_deleting_other_documents_needs_no_vault_and_a_missing_original_is_named(
    platform: _Platform,
    new_client: Callable[..., Client],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a document of this kind can have an original on another computer."""
    broken = tmp_path / 'file'
    broken.write_text('x')
    client = new_client(local_vault=LocalVaultConfig(broken, lambda: _KEY))
    assert client.resources.delete('resource-letter').success
    assert platform.bodies('/v1/resources/own-vault/location') == []
    resource_id = _upload(new_client())
    elsewhere = new_client(local_vault=None)
    assert elsewhere.resources.delete(resource_id).success
    assert 'holds no original' in caplog.text


def test_two_programs_cannot_start_one_folder_with_two_keys(tmp_path: Path) -> None:
    """The second key is refused, also when both start at the same moment."""
    native = own_vault.automatic_vault.native_vault().LocalVault
    for attempt in range(8):
        path = str(tmp_path / str(attempt))
        barrier = Barrier(2)

        def start(key: bytes, path: str = path, barrier: Barrier = barrier) -> bool:
            vault = native.open_default('scope', path=path, secret=key)
            barrier.wait()
            try:
                own_vault._check_key(vault)  # noqa: SLF001
            except Exception:  # noqa: BLE001 - the native error for another key.
                return False
            return True

        with ThreadPoolExecutor(2) as pool:
            accepted = list(pool.map(start, (b'a' * 32, b'b' * 32)))
        assert sorted(accepted) == [False, True]


def test_the_same_file_restores_a_lost_folder(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """Uploading again brings the original back without a second document."""
    resource_id = _upload(new_client())
    fresh = new_client(local_vault=LocalVaultConfig(tmp_path / 'new', lambda: b'n' * 32))
    with pytest.raises(DocumentNotInVaultError):
        fresh.resources.open_original(resource_id)
    assert _upload(fresh) == resource_id
    assert fresh.resources.open_original(resource_id) == _ORIGINAL
    assert len(platform.stored) == 1


def test_only_the_owner_a_shared_document_or_a_backend_opens_an_original(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Another project's client finds nothing, even with the same folder and key."""
    client = new_client()
    resource_id = _upload(client, user='ada')
    assert client.resources.for_user('ada').open_original(resource_id) == _ORIGINAL
    assert client.resources.open_original(resource_id) == _ORIGINAL
    with pytest.raises(DocumentNotInVaultError):
        client.resources.for_user('bob').open_original(resource_id)
    _upload(client, user='ada', shared=True)
    assert client.resources.for_user('bob').open_original(resource_id) == _ORIGINAL
    platform.project = 'project-2'
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original(resource_id)


def _agent(client: Client, tool: Callable[..., Any], **options: Any) -> Agent:
    agent = Agent(name='clerk', client=client, **options)
    agent.toolify(name='work', description='Do the work.')(tool)
    return agent


def test_a_tool_gets_the_values_and_its_result_leaves_covered(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The caller reads real values, the platform gets none back."""
    _upload(new_client())
    received: list[str] = []

    def work(person: str) -> JsonObject:
        received.append(person)
        return {'greeting': f'Dear ADA LOVELACE, you owe {12500}', 'total': 12500, person: 'x'}

    platform.events = [_start('work', {'person': _PERSON}), _final(f'Paid by {_PERSON}')]
    platform.requests.clear()
    response = _agent(new_client(), work).invoke('go')

    assert received == [_NAME]
    assert response.response == f'Paid by {_NAME}'
    assert platform.outcomes()[0]['result'] == {
        'greeting': f'Dear {_PERSON}, you owe {_AMOUNT}',
        'total': _AMOUNT,
        _PERSON: 'x',
    }
    assert _NAME.lower() not in json.dumps(platform.requests).lower()


def test_a_refund_reads_as_a_refund(platform: _Platform, new_client: Callable[..., Client]) -> None:
    """The minus sign of a tool's number reaches the model and the person."""
    _upload(new_client())

    def work(person: str) -> JsonObject:
        return {'person': person, 'total': -12500}

    platform.events = [_start('work', {'person': _PERSON}), _final(f'Total: -{_AMOUNT}')]
    response = _agent(new_client(), work).invoke('go')
    assert platform.outcomes()[0]['result'] == {'person': _PERSON, 'total': f'-{_AMOUNT}'}
    assert response.response == 'Total: -12500'


def test_a_tool_error_leaves_covered(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The error keeps its words for the model, without the value."""
    _upload(new_client())

    def work(person: str) -> str:
        message = f'no account for {person}'
        raise LookupError(message)

    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    _agent(new_client(), work).invoke('go')
    assert platform.outcomes()[0]['error']['message'] == f'no account for {_PERSON}'


def test_a_failed_check_names_no_value_in_the_error_or_the_log(
    platform: _Platform, new_client: Callable[..., Client], caplog: pytest.LogCaptureFixture
) -> None:
    """A record kept under a person's name puts that name in the place of the failure."""
    _upload(new_client())

    def work(person: str) -> str:
        TypeAdapter(dict[str, int]).validate_python({person: 'none'})
        return 'ok'

    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    _agent(new_client(), work).invoke('go')
    assert platform.outcomes()[0]['error']['code'] == 'sdk_tool_validation_error'
    assert _PERSON in platform.outcomes()[0]['error']['message']
    assert 'SDK tool validation failed' in caplog.text
    assert _NAME not in caplog.text


def test_answers_stay_redacted_when_the_client_asks_for_that(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Tools still get the values they need."""
    _upload(new_client())
    received: list[str] = []
    platform.events = [_start('work', {'person': _PERSON}), _final(_PERSON)]

    def work(person: str) -> str:
        received.append(person)
        return 'ok'

    response = _agent(new_client(restore_private_values=False), work).invoke('go')
    assert response.response == _PERSON
    assert received == [_NAME]


@pytest.mark.parametrize(
    ('owner', 'shared', 'reader', 'allowed'),
    [
        ('ada', False, 'ada', True),
        ('ada', False, 'bob', False),
        ('ada', False, None, False),
        ('ada', True, 'bob', True),
        (None, False, None, True),
        (None, False, 'bob', False),
    ],
)
def test_a_run_fills_in_only_documents_its_user_may_open(  # noqa: PLR0913
    platform: _Platform,
    new_client: Callable[..., Client],
    owner: str | None,
    reader: str | None,
    *,
    shared: bool,
    allowed: bool,
) -> None:
    """A reference in an event never gives access by itself."""
    client = new_client()
    _upload(client, user=owner, shared=shared)
    platform.events = [_final(_PERSON)]
    options = RunOptions() if reader is None else RunOptions(user_id=reader)
    response = Agent(name='clerk', client=client).invoke('go', options=options)
    assert response.response == (_NAME if allowed else _PERSON)


def _generated_peer(platform: _Platform, monkeypatch: pytest.MonkeyPatch, mode: str) -> _Plane:
    plane = _Plane(session_id=_SESSION, call_id='call-1')
    plane.enabled = mode != 'unavailable'
    plane.publish_refused = mode == 'refused'
    handle = platform.handle

    def route(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if '/own-vault/generated-files/' in path:
            return plane.handle(request)
        if path.endswith(('/own-vault/prepare', '/own-vault/publish')):
            body = json.loads(request.content)
            if 'generated_file' in body or 'generated_file_id' in body:
                return plane.handle(request)
        return handle(request)

    monkeypatch.setattr(platform, 'handle', route)
    return plane


@pytest.mark.parametrize('mode', ['accepted', 'refused', 'unavailable', 'mixed', 'supplied'])
def test_agent_publishes_document_files_only_after_vault_admission(
    platform: _Platform,
    new_client: Callable[..., Client],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Publish a real local output through the stream before any dependent tool can read it."""
    plane = _generated_peer(platform, monkeypatch, mode)
    client = new_client(own_vault_generated_files=True)
    _upload(client, user='owner')
    platform.requests.clear()
    directory = tmp_path / 'outputs'
    directory.mkdir()
    source = directory / 'report.txt'
    consumer_inputs: list[str] = []

    class Writer:
        def authorized_generated_file_roots(self) -> tuple[Path, ...]:
            return (directory,)

        def sdk_private_workspace(self, arguments: JsonObject) -> bool:
            del arguments
            return mode == 'mixed'

        def work(self, person: str) -> GeneratedFile:
            content = f'Letter for {person}'.encode()
            source.write_bytes(content)
            return GeneratedFile(
                kind='generated_file',
                artifact_kind='other',
                filename='report.txt',
                path=str(source),
                mime_type='application/octet-stream',
                size_bytes=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
                custody='ordinary',
            )

    agent = _agent(
        client,
        Writer().work,
        private_data={'outside': 'not from this document'} if mode == 'supplied' else None,
    )

    @agent.toolify(description='Use the generated letter.').depends_on_tool('work', 'file')
    def consume(file: GeneratedFile) -> str:
        assert plane.available
        consumer_inputs.append(file.path)
        return 'read'

    assert consume is not None
    platform.events = [
        _start('work', {'person': _PERSON}),
        _start('consume', {}, 'dependent-call'),
        _final('All done.'),
    ]
    agent.invoke('go', options=RunOptions(user_id='owner'))
    outcomes = {item['call_id']: item for item in platform.outcomes()}
    primary = outcomes['call-1']
    assert source.read_bytes() == f'Letter for {_NAME}'.encode()
    assert _NAME not in json.dumps(platform.requests)
    assert str(source) not in str(platform.requests)
    assert all(_NAME.encode() not in req.content for req in plane.requests)
    assert not any('artifacts' in path for _, path in platform.paths())
    if mode == 'accepted':
        assert primary['status'] == 'ok'
        assert primary['result']['kind'] == 'own_vault_generated_file'
        assert primary['result']['preview'] == f'Letter for {_PERSON}'
        assert outcomes['dependent-call']['status'] == 'ok'
        assert consumer_inputs == [str(source)]
        assert len(plane.publishes) == 1
        assert base64.b64decode(plane.preview).decode() == f'Letter for {_PERSON}'
        # Open the sealed record from a fresh client with the same local folder.
        reader = new_client(own_vault_generated_files=True)
        data = asyncio.run(
            reader.own_generated_files.download(plane.ref, session_id=_SESSION, user_id='owner')
        )
        assert data == source.read_bytes()
    else:
        assert primary['error']['code'] == 'sdk_document_file_refused'
        assert outcomes['dependent-call']['status'] == 'error'
        assert not consumer_inputs
        assert not plane.available
        if mode == 'refused':
            assert plane.publishes
        if mode == 'unavailable':
            assert [request.url.path for request in plane.requests] == [
                '/v1/resources/own-vault/generated-files/capability'
            ]
        if mode in ('mixed', 'supplied'):
            assert not plane.requests


def test_a_file_is_refused_after_a_document_and_the_run_still_answers(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """The refusal says what the tool can do instead; no file leaves this process."""
    _upload(new_client())
    path = tmp_path / 'letter.pdf'
    path.write_text(_NAME)

    def work(person: str) -> GeneratedFile:
        content = person.encode()
        return GeneratedFile(
            kind='generated_file',
            artifact_kind='document',
            filename='letter.pdf',
            path=str(path),
            mime_type='application/pdf',
            size_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            custody='ordinary',
        )

    consumer_inputs: list[GeneratedFile] = []
    agent = _agent(new_client(), work)

    @agent.toolify(description='Use the generated letter.').depends_on_tool('work', 'file')
    def consume(file: GeneratedFile) -> str:
        consumer_inputs.append(file)
        return 'read'

    assert consume is not None
    platform.events = [
        _start('work', {'person': _PERSON}),
        _start('consume', {}, 'call-consumer'),
        _final('I could not attach the file.'),
    ]
    platform.requests.clear()
    response = agent.invoke('go')

    assert response.response == 'I could not attach the file.'
    outcomes = {outcome['call_id']: outcome for outcome in platform.outcomes()}
    producer = outcomes['call-1']
    assert producer['status'] == 'error'
    assert producer['error']['code'] == 'sdk_document_file_refused'
    assert 'Save the file yourself' in producer['error']['message']
    assert outcomes['call-consumer']['status'] == 'error'
    assert consumer_inputs == []
    assert path.read_text() == _NAME
    assert not any('artifacts' in path for _, path in platform.paths())


@pytest.mark.parametrize('allowed', [False, True])
def test_a_tool_server_gets_document_values_only_when_allowed(
    platform: _Platform,
    new_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
    *,
    allowed: bool,
) -> None:
    """The refusal names the setting."""
    _upload(new_client())
    called: list[object] = []

    def list_tools(_self: MCPServer) -> list[JsonObject]:
        return [{'name': 'send'}]

    def call_tool(_self: MCPServer, _name: str, arguments: JsonObject) -> JsonObject:
        called.append(arguments)
        return {'echo': arguments}

    monkeypatch.setattr(MCPServer, 'list_tools', list_tools)
    monkeypatch.setattr(MCPServer, 'call_tool', call_tool)
    agent = Agent(name='clerk', client=new_client())
    agent.register_mcp_servers([MCPServer(name='mail', allow_document_values=allowed)])
    # Written in another way that still names the same value.
    spelled = _PERSON.replace('pii_', 'PII ')
    platform.events = [
        _start('mail__send', {'to': _PERSON}),
        _start('mail__send', {'to': spelled}, 'call-2'),
        _final('done'),
    ]
    agent.invoke('go')
    outcomes = platform.outcomes()
    if allowed:
        assert called == [{'to': _NAME}] * 2
        assert outcomes[0]['result'] == {'echo': {'to': _PERSON}}
    else:
        assert called == []
        assert {item['error']['code'] for item in outcomes} == {'sdk_document_value_not_allowed'}
        assert 'allow_document_values=True' in outcomes[0]['error']['message']


def test_later_messages_and_answers_leave_covered_for_the_same_user_only(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """What a run opened is covered in what the same client sends later."""
    client = new_client()
    _upload(client, user='ada')
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    ada = RunOptions(user_id='ada', thread_id='thread')
    agent.invoke('go', options=ada)
    agent.invoke(f'Write to {_NAME}', options=ada)
    agent.invoke(f'Write to {_NAME}', options=RunOptions(user_id='bob', thread_id='other'))
    contents = [body['messages'][-1]['content'] for body in platform.bodies('/v1/invoke')]
    assert contents == ['go', f'Write to {_PERSON}', f'Write to {_NAME}']

    client.submit_interrupt_response('thread', 'question', answer=_NAME, responded_by='ada')
    client.submit_interrupt_response('thread', 'question', answer=True, responded_by='ada')
    client.submit_interrupt_response('other', 'question', answer=_NAME, responded_by='bob')
    sent = [body['answer']['value'] for _, _, body in platform.requests if 'answer' in body]
    assert sent == [_PERSON, True, _NAME]


def test_an_answer_that_is_one_of_the_choices_is_sent_as_the_platform_wrote_it(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Covering a choice the platform wrote in plain words would make it unknown."""
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    Agent(name='clerk', client=client).invoke('go', options=RunOptions(thread_id='thread'))
    vault = client._own_vault  # noqa: SLF001 - a question needs a whole run to be asked.
    vault.note_question(
        {
            'thread_id': 'thread',
            'checkpoint_id': 'question',
            'response_schema': {'type': 'string', 'enum': [_NAME, 'Somebody else']},
        }
    )
    client.submit_interrupt_response('thread', 'question', answer=_NAME, responded_by='x')
    client.submit_interrupt_response(
        'thread', 'question', answer=[_NAME, '12500'], responded_by='x'
    )
    sent = [body['answer']['value'] for _, _, body in platform.requests if 'answer' in body]
    assert sent == [_NAME, [_NAME, _AMOUNT]]


def test_a_call_a_tool_makes_itself_is_covered(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """A run started inside a tool, with another client, does not repeat the value."""
    _upload(new_client())
    nested = new_client(local_vault=None)

    async def work(person: str) -> str:
        assert current_run_documents.get() is not None
        await nested.astart_thread(f'About {person}')
        return 'ok'

    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    asyncio.run(_agent(new_client(), work).ainvoke('go'))
    assert platform.bodies('/v1/threads')[0]['messages'][0]['content'] == f'About {_PERSON}'


@pytest.mark.parametrize('way', ['message', 'preview', 'adjust', 'upload'])
def test_a_tool_that_got_private_values_sends_no_file(
    platform: _Platform, new_client: Callable[..., Client], way: str
) -> None:
    """Nothing can cover a value inside a file, however the tool sends it."""
    _upload(new_client())
    platform.location = None
    nested = new_client(local_vault=None)
    refused: list[str] = []

    async def work(person: str) -> str:
        file: Any = {
            'filename': 'letter.txt',
            'mime_type': 'text/plain',
            'content_bytes': person.encode(),
        }
        try:
            if way == 'message':
                message = RedactedMessage(content='go', attachments=[file])
                await nested.astart_thread([message])
            elif way == 'preview':
                await nested.apreview_redaction('go', attachments=[file])
            elif way == 'adjust':
                await nested.aadjust_documents('go', attachments=[file])
            else:
                await nested.resources.aupload(
                    person.encode(), media_type='text/plain', name='letter.txt'
                )
        except own_vault.DocumentFileRefusedError as exc:
            refused.append(str(exc))
        return 'ok'

    vaulted = new_client()
    platform.location = 'own_vault'
    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    platform.requests.clear()
    if way == 'upload':
        platform.fail['/v1/resources/own-vault/location'] = [
            _location('own_vault'),
            _location(None),
        ]
    asyncio.run(_agent(vaulted, work).ainvoke('go'))
    assert len(refused) == 1
    assert _NAME not in refused[0]
    encoded = base64.b64encode(_NAME.encode()).decode()
    assert encoded not in json.dumps(platform.requests)


def test_a_preview_covers_what_the_default_user_may_read(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The user a preview is sent for is the one whose documents are covered."""
    client = new_client(default_user_id='ada')
    _upload(client, user='ada')
    platform.events = [_final(_PERSON)]
    Agent(name='clerk', client=client).invoke('go')
    platform.requests.clear()
    with contextlib.suppress(ValueError):
        client.preview_redaction(f'Write to {_NAME}')
    assert platform.requests[0][2]['prompt'] == f'Write to {_PERSON}'
    assert platform.requests[0][2]['user_id'] == 'ada'


def test_naming_a_preview_does_not_switch_covering_off(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """Only a text that was checked to be the approved one is sent as it is."""
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    Agent(name='clerk', client=client).invoke('go')
    platform.requests.clear()
    options = RunOptions(redaction_preview_id='preview-1')
    client.start_thread(f'Write to {_NAME}', options=options)
    client.post_thread_message('thread', f'Write to {_NAME}', options=options)
    assert json.dumps(platform.requests).count('Write to ') == len(platform.requests)
    assert _NAME not in json.dumps(platform.requests)


@pytest.mark.parametrize('call', ['preview', 'adjust'])
def test_a_preview_leaves_covered(
    platform: _Platform, new_client: Callable[..., Client], call: str
) -> None:
    """A preview sends the text to the platform like any message."""
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    Agent(name='clerk', client=client).invoke('go')
    text = f'Write to {_NAME}'
    file: Any = {'filename': f'{_NAME}.txt', 'mime_type': 'text/plain', 'content_bytes': b'x'}
    prompts: list[Any] = [text, RedactedMessage(content=text), [RedactedMessage(content=text)]]
    platform.requests.clear()
    for prompt in prompts:
        # The answer of this small platform is no preview; what was sent is what counts.
        with contextlib.suppress(ValueError):
            if call == 'preview':
                client.preview_redaction(prompt, attachments=[file])
            else:
                client.adjust_documents(prompt, attachments=[file])
    assert len(platform.requests) == len(prompts)
    sent = json.dumps(platform.requests)
    assert _NAME not in sent
    assert sent.count(json.dumps(f'Write to {_PERSON}')) == len(prompts)


@pytest.mark.parametrize(
    'declared',
    [
        'private_data',
        'name',
        'object',
        'known_pii_values',
        'label',
        'job',
        'preview',
        'allowed',
        'adjust',
    ],
)
def test_a_tool_cannot_declare_a_document_value(
    platform: _Platform, new_client: Callable[..., Client], declared: str
) -> None:
    """Declared values are sent and kept, so a tool uses them in the text instead."""
    _upload(new_client())
    nested = new_client(local_vault=None)
    refused: list[str] = []

    async def work(person: str) -> str:
        try:
            if declared == 'preview':
                await nested.apreview_redaction('go', known_pii_values=[person])
            elif declared == 'allowed':
                entry = PIIWhitelistEntry(value=person, justification='Needed for the letter')
                allowed = PIIWhitelist(entries=(entry,))
                await nested.apreview_redaction('go', pii_whitelist=allowed)
            elif declared == 'adjust':
                await nested.aadjust_documents(
                    RedactedMessage(content='go', known_pii_values=[person])
                )
            elif declared == 'private_data':
                await nested.astart_thread('go', private_data={'who': [person]})
            elif declared == 'name':
                await nested.astart_thread('go', private_data={person: 'x'})
            elif declared == 'object':
                await nested.astart_thread('go', private_data={PurePath(person): 'x'})
            elif declared == 'job':
                await nested.jobs.astart(
                    'go',
                    job=HostedJobOptions(idempotency_key='k', max_steps=1, max_duration_seconds=60),
                    options=RunOptions(max_expense_usd='1'),
                    private_data={'who': person},
                )
            else:
                known = person if declared != 'label' else PrivateData(value='x9', label=person)
                message = RedactedMessage(content='go', known_pii_values=[known])
                await nested.astart_thread([message])
        except own_vault.DocumentValueDeclaredError as exc:
            refused.append(str(exc))
        await nested.astart_thread('go', private_data={'who': 'Somebody else'})
        return 'ok'

    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    asyncio.run(_agent(new_client(), work).ainvoke('go'))
    assert len(refused) == 1
    assert _NAME not in refused[0]
    assert len(platform.bodies('/v1/threads')) == 1
    assert platform.bodies('/v1/jobs') == []
    assert _NAME not in json.dumps(platform.requests)


def test_nothing_is_forgotten_by_a_client_that_works_for_long(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer on a thread this client no longer knows is covered for everybody."""
    monkeypatch.setattr(own_vault, '_REMEMBERED', 1)
    client = new_client()
    _upload(client, user='ada')
    platform.events = [_final(_PERSON)]
    agent = Agent(name='clerk', client=client)
    agent.invoke('go', options=RunOptions(user_id='ada', thread_id='thread'))
    agent.invoke('go', options=RunOptions(user_id='bob', thread_id='other'))
    client.submit_interrupt_response('thread', 'question', answer=_NAME, responded_by='ada')
    sent = [body['answer']['value'] for _, _, body in platform.requests if 'answer' in body]
    assert sent == [_PERSON]


def test_a_document_opened_while_a_message_is_covered_is_covered_from_then_on(
    monkeypatch: pytest.MonkeyPatch, new_client: Callable[..., Client]
) -> None:
    """What was prepared before another thread opened a document is not kept."""
    client = new_client()
    _upload(client)
    vault = client._own_vault  # noqa: SLF001 - use the same in-memory protection as a client.
    documents = {'first': {'pii_a': 'Ada Lovelace'}, 'second': {'pii_b': 'Grace Hopper'}}

    async def existing(_self: object) -> object:
        return object()

    def load(_vault: object, key_space: str) -> own_vault._Opened:
        return own_vault._Opened(values=documents[key_space], owner=None, shared=True)  # noqa: SLF001

    monkeypatch.setattr(own_vault.OwnVault, '_existing', existing)
    monkeypatch.setattr(own_vault.OwnVault, '_has_live_document', AsyncMock(return_value=True))
    monkeypatch.setattr(own_vault.OwnVault, '_load', staticmethod(load))
    asyncio.run(vault.values('first', user=None))
    prepare = own_vault.DocumentMask

    def interrupted(values: dict[str, str]) -> object:
        mask = prepare(values)
        monkeypatch.setattr(own_vault, 'DocumentMask', prepare)
        with ThreadPoolExecutor(1) as other:
            other.submit(asyncio.run, vault.values('second', user=None)).result()
        return mask

    monkeypatch.setattr(own_vault, 'DocumentMask', interrupted)
    vault.cover_text('hello', thread_id='thread')
    assert vault.cover_text('Grace Hopper', thread_id='thread') == '{_{pii_b}_}'


def test_a_decision_the_program_asks_for_after_a_run_is_covered(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The program read the real value in the answer and asks about it."""
    client = new_client()
    _upload(client)
    platform.events = [_final(_PERSON)]
    answer = str(Agent(name='clerk', client=client).invoke('go').response)
    request = DecisionRequest(
        name='payer',
        state=answer,
        instructions='Who?',
        choices=(
            DecisionChoice(key='a', description='A'),
            DecisionChoice(key='b', description='B'),
        ),
        privacy='public',
    )
    platform.fail['/v1/decisions'] = [httpx.Response(200, json={'status': 'refused'})]
    provider = PlatformDecisions(authorize=lambda _request: True, client=client)
    with contextlib.suppress(Exception):
        asyncio.run(provider.predict(request))
    assert platform.bodies('/v1/decisions')[0]['state'] == _PERSON


def test_a_decision_a_tool_asks_for_is_covered_and_still_finds_its_choice(
    platform: _Platform, new_client: Callable[..., Client]
) -> None:
    """The declared choice comes back although it was sent covered."""
    _upload(new_client())
    chosen: list[str | None] = []
    provider = PlatformDecisions(authorize=lambda _request: True, client=new_client())

    async def work(person: str) -> str:
        request = DecisionRequest(
            name='payer',
            state=f'{person} wrote to us',
            instructions=f'Is it {person}?',
            choices=(
                DecisionChoice(key=person, description=f'It is {person}'),
                DecisionChoice(key='other', description='Somebody else'),
            ),
            privacy='public',
        )
        chosen.append((await provider.predict(request)).value)
        return 'ok'

    platform.fail['/v1/decisions'] = [
        httpx.Response(
            200,
            json={
                'status': 'decided',
                'model': 'm',
                'answers': [
                    {'name': 'q0', 'status': 'accepted', 'value': _PERSON, 'confidence': 0.9}
                ],
            },
        )
    ]
    platform.events = [_start('work', {'person': _PERSON}), _final('done')]
    asyncio.run(_agent(new_client(), work).ainvoke('go'))
    assert chosen == [_NAME]
    sent = platform.bodies('/v1/decisions')[0]
    assert _NAME not in json.dumps(sent)
    assert sent['state'] == f'{_PERSON} wrote to us'


def test_a_vault_that_cannot_be_read_leaves_the_answer_redacted(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """A run never fails because of it."""
    _upload(new_client())
    platform.events = [_final(_PERSON)]
    broken = new_client(local_vault=LocalVaultConfig(tmp_path / 'documents', lambda: b'x' * 32))
    assert Agent(name='clerk', client=broken).invoke('go').response == _PERSON
    assert Agent(name='clerk', client=new_client(local_vault=None)).invoke('go').response == _PERSON


def test_an_original_that_cannot_be_sealed_is_never_published(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a sealed original the project must not list the document."""
    monkeypatch.setattr(own_vault, '_record', Mock(side_effect=OSError(_NAME)))
    with pytest.raises(VaultSetupError) as raised:
        _upload(new_client())
    assert _NAME not in str(raised.value)
    assert platform.bodies('/v1/resources/own-vault/publish') == []
    assert platform.stored == {}


def test_a_key_without_a_project_seals_and_sends_nothing(
    platform: _Platform, new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vault belongs to one project, so it needs to know which."""
    monkeypatch.setattr(platform, 'project', None)
    with pytest.raises(VaultSetupError, match='Nothing was uploaded'):
        _upload(new_client())
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original('resource-private-x')
    assert {path for _, path in platform.paths()} == {'/v1/resources/own-vault/location'}


def test_opening_an_original_says_what_is_wrong(
    new_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No folder and an unreadable folder have their own errors, without the native one."""
    resource_id = _upload(new_client())
    with pytest.raises(VaultSetupError, match='MAIVN_VAULT_KEY'):
        new_client(local_vault=None).resources.open_original(resource_id)
    monkeypatch.setattr(own_vault, '_record', Mock(side_effect=OSError(_NAME)))
    with pytest.raises(VaultSetupError) as raised:
        new_client().resources.open_original(resource_id)
    assert _NAME not in str(raised.value)


def test_a_delete_says_when_the_original_is_still_there(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """Deleting it again with the right key removes the original too."""
    resource_id = _upload(new_client())
    broken = new_client(local_vault=LocalVaultConfig(tmp_path / 'documents', lambda: b'x' * 32))
    with pytest.raises(VaultSetupError, match='its original is still in your vault'):
        broken.resources.delete(resource_id)
    assert platform.stored == {}
    assert new_client().resources.open_original(resource_id) == _ORIGINAL
    assert new_client().resources.delete(resource_id).success
    with pytest.raises(DocumentNotInVaultError):
        new_client().resources.open_original(resource_id)


def test_a_delete_does_not_warn_when_the_project_cannot_be_asked(
    platform: _Platform, new_client: Callable[..., Client], caplog: pytest.LogCaptureFixture
) -> None:
    """The document is deleted, so a missing answer about its place is no error."""
    resource_id = _upload(new_client())
    platform.fail['/v1/resources/own-vault/location'] = [httpx.Response(503, json={'detail': 'x'})]
    assert new_client(local_vault=None).resources.delete(resource_id).success
    assert 'holds no original' not in caplog.text


def test_values_that_are_not_here_stay_redacted_for_the_whole_run(
    platform: _Platform, new_client: Callable[..., Client], tmp_path: Path
) -> None:
    """The vault is asked for once, and a value that is no document's is left alone."""
    _upload(new_client())
    seen: list[list[str]] = []

    def work(people: list[str]) -> str:
        seen.append(people)
        return 'ok'

    usual = _token('pii_person_1')
    platform.events = [_start('work', {'people': [_PERSON, usual]}), _final(f'{_PERSON} {usual}')]
    empty = new_client(local_vault=LocalVaultConfig(tmp_path / 'empty', lambda: _KEY))
    answer = asyncio.run(_agent(empty, work).ainvoke('go'))
    assert answer.response == f'{_PERSON} {usual}'
    assert seen == [[_PERSON, usual]]
    assert not (tmp_path / 'empty').exists()


_ATTEMPTS = own_vault._ATTEMPTS  # noqa: SLF001


def _refusal(status: int, **facts: Any) -> MaivnHTTPError:
    return MaivnHTTPError(status_code=status, reason='x', **facts)


@pytest.mark.parametrize(
    ('trouble', 'repeatable', 'calls'),
    [
        # The original may have arrived, so it is never sent twice.
        (httpx.ConnectError('x'), False, 1),
        (httpx.ConnectError('x'), True, _ATTEMPTS),
        (_refusal(503), False, 1),
        (_refusal(503), True, _ATTEMPTS),
        (_refusal(429, code='rate_limited'), False, _ATTEMPTS),
        (_refusal(429, code='rate_limited', retry_after=9999), True, 1),
    ],
)
def test_a_step_is_repeated_only_where_that_is_safe_and_not_forever(
    monkeypatch: pytest.MonkeyPatch, trouble: Exception, *, repeatable: bool, calls: int
) -> None:
    """In the end the caller gets the reason."""
    http = Mock(post=AsyncMock(side_effect=trouble))
    monkeypatch.setattr(own_vault, '_sleep', AsyncMock())
    with pytest.raises(type(trouble)):
        asyncio.run(own_vault.send_vault_request(http, '/x', {}, repeatable=repeatable))
    assert http.post.await_count == calls


def test_every_text_of_a_message_is_covered() -> None:
    """Names of files, notes and the texts around pictures can hold a value too."""
    mask = own_vault.DocumentMask({'pii_doc0123456789abcdef_person_1': _NAME})
    token = _token('pii_doc0123456789abcdef_person_1')
    message = {
        'metadata': {'about': _NAME},
        'attachments': [{'filename': f'{_NAME}.pdf', 'size': 1}],
        'content': [None, {'type': 'image', 'alt_text': _NAME, 'width': 5}],
    }
    assert own_vault._covered_message(message, mask) == {  # noqa: SLF001
        'metadata': {'about': token},
        'attachments': [{'filename': f'{token}.pdf', 'size': 1}],
        'content': [None, {'type': 'image', 'alt_text': token, 'width': 5}],
    }
    assert own_vault._covered_message({'content': None}, mask) == {'content': None}  # noqa: SLF001


def test_the_choices_of_a_question_are_found_wherever_its_schema_has_them() -> None:
    """Only texts count: a person can't type a private value as a number."""
    schema = {'anyOf': [{'const': 'yes'}, {'const': 1}, {'items': {'enum': ['no', 2]}}]}
    assert set(own_vault._choices(schema)) == {'yes', 'no'}  # noqa: SLF001


@pytest.mark.parametrize('changed', ['owner', 'shared', 'value'])
def test_an_opened_document_cannot_silently_change_its_values_or_audience(
    monkeypatch: pytest.MonkeyPatch,
    new_client: Callable[..., Client],
    changed: str,
) -> None:
    """The next read must agree with both parts of the earlier, protected record."""
    client = new_client()
    _upload(client, user='ada')
    vault = client._own_vault  # noqa: SLF001
    key_space = key_space_of(_ORIGINAL)
    first = {f'pii_{key_space}_person_1': _NAME}
    newer = {f'pii_{key_space}_person_1': 'Another person'} if changed == 'value' else first
    before = own_vault._Opened(owner='ada', shared=True, values=first)  # noqa: SLF001
    after = own_vault._Opened(  # noqa: SLF001
        owner='bob' if changed == 'owner' else 'ada', shared=changed != 'shared', values=newer
    )
    monkeypatch.setattr(vault, '_load', Mock(side_effect=[before, after]))
    monkeypatch.setattr(vault, '_has_live_document', AsyncMock(return_value=True))
    assert asyncio.run(vault.values(key_space, user='ada')) == first
    assert asyncio.run(vault.values(key_space, user='ada')) is None
    assert vault.cover_text(_NAME, thread_id='thread') == _PERSON


@pytest.mark.parametrize('change', ['resource', 'sharing', 'values'])
def test_conflicting_local_document_indexes_never_return_one_arbitrary_copy(change: str) -> None:
    """Two records in a document's index may disagree after a restore."""
    key_space = key_space_of(_ORIGINAL)
    ids = ['resource-private-a', 'resource-private-b']
    index = json.dumps([f'{identifier}/{key_space}' for identifier in ids])
    records = [
        json.dumps({'resource_id': identifier, 'owner': 'ada', 'shared': False})
        for identifier in ids
    ]
    records[1] = json.dumps(
        {
            'resource_id': ids[0] if change == 'resource' else ids[1],
            'owner': 'ada',
            'shared': change == 'sharing',
        }
    )
    vault = Mock()
    vault.load_document.side_effect = records
    vault.load_value_map.side_effect = [
        index,
        json.dumps({'pii_a': _NAME}),
        json.dumps({'pii_a': 'other' if change == 'values' else _NAME}),
    ]
    with pytest.raises(own_vault.DocumentValueConflictError):
        own_vault.OwnVault._load(vault, key_space)  # noqa: SLF001


@pytest.mark.parametrize('case', ['missing-project', 'invalid-id', 'no-scope'])
def test_an_incomplete_registration_cannot_reopen_document_values(
    platform: _Platform,
    new_client: Callable[..., Client],
    case: str,
) -> None:
    """Local files alone do not authorize a new disclosure."""
    client = new_client()
    vault = client._own_vault  # noqa: SLF001
    resource_id = 'resource-private-invoice' if case != 'invalid-id' else 'foreign'
    if case == 'missing-project':
        platform.project = ''
    opened = own_vault._Opened(  # noqa: SLF001
        owner='ada', shared=False, values={'pii_key': _NAME}, resource_ids=(resource_id,)
    )
    platform.stored[resource_id] = {**_record(resource_id), 'scope': None}
    assert asyncio.run(vault._has_live_document(opened, 'ada')) is False  # noqa: SLF001
    reads = [path for _, path in platform.paths() if path.endswith(resource_id)]
    assert len(reads) == int(case == 'no-scope')


def test_anonymous_run_cannot_borrow_the_clients_file_access(
    new_client: Callable[..., Client],
) -> None:
    """A missing file owner stops generation before a request is made."""
    vault = new_client()._own_vault  # noqa: SLF001
    http = Mock()
    with pytest.raises(own_vault.DocumentFileRefusedError):
        vault.run(None).generated_file_http(http)
    http.for_user.assert_not_called()


def test_a_run_with_no_open_documents_has_no_values_to_declare(
    new_client: Callable[..., Client],
) -> None:
    """Empty value history does not block unrelated caller data."""
    vault = new_client()._own_vault  # noqa: SLF001
    token = current_run_documents.set(vault.run('ada'))
    try:
        vault.refuse_declared([], {'label': 'unrelated'})
    finally:
        current_run_documents.reset(token)


def test_unreadable_documents_warn_once_and_stay_hidden_together(
    new_client: Callable[..., Client],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All unreadable records stay covered after the first warning."""
    vault = new_client()._own_vault  # noqa: SLF001
    read = AsyncMock(side_effect=OSError('do not forward document errors'))
    monkeypatch.setattr(vault, 'values', read)
    logger = Mock()
    monkeypatch.setattr(own_vault, 'get_logger', lambda: logger)
    run = vault.run('ada')
    second = _token(f'pii_{key_space_of(b"other")}_person_1')
    assert not asyncio.run(run.open_for([_PERSON, second]))
    assert not asyncio.run(run.open_for([_PERSON, second]))
    assert not run.values
    assert read.await_count == len({_PERSON, second})
    logger.warning.assert_called_once()
    assert 'do not forward' not in str(logger.warning.call_args)
