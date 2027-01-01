"""HTTP primitives for the mAIvn SDK client.

Adapted from the v1 SDK client HTTP mixin. v2 uses bearer authentication across
the public `/v1` route surface.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from http import HTTPStatus
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias, cast
from urllib.parse import quote

import httpx
from maivn_contracts.runtime.customer_scope import memory_owner_user_id
from maivn_contracts.tools.review_scope import REVIEW_HEADER, REVIEW_OUTCOME_HEADER, REVIEW_VERSION

from maivn._internal.compat.logging import get_logger
from maivn._internal.concurrent_jobs import (
    CONCURRENT_JOBS_ERROR_CODE,
    DEFAULT_CONCURRENT_JOBS_WAIT_SECONDS,
    ConcurrentJobsLimitError,
    concurrent_jobs_wait,
)
from maivn._internal.error_diagnostics import budget_message, provider_safety_message
from maivn._internal.errors import (
    HOSTED_JOB_LOCAL_TOOLS_ERROR_CODE,
    HostedJobLocalToolsError,
    MaivnHTTPError,
)
from maivn._internal.plan_limits import PLAN_LIMIT_ERROR_CODE, PlanLimitExceededError
from maivn._internal.tls import tls_context
from maivn._internal.tracing import SdkTracing
from maivn._internal.transport.leases import lease_transport

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from types import TracebackType
    from typing import BinaryIO, Self

JsonObject: TypeAlias = dict[str, Any]
JsonValue: TypeAlias = JsonObject | list[Any] | str | int | float | bool | None
HTTP_ERROR_MIN_STATUS = 400
# Looked up at call time so tests can record waits instead of sleeping.
_sleep = asyncio.sleep


review_outcome: ContextVar[Literal['no_answer', 'not_shown'] | None] = ContextVar(
    'review_outcome', default=None
)


class AsyncTransport(Protocol):
    """Minimal async transport protocol accepted by httpx.AsyncClient."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Handle one async request."""
        ...


class _TracingAsyncClient(httpx.AsyncClient):
    """Close failed hook spans while preserving httpx transport/proxy selection."""

    def __init__(self, *, tracing: SdkTracing, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._tracing = tracing

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: Any = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        try:
            return await super().send(
                request,
                stream=stream,
                auth=auth,
                follow_redirects=follow_redirects,
            )
        except BaseException as error:
            self._tracing.on_error(request, error)
            raise


class HttpJsonClient:
    """Small async JSON HTTP client with SDK auth headers."""

    @property
    def base_url(self) -> str:
        """Return the configured service origin."""
        return self._base_url

    def __init__(  # noqa: PLR0913 - keyword-only transport settings.
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
        tracing: SdkTracing | None = None,
        run_start_wait_seconds: float = DEFAULT_CONCURRENT_JOBS_WAIT_SECONDS,
    ) -> None:
        """Create an async JSON client wrapper.

        ``run_start_wait_seconds`` is the total time `post_run_start` may spend
        waiting out concurrent-job refusals before it raises.
        """
        self._base_url = base_url
        self._run_start_wait_seconds = run_start_wait_seconds
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._tracing = tracing if tracing is not None else SdkTracing.from_environment()
        self._context_lock = Lock()
        self._shared_client: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None
        self._memory_subject: str | None = None

    @property
    def memory_subject(self) -> str | None:
        """The customer subject this client was bound to, if any."""
        return self._memory_subject

    def for_user(self, user_id: str) -> HttpJsonClient:
        """Bind a developer-asserted customer subject to an independent client."""
        subject = memory_owner_user_id(user_id)
        if subject is None:
            message = 'customer memory management requires an explicit user_id'
            raise ValueError(message)
        client = HttpJsonClient(
            base_url=self._base_url,
            api_key=self._api_key,
            timeout_seconds=self._timeout_seconds,
            transport=self._transport,
            tracing=self._tracing,
            run_start_wait_seconds=self._run_start_wait_seconds,
        )
        client._memory_subject = subject
        return client

    async def __aenter__(self) -> Self:
        """Keep one connection pool open for a bounded multi-request operation."""
        loop = asyncio.get_running_loop()
        with self._context_lock:
            if self._shared_client is not None:
                message = 'HTTP client context is already open'
                raise RuntimeError(message)
            self._shared_client = (loop, self._client())
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the bounded connection pool."""
        _ = exc_type, exc, traceback
        loop = asyncio.get_running_loop()
        with self._context_lock:
            if self._shared_client is None:
                return
            owner, client = self._shared_client
            if owner is not loop:
                message = 'HTTP client context must be closed on its owning event loop'
                raise RuntimeError(message)
            self._shared_client = None
        await client.aclose()

    async def post(self, path: str, payload: JsonObject) -> JsonObject:
        """POST a JSON object and return a JSON object."""
        run = path in {'/v1/invoke', '/v1/threads'} or (
            path.startswith('/v1/threads/') and path.endswith(('/messages', '/time-travel'))
        )
        headers = self._headers()
        status = review_outcome.get()
        if status and '/interrupts/tool-approval-' in path and path.endswith('/responses'):
            headers[REVIEW_OUTCOME_HEADER] = status
        guarded = run and _asks(payload)
        if run:
            headers[REVIEW_HEADER] = REVIEW_VERSION
        async with self._request_client() as client:
            if guarded:
                # Check before starting a run. Confirm the actual response too in case
                # a rolling release routed it to a different version.
                probe = await client.head('/v1/invoke', headers=headers)
                if probe.status_code in (
                    HTTPStatus.UNAUTHORIZED,
                    HTTPStatus.FORBIDDEN,
                    HTTPStatus.TOO_MANY_REQUESTS,
                ):
                    _raise_for_status(probe)
                _check_protocol(probe)
            response = await client.post(path, json=payload, headers=headers)
            result = _response_object(response)
            if guarded:
                _check_protocol(response)
            return result

    async def post_run_start(
        self, path: str, payload: JsonObject, *, saved_answer: bool = False
    ) -> JsonObject:
        """POST a request that starts or resumes a run, waiting out concurrent-job refusals.

        Used for run starts and for answers that resume a paused run (approvals and
        interrupt responses). A request refused because too many runs are in
        progress admitted and recorded nothing, so the same request is sent again
        after the wait the platform asked for (else 5 seconds, kept within 1..30).
        When the next wait would take the total past the wait budget, the refusal
        is raised. Only a saved question can additionally wait once for a
        confirmed pending save. Other errors still surface immediately.
        """
        return await self._wait_for_admission(
            path, payload, operation='answer' if saved_answer else 'start'
        )

    async def post_checkpoint_review(self, path: str) -> JsonObject:
        """Ask for the current action again only if it was still being saved."""
        return await self._wait_for_admission(path, {}, operation='review')

    async def _wait_for_admission(
        self, path: str, payload: JsonObject, *, operation: Literal['start', 'answer', 'review']
    ) -> JsonObject:
        waited = 0.0
        retried_save = False
        while True:
            try:
                return await self.post(path, payload)
            except ConcurrentJobsLimitError as refusal:
                wait = concurrent_jobs_wait(refusal)
                if operation == 'review' or waited + wait > self._run_start_wait_seconds:
                    raise
                get_logger().info(
                    'Concurrent job limit reached (%s of %s in progress); retrying in %d seconds.',
                    _shown(refusal.in_progress),
                    _shown(refusal.limit),
                    wait,
                )
            except MaivnHTTPError as error:
                # The server can confirm that it never offered this answer.
                # A lost reply, a timeout or a generic 503 makes no such promise.
                wait = 1
                if (
                    operation == 'start'
                    or retried_save
                    or waited + wait > self._run_start_wait_seconds
                    or error.status_code != HTTPStatus.SERVICE_UNAVAILABLE
                    or error.code != 'checkpoint_storage_unavailable'
                    or not isinstance(error.detail, dict)
                    or cast('JsonObject', error.detail).get('checkpoint_save_pending') is not True
                ):
                    raise
                retried_save = True
            await _sleep(wait)
            waited += wait

    async def post_bytes(self, path: str, payload: JsonObject) -> HttpBinaryResponse:
        """POST an exact JSON selection and return authenticated binary content."""
        async with self._request_client() as client:
            response = await client.post(path, json=payload, headers=self._headers())
            _raise_for_status(response)
            return HttpBinaryResponse(content=response.content, headers=dict(response.headers))

    async def post_framed_file(
        self,
        path: str,
        *,
        control: JsonObject,
        stream: BinaryIO,
        size_bytes: int,
        source: bytes | None = None,
    ) -> JsonObject:
        """POST a bounded canonical control frame followed by raw file bytes."""
        control_bytes = json.dumps(
            control,
            ensure_ascii=True,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('ascii')
        prefix = len(control_bytes).to_bytes(4, byteorder='big')
        content_length = len(prefix) + len(control_bytes) + size_bytes + len(source or b'')

        async def body() -> AsyncGenerator[bytes]:
            yield prefix
            yield control_bytes
            while chunk := stream.read(64 * 1024):
                yield chunk
            if source is not None:
                yield source

        headers = {
            **self._headers(),
            'Accept': 'application/json',
            'Content-Type': 'application/vnd.maivn.tool-file+binary',
            'Content-Length': str(content_length),
        }
        async with self._request_client() as client:
            response = await client.post(path, content=body(), headers=headers)
            return _response_object(response)

    async def patch(self, path: str, payload: JsonObject) -> JsonObject:
        """PATCH a JSON object and return a JSON object."""
        async with self._request_client() as client:
            response = await client.patch(path, json=payload, headers=self._headers())
            return _response_object(response)

    async def delete(self, path: str) -> JsonObject:
        """DELETE a JSON object and return a JSON object."""
        async with self._request_client() as client:
            response = await client.delete(path, headers=self._headers())
            return _response_object(response)

    async def get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> JsonObject:
        """GET a JSON object."""
        async with self._request_client() as client:
            response = await client.get(
                path,
                params=params,
                headers={**self._headers(), **dict(headers or {})},
            )
            return _response_object(response)

    async def get_bytes(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> HttpBinaryResponse:
        """GET bounded response bytes and return only allowlisted transport facts."""
        async with self._request_client() as client:
            response = await client.get(
                path,
                params=params,
                headers={**self._headers(), 'Accept': 'application/octet-stream'},
            )
            _raise_for_status(response)
            return HttpBinaryResponse(
                content=response.content,
                headers=dict(response.headers),
            )

    async def stream(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Open a streaming GET response.

        The caller owns closing the returned response.
        """
        client = self._client()
        response: httpx.Response | None = None
        try:
            request = client.build_request(
                'GET',
                path,
                params=params,
                headers={**self._headers(), **dict(headers or {}), 'Accept': 'text/event-stream'},
            )
            response = await client.send(request, stream=True)
            _raise_for_status(response)
        except BaseException:
            try:
                await _close_response_and_client(response, client)
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - preserve the original failure.
                get_logger().debug('Could not finish HTTP stream cleanup after opening failed.')
            raise
        response.extensions['maivn_client'] = client
        return response

    def _client(self) -> httpx.AsyncClient:
        if self._tracing is not None:
            return _TracingAsyncClient(
                tracing=self._tracing,
                base_url=self._base_url,
                timeout=self._timeout_seconds,
                transport=lease_transport(self._transport),
                event_hooks=self._tracing.event_hooks,
                verify=tls_context(),
            )
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout_seconds,
            transport=lease_transport(self._transport),
            verify=tls_context(),
        )

    @asynccontextmanager
    async def _request_client(self) -> AsyncGenerator[httpx.AsyncClient]:
        """Reuse the bounded client on its owning loop and scope other clients per request."""
        with self._context_lock:
            shared = self._shared_client
        if shared is not None and shared[0] is asyncio.get_running_loop():
            yield shared[1]
            return
        async with self._client() as client:
            yield client

    def _headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self._api_key}',
            'Content-Type': 'application/json',
            **(
                {'X-Maivn-User-Id': quote(self._memory_subject, safe='')}
                if self._memory_subject is not None
                else {}
            ),
        }


def _asks(payload: JsonObject) -> bool:
    """Read the registration fields only. Ignore questions and user content."""

    def items(value: object) -> list[JsonObject]:
        if not isinstance(value, (list, tuple)):
            return []
        return [cast('JsonObject', v) for v in cast('list[object]', value) if isinstance(v, dict)]

    for tool in items(payload.get('tools')):
        if tool.get('approval_policy') == 'ask' or any(
            field.get('approval_choice') is not None
            for field in items(tool.get('interrupt_dependencies'))
        ):
            return True
    return any(_asks(agent) for agent in items(payload.get('agents')))


def _check_protocol(response: httpx.Response) -> None:
    if not response.is_success or response.headers.get_list(REVIEW_HEADER) != [REVIEW_VERSION]:
        raise MaivnHTTPError(
            status_code=HTTPStatus.PRECONDITION_FAILED,
            reason=(
                'This server cannot confirm the exact action for approval. '
                'Update the service before retrying.'
            ),
            code='action_review_unavailable',
        )


def _response_object(response: httpx.Response) -> JsonObject:
    _raise_for_status(response)
    if not response.content:
        return {}
    value = response.json()
    if isinstance(value, dict):
        return cast('JsonObject', value)
    message = 'expected JSON object response from mAIvn API'
    raise MaivnHTTPError(status_code=response.status_code, reason=message)


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < HTTP_ERROR_MIN_STATUS:
        return
    # Every API error reply is one envelope: `detail` (message), `code`, and
    # optionally `fields`, `retry_after` and `context`.
    body = _error_body(response)
    reason = _string_field(body, 'detail') or response.reason_phrase
    code = _string_field(body, 'code')
    if safety := provider_safety_message(code, reason):
        raise MaivnHTTPError(status_code=response.status_code, reason=safety, code=code)
    context = body.get('context') if body is not None else None
    if guidance := budget_message(
        code, cast('JsonObject', context).get('budget') if isinstance(context, dict) else None
    ):
        raise MaivnHTTPError(
            status_code=response.status_code,
            reason=guidance,
            code=code,
            detail=cast('JsonObject', context) if isinstance(context, dict) else None,
        )
    fields = _fields(body)
    if response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY and _rejects_await_for(fields):
        reason = _AWAIT_FOR_UNSUPPORTED
    retry_after = body.get('retry_after') if body is not None else None
    error_type: type[MaivnHTTPError] = MaivnHTTPError
    if code == PLAN_LIMIT_ERROR_CODE:
        error_type = PlanLimitExceededError
    elif code == HOSTED_JOB_LOCAL_TOOLS_ERROR_CODE:
        error_type = HostedJobLocalToolsError
    elif code == CONCURRENT_JOBS_ERROR_CODE:
        error_type = ConcurrentJobsLimitError
        if not isinstance(retry_after, int):
            retry_after = _header_seconds(response.headers.get('retry-after'))
    # Typed here, at the one place every non-2xx response passes through, so no
    # caller has to remember to inspect `code` before deciding whether to retry.
    # The status is carried through unchanged -- a classification, not a rewrite.
    raise error_type(
        status_code=response.status_code,
        reason=reason,
        code=code,
        detail=cast('JsonObject', context) if isinstance(context, dict) else None,
        fields=fields,
        retry_after=retry_after if isinstance(retry_after, int) else None,
    )


# An older server forbids unknown request fields, so an SDK that sends await-for
# declarations to it gets a bare field error. Name the cause instead.
_AWAIT_FOR_UNSUPPORTED = (
    'This mAIvn server is too old for depends_on_await_for: it does not accept '
    "'await_for_controls'. Upgrade to a platform release with await-for support, "
    'or remove depends_on_await_for from your tools.'
)


def _rejects_await_for(fields: list[dict[str, str]]) -> bool:
    return any(
        field['field'].split('.', 1)[0] == 'await_for_controls'
        and field['message'].startswith('Extra inputs are not permitted')
        for field in fields
    )


def _fields(body: JsonObject | None) -> list[dict[str, str]]:
    raw = body.get('fields') if body is not None else None
    if not isinstance(raw, list):
        return []
    fields: list[dict[str, str]] = []
    for item in cast('list[object]', raw):
        if isinstance(item, dict):
            entry = cast('dict[str, object]', item)
            field = entry.get('field')
            message = entry.get('message')
            if isinstance(field, str) and isinstance(message, str):
                fields.append({'field': field, 'message': message})
    return fields


def _error_body(response: httpx.Response) -> JsonObject | None:
    try:
        value = response.json()
    except (ValueError, httpx.ResponseNotRead):
        return None
    if isinstance(value, dict):
        return cast('JsonObject', value)
    return None


def _header_seconds(value: str | None) -> int | None:
    """Read a Retry-After header given in whole seconds; a date form is ignored."""
    if value is None or not value.strip().isdigit():
        return None
    return int(value.strip())


def _shown(value: int | None) -> str:
    return '?' if value is None else str(value)


def _string_field(value: JsonObject | None, key: str) -> str | None:
    if value is None:
        return None
    raw = value.get(key)
    if isinstance(raw, str) and raw:
        return raw
    return None


async def close_stream_response(response: httpx.Response) -> None:
    """Close a streaming response and its owning transient client."""
    client = response.extensions.pop('maivn_client', None)
    await _close_response_and_client(
        response, client if isinstance(client, httpx.AsyncClient) else None
    )


async def _close_response_and_client(
    response: httpx.Response | None, client: httpx.AsyncClient | None
) -> None:
    try:
        if response is not None:
            await response.aclose()
    finally:
        if client is not None:
            await client.aclose()


@dataclass(frozen=True, slots=True)
class HttpBinaryResponse:
    """Response bytes plus headers, with request URL and auth intentionally discarded."""

    content: bytes
    headers: Mapping[str, str]


__all__ = [
    'HttpBinaryResponse',
    'HttpJsonClient',
    'JsonObject',
    'JsonValue',
    'close_stream_response',
    'review_outcome',
]
