"""Synthetic SDK own-vault generated-file lifecycle through its HTTP adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from http import HTTPStatus
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from maivn_contracts.artifacts import GeneratedFile, PrivateArtifactRef

from maivn._internal.document_masking import DocumentMask
from maivn._internal.errors import MaivnHTTPError
from maivn._internal.own_generated_files import (
    OwnGeneratedFileError,
    OwnGeneratedFiles,
    generated_preview,
)
from maivn._internal.transport.http import HttpJsonClient

_ORIGINAL = b'Invoice for Ada Sample'
_SOURCE = b'Editable source Ada Sample'
_MARKER = 'pii_doc0000000000000001_person_1'
_ARTIFACT = 'own_gen_' + 'a' * 32
_FILE_PATH = '/v1/resources/own-vault/generated-files'


def _reference(*, session_id: str = 'session', call_id: str = 'call') -> PrivateArtifactRef:
    return PrivateArtifactRef.model_validate(
        {
            'artifact_id': _ARTIFACT,
            'logical_output_id': _ARTIFACT,
            'revision': 1,
            'kind': 'other',
            'mime_type': 'application/octet-stream',
            'custody': 'vault_private',
            'state': 'available_in_vault',
            'created_at': '2026-12-27T00:00:00Z',
            'effective_retention': {
                'policy_snapshot_id': 'policy',
                'retention_class': 'test',
                'expires_at': '2027-01-02T00:00:00Z',
            },
            'display_label': 'Private artifact',
            'producer': {
                'producer_class': 'vault',
                'producer_id': 'customer_own_vault',
                'root_invocation_id': 'invocation',
                'session_id': session_id,
                'call_id': call_id,
            },
            'creation_receipt_id': _ARTIFACT,
            'retrieval_action': {'relation': 'artifact.vault_download_authorization'},
        }
    )


def _output() -> GeneratedFile:
    return GeneratedFile(
        kind='generated_file',
        artifact_kind='other',
        filename='report.txt',
        path='/synthetic/report.txt',
        mime_type='application/octet-stream',
        size_bytes=len(_ORIGINAL),
        sha256=hashlib.sha256(_ORIGINAL).hexdigest(),
        custody='ordinary',
    )


class _Vault:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], tuple[bytes, bytes, bytes]] = {}
        self.purges = 0

    def store_record(
        self, collection: str, name: str, original: bytes, manifest: bytes, extra: bytes
    ) -> None:
        self.records[collection, name] = original, manifest, extra

    def load_document(self, collection: str, name: str) -> bytes:
        return self.records[collection, name][1]

    def load_original(self, collection: str, name: str) -> bytes:
        return self.records[collection, name][0]

    def purge(self, collection: str, name: str) -> None:
        del self.records[collection, name]
        self.purges += 1


class _Plane:
    """Implement only the closed response fields used by the data-plane route."""

    def __init__(self, *, session_id: str = 'session', call_id: str = 'call') -> None:
        self.ref = _reference(session_id=session_id, call_id=call_id)
        self.nonce = ''
        self.preview = ''
        self.available = False
        self.enabled = True
        self.prepare_refused = False
        self.publish_refused = False
        self.lost_replies = 0
        self.publishes: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.state_override: str | None = None
        self.changed_nonce = False
        self.status_reads = 0
        self.withdraw_after_first_read = False
        self.deletion_pending = False

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path
        if req.headers.get('x-maivn-user-id') != 'owner':
            return httpx.Response(
                HTTPStatus.CONFLICT, json={'code': 'own_generated_file_unavailable'}
            )
        if path == _FILE_PATH + '/capability':
            return httpx.Response(HTTPStatus.OK, json={'enabled': self.enabled})
        if path == '/v1/resources/own-vault/prepare':
            return self._prepare(req)
        if path == '/v1/resources/own-vault/publish':
            return self._publish(req)
        if path == _FILE_PATH + '/by-slot':
            assert req.url.params == httpx.QueryParams(
                {'session_id': 'session', 'call_id': 'call', 'output_index': '0'}
            )
            return httpx.Response(HTTPStatus.OK, json=self.reply('pending'))
        if path == _FILE_PATH + '/' + _ARTIFACT:
            return self._status(req)
        message = f'unexpected synthetic route: {path}'
        raise AssertionError(message)

    def _prepare(self, req: httpx.Request) -> httpx.Response:
        if self.prepare_refused:
            return httpx.Response(
                HTTPStatus.CONFLICT, json={'code': 'own_generated_file_unavailable'}
            )
        body = json.loads(req.content)
        target = body['generated_file']
        assert target['session_id'] == self.ref.producer.session_id
        assert target['call_id'] == self.ref.producer.call_id
        assert target['output_index'] == 0
        self.nonce = target['nonce']
        self.preview = body['content_base64']
        return httpx.Response(
            HTTPStatus.OK,
            json={
                'artifact': self.ref.model_dump(mode='json'),
                'resource_id': 'resource-1',
                'max_original_bytes': 52_428_800,
                'publication': 'signed-publication',
                'content_base64': self.preview,
            },
        )

    def _publish(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        self.publishes.append(body)
        if self.publish_refused:
            return httpx.Response(
                HTTPStatus.CONFLICT, json={'code': 'own_generated_file_unavailable'}
            )
        self.available = True
        if self.lost_replies:
            self.lost_replies -= 1
            message = 'synthetic lost response'
            raise httpx.ReadError(message, request=req)
        return httpx.Response(
            HTTPStatus.OK,
            json={
                'resource_id': 'resource-1',
                'metadata': {'own_vault_generated_file': self.ref.model_dump(mode='json')},
            },
        )

    def _status(self, req: httpx.Request) -> httpx.Response:
        assert req.url.params == httpx.QueryParams({'session_id': self.ref.producer.session_id})
        if req.method == 'DELETE':
            if not self.deletion_pending:
                self.available = False
            return httpx.Response(
                HTTPStatus.OK, json=self.reply('pending' if self.deletion_pending else 'deleted')
            )
        self.status_reads += 1
        state = self.state_override or ('available' if self.available else 'pending')
        if self.withdraw_after_first_read and self.status_reads > 1:
            state = 'pending'
        return httpx.Response(HTTPStatus.OK, json=self.reply(state))

    def reply(self, state: str) -> dict[str, Any]:
        return {
            'artifact': self.ref.model_dump(mode='json'),
            'resource_id': 'resource-1',
            'nonce': 'f' * 64 if self.changed_nonce else self.nonce,
            'state': state,
        }


def _rig(plane: _Plane, vault: _Vault) -> tuple[OwnGeneratedFiles, HttpJsonClient]:
    http = HttpJsonClient(
        base_url='http://synthetic.test',
        api_key='fixture',
        timeout_seconds=3,
        transport=httpx.MockTransport(plane.handle),
    )

    async def open_vault() -> _Vault:
        return vault

    service = OwnGeneratedFiles(
        lambda: http,
        enabled=True,
        open_new=open_vault,
        open_existing=open_vault,
        secret=lambda: b'k' * 32,
    )
    return service, http.for_user('owner')


async def _publish(
    service: OwnGeneratedFiles, http: HttpJsonClient
) -> tuple[PrivateArtifactRef, str, str]:
    preview = generated_preview('report.txt', _ORIGINAL, DocumentMask({_MARKER: 'Ada Sample'}).text)
    return await service.publish(
        http=http,
        output=_output(),
        original=_ORIGINAL,
        source=_SOURCE,
        preview=preview,
        session_id='session',
        call_id='call',
        index=0,
    )


def test_publishes_and_recovers_only_redacted_view_then_retains_pending_original() -> None:
    """Keep original/source local until confirmed deletion, and send a masked preview."""

    async def exercise() -> None:
        plane, vault = _Plane(), _Vault()
        service, http = _rig(plane, vault)
        ref, resource, preview = await _publish(service, http)
        assert resource == 'resource-1'
        assert 'Ada Sample' not in preview
        assert (
            await service.find_output(
                session_id='session', call_id='call', output_index=0, user_id='owner'
            )
            == ref
        )
        assert await service.download(ref, session_id='session', user_id='owner') == _ORIGINAL
        assert (
            await service.download(ref, session_id='session', user_id='owner', source=True)
            == _SOURCE
        )
        assert all(b'Ada Sample' not in request.content for request in plane.requests)
        assert all(_SOURCE not in request.content for request in plane.requests)
        assert all(base64.b64encode(_ORIGINAL) not in request.content for request in plane.requests)
        assert all(base64.b64encode(_SOURCE) not in request.content for request in plane.requests)
        prepare = next(
            request for request in plane.requests if request.url.path.endswith('/prepare')
        )
        preview_bytes = base64.b64decode(
            json.loads(prepare.content)['content_base64'], validate=True
        )
        assert b'Ada Sample' not in preview_bytes
        assert _MARKER.encode() in preview_bytes
        assert all(
            base64.b64decode(body['content_base64'], validate=True) == preview_bytes
            for body in plane.publishes
        )
        plane.deletion_pending = True
        pending = await service.delete(ref, session_id='session', user_id='owner')
        assert pending.pending
        assert not pending.local_removed
        assert len(vault.records) == 1
        assert vault.purges == 0
        plane.deletion_pending = False
        deleted = await service.delete(ref, session_id='session', user_id='owner')
        assert not deleted.pending
        assert deleted.local_removed
        assert not vault.records
        assert vault.purges == 1

    asyncio.run(exercise())


def test_lost_publish_replies_recover_receipt_then_replay_same_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uncertain publish reuses the persisted slot and exact publication body."""

    async def exercise() -> None:
        monkeypatch.setattr('maivn._internal.own_vault._sleep', AsyncMock())
        plane, vault = _Plane(), _Vault()
        plane.lost_replies = 4
        service, http = _rig(plane, vault)
        ref, _, _ = await _publish(service, http)
        expected_attempts = 5
        assert len(plane.publishes) == expected_attempts
        assert all(body == plane.publishes[0] for body in plane.publishes)
        assert plane.status_reads == 1
        assert await service.download(ref, session_id='session', user_id='owner') == _ORIGINAL

    asyncio.run(exercise())


@pytest.mark.parametrize('refusal', ['capability', 'quota_or_hold'])
def test_prepare_refusal_never_records_an_original(refusal: str) -> None:
    """Disabled, quota or hold refusals do not publish or persist new content."""

    async def exercise() -> None:
        plane, vault = _Plane(), _Vault()
        plane.enabled = refusal != 'capability'
        plane.prepare_refused = refusal == 'quota_or_hold'
        service, http = _rig(plane, vault)
        expected = OwnGeneratedFileError if refusal == 'capability' else MaivnHTTPError
        with pytest.raises(expected):
            await _publish(service, http)
        assert not vault.records
        assert not plane.publishes

    asyncio.run(exercise())


def test_refused_publication_can_resume_only_the_persisted_exact_record() -> None:
    """An uncertain saved original remains recoverable for the same subject and slot."""

    async def exercise() -> None:
        plane, vault = _Plane(), _Vault()
        plane.publish_refused = True
        service, http = _rig(plane, vault)
        with pytest.raises(OwnGeneratedFileError):
            await _publish(service, http)
        assert len(vault.records) == 1
        ref = await service.find_output(
            session_id='session', call_id='call', output_index=0, user_id='owner'
        )
        plane.publish_refused = False
        assert await service.resume(ref, session_id='session', user_id='owner') == ref
        assert plane.publishes[-1] == plane.publishes[0]
        assert await service.download(ref, session_id='session', user_id='owner') == _ORIGINAL

    asyncio.run(exercise())


@pytest.mark.parametrize(
    'problem', ['expired', 'wrong_owner', 'wrong_session', 'changed_nonce', 'withdrawn_during_read']
)
def test_stale_or_wrong_authority_never_returns_original(problem: str) -> None:
    """Require the same live receipt both before and after reading local bytes."""

    async def exercise() -> None:
        plane, vault = _Plane(), _Vault()
        service, http = _rig(plane, vault)
        ref, _, _ = await _publish(service, http)
        if problem == 'expired':
            plane.state_override = 'pending'
        if problem == 'changed_nonce':
            plane.changed_nonce = True
        if problem == 'withdrawn_during_read':
            plane.withdraw_after_first_read = True
        user = 'other' if problem == 'wrong_owner' else 'owner'
        session = 'other' if problem == 'wrong_session' else 'session'
        expected = MaivnHTTPError if problem == 'wrong_owner' else OwnGeneratedFileError
        with pytest.raises(expected):
            await service.download(ref, session_id=session, user_id=user)
        assert len(vault.records) == 1
        assert vault.purges == 0

    asyncio.run(exercise())


@pytest.mark.parametrize('problem', ['disabled', 'missing_key'])
def test_no_unprotected_original_is_registered(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """A missing local prerequisite must stop publication before preparation."""
    plane, vault = _Plane(), _Vault()
    service, http = _rig(plane, vault)
    if problem == 'disabled':
        service.enabled = False
    else:
        monkeypatch.setattr(service, '_secret', lambda: None)
    with pytest.raises(OwnGeneratedFileError):
        asyncio.run(_publish(service, http))
    assert not vault.records
    assert not plane.publishes
    assert all(r.url.path.endswith('/capability') for r in plane.requests)


@pytest.mark.parametrize(
    ('stage', 'field', 'value'),
    [
        ('_prepare', 'max_original_bytes', 1),
        ('_prepare', 'content_base64', ''),
        ('_publish', 'resource_id', 'other'),
    ],
)
def test_publication_requires_valid_limits_preview_and_matching_resource(
    monkeypatch: pytest.MonkeyPatch, stage: str, field: str, value: object
) -> None:
    """A rejected preparation cannot save an original, a lost receipt must keep it."""
    plane, vault = _Plane(), _Vault()
    original = getattr(plane, stage)

    def altered(request: httpx.Request) -> httpx.Response:
        return httpx.Response(HTTPStatus.OK, json={**original(request).json(), field: value})

    monkeypatch.setattr(plane, stage, altered)
    service, http = _rig(plane, vault)
    with pytest.raises(OwnGeneratedFileError):
        asyncio.run(_publish(service, http))
    assert bool(vault.records) is (stage == '_publish')
    assert vault.purges == 0


@pytest.mark.parametrize('problem', ['owner', 'content', 'authority', 'gone'])
def test_recheck_the_owner_original_and_server_before_download(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    """A valid reference alone cannot release a modified or missing file."""
    plane, vault = _Plane(), _Vault()
    service, http = _rig(plane, vault)
    ref, _, _ = asyncio.run(_publish(service, http))
    (record,) = vault.records
    original, manifest, extra = vault.records[record]
    if problem == 'owner':
        different = json.dumps({**json.loads(manifest), 'owner': 'other'}).encode()
        vault.records[record] = original, different, extra
    if problem == 'content':
        vault.records[record] = b'changed', manifest, extra
    if problem == 'authority':
        plane.nonce = ''
    if problem == 'gone':
        monkeypatch.setattr(service, '_open_existing', AsyncMock(return_value=None))
    with pytest.raises(OwnGeneratedFileError):
        asyncio.run(service.download(ref, session_id='session', user_id='owner'))
    assert vault.purges == 0


def test_deletion_without_a_local_vault_does_not_claim_local_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful service deletion cannot attest to removal on a different computer."""
    plane, vault = _Plane(), _Vault()
    service, http = _rig(plane, vault)
    ref, _, _ = asyncio.run(_publish(service, http))
    monkeypatch.setattr(service, '_open_existing', AsyncMock(return_value=None))
    result = asyncio.run(service.delete(ref, session_id='session', user_id='owner'))
    assert not result.pending
    assert not result.local_removed
    assert vault.purges == 0
    assert len(vault.records) == 1


def test_unknown_deletion_reply_does_not_purge_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a confirmed deletion may remove the local copy."""
    plane, vault = _Plane(), _Vault()
    service, http = _rig(plane, vault)
    ref, _, _ = asyncio.run(_publish(service, http))

    def not_deleted(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(HTTPStatus.OK, json=plane.reply('available'))

    monkeypatch.setattr(plane, '_status', not_deleted)
    with pytest.raises(OwnGeneratedFileError):
        asyncio.run(service.delete(ref, session_id='session', user_id='owner'))
    assert vault.purges == 0
    assert len(vault.records) == 1
