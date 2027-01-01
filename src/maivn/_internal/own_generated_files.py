"""Local-only custody for generated files from an own-vault document run."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import httpx
from maivn_contracts.artifacts import PrivateArtifactRef

from maivn._internal import automatic_vault
from maivn._internal.concurrency import run_file_io, run_owned_worker
from maivn._internal.errors import MaivnHTTPError, MaivnSDKError
from maivn._internal.wire import (
    OWN_GENERATED_BY_SLOT_PATH,
    OWN_GENERATED_CAPABILITY_PATH,
    OWN_GENERATED_FILE_PATH,
    OWN_VAULT_PREPARE_PATH,
    OWN_VAULT_PUBLISH_PATH,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from maivn_contracts.artifacts import GeneratedFile

    from maivn._internal.transport.http import HttpJsonClient

_LOCAL_RECORDS = 'own-generated-files-v1'
_PRODUCER = 'customer_own_vault'
_ID = re.compile(r'own_gen_[0-9a-f]{32}\Z')
_NONCE = re.compile(r'[0-9a-f]{64}\Z')
_MAX_ORIGINAL = 52_428_800
_MAX_XML_BYTES = 262_144
_MAX_ENTRIES = 512
_MAX_OFFICE_INPUT = 8 * 1024 * 1024
_MAX_PREVIEW_CHARS = 12_000
_MAX_REDACTED_PREVIEW_BYTES = 98_304
_OFFICE_PARTS = {
    '.docx': re.compile(r'word/(?:document|header[0-9]+|footer[0-9]+|footnotes|endnotes)\.xml'),
    '.xlsx': re.compile(r'xl/(?:sharedStrings|worksheets/sheet[0-9]+)\.xml'),
    '.pptx': re.compile(r'ppt/slides/slide[0-9]+\.xml'),
}
_TEXT_EXTENSIONS = frozenset({'.txt', '.csv', '.tsv', '.md'})
_TEXT_NAMES = frozenset({'t', 'v'})
_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


class OwnGeneratedFileError(MaivnSDKError):
    """A fixed refusal. Original bytes and local paths stay out of the error."""

    def __init__(self) -> None:
        super().__init__('The generated file could not be shared from your own vault.')


@dataclass(frozen=True, slots=True)
class OwnGeneratedDeleteResult:
    """The platform removal and local erasure result for one own-vault file."""

    pending: bool
    local_removed: bool


def uses_own_generated_custody(ref: PrivateArtifactRef) -> bool:
    """Reserve these markers even on malformed refs, so there is no hosted fallback."""
    return ref.artifact_id.startswith('own_gen_') or ref.producer.producer_id == _PRODUCER


def _file_url(artifact: PrivateArtifactRef, session_id: str) -> str:
    path = OWN_GENERATED_FILE_PATH.format(artifact_id=artifact.artifact_id)
    return path + '?' + urlencode({'session_id': session_id})


def _verify_ref(ref: PrivateArtifactRef, *, session_id: str, call_id: str | None = None) -> None:
    if (
        _ID.fullmatch(ref.artifact_id) is None
        or ref.logical_output_id != ref.artifact_id
        or ref.producer.producer_id != _PRODUCER
        or ref.producer.session_id != session_id
        or (call_id is not None and ref.producer.call_id != call_id)
        or ref.revision != 1
        or ref.state != 'available_in_vault'
    ):
        raise OwnGeneratedFileError


def _office_text(original: bytes, parts: re.Pattern[str]) -> str:
    with ZipFile(BytesIO(original)) as source:
        entries = source.infolist()
        if len(entries) > _MAX_ENTRIES:
            raise OwnGeneratedFileError
        selected = [entry for entry in entries if parts.fullmatch(entry.filename)]
        if not selected or sum(entry.file_size for entry in selected) > _MAX_XML_BYTES:
            raise OwnGeneratedFileError
        if len({entry.filename for entry in selected}) != len(selected):
            raise OwnGeneratedFileError
        lines: list[str] = []
        for entry in sorted(selected, key=lambda item: item.filename):
            with source.open(entry) as stream:
                xml = stream.read(entry.file_size + 1)
            if len(xml) != entry.file_size or b'<!' in xml or b'\x00' in xml:
                raise OwnGeneratedFileError
            root = ET.fromstring(xml.decode('utf-8'))  # noqa: S314 - bounded XML, no DTD
            # Word may split a value across formatting runs. Join text inside
            # each paragraph before masking; spaces between cells remain visible.
            for node in root.iter():
                parent = node.tag.rsplit('}', 1)[-1]
                if parent in {'p', 'c', 'si'}:
                    line = ''.join(
                        child.text or ''
                        for child in node.iter()
                        if child.tag.rsplit('}', 1)[-1] in _TEXT_NAMES
                    )
                    if line.strip():
                        lines.append(line)
    return '\n'.join(lines)


def generated_preview(filename: str, original: bytes, cover: Callable[[str], str]) -> str:
    """Build and mask a bounded text view. The original never leaves this process."""
    suffix = Path(filename).suffix.lower()
    try:
        if suffix in _TEXT_EXTENSIONS and len(original) <= _MAX_XML_BYTES:
            text = original.decode('utf-8-sig')
        elif suffix in _OFFICE_PARTS and len(original) <= _MAX_OFFICE_INPUT:
            text = _office_text(original, _OFFICE_PARTS[suffix])
        else:
            raise OwnGeneratedFileError
        if not text.strip() or _CONTROL.search(text) is not None:
            raise OwnGeneratedFileError
        # Mask before truncation, so a value crossing the display bound is covered whole.
        masked = cover(text)
        if not masked.strip():
            raise OwnGeneratedFileError
        return masked[:_MAX_PREVIEW_CHARS]
    except (BadZipFile, ET.ParseError, OSError, RuntimeError, ValueError):
        raise OwnGeneratedFileError from None


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode('ascii')


async def _retry_publish(http: HttpJsonClient, body: dict[str, Any]) -> dict[str, Any]:
    from maivn._internal.own_vault import (  # noqa: PLC0415 - avoid the own-vault import cycle
        send_vault_request,
    )

    return await send_vault_request(http, OWN_VAULT_PUBLISH_PATH, body, repeatable=True)


class OwnGeneratedFiles:
    """The local records, retrievable only after fresh platform authorization."""

    def __init__(
        self,
        http: Callable[[], HttpJsonClient],
        *,
        enabled: bool,
        open_new: Callable[[], Awaitable[Any]],
        open_existing: Callable[[], Awaitable[Any]],
        secret: Callable[[], bytes | None],
    ) -> None:
        self._http = http
        self.enabled = enabled
        self._open_new = open_new
        self._open_existing = open_existing
        self._secret = secret

    async def publish(  # noqa: PLR0913 - local file, safe preview and exact call coordinates.
        self,
        *,
        http: HttpJsonClient,
        output: GeneratedFile,
        original: bytes,
        source: bytes,
        preview: str,
        session_id: str,
        call_id: str,
        index: int,
    ) -> tuple[PrivateArtifactRef, str, str]:
        if (
            not self.enabled
            or not original
            or len(original) > _MAX_ORIGINAL
            or len(source) > _MAX_ORIGINAL
            or output.expected_base is not None
            or output.private_expected_base is not None
            or http.memory_subject is None
            or len(original) != output.size_bytes
            or hashlib.sha256(original).hexdigest() != output.sha256
        ):
            raise OwnGeneratedFileError
        capability = await http.get(OWN_GENERATED_CAPABILITY_PATH)
        if capability.get('enabled') is not True:
            raise OwnGeneratedFileError
        vault = await self._open_new()
        key = await run_file_io(self._secret)
        if key is None:
            raise OwnGeneratedFileError
        nonce = hmac.new(
            key,
            b'maivn-own-generated-file-v1\0'
            + _json(
                [
                    http.base_url,
                    session_id,
                    call_id,
                    index,
                    output.sha256,
                    hashlib.sha256(source).hexdigest(),
                    output.mime_type,
                    output.filename,
                ]
            ),
            'sha256',
        ).hexdigest()
        prepared = await http.post(
            OWN_VAULT_PREPARE_PATH,
            {
                'name': 'Generated file preview',
                'media_type': 'text/plain',
                'content_base64': _b64(preview.encode()),
                'generated_file': {
                    'session_id': session_id,
                    'call_id': call_id,
                    'output_index': index,
                    'nonce': nonce,
                    'kind': output.artifact_kind,
                    'mime_type': output.mime_type,
                },
            },
        )
        ref = PrivateArtifactRef.model_validate(prepared['artifact'])
        _verify_ref(ref, session_id=session_id, call_id=call_id)
        resource_id = prepared['resource_id']
        limit = prepared['max_original_bytes']
        if (
            not isinstance(resource_id, str)
            or type(limit) is not int
            or not 0 < len(original) <= limit <= _MAX_ORIGINAL
            or ref.kind != output.artifact_kind
            or ref.mime_type != output.mime_type
        ):
            raise OwnGeneratedFileError
        redacted_preview = base64.b64decode(prepared['content_base64'], validate=True)
        if not redacted_preview or len(redacted_preview) > _MAX_REDACTED_PREVIEW_BYTES:
            raise OwnGeneratedFileError
        preview_text = redacted_preview.decode('utf-8')
        payload = {
            'publication': prepared['publication'],
            'content_base64': prepared['content_base64'],
            'generated_file_id': ref.artifact_id,
            'session_id': session_id,
        }
        manifest = _json(
            {
                'version': 1,
                'artifact': ref.model_dump(mode='json'),
                'resource_id': resource_id,
                'nonce': nonce,
                'owner': http.memory_subject,
                'sha256': output.sha256,
                'source': _b64(source),
                'publication': payload,
            }
        )
        # The nonce is a vault-keyed commitment to the exact bytes and slot. A
        # competing payload has a different local record and cannot replace this one.
        name = _record(ref.artifact_id, nonce)
        await run_owned_worker(
            lambda: vault.store_record(_LOCAL_RECORDS, name, original, manifest, b'{}')
        )
        try:
            published = await _retry_publish(http, payload)
        except (MaivnHTTPError, httpx.TransportError):
            recovered = await self._read_authority(http, ref, session_id)
            if recovered['state'] != 'available' or recovered['resource_id'] != resource_id:
                raise OwnGeneratedFileError from None
            # Replaying while the call is pending binds the exact durable result
            # even when the reply to publication was lost.
            published = await _retry_publish(http, payload)
        _check_published(published, ref, resource_id)
        return ref, resource_id, preview_text

    async def find_output(
        self, *, session_id: str, call_id: str, output_index: int, user_id: str
    ) -> PrivateArtifactRef:
        """Find a persisted receipt even if the run did not return its artifact reference."""
        query = urlencode(
            {
                'session_id': session_id,
                'call_id': call_id,
                'output_index': output_index,
            }
        )
        http = self._http().for_user(user_id)
        body = await http.get(OWN_GENERATED_BY_SLOT_PATH + '?' + query)
        artifact = PrivateArtifactRef.model_validate(body.get('artifact'))
        _verify_ref(artifact, session_id=session_id, call_id=call_id)
        return artifact

    async def resume(
        self, artifact: PrivateArtifactRef, *, session_id: str, user_id: str
    ) -> PrivateArtifactRef:
        """Replay the same persisted publication while its matching SDK call is pending."""
        _verify_ref(artifact, session_id=session_id)
        http = self._http().for_user(user_id)
        vault, metadata, name = await self._metadata(http, artifact, session_id=session_id)
        found = await run_file_io(
            lambda: _manifest(vault, name, metadata, artifact, http.memory_subject)
        )
        published = await _retry_publish(http, found['publication'])
        _check_published(published, artifact, metadata['resource_id'])
        return artifact

    async def download(
        self, artifact: PrivateArtifactRef, *, session_id: str, user_id: str, source: bool = False
    ) -> bytes:
        """Read the original or editable source only from the local encrypted record."""
        _verify_ref(artifact, session_id=session_id)
        http = self._http().for_user(user_id)
        vault, metadata, name = await self._metadata(http, artifact, session_id=session_id)
        if metadata.get('state') != 'available':
            raise OwnGeneratedFileError

        def read() -> bytes:
            found = _manifest(vault, name, metadata, artifact, http.memory_subject)
            if source:
                return base64.b64decode(found['source'], validate=True)
            content = vault.load_original(_LOCAL_RECORDS, name)
            if (
                not isinstance(content, bytes)
                or len(content) > _MAX_ORIGINAL
                or hashlib.sha256(content).hexdigest() != found['sha256']
            ):
                raise OwnGeneratedFileError
            return content

        try:
            content = await run_file_io(read)
        except Exception:  # noqa: BLE001 - hide local vault details on every failure
            raise OwnGeneratedFileError from None
        # Do not hand back bytes if the proof ceased to be live during the local read.
        if await self._read_authority(http, artifact, session_id) != metadata:
            raise OwnGeneratedFileError
        return content

    async def delete(
        self, artifact: PrivateArtifactRef, *, session_id: str, user_id: str
    ) -> OwnGeneratedDeleteResult:
        """Erase the vault record only after exact server-side removal is confirmed."""
        _verify_ref(artifact, session_id=session_id)
        http = self._http().for_user(user_id)
        metadata = await http.delete(_file_url(artifact, session_id))
        _check_authority(metadata, artifact)
        if metadata.get('state') == 'pending':
            return OwnGeneratedDeleteResult(pending=True, local_removed=False)
        if metadata.get('state') != 'deleted':
            raise OwnGeneratedFileError
        vault = await self._open_existing()
        if vault is None:
            return OwnGeneratedDeleteResult(pending=False, local_removed=False)
        name = _record(artifact.artifact_id, metadata['nonce'])

        def erase() -> bool:
            try:
                _manifest(vault, name, metadata, artifact, http.memory_subject)
                vault.purge(_LOCAL_RECORDS, name)
            except automatic_vault.native_vault().RecordNotFound:
                return False
            return True

        try:
            removed = await run_owned_worker(erase)
        except Exception:  # noqa: BLE001 - hide local vault details on every failure
            raise OwnGeneratedFileError from None
        return OwnGeneratedDeleteResult(pending=False, local_removed=removed)

    async def _read_authority(
        self, http: HttpJsonClient, artifact: PrivateArtifactRef, session_id: str
    ) -> dict[str, Any]:
        result = await http.get(_file_url(artifact, session_id))
        _check_authority(result, artifact)
        return result

    async def _metadata(
        self, http: HttpJsonClient, artifact: PrivateArtifactRef, *, session_id: str
    ) -> tuple[Any, dict[str, Any], str]:
        metadata = await self._read_authority(http, artifact, session_id)
        vault = await self._open_existing()
        if vault is None:
            raise OwnGeneratedFileError
        return vault, metadata, _record(artifact.artifact_id, metadata['nonce'])


def _check_authority(reply: dict[str, Any], ref: PrivateArtifactRef) -> None:
    if (
        PrivateArtifactRef.model_validate(reply.get('artifact')) != ref
        or not isinstance(reply.get('nonce'), str)
        or _NONCE.fullmatch(reply['nonce']) is None
        or not isinstance(reply.get('resource_id'), str)
    ):
        raise OwnGeneratedFileError


def _manifest(
    vault: Any, name: str, reply: dict[str, Any], ref: PrivateArtifactRef, user: str | None
) -> dict[str, Any]:
    found = json.loads(vault.load_document(_LOCAL_RECORDS, name))
    if (
        found.get('version') != 1
        or found.get('owner') != user
        or found.get('resource_id') != reply['resource_id']
        or found.get('nonce') != reply['nonce']
        or PrivateArtifactRef.model_validate(found.get('artifact')) != ref
    ):
        raise OwnGeneratedFileError
    return found


def _check_published(
    published: dict[str, Any], artifact: PrivateArtifactRef, resource_id: str
) -> None:
    if (
        published.get('resource_id') != resource_id
        or PrivateArtifactRef.model_validate(
            published.get('metadata', {}).get('own_vault_generated_file')
        )
        != artifact
    ):
        raise OwnGeneratedFileError


def _record(artifact_id: str, nonce: str) -> str:
    if _ID.fullmatch(artifact_id) is None or _NONCE.fullmatch(nonce) is None:
        raise OwnGeneratedFileError
    return f'{artifact_id}/{nonce}'
