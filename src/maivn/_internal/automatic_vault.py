"""Lazy native storage scoped by authenticated identity rather than API keys."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from maivn._internal.concurrency import run_file_io
from maivn._internal.errors import ConfigurationError
from maivn._internal.private_data_store import (
    EncryptedFilePrivateDataStore,
    merged_private_data,
    persistable_pairs,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from maivn._internal.transport.http import HttpJsonClient


class VaultSetupError(ConfigurationError):
    """Private storage could not open without weakening its custody policy."""


@dataclass(frozen=True)
class LocalVaultConfig:
    """Optional location and a server secret-store callback.

    The provider returns 32 secret bytes and requires a durable directory.
    It runs only when private storage is used.
    """

    directory: str | Path | None = None
    key_provider: Callable[[], bytes] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Reject incomplete server configuration before side effects."""
        if self.key_provider is not None and self.directory is None:
            message = 'A server vault key provider requires an explicit durable directory.'
            raise ValueError(message)
        if self.directory is not None and not str(self.directory).strip():
            message = 'The vault directory must not be empty.'
            raise ValueError(message)


class AutoVault:
    """Distinguish an omitted store from explicit no-persistence."""


AUTO_VAULT = AutoVault()
_KEY_BYTES = 32


def _native() -> Any:
    return import_module('private_data_vault')


def native_vault() -> Any:
    """Return the compiled vault module, loaded only when it is needed."""
    return _native()


def requires_open(native: Any, scope: str | None = None, *, path: str | None) -> bool:
    """Say whether storage was made here before, without asking for a key."""
    # Older wheels cannot distinguish leftover setup from established storage.
    probe = getattr(native, 'default_requires_open', native.default_exists)
    return bool(probe(scope, path=path))


class AutomaticVault:
    """Resolve stable authority and open a native store when needed."""

    def __init__(self, http: Callable[[], HttpJsonClient], config: LocalVaultConfig | None) -> None:
        """Keep only configuration until a thread needs persistence."""
        self._http = http
        self._config = config
        self._store: EncryptedFilePrivateDataStore | None = None

    async def store(self, *, has_values: bool) -> EncryptedFilePrivateDataStore | None:
        """Open existing storage, or create it for newly supplied private values."""
        if self._store is not None:
            return self._store
        from maivn._internal.config import (  # noqa: PLC0415 - lazy config boundary.
            local_vault_directory_from_environment,
            local_vault_from_environment,
        )

        directory = (
            self._config.directory
            if self._config is not None
            else local_vault_directory_from_environment()
        )
        path = None if directory is None else str(directory)
        try:
            native = _native().LocalVault
            if not has_values and not await run_file_io(requires_open, native, path=path):
                return None
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            native = None
        if native is None:
            raise VaultSetupError(_SETUP_HELP) from None
        if self._config is None:
            self._config = local_vault_from_environment()
        scope = await self._verified_scope()
        try:
            if not has_values and not await run_file_io(requires_open, native, scope, path=path):
                return None
            vault = await run_file_io(self._open, native, scope, path)
            store = EncryptedFilePrivateDataStore.from_native(vault)
        except Exception:  # noqa: BLE001 - native errors are kept outside the public exception.
            store = None
        if store is None:
            raise VaultSetupError(_SETUP_HELP) from None
        self._store = store
        return store

    async def _verified_scope(self) -> str:
        try:
            http = self._http()
            identity = await http.get('/v1/vault/identity')
            scope = _scope(http.base_url, identity)
        except Exception:  # noqa: BLE001 - identity errors are kept outside the public exception.
            scope = None
        if scope is None:
            message = (
                'Unable to verify vault account identity. '
                'Check your API key and network connection. '
                'In offline tests (for example with httpx.MockTransport), pass '
                'private_data_store=InMemoryPrivateDataStore() to Client so the SDK does not '
                'open the local vault.'
            )
            raise VaultSetupError(message) from None
        return scope

    async def merge(
        self,
        thread_id: str,
        supplied: Mapping[object, object] | None,
    ) -> Mapping[object, object] | None:
        """Remember caller values and resolve the thread without exposing native errors."""
        pairs = persistable_pairs(supplied)
        store = await self.store(has_values=bool(pairs))
        if store is None:
            return supplied
        try:
            if pairs:
                await store.remember(thread_id, pairs)
            stored = await store.resolve(thread_id, ())
        except Exception:  # noqa: BLE001 - native diagnostics are not public SDK errors.
            stored = None
        if stored is None:
            raise VaultSetupError(_SETUP_HELP) from None
        return merged_private_data(stored, supplied) if stored or supplied else supplied

    async def remember(self, thread_id: str, pairs: Mapping[str, str]) -> None:
        """Keep values a finished run handed back, opening storage if needed."""
        if not pairs:
            return
        store = await self.store(has_values=True)
        if store is None:
            return
        try:
            await store.remember(thread_id, pairs)
        except Exception:  # noqa: BLE001, S110 - raise outside private diagnostic context.
            pass
        else:
            return
        raise VaultSetupError(_SETUP_HELP) from None

    async def forget(self, thread_id: str) -> None:
        """Purge local values without creating a new vault or leaking native errors."""
        store = await self.store(has_values=False)
        if store is None:
            return
        try:
            await store.forget(thread_id)
        except Exception:  # noqa: BLE001, S110 - raise outside private diagnostic context.
            pass
        else:
            return
        raise VaultSetupError(_SETUP_HELP) from None

    def _open(self, native: Any, scope: str, path: str | None) -> Any:
        return native.open_default(scope, path=path, secret=vault_secret(self._config))


def vault_secret(config: LocalVaultConfig | None) -> bytes | None:
    """Ask for the caller's own key, or return None when the system keeps one."""
    if config is None or config.key_provider is None:
        return None
    secret = config.key_provider()
    if type(secret) is not bytes or len(secret) != _KEY_BYTES:
        message = 'The vault key provider must return 32 secret bytes.'
        raise ValueError(message)
    return secret


def normalized_origin(base_url: str) -> str:
    """Return one spelling for each API address, refusing one that carries credentials."""
    origin = urlsplit(base_url)
    if (
        origin.username is not None
        or origin.password is not None
        or origin.query
        or origin.fragment
    ):
        message = 'Invalid API origin.'
        raise ValueError(message)
    authority = origin.hostname
    if not authority or origin.scheme not in {'http', 'https'}:
        message = 'Invalid API origin.'
        raise ValueError(message)
    if ':' in authority:
        authority = '[' + authority + ']'
    if origin.port and (origin.scheme, origin.port) not in {('https', 443), ('http', 80)}:
        authority += ':' + str(origin.port)
    return urlunsplit((origin.scheme, authority, origin.path.rstrip('/'), '', ''))


def _scope(base_url: str, identity: dict[str, Any]) -> str:
    normalized = normalized_origin(base_url)
    ids = [str(UUID(cast('str', identity[name]))) for name in ('user_id', 'org_id', 'project_id')]
    payload = json.dumps(['maivn-local-vault-v1', normalized, *ids], separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()


_SETUP_HELP = (
    'Encrypted local storage is unavailable. Unlock your operating-system credential store. '
    'On servers, provide LocalVaultConfig(directory=..., key_provider=...) using a secret '
    'manager and durable storage. Serverless temporary files are not durable vault storage. '
    'Existing vault data and its key must be restored together; no fallback was used.'
)
