"""V1-compatible MCP authoring adapters."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol, TypeAlias, cast

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from maivn._internal.removed_settings import refuse_removed_fields
from maivn._internal.tls import tls_context

JsonObject: TypeAlias = dict[str, object]

# Module-level so tests can drive the call budget with a fake clock.
_monotonic = time.monotonic
_sleep = time.sleep

_ESSENTIAL_ENV_KEYS = frozenset(
    {
        'COMSPEC',
        'HOME',
        'LANG',
        'PATH',
        'PATHEXT',
        'PYTHONIOENCODING',
        'SYSTEMROOT',
        'TEMP',
        'TMP',
        'USERPROFILE',
    }
)
_HTTP_ACCEPTED = 202

# Argument names an MCP server may advertise that are the SDK's business, never the
# model's. Matched on the normalized name so `apiKey`, `api-key` and `API_KEY` are one
# thing. Deliberately narrow: these are names that only ever hold a credential, so
# hiding them cannot cost a tool an argument it actually needed from the model.
_CREDENTIAL_ARG_NAMES = frozenset(
    {
        'accesskey',
        'accesstoken',
        'apikey',
        'apisecret',
        'apitoken',
        'authtoken',
        'authorization',
        'bearertoken',
        'clientsecret',
        'credential',
        'credentials',
        'password',
        'privatekey',
        'refreshtoken',
        'secret',
        'secretkey',
        'sessiontoken',
        'token',
    }
)
_ARG_NAME_SEPARATORS = re.compile(r'[-_\s]')


def is_credential_arg_name(name: str) -> bool:
    """Return True when an argument name only ever holds a credential."""
    return _ARG_NAME_SEPARATORS.sub('', name).lower() in _CREDENTIAL_ARG_NAMES


def hide_tool_args_from_model(schema: JsonObject, hidden: frozenset[str]) -> JsonObject:
    """Return the schema with hidden arguments removed from properties and required.

    A hidden argument left in `required` advertises a contract the model cannot
    satisfy, which is worse than advertising it at all - so both have to go.
    """
    if not hidden:
        return schema
    properties = schema.get('properties')
    if not isinstance(properties, Mapping):
        return schema
    visible = {
        name: value
        for name, value in cast('Mapping[str, object]', properties).items()
        if name not in hidden
    }
    trimmed: JsonObject = {**schema, 'properties': visible}
    required = schema.get('required')
    if isinstance(required, list):
        trimmed['required'] = [
            name for name in cast('list[object]', required) if name not in hidden
        ]
    return trimmed


class MCPRuntimeError(RuntimeError):
    """Raised when an MCP peer returns an error response."""


@dataclass
class _CallBudget:
    """Sliding per-minute pacing and per-day cap for one server's tool calls."""

    per_minute: int | None
    per_day: int | None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _minute: deque[float] = field(default_factory=deque)
    _day: deque[float] = field(default_factory=deque)

    def acquire(self, server_name: str) -> None:
        # The lock is held while waiting, so concurrent callers queue in order.
        with self._lock:
            now = _monotonic()
            _drop_before(self._day, now - 86_400)
            if self.per_day is not None and len(self._day) >= self.per_day:
                message = f'MCP server {server_name!r} reached max_calls_per_day ({self.per_day})'
                raise MCPRuntimeError(message)
            _drop_before(self._minute, now - 60)
            if self.per_minute is not None and len(self._minute) >= self.per_minute:
                _sleep(self._minute[0] + 60 - now)
                now = _monotonic()
                _drop_before(self._minute, now - 60)
            self._minute.append(now)
            self._day.append(now)


def _drop_before(stamps: deque[float], cutoff: float) -> None:
    while stamps and stamps[0] <= cutoff:
        _ = stamps.popleft()


class _MCPRuntime(Protocol):
    def list_tools(self) -> list[JsonObject]: ...

    def call_tool(self, name: str, arguments: JsonObject) -> JsonObject: ...

    def close(self) -> None: ...


class _MCPRuntimeBase:
    """Shared synchronous MCP initialization and request projection."""

    def __init__(self, server: MCPServer) -> None:
        self._server = server
        self._request_id = 0
        self._initialized = False

    def list_tools(self) -> list[JsonObject]:
        self._initialize()
        result = self._request('tools/list', {})
        tools = result.get('tools')
        if not isinstance(tools, list):
            message = 'MCP tools/list response did not contain a tools array'
            raise TypeError(message)
        return [
            cast('JsonObject', item)
            for item in cast('list[object]', tools)
            if isinstance(item, dict)
        ]

    def call_tool(self, name: str, arguments: JsonObject) -> JsonObject:
        self._initialize()
        return self._request('tools/call', {'name': name, 'arguments': arguments})

    def _initialize(self) -> None:
        if self._initialized:
            return
        _ = self._request(
            'initialize',
            {
                'protocolVersion': self._server.protocol_version,
                'capabilities': {},
                'clientInfo': {
                    'name': self._server.client_name,
                    'title': self._server.client_title,
                    'version': self._server.client_version,
                },
            },
        )
        self._notify('notifications/initialized', {})
        self._initialized = True

    def _next_request(self, method: str, params: JsonObject) -> JsonObject:
        self._request_id += 1
        return {
            'jsonrpc': '2.0',
            'id': self._request_id,
            'method': method,
            'params': params,
        }

    def _request(self, method: str, params: JsonObject) -> JsonObject:
        raise NotImplementedError

    def _notify(self, method: str, params: JsonObject) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return


def _response_result(response: object) -> JsonObject:
    if not isinstance(response, dict):
        message = 'MCP server returned a non-object response'
        raise TypeError(message)
    payload = cast('JsonObject', response)
    error = payload.get('error')
    if isinstance(error, dict):
        raw_message = cast('JsonObject', error).get('message')
        message = raw_message if isinstance(raw_message, str) else 'MCP request failed'
        raise MCPRuntimeError(message)
    result = payload.get('result')
    if not isinstance(result, dict):
        message = 'MCP response did not contain an object result'
        raise TypeError(message)
    return cast('JsonObject', result)


_STDERR_TAIL_LINES = 20
_STDERR_LINE_CHARS = 500
_STDERR_SETTLE_SECONDS = 1.0
_SECRET_ENV_NAME = re.compile(r'KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH', re.IGNORECASE)
_MIN_REDACTED_CHARS = 4

logger = logging.getLogger('maivn.mcp')


def _secret_values(server: MCPServer) -> list[str]:
    """Return values to scrub from a server's logged stderr, longest first."""
    values: set[str] = set()
    for configured in (server.env, server.auto_setup.env if server.auto_setup else None):
        values.update((configured or {}).values())
    for key, value in _stdio_environment(server).items():
        if key.upper() == 'MAIVN_API_KEY' or _SECRET_ENV_NAME.search(key):
            values.add(value)
    api_key = os.environ.get('MAIVN_API_KEY')
    if api_key:
        values.add(api_key)
    return sorted(
        (value for value in values if len(value) >= _MIN_REDACTED_CHARS), key=len, reverse=True
    )


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, '[REDACTED]')
    return text


class _StdioMCPRuntime(_MCPRuntimeBase):
    def __init__(self, server: MCPServer) -> None:
        super().__init__(server)
        command, args = _stdio_command(server)
        self._process = subprocess.Popen(  # noqa: S603 - developer-configured MCP command.
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            bufsize=1,
            cwd=server.working_dir,
            env=_stdio_environment(server),
        )
        self._responses: queue.Queue[str] = queue.Queue()
        self._reader = threading.Thread(target=self._drain_stdout, daemon=True)
        self._reader.start()
        # Keep only a bounded tail of stderr: enough to explain a startup crash,
        # never an unbounded buffer, and always drained so the child cannot block.
        self._stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_reader.start()
        self._lock = threading.Lock()

    def _drain_stderr(self) -> None:
        stderr = self._process.stderr
        if stderr is None:
            return
        for line in stderr:
            self._stderr_tail.append(line.rstrip('\r\n')[:_STDERR_LINE_CHARS])

    def _closed_error(self) -> RuntimeError:
        """Describe a dead server with fixed text; its stderr tail goes only to the local log.

        The raised text can become a tool outcome the platform and model see, so it
        never carries the child's stderr, which may print secrets. The tail is logged
        here at WARNING with the server's configured env values and other
        secret-looking environment values redacted.
        """
        try:
            code = self._process.wait(timeout=_STDERR_SETTLE_SECONDS)
        except subprocess.TimeoutExpired:
            code = None
        self._stderr_reader.join(timeout=_STDERR_SETTLE_SECONDS)
        name = self._server.name
        message = f"MCP stdio server '{name}' closed unexpectedly"
        if code is not None:
            message += f' (exit code {code})'
        tail = [line for line in list(self._stderr_tail) if line.strip()]
        if tail:
            message += '; see the local log for its stderr.'
            logger.warning(
                "MCP stdio server '%s' exited (exit code %s). Last stderr lines (redacted):\n%s",
                name,
                code,
                _redact('\n'.join(tail), _secret_values(self._server)),
            )
        return RuntimeError(message)

    def _drain_stdout(self) -> None:
        stdout = self._process.stdout
        if stdout is None:
            self._responses.put('')
            return
        for line in stdout:
            self._responses.put(line)
        self._responses.put('')

    def _request(self, method: str, params: JsonObject) -> JsonObject:
        with self._lock:
            payload = self._next_request(method, params)
            self._send(payload)
            request_id = payload['id']
            while True:
                try:
                    line = self._responses.get(timeout=self._timeout_seconds())
                except queue.Empty as exc:
                    message = f'MCP stdio request timed out: {method}'
                    raise TimeoutError(message) from exc
                if not line:
                    raise self._closed_error()
                try:
                    decoded: object = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(decoded, dict):
                    continue
                response = cast('JsonObject', decoded)
                if response.get('id') == request_id:
                    return _response_result(response)

    def _notify(self, method: str, params: JsonObject) -> None:
        self._send({'jsonrpc': '2.0', 'method': method, 'params': params})

    def _send(self, payload: JsonObject) -> None:
        stdin = self._process.stdin
        if stdin is None:
            message = 'MCP stdio server has no stdin'
            raise RuntimeError(message)
        try:
            _ = stdin.write(json.dumps(payload, ensure_ascii=True) + '\n')
            stdin.flush()
        except OSError as exc:  # BrokenPipeError, or EINVAL on Windows, once the child died.
            raise self._closed_error() from exc

    def _timeout_seconds(self) -> float | None:
        return self._server.stdio_response_timeout_seconds

    def close(self) -> None:
        if self._process.poll() is not None:
            return
        self._process.terminate()
        try:
            _ = self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._process.kill()
            _ = self._process.wait(timeout=2)


class _HttpMCPRuntime(_MCPRuntimeBase):
    def __init__(self, server: MCPServer) -> None:
        super().__init__(server)
        self._client = httpx.Client(
            timeout=server.request_timeout_seconds or 30.0, verify=tls_context()
        )
        self._session_id: str | None = None

    def _request(self, method: str, params: JsonObject) -> JsonObject:
        payload = self._next_request(method, params)
        response = self._post(payload)
        return _response_result(response)

    def _notify(self, method: str, params: JsonObject) -> None:
        _ = self._post({'jsonrpc': '2.0', 'method': method, 'params': params})

    def _post(self, payload: JsonObject) -> object:
        headers = {
            'Accept': 'application/json, text/event-stream',
            'Content-Type': 'application/json',
            **(self._server.headers or {}),
        }
        if self._session_id is not None:
            headers['Mcp-Session-Id'] = self._session_id
        response = self._client.post(self._server.url or '', headers=headers, json=payload)
        response.raise_for_status()
        self._session_id = response.headers.get('Mcp-Session-Id', self._session_id)
        if response.status_code == _HTTP_ACCEPTED or not response.content:
            return {}
        if 'text/event-stream' in response.headers.get('Content-Type', '').lower():
            return _last_sse_payload(response.text)
        return response.json()

    def close(self) -> None:
        self._client.close()


def _last_sse_payload(body: str) -> object:
    for block in reversed(body.split('\n\n')):
        data = '\n'.join(
            line.removeprefix('data:').lstrip()
            for line in block.splitlines()
            if line.startswith('data:')
        )
        if data:
            return json.loads(data)
    return {}


def _stdio_command(server: MCPServer) -> tuple[str, list[str]]:
    if server.command:
        return server.command, list(server.args)
    if server.auto_setup is not None:
        return server.auto_setup.resolve_command()
    message = 'stdio MCPServer requires command or auto_setup'
    raise ValueError(message)


def _stdio_environment(server: MCPServer) -> dict[str, str]:
    allowlist = set(server.inherit_env_allowlist or ())
    if server.inherit_env and not allowlist:
        inherited = os.environ.copy()
    else:
        allowed = {key.upper() for key in (*_ESSENTIAL_ENV_KEYS, *allowlist)}
        inherited = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    if server.auto_setup is not None and server.auto_setup.env:
        inherited.update(server.auto_setup.env)
    if server.env:
        inherited.update(server.env)
    return inherited


class MCPAutoSetup(BaseModel):
    """Auto-setup instructions for local stdio MCP servers."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra='forbid', populate_by_name=True)

    provider: Literal['uvx'] = 'uvx'
    package: str
    args: list[str] = Field(default_factory=list)
    # Extra requirement specs installed beside the package (uvx --with). The
    # sanctioned place to pin a server's floating dependency when an upstream
    # release breaks it -- e.g. mcp-server-fetch against the mcp 2.x rename.
    with_packages: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    uvx_command: str | None = None

    @model_validator(mode='before')
    @classmethod
    def _refuse_removed_settings(cls, data: object) -> object:
        return refuse_removed_fields(
            'MCPAutoSetup',
            {'working_dir': 'it was never applied; set MCPServer.working_dir'},
            data,
        )

    @field_validator('package')
    @classmethod
    def _validate_package(cls, value: str) -> str:
        if not value:
            message = 'auto_setup.package must be a non-empty string'
            raise ValueError(message)
        return value

    def resolve_command(self) -> tuple[str, list[str]]:
        """Resolve the command and arguments for running the MCP server."""
        command = self.uvx_command or 'uvx'
        with_args = [arg for spec in self.with_packages for arg in ('--with', spec)]
        return command, [*with_args, self.package, *self.args]


_REMOVED_SERVER_FIELDS = {
    'tool_overrides': (
        'overrides were never applied; use tool_name_prefix, tool_defaults and '
        'injected_tool_args, or wrap the call in your own @toolify tool'
    ),
    'raise_on_tool_error': (
        "it was never read; a server's protocol error raises, and a tool's own error "
        'result is returned to the model'
    ),
    'soft_error_handling': 'soft-error retries were never run; it has no replacement',
}


class MCPServer(BaseModel):
    """MCP server registration metadata."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra='forbid',
        arbitrary_types_allowed=True,
        populate_by_name=True,
    )

    name: str
    transport: Literal['http', 'stdio'] = 'stdio'
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    inherit_env: bool = False
    inherit_env_allowlist: list[str] | None = None
    working_dir: str | None = None
    headers: dict[str, str] | None = None
    protocol_version: str = '2024-11-05'
    client_name: str = 'maivn'
    client_title: str = 'mAIvn'
    client_version: str = '0.1.0'
    tool_name_prefix: str | None = None
    tool_name_separator: str = '__'
    default_tool_args: JsonObject | None = None
    tool_defaults: dict[str, JsonObject] | None = None
    injected_tool_args: JsonObject | None = None
    model_visible_tool_args: list[str] | None = None
    read_only_tools: tuple[str, ...] = Field(default=(), exclude_if=lambda x: not x)
    # Discovery may add new actions. The author can require a decision for
    # every action on this server. Only the rule travels with saved settings.
    approval_policy: Literal['ask', 'deny'] | None = Field(
        default=None, exclude_if=lambda x: x is None
    )
    approval_handler: SkipJsonSchema[Callable[..., object] | None] = Field(
        default=None, exclude=True, repr=False
    )
    allow_document_values: bool = False
    max_calls_per_minute: int | None = None
    max_calls_per_day: int | None = None
    request_timeout_seconds: float | None = None
    stdio_response_timeout_seconds: float | None = None
    auto_setup: MCPAutoSetup | None = None
    _runtime: _MCPRuntime | None = PrivateAttr(default=None)
    _call_budget: _CallBudget | None = PrivateAttr(default=None)

    @model_validator(mode='before')
    @classmethod
    def _refuse_removed_settings(cls, data: object) -> object:
        return refuse_removed_fields('MCPServer', _REMOVED_SERVER_FIELDS, data)

    @field_validator('name', 'tool_name_separator')
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        if not value:
            message = 'MCPServer name and tool_name_separator must be non-empty'
            raise ValueError(message)
        return value

    @field_validator('max_calls_per_minute', 'max_calls_per_day')
    @classmethod
    def _validate_call_limit(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            message = 'MCPServer call limits must allow at least 1 call'
            raise ValueError(message)
        return value

    def build_tool_name(self, mcp_tool_name: str) -> str:
        """Build a prefixed public tool name."""
        prefix = self.tool_name_prefix if self.tool_name_prefix is not None else self.name
        raw = f'{prefix}{self.tool_name_separator}{mcp_tool_name}' if prefix else mcp_tool_name
        return raw.replace('-', '_').replace(' ', '_')

    def resolve_tool_defaults(self, mcp_tool_name: str) -> JsonObject:
        """Resolve default arguments for a tool."""
        defaults: JsonObject = {}
        if self.default_tool_args is not None:
            defaults.update(self.default_tool_args)
        if self.tool_defaults is not None:
            defaults.update(self.tool_defaults.get(mcp_tool_name, {}))
        return defaults

    def resolve_injected_tool_args(self, mcp_tool_name: str) -> JsonObject:
        """Resolve arguments the SDK supplies itself, which the model never authors."""
        injected: JsonObject = {}
        if self.injected_tool_args is not None:
            injected.update(self.injected_tool_args)
        for name, value in self.resolve_tool_defaults(mcp_tool_name).items():
            injected.setdefault(name, value)
        return injected

    def model_hidden_arg_names(self, mcp_tool_name: str, schema: JsonObject) -> frozenset[str]:
        """Return the schema's argument names the model must never be shown.

        A credential is not a decision. When a server advertises one as an ordinary
        argument the model has to guess, and a model that guesses "I have no key"
        does not call the tool at all - it reports the credential as missing and
        returns nothing, which is how a correctly configured mcp-auto-setup failed
        three runs in four. Hiding the argument removes the guess.

        `model_visible_tool_args` is the escape hatch for the rare server that
        genuinely wants the model to choose a key; `injected_tool_args` extends the
        set to arguments no name-based rule could infer, such as a tenant id.
        """
        properties = schema.get('properties')
        if not isinstance(properties, Mapping):
            return frozenset()
        forced_visible = set(self.model_visible_tool_args or ())
        explicitly_injected = set(self.resolve_injected_tool_args(mcp_tool_name))
        hidden = {
            name
            for name in cast('Mapping[str, object]', properties)
            if name not in forced_visible
            and (name in explicitly_injected or is_credential_arg_name(name))
        }
        return frozenset(hidden)

    def list_tools(self) -> list[JsonObject]:
        """Discover tools from the configured MCP transport."""
        return self._get_runtime().list_tools()

    def call_tool(self, tool_name: str, arguments: JsonObject) -> JsonObject:
        """Execute one tool through the configured MCP transport, within its call limits."""
        if self.max_calls_per_minute is not None or self.max_calls_per_day is not None:
            if self._call_budget is None:
                self._call_budget = _CallBudget(self.max_calls_per_minute, self.max_calls_per_day)
            self._call_budget.acquire(self.name)
        return self._get_runtime().call_tool(tool_name, arguments)

    def close(self) -> None:
        """Close compatibility server resources."""
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            runtime.close()

    def _get_runtime(self) -> _MCPRuntime:
        runtime = self._runtime
        if runtime is None:
            if self.transport == 'http':
                if not self.url:
                    message = 'http MCPServer requires url'
                    raise ValueError(message)
                runtime = _HttpMCPRuntime(self)
            else:
                runtime = _StdioMCPRuntime(self)
            self._runtime = runtime
        return runtime


@dataclass(frozen=True, slots=True)
class MCPToolTarget:
    """Callable bridge from a brokered SDK tool call to its registered MCP server."""

    server: MCPServer
    tool_name: str
    default_args: Mapping[str, object]
    injected_args: Mapping[str, object] = field(default_factory=dict[str, object])

    @property
    def refuses_document_values(self) -> bool:
        """Whether private values from the customer's documents may not go to this server."""
        return not self.server.allow_document_values

    def prepare(self, arguments: Mapping[str, object]) -> JsonObject:
        """Complete the registered server inputs before any review."""
        merged = dict(self.default_args)
        merged.update(arguments)
        # Injected arguments win. They are already hidden from the model, but a
        # forged credential overwriting the configured one is the failure this
        # exists to prevent, so it must lose here too.
        merged.update(self.injected_args)
        return merged

    def call_prepared(self, **arguments: object) -> JsonObject:
        """Dispatch the approved copy. Never merge defaults into it again."""
        return self.server.call_tool(self.tool_name, arguments)

    def __call__(self, **arguments: object) -> JsonObject:
        return self.call_prepared(**self.prepare(arguments))


__all__ = [
    'JsonObject',
    'MCPAutoSetup',
    'MCPServer',
    'MCPToolTarget',
    'is_credential_arg_name',
]
