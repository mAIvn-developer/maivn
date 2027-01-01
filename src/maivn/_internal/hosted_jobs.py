"""Explicit detached jobs; closing this SDK never cancels their server work."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from typing import TYPE_CHECKING, Any

from maivn_contracts.jobs import HostedJobOptions, HostedJobStatus

from maivn._internal.api.async_stream import run_blocking
from maivn._internal.concurrency import run_with_timeout
from maivn._internal.wire import (
    invocation_options,
    message_payloads,
    optional_run_options,
    run_config_payload,
    skill_selection_payload,
    to_contract_messages,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from maivn._internal.models import RunOptions
    from maivn._internal.own_vault import OwnVault
    from maivn._internal.transport.http import HttpJsonClient
    from maivn.messages import SdkMessagesInput


DEFAULT_JOB_POLL_INTERVAL_SECONDS = 2.0


def _check_poll_interval(poll_interval: float) -> None:
    if not poll_interval > 0:
        message = 'poll_interval must be greater than 0 seconds'
        raise ValueError(message)


def _refuse_local_tools(tools: Sequence[object]) -> None:
    if not tools:
        return
    names = [
        str(getattr(tool, 'name', None) or getattr(tool, '__name__', type(tool).__name__))
        for tool in tools
    ]
    message = (
        f'hosted jobs cannot run SDK-local Python tools: {", ".join(names)}. A hosted job '
        'runs on the platform without this process. Use a registered agent whose tools are '
        'hosted (MCP or platform tools), or run the agent with invoke() instead.'
    )
    raise ValueError(message)


class HostedJobsClient:
    """No SDK-local tools, automatic resume, provider retries or private-value restoration."""

    def __init__(
        self,
        http: Callable[[], HttpJsonClient],
        options: Callable[[RunOptions | None], RunOptions],
        api_key: Callable[[], str],
        default_thread_id: Callable[[], str | None] | None = None,
        own_vault: OwnVault | None = None,
    ) -> None:
        """Bind the existing HTTP transport and caller run options."""
        self._http, self._options = http, options
        self._default_thread_id = default_thread_id
        self._api_key = api_key
        self._own_vault = own_vault

    def start(
        self,
        messages: SdkMessagesInput,
        *,
        job: HostedJobOptions,
        options: RunOptions,
        private_data: Mapping[object, object] | None = None,
        tools: Sequence[object] = (),
    ) -> HostedJobStatus:
        """Start immediately with all bounds and an exact options.max_expense_usd."""
        return run_blocking(
            lambda: self.astart(
                messages, job=job, options=options, private_data=private_data, tools=tools
            )
        )

    async def astart(
        self,
        messages: SdkMessagesInput,
        *,
        job: HostedJobOptions,
        options: RunOptions,
        private_data: Mapping[object, object] | None = None,
        tools: Sequence[object] = (),
    ) -> HostedJobStatus:
        """Start a bounded server job without transferring lifetime to this client.

        ``tools`` exists only to refuse SDK-local Python tools before anything is
        sent: a hosted job runs without this process, so they could never run.
        """
        _refuse_local_tools(tools)
        if not options.thread_id:
            configured = self._default_thread_id() if self._default_thread_id is not None else None
            thread_id = (
                configured
                or 'thr-job-'
                + hmac.new(
                    self._api_key().encode(),
                    b'maivn-hosted-job-thread-v1\0' + job.idempotency_key.encode(),
                    hashlib.sha256,
                ).hexdigest()
            )
            options = options.model_copy(update={'thread_id': thread_id})
        resolved = self._options(options)
        if resolved.max_expense_usd is None:
            message = 'hosted jobs require explicit max_expense_usd'
            raise ValueError(message)
        if resolved.session_id is not None:
            message = 'hosted job session identities are server assigned'
            raise ValueError(message)
        outgoing = message_payloads(messages)
        if self._own_vault is not None:
            self._own_vault.refuse_declared(to_contract_messages(messages), private_data)
            outgoing = self._own_vault.cover_messages(
                outgoing, user_id=resolved.user_id, thread_id=resolved.thread_id
            )
        invoke: dict[str, Any] = {
            'messages': outgoing,
            'run_config': run_config_payload(resolved),
            **optional_run_options(resolved),
            **skill_selection_payload(resolved),
            **invocation_options((), private_data=private_data, force_final_tool=False),
        }
        payload = {**job.model_dump(mode='json'), 'invoke': invoke}
        return HostedJobStatus.model_validate(
            await self._http().post_run_start('/v1/jobs', payload)
        )

    def get(self, session_id: str) -> HostedJobStatus:
        """Read durable shielded progress/output after disconnect or owner loss."""
        return run_blocking(lambda: self.aget(session_id))

    async def aget(self, session_id: str) -> HostedJobStatus:
        """Read the durable shielded status without a local run handle."""
        return HostedJobStatus.model_validate(await self._http().get(self._path(session_id)))

    def wait(
        self,
        session_id: str,
        *,
        timeout: float | None = None,
        poll_interval: float = DEFAULT_JOB_POLL_INTERVAL_SECONDS,
    ) -> HostedJobStatus:
        """Poll :meth:`get` until the job leaves ``running``; return that final status.

        A positive timeout includes in-flight requests. A nonpositive timeout
        checks once. If the job is still running, waiting raises TimeoutError
        without cancelling the job.
        """
        return run_blocking(
            lambda: self.async_wait(session_id, timeout=timeout, poll_interval=poll_interval)
        )

    async def async_wait(
        self,
        session_id: str,
        *,
        timeout: float | None = None,  # noqa: ASYNC109 - public wait API allows a zero-time poll
        poll_interval: float = DEFAULT_JOB_POLL_INTERVAL_SECONDS,
    ) -> HostedJobStatus:
        """Asynchronously poll until the job leaves ``running``; see :meth:`wait`."""
        _check_poll_interval(poll_interval)
        if timeout is None:
            return await self._poll_to_completion(session_id, poll_interval)
        message = f'hosted job {session_id} was still running when the wait timed out'
        if timeout <= 0:
            status = await self.aget(session_id)
            if status.state != 'running':
                return status
            raise TimeoutError(message)
        try:
            return await run_with_timeout(
                self._poll_to_completion(session_id, poll_interval), timeout=timeout
            )
        except TimeoutError:
            raise TimeoutError(message) from None

    async def _poll_to_completion(self, session_id: str, poll_interval: float) -> HostedJobStatus:
        while True:
            status = await self.aget(session_id)
            if status.state != 'running':
                return status
            await asyncio.sleep(poll_interval)

    def cancel(self, session_id: str) -> HostedJobStatus:
        """Request durable cancellation; it cannot undo in-flight external effects."""
        return run_blocking(lambda: self.acancel(session_id))

    async def acancel(self, session_id: str) -> HostedJobStatus:
        """Commit cancellation through the owning server authority."""
        return HostedJobStatus.model_validate(
            await self._http().post(self._path(session_id) + '/cancel', {})
        )

    @staticmethod
    def _path(session_id: str) -> str:
        # Server job identities are ASCII UUID-derived segments, not arbitrary paths.
        if (
            not session_id.startswith('job-')
            or len(session_id) != len('job-') + 32
            or any(c not in '0123456789abcdef' for c in session_id[4:])
        ):
            message = 'invalid hosted job session identity'
            raise ValueError(message)
        return '/v1/jobs/' + session_id
