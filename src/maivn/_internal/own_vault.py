"""Private documents whose originals stay in the customer's own encrypted vault.

The original is sent to the platform once, to have private details removed. It comes back
as a redacted copy and the values found in it. This process seals the original and the
values in the customer's folder, with the customer's key, before the platform stores the
redacted copy. Only then does the document exist there.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from threading import Lock
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import httpx
from maivn_contracts.runtime import (
    PLACEHOLDER_PATTERN,
    BooleanInterruptResponse,
    sanitize_private_key_name,
)
from maivn_contracts.runtime.customer_scope import memory_owner_user_id
from pydantic import BaseModel

from maivn._internal import automatic_vault
from maivn._internal.automatic_vault import LocalVaultConfig, VaultSetupError
from maivn._internal.compat.logging import get_logger
from maivn._internal.concurrency import run_file_io, run_owned_worker
from maivn._internal.document_masking import DocumentMask, DocumentValueConflictError
from maivn._internal.errors import MaivnHTTPError, MaivnSDKError
from maivn._internal.own_generated_files import OwnGeneratedFiles
from maivn._internal.wire import (
    OWN_VAULT_LOCATION_PATH,
    OWN_VAULT_PREPARE_PATH,
    OWN_VAULT_PUBLISH_PATH,
    RESOURCE_PATH,
    RESOURCES_PATH,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from maivn_contracts.runtime import InterruptResponse

    from maivn._internal.transport.http import HttpJsonClient

# One record per upload of a document, never shared between two uploads: a late upload or a
# late deletion can then only touch its own. The two lists lead to it, by document id and by
# key space. They hold no private value and only grow, so no two processes undo each other.
_DOCUMENTS = 'own-vault-documents'
_IDS = 'own-vault-ids'
_KEY_SPACES = 'own-vault-key-spaces'
_HISTORY = 'own-vault-outgoing-masks'
_CHECK = ('own-vault-check', 'key')
_PRIVATE_ID = 'resource-private-'
_KEY_SPACE = re.compile(r'pii_(doc[0-9a-f]{16})_')
_ATTEMPTS = 4
_MAX_WAIT_SECONDS = 60
_REMEMBERED = 10_000
_DELETED_MEANWHILE = 'private_document_deleted_meanwhile'
_UNAVAILABLE = frozenset(
    {HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.GATEWAY_TIMEOUT}
)
# Looked up at call time so tests can record waits instead of sleeping.
_sleep = asyncio.sleep

_KEY_HELP = (
    'This project keeps private documents in your own vault, so the SDK needs a folder and a '
    'key that you can back up. Set MAIVN_VAULT_DIRECTORY to a full folder path on this computer '
    'and MAIVN_VAULT_KEY to your key, or pass LocalVaultConfig(directory=..., key_provider=...) '
    'to Client. To make a key, run: python -c "import base64, secrets; '
    'print(base64.b64encode(secrets.token_bytes(32)).decode())". Keep a copy of the key apart '
    'from the folder: without it nobody can open the originals, including us.'
)
_NOTHING_SENT = ' Nothing was uploaded.'
_OPEN_HELP = (
    'Your document vault could not be opened. Check that the folder is given as a full path on '
    'this computer or an attached disk, that this program may write to it, and that the key is '
    'the one the folder was made with.'
)
_NOT_SEALED = (
    ' The upload stopped, and the project has no new document. An encrypted copy may already be '
    'in your vault. Correct the problem and upload the same file again.'
)


class DocumentNotInVaultError(MaivnSDKError):
    """The original of this document isn't in this vault, or this user may not open it."""

    def __init__(self) -> None:
        """Say where else to look."""
        super().__init__(
            'The original of this document is not in this vault for this user. Use the folder '
            'and key of the computer that uploaded it, or upload the same file again.'
        )


class DocumentFileRefusedError(MaivnSDKError):
    """A tool made a file in a run that opened a private document."""

    sdk_error_code = 'sdk_document_file_refused'
    message = (
        'This file was not sent, because this run opened a document from your own vault and '
        'the file could contain its private values. Save the file yourself inside the tool '
        'and return its name or a short description instead.'
    )


class DocumentValueNotAllowedError(MaivnSDKError):
    """A tool server was about to receive a private value from a document."""

    sdk_error_code = 'sdk_document_value_not_allowed'

    def __init__(self) -> None:
        """Name the setting that allows it."""
        super().__init__(
            'This tool server may not receive private values from documents in your own vault. '
            'Call it without them, or allow it with '
            'MCPServer(..., allow_document_values=True) if you trust the server with them.'
        )


class DocumentValueDeclaredError(MaivnSDKError):
    """A tool was about to declare a private value from a document to the platform."""

    sdk_error_code = 'sdk_document_value_declared'

    def __init__(self) -> None:
        """Say what works instead."""
        super().__init__(
            'This call was not sent, because its private_data or known_pii_values contain a '
            'private value from a document in your own vault. Leave the value out there and use '
            'it in the message text: the SDK removes it before sending, and your tools still '
            'get the real value.'
        )


@dataclass(frozen=True, slots=True)
class _Audience:
    """Who may use a previously opened document for outgoing masking."""

    owner: str | None
    shared: bool

    def readable(self, user: str | None) -> bool:
        return self.owner is None if user is None else self.shared or self.owner == user


@dataclass(frozen=True, slots=True)
class _Opened(_Audience):
    """One fresh read of a document. Never retained as client-wide state."""

    values: Mapping[str, str] = field(repr=False)
    resource_ids: tuple[str, ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class _Place:
    """Where this API key's project keeps private documents."""

    organization_id: str | None
    project_id: str | None
    own_vault: bool


class OwnVault:
    """The document vault of one client's project."""

    def __init__(
        self,
        http: Callable[[], HttpJsonClient],
        config: LocalVaultConfig | None,
        *,
        generated_files_enabled: bool = False,
        generated_http: Callable[[], HttpJsonClient] | None = None,
    ) -> None:
        """Keep only configuration until a document needs the vault."""
        self._http = http
        self._given = config
        self._configured: LocalVaultConfig | None = None
        self._checked = False
        self._place: _Place | None = None
        self._vault: Any = None
        self.generated_files = OwnGeneratedFiles(
            generated_http or http,
            enabled=generated_files_enabled,
            open_new=self._open_for_upload,
            open_existing=self._existing,
            secret=lambda: automatic_vault.vault_secret(self._config()),
        )
        # Keep the masking history sealed in memory under the customer's existing key.
        # A history entry is never authority to restore a document or open a file.
        self._history: Any = None
        self._opened: dict[str, _Audience] = {}
        self._deletions = 0
        self._memory = Lock()
        self._thread_users: OrderedDict[str, str | None] = OrderedDict()
        self._choices: OrderedDict[tuple[str, str], frozenset[str]] = OrderedDict()

    async def upload(
        self, http: HttpJsonClient, payload: dict[str, Any], *, content: bytes, shared: bool
    ) -> dict[str, Any]:
        """Upload one document the way its project asks for."""
        self.refuse_declared([], {'pii_whitelist': payload.get('pii_whitelist')})
        if not (await self._located()).own_vault:
            if _receives_values():
                raise DocumentFileRefusedError
            try:
                return await http.post(RESOURCES_PATH, payload)
            except MaivnHTTPError as exc:
                if exc.code != 'private_documents_in_own_vault':
                    raise
            # An admin chose the customer's own vault after this client had asked.
            self._place = None
            await self._located()
        vault = await self._open_for_upload()
        try:
            prepared = await send_vault_request(
                http, OWN_VAULT_PREPARE_PATH, payload, repeatable=False
            )
        except MaivnHTTPError:
            # Ask again next time: the refusal may be about the location. This file was meant
            # for the customer's own vault, so it never goes to the usual upload by itself.
            self._place = None
            raise
        return await self._seal_and_publish(
            http, vault, prepared, payload=payload, content=content, shared=shared
        )

    async def _seal_and_publish(  # noqa: PLR0913 - the resolved facts of one upload.
        self,
        http: HttpJsonClient,
        vault: Any,
        prepared: dict[str, Any],
        *,
        payload: dict[str, Any],
        content: bytes,
        shared: bool,
    ) -> dict[str, Any]:
        key_space = cast('str', prepared['key_space'])
        resource_id = cast('str', prepared['resource_id'])
        values = cast('dict[str, str]', json.loads(base64.b64decode(prepared['values_base64'])))
        owner = http.memory_subject
        manifest = {
            'version': 1,
            'resource_id': resource_id,
            'owner': owner,
            'shared': shared,
            'name': payload['name'],
            'media_type': payload['media_type'],
        }

        # Two simultaneous first uploads can get the same resource ID. An immutable
        # local slot lets a definitive refusal erase only this attempt. The reverse
        # indexes still produce the same record path for older SDK readers.
        slot = uuid4().hex if prepared.get('existing') is None else None
        by_document = f'{slot}/{key_space}' if slot else key_space
        by_space = f'{resource_id}/{slot}' if slot else resource_id

        def seal() -> None:
            # The lists first, so that a record is never there without a way to delete it.
            vault.merge_value_map(_IDS, resource_id, _json({by_document: ''}))
            vault.merge_value_map(_KEY_SPACES, key_space, _json({by_space: ''}))
            vault.store_record(
                _DOCUMENTS,
                _record(resource_id, by_document),
                content,
                _json(manifest),
                _json(values),
            )

        try:
            await run_owned_worker(seal)
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            sealed = False
        else:
            sealed = True
        if not sealed:
            raise VaultSetupError(_OPEN_HELP + _NOT_SEALED)
        retried = False

        def note_retry() -> None:
            nonlocal retried
            retried = True

        try:
            # Also for a document that is live already: it may have been deleted meanwhile.
            return await send_vault_request(
                http,
                OWN_VAULT_PUBLISH_PATH,
                {
                    'publication': prepared['publication'],
                    'content_base64': prepared['content_base64'],
                },
                repeatable=True,
                on_retry=note_retry,
            )
        except (MaivnHTTPError, httpx.TransportError) as exc:
            self._place = None
            if isinstance(exc, MaivnHTTPError) and exc.code == _DELETED_MEANWHILE:
                # That id never comes back, so its original may go too.
                await self.forget(resource_id)
            elif (
                slot is not None
                and not retried
                and isinstance(exc, MaivnHTTPError)
                and exc.status_code == HTTPStatus.FORBIDDEN
                and exc.code == 'private_documents_not_in_own_vault'
            ):
                # Only this response promises nothing was stored. An earlier
                # timeout would make even this response insufficient evidence.
                await self._discard_refused(vault, _record(resource_id, by_document))
            else:
                # A failed response can follow a successful publication or another
                # client may already be using this record. Keep the sealed original.
                get_logger().warning(
                    'Document publication could not be confirmed. Its original remains '
                    'encrypted in your vault. To retry, upload the same file.'
                )
            raise

    async def _discard_refused(self, vault: Any, record: str) -> None:
        """Remove only this never-published slot. Preserve the original refusal on error."""
        try:
            await run_owned_worker(vault.purge, _DOCUMENTS, record)
        except Exception:  # noqa: BLE001 - no local path or contents in the warning.
            get_logger().warning(
                'The upload was refused. Its unused original could not be removed from your vault.'
            )
        else:
            with self._memory:
                self._deletions += 1

    async def original(self, resource_id: str, *, user: str | None) -> bytes:
        """Return the exact original from the vault; nothing is sent anywhere.

        A client without a user is a trusted backend and may open every document of its
        project.
        """
        vault = await self._existing()
        if vault is None:
            if self._config() is None:
                raise VaultSetupError(_KEY_HELP)
            raise DocumentNotInVaultError

        def load() -> bytes | None:
            for key_space in _listed(vault, _IDS, resource_id):
                record = _record(resource_id, key_space)
                try:
                    found = _access(json.loads(vault.load_document(_DOCUMENTS, record)), {})
                    if user is None or found.readable(user):
                        return cast('bytes', vault.load_original(_DOCUMENTS, record))
                except automatic_vault.native_vault().RecordNotFound:
                    continue
            return None

        try:
            content = await run_file_io(load)
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            raise VaultSetupError(_OPEN_HELP) from None
        if content is None:
            raise DocumentNotInVaultError
        return content

    async def forget(self, resource_id: str) -> None:
        """Remove what this vault keeps of a document the platform has deleted."""
        if not resource_id.startswith(_PRIVATE_ID):
            return  # Never kept here, so the folder and the key don't matter.
        failed = False
        removed = False
        try:
            vault = await self._existing()
            if vault is not None:
                removed = await run_owned_worker(self._forget, vault, resource_id)
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            failed = True
        if failed:
            message = (
                'We deleted the document, but its original is still in your vault. '
                + _OPEN_HELP
                + ' Then delete the document again to remove it.'
            )
            raise VaultSetupError(message)
        with self._memory:
            self._deletions += 1
        if not removed and await self._kept_elsewhere():
            get_logger().warning(
                'Deleted document %s from the project. This vault holds no original of it. If '
                'another computer uploaded it, delete it there too, with its folder and key.',
                resource_id,
            )

    async def _kept_elsewhere(self) -> bool:
        try:
            return (await self._located()).own_vault
        except (MaivnHTTPError, httpx.TransportError):
            return False

    @staticmethod
    def _forget(vault: Any, resource_id: str) -> bool:
        removed = False
        for key_space in _listed(vault, _IDS, resource_id):
            record = _record(resource_id, key_space)
            try:
                vault.load_document(_DOCUMENTS, record)
            except automatic_vault.native_vault().RecordNotFound:
                continue  # Listed, but never sealed here or removed before.
            vault.purge(_DOCUMENTS, record)
            removed = True
        return removed

    def run(self, user_id: str | None, *, thread_id: str | None = None) -> RunDocuments:
        """Return the documents one run may use."""
        user = memory_owner_user_id(user_id)
        if thread_id is not None:
            _remember(self._thread_users, thread_id, user)
        return RunDocuments(self, user)

    async def values(self, key_space: str, *, user: str | None) -> Mapping[str, str] | None:
        """Read this user's values from the vault each time they may be disclosed."""
        vault = await self._existing()
        if vault is None:
            return None
        while True:
            with self._memory:
                before = self._deletions
            found = await run_file_io(self._load, vault, key_space)
            readable = (
                found is not None
                and found.readable(user)
                and await self._has_live_document(found, user)
            )
            with self._memory:
                if before != self._deletions:
                    # A delete ended during the read. The copy it saw may be gone.
                    continue
                if found is None or not readable:
                    return None
                audience = _Audience(found.owner, found.shared)
                remembered = self._opened.get(key_space)
                if remembered is None:
                    # Complete the seal before a caller can learn any new value.
                    self._history.seal_record(
                        _HISTORY, key_space, b'{}', b'{}', _json(found.values)
                    )
                    self._opened[key_space] = audience
                elif remembered != audience or self._masking_values(key_space) != found.values:
                    return None
                return found.values

    def _masking_values(self, key_space: str) -> dict[str, str]:
        """Open only for masking and comparison. A failed read must stop the send."""
        try:
            raw = self._history.load_value_map(_HISTORY, key_space)
            return cast('dict[str, str]', json.loads(raw))
        except Exception:  # noqa: BLE001 - never repeat native errors or private text.
            message = 'Could not protect the document values in this message. Nothing was sent.'
            raise VaultSetupError(message) from None

    async def _has_live_document(self, found: _Opened, user: str | None) -> bool:
        """Recheck project membership before restoring. The local original stays offline."""
        place = await self._located()
        if not place.project_id:
            return False
        http = self._http()
        if user is not None:
            http = http.for_user(user)
        for resource_id in found.resource_ids:
            if not re.fullmatch(r'resource-private-[a-zA-Z0-9_-]+', resource_id):
                continue
            try:
                row = await http.get(RESOURCE_PATH.format(resource_id=resource_id))
            except MaivnHTTPError as exc:
                if exc.status_code == HTTPStatus.NOT_FOUND:
                    continue
                raise
            raw_scope = row.get('scope')
            if not isinstance(raw_scope, dict):
                continue
            scope = cast('dict[str, object]', raw_scope)
            if (
                row.get('resource_id') == resource_id
                and row.get('status') == 'registered'
                and scope.get('project_id') == place.project_id
                and scope.get('organization_id') == place.organization_id
            ):
                return True
        return False

    @staticmethod
    def _load(vault: Any, key_space: str) -> _Opened | None:
        # The same document can be re-uploaded under a new generation. A missing
        # original or a retired generation must not hide another live record.
        first: _Opened | None = None
        ids: set[str] = set()
        for address in _listed(vault, _KEY_SPACES, key_space):
            record = _record(address, key_space)
            try:
                manifest = json.loads(vault.load_document(_DOCUMENTS, record))
                values = json.loads(vault.load_value_map(_DOCUMENTS, record))
            except automatic_vault.native_vault().RecordNotFound:
                continue
            candidate = _access(manifest, values)
            resource_id = address.split('/', 1)[0]
            if manifest.get('resource_id') != resource_id or (
                first is not None and candidate != first
            ):
                raise DocumentValueConflictError
            ids.add(resource_id)
            first = candidate
        return None if first is None else replace(first, resource_ids=tuple(sorted(ids)))

    @property
    def enabled(self) -> bool:
        """Whether this client has a folder and a key for documents."""
        try:
            return self._config() is not None
        except VaultSetupError:
            return False

    def cover_messages(
        self,
        messages: list[Any],
        *,
        user_id: str | None,
        thread_id: str | None = None,
        everyone: bool = False,
    ) -> list[Any]:
        """Cover known values in the text of outgoing messages, not in files or images."""
        if _receives_values() and any(map(_has_file, messages)):
            raise DocumentFileRefusedError
        user = memory_owner_user_id(user_id)
        if thread_id is not None:
            _remember(self._thread_users, thread_id, user)
        mask = self._mask(user, everyone=everyone)
        return messages if mask is None else [_covered_message(item, mask) for item in messages]

    def refuse_declared(
        self, messages: list[Any], private_data: Mapping[object, object] | None
    ) -> None:
        """Refuse a document value that a tool declares; declared values are sent and kept.

        Outside a tool the caller declares its own data, which is its own decision.
        """
        if current_run_documents.get() is None:
            return
        mask = self._mask(None, everyone=True)
        if mask is None:
            return
        declared: list[object] = [private_data, *(getattr(m, 'redaction', None) for m in messages)]
        if any(_mentions(value, mask) for value in declared):
            raise DocumentValueDeclaredError

    def note_question(self, interrupt: Mapping[str, object] | None) -> None:
        """Remember the choices of a question as the platform wrote them; it knows those."""
        choices = frozenset(_choices((interrupt or {}).get('response_schema')))
        if interrupt is not None and choices:
            key = (str(interrupt.get('thread_id')), str(interrupt.get('checkpoint_id')))
            _remember(self._choices, key, choices)

    def cover_answer(
        self, answer: InterruptResponse, *, thread_id: str, interrupt_id: str
    ) -> InterruptResponse:
        """Cover known values in what a person typed as an answer."""
        if isinstance(answer, BooleanInterruptResponse):
            return answer
        mask = self._thread_mask(thread_id)
        if mask is None:
            return answer
        choices = self._choices.get((thread_id, interrupt_id), frozenset())
        value: object = answer.value
        if isinstance(value, list):
            covered: object = [
                item if item in choices else mask.cover(item)
                for item in cast('list[object]', value)
            ]
        else:
            covered = value if isinstance(value, str) and value in choices else mask.cover(value)
        return answer.model_copy(update={'value': covered})

    def cover(self, value: object) -> object:
        """Cover known values, whoever's they are, in something sent for nobody in particular."""
        mask = self._mask(None, everyone=True)
        return value if mask is None else mask.cover(value)

    def cover_text(self, text: str | None, *, thread_id: str) -> str | None:
        """Cover known values in one text a person wrote on a thread."""
        mask = self._thread_mask(thread_id)
        return text if text is None or mask is None else mask.text(text)

    def _thread_mask(self, thread_id: str) -> DocumentMask | None:
        # Without knowing whose thread it is, everything that was opened is covered.
        known = thread_id in self._thread_users
        return self._mask(self._thread_users.get(thread_id), everyone=not known)

    def _mask(self, user: str | None, *, everyone: bool = False) -> DocumentMask | None:
        running = current_run_documents.get()
        # A tool of a run is calling. It may have received these values.
        received: Mapping[str, str] = running.received_values if running is not None else {}
        with self._memory:
            documents = tuple(self._opened.items())
        values: dict[str, str] = {}
        for key_space, audience in documents:
            if everyone or audience.readable(user):
                values.update(self._masking_values(key_space))
        values.update(received)
        # A prepared mask contains the spellings themselves. Do not cache it on the client.
        return DocumentMask(values) if values else None

    def _config(self) -> LocalVaultConfig | None:
        """Return the chosen folder and key, or None when either is missing."""
        if not self._checked:
            from maivn._internal.config import (  # noqa: PLC0415 - lazy config boundary.
                local_vault_from_environment,
            )

            config = self._given if self._given is not None else local_vault_from_environment()
            complete = config.directory is not None and config.key_provider is not None
            self._configured = config if complete else None
            self._checked = True
        return self._configured

    async def _located(self) -> _Place:
        """Ask once where this project keeps private documents."""
        if self._place is None:
            try:
                answer = await self._http().get(OWN_VAULT_LOCATION_PATH)
            except MaivnHTTPError as exc:
                if exc.status_code not in {HTTPStatus.NOT_FOUND, HTTPStatus.METHOD_NOT_ALLOWED}:
                    raise
                answer = {}  # An older platform, which knows only the usual upload.
            self._place = _Place(
                organization_id=answer.get('organization_id'),
                project_id=answer.get('project_id'),
                own_vault=answer.get('location') == 'own_vault',
            )
        return self._place

    async def _open_for_upload(self) -> Any:
        if self._config() is None:
            raise VaultSetupError(_KEY_HELP + _NOTHING_SENT)
        vault = await self._open(create=True)
        if vault is None:
            raise VaultSetupError(_OPEN_HELP + _NOTHING_SENT)
        return vault

    async def _existing(self) -> Any:
        """Open the vault only where one was made before."""
        return None if self._config() is None else await self._open(create=False)

    async def _open(self, *, create: bool) -> Any:
        if self._vault is not None:
            return self._vault
        config = self._config()
        if config is None:
            return None
        place = await self._located()
        if place.project_id is None:
            return None
        base_url = self._http().base_url

        def open_vault() -> tuple[Any, Any] | None:
            path = str(config.directory)
            scope = _scope(base_url, place)
            native = automatic_vault.native_vault()
            if not create and not automatic_vault.requires_open(
                native.LocalVault, scope, path=path
            ):
                return None
            secret = automatic_vault.vault_secret(config)
            vault = native.LocalVault.open_default(scope, path=path, secret=secret)
            _check_key(vault)
            # Separate in-memory scope with no disk copy or additional key provider.
            return native.ExchangeVault(uuid4().bytes, secret), vault

        try:
            opened = await run_file_io(open_vault)
            with self._memory:
                if self._vault is None and opened is not None:
                    self._history, self._vault = opened
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            failed = True
        else:
            failed = False
        if failed:
            raise VaultSetupError(_OPEN_HELP + (_NOTHING_SENT if create else ''))
        return self._vault


class RunDocuments:
    """The documents one run has opened. Nothing here is saved or sent."""

    def __init__(self, vault: OwnVault, user: str | None) -> None:
        """Start with none open."""
        self._vault = vault
        self._user = user
        self._open: dict[str, Mapping[str, str]] = {}
        self._closed: set[str] = set()
        self._warned = False
        self._mask: DocumentMask | None = None
        self._received_values: dict[str, str] = {}

    @property
    def values(self) -> dict[str, str]:
        """Return values that are still available for local restoration."""
        return {key: value for document in self._open.values() for key, value in document.items()}

    @property
    def received_values(self) -> Mapping[str, str]:
        """Keep previously disclosed values available for masking and file refusal."""
        return self._received_values

    @property
    def generated_files(self) -> OwnGeneratedFiles:
        """Keep generated-file publication in this run's own vault."""
        return self._vault.generated_files

    def generated_file_http(self, http: HttpJsonClient) -> HttpJsonClient:
        """Send the same subject that was allowed to see the run's values."""
        if self._user is None:
            raise DocumentFileRefusedError
        return http.for_user(self._user)

    async def generated_file_mask(self) -> Callable[[str], str]:
        """Refresh restoration authority while retaining every disclosed value for covering."""
        await self.open_for({}, recheck_open=True)
        authorized = frozenset(self.values)

        def mask(text: str) -> str:
            covered = str(self._vault.cover(self.cover(text)))
            return re.sub(
                r'\{_\{([^{}]+)\}_\}',
                lambda match: match.group(0) if match.group(1) in authorized else '[private value]',
                covered,
            )

        return mask

    def note_question(self, interrupt: Mapping[str, object] | None) -> None:
        """Remember the choices of a question this run asks."""
        self._vault.note_question(interrupt)

    async def open_for(self, value: object, *, recheck_open: bool = False) -> bool:
        """Recheck records before restoring references or reusing open tool values."""
        if not self._vault.enabled:
            return False
        referenced = set(_key_spaces(value))
        to_check = referenced | self._open.keys() if recheck_open else referenced
        for key_space in to_check - self._closed:
            try:
                values = await self._vault.values(key_space, user=self._user)
            except Exception as exc:  # noqa: BLE001 - an unreadable vault leaves it redacted.
                values = None
                if not self._warned:
                    self._warned = True
                    get_logger().warning(
                        'Your document vault could not be read, so some values stay redacted: %s',
                        type(exc).__name__,
                    )
            if key_space in self._closed:
                # Another consumer of this run stopped using it while this read was pending.
                continue
            if not values:
                self._open.pop(key_space, None)
                self._closed.add(key_space)
                continue
            self._open[key_space] = values
            if any(self._received_values.get(key) != value for key, value in values.items()):
                self._received_values.update(values)
                self._mask = None
        return not referenced.isdisjoint(self._open)

    def cover(self, value: object) -> object:
        """Cover the real values in something that leaves this process."""
        if not self._received_values:
            return value
        if self._mask is None:
            self._mask = DocumentMask(self._received_values)
        return self._mask.cover(value)


#: The run whose tool is executing, for calls that tool makes to the platform itself.
current_run_documents: ContextVar[RunDocuments | None] = ContextVar(
    'maivn_current_run_documents', default=None
)


async def send_vault_request(
    http: HttpJsonClient,
    path: str,
    payload: dict[str, Any],
    *,
    repeatable: bool,
    on_retry: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Send one step; wait when asked to, and repeat the step that may be repeated."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await http.post(path, payload)
        except MaivnHTTPError as exc:
            if exc.code == 'rate_limited':
                wait = float(exc.retry_after or 1)
            elif repeatable and exc.status_code in _UNAVAILABLE:
                wait = float(attempt)
            else:
                raise
            if attempt == _ATTEMPTS or wait > _MAX_WAIT_SECONDS:
                raise
        except httpx.TransportError:
            if not repeatable or attempt == _ATTEMPTS:
                raise
            wait = float(attempt)
        if on_retry is not None:
            on_retry()
        await _sleep(wait)
    raise AssertionError


def _check_key(vault: Any) -> None:
    """Refuse another key than the rest of the folder has.

    The vault itself opens with any key. Two keys in one folder would mean that no single
    backup of a key can open all originals. Merging reads and writes under one lock, so of
    two programs that start a folder with different keys, the second is refused.
    """
    try:
        vault.load_value_map(*_CHECK)
    except automatic_vault.native_vault().RecordNotFound:
        vault.merge_value_map(*_CHECK, _json({'version': '1'}))


def _record(resource_id: str, key_space: str) -> str:
    return f'{resource_id}/{key_space}'


def _listed(vault: Any, kind: str, name: str) -> list[str]:
    try:
        return sorted(json.loads(vault.load_value_map(kind, name)))
    except automatic_vault.native_vault().RecordNotFound:
        return []


def _mentions(value: object, mask: DocumentMask) -> bool:
    if isinstance(value, BaseModel):
        # The names of the fields are ours; everything in them came from the caller.
        return any(_mentions(getattr(value, name), mask) for name in type(value).model_fields)
    if isinstance(value, Mapping):
        entries = cast('Mapping[object, object]', value)
        return any(_mentions(item, mask) for pair in entries.items() for item in pair)
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_mentions(item, mask) for item in cast('list[object]', value))
    if value is None or isinstance(value, bool):
        return False
    # A date or another object is sent as its text.
    return mask.cover(value) != value or mask.text(str(value)) != str(value)


def _scope(base_url: str, place: _Place) -> str:
    parts = [
        'maivn-document-vault-v1',
        automatic_vault.normalized_origin(base_url),
        place.organization_id,
        place.project_id,
    ]
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def _access(manifest: Mapping[str, Any], values: Mapping[str, str]) -> _Opened:
    return _Opened(manifest['owner'], manifest['shared'] is True, values)


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def _key_spaces(value: object) -> Iterator[str]:
    if isinstance(value, str):
        for token in PLACEHOLDER_PATTERN.finditer(value):
            # The same reading as when the value is filled in, so none is given unnoticed.
            if found := _KEY_SPACE.search(sanitize_private_key_name(token.group(1))):
                yield found.group(1)
    elif isinstance(value, Mapping):
        for item in cast('Mapping[object, object]', value).values():
            yield from _key_spaces(item)
    elif isinstance(value, (list, tuple)):
        for item in cast('list[object]', value):
            yield from _key_spaces(item)


def _choices(schema: object) -> Iterator[str]:
    if isinstance(schema, Mapping):
        for name, item in cast('Mapping[object, object]', schema).items():
            if name == 'const' and isinstance(item, str):
                yield item
            elif name == 'enum' and isinstance(item, list):
                yield from (one for one in cast('list[object]', item) if isinstance(one, str))
            else:
                yield from _choices(item)
    elif isinstance(schema, list):
        for item in cast('list[object]', schema):
            yield from _choices(item)


def _receives_values() -> bool:
    """Whether a tool is calling that may have put private values in a file it sends."""
    running = current_run_documents.get()
    return running is not None and bool(running.received_values)


def _has_file(message: dict[str, Any]) -> bool:
    files = cast('list[dict[str, Any]]', message.get('attachments') or [])
    return any(file.get('inline_base64') for file in files)


def _covered_message(message: dict[str, Any], mask: DocumentMask) -> dict[str, Any]:
    if message.get('metadata'):
        message = {**message, 'metadata': mask.cover(message['metadata'])}
    if message.get('attachments'):
        files = cast('list[dict[str, Any]]', message['attachments'])
        message = {
            **message,
            'attachments': [{**file, 'filename': mask.text(file['filename'])} for file in files],
        }
    content: object = message.get('content')
    if isinstance(content, str):
        return {**message, 'content': mask.text(content)}
    if not isinstance(content, list):
        return message
    return {**message, 'content': [_covered_block(b, mask) for b in cast('list[object]', content)]}


def _covered_block(block: object, mask: DocumentMask) -> object:
    if not isinstance(block, dict):
        return block
    fields = cast('dict[str, object]', block)
    covered = {
        name: mask.text(text)
        for name in ('text', 'alt_text', 'title')
        if isinstance(text := fields.get(name), str)
    }
    return {**fields, **covered}


def _remember(store: OrderedDict[Any, Any], key: object, value: object) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > _REMEMBERED:
        store.popitem(last=False)


__all__ = [
    'DocumentFileRefusedError',
    'DocumentNotInVaultError',
    'DocumentValueDeclaredError',
    'DocumentValueNotAllowedError',
    'OwnVault',
    'RunDocuments',
    'current_run_documents',
]
