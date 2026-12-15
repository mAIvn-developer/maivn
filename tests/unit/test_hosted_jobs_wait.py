"""Hosted job wait helpers, local-tool refusal and the typed 422 refusal."""

# ruff: noqa: PLR2004 - explicit fixture counts.
from __future__ import annotations

import asyncio
from typing import Any, cast

import httpx
import pytest

from maivn import Client, HostedJobLocalToolsError, HostedJobOptions, RunOptions
from maivn._internal.hosted_jobs import HostedJobsClient

_SESSION = 'job-' + 'b' * 32


def _status(state: str) -> dict[str, Any]:
    return {
        'session_id': _SESSION,
        'state': state,
        'deadline_at': '2026-10-22T23:00:00Z',
        'max_steps': 4,
        'steps_used': 1,
        'max_expense_usd': '1.00',
        'progress_position': 0,
    }


class _Http:
    """Answer ``get`` with a scripted sequence of job states."""

    def __init__(self, states: list[str]) -> None:
        self.states = states
        self.gets = 0

    async def get(self, _path: str) -> dict[str, Any]:
        state = self.states[min(self.gets, len(self.states) - 1)]
        self.gets += 1
        return _status(state)


def _jobs(http: _Http) -> HostedJobsClient:
    return HostedJobsClient(
        lambda: cast('Any', http), lambda x: cast('RunOptions', x), lambda: 'offline-only'
    )


def test_wait_polls_until_a_terminal_state() -> None:
    """``wait`` returns the first non-running status."""
    http = _Http(['running', 'running', 'completed'])
    status = _jobs(http).wait(_SESSION, poll_interval=0.01)
    assert status.state == 'completed'
    assert http.gets == 3


def test_async_wait_polls_until_a_terminal_state() -> None:
    """The async variant behaves the same."""
    http = _Http(['running', 'budget_exhausted'])
    status = asyncio.run(_jobs(http).async_wait(_SESSION, poll_interval=0.01))
    assert status.state == 'budget_exhausted'


def test_wait_times_out_with_the_last_state() -> None:
    """A job still running at the deadline raises TimeoutError naming the job."""
    http = _Http(['running'])
    with pytest.raises(TimeoutError, match=_SESSION):
        _ = _jobs(http).wait(_SESSION, timeout=0.05, poll_interval=0.01)


@pytest.mark.parametrize('timeout', [0, -1])
def test_nonpositive_wait_checks_once_and_validates_the_handle(timeout: int) -> None:
    """An immediate status check can still return an already completed job."""
    completed = _Http(['completed'])
    assert _jobs(completed).wait(_SESSION, timeout=timeout).state == 'completed'
    assert completed.gets == 1
    running = _Http(['running', 'completed'])
    with pytest.raises(TimeoutError, match=_SESSION):
        _ = asyncio.run(_jobs(running).async_wait(_SESSION, timeout=timeout))
    assert running.gets == 1
    with pytest.raises(ValueError, match='invalid hosted job'):
        _ = _jobs(running).wait('bad', timeout=timeout)
    assert running.gets == 1


def test_completion_cannot_override_simultaneous_caller_cancellation() -> None:
    """Cancelling the waiter takes precedence over a simultaneous result."""

    async def exercise() -> None:
        owner = asyncio.current_task()
        assert owner is not None

        class CancellingHttp(_Http):
            async def get(self, _path: str) -> dict[str, Any]:
                assert owner is not None
                owner.cancel()
                return _status('completed')

        _ = await _jobs(CancellingHttp([])).async_wait(_SESSION, timeout=2)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(exercise())


def test_wait_rejects_a_non_positive_poll_interval() -> None:
    """The poll interval must be positive."""
    with pytest.raises(ValueError, match='poll_interval'):
        _ = _jobs(_Http(['completed'])).wait(_SESSION, poll_interval=0)


def test_start_refuses_sdk_local_tools_before_submitting() -> None:
    """Local Python tools cannot run in a hosted job; the SDK says so before any request."""
    http = _Http(['running'])

    def lookup_order(order_id: str) -> str:
        return order_id

    with pytest.raises(ValueError, match='lookup_order') as caught:
        _ = _jobs(http).start(
            ['hi'],
            job=HostedJobOptions(idempotency_key='k', max_steps=2, max_duration_seconds=30),
            options=RunOptions(max_expense_usd='0.10', thread_id='thr-1'),
            tools=[lookup_order],
        )
    assert 'hosted job' in str(caught.value)
    assert http.gets == 0


def test_server_refusal_of_local_tools_is_a_typed_error() -> None:
    """422 hosted_job_local_tools_unsupported becomes HostedJobLocalToolsError naming the tools."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={
                'detail': 'Hosted jobs cannot run SDK-local tools: lookup_order',
                'code': 'hosted_job_local_tools_unsupported',
                'context': {'tools': ['lookup_order']},
            },
        )

    client = Client(
        api_key='test', base_url='https://example.test', transport=httpx.MockTransport(handler)
    )
    with pytest.raises(HostedJobLocalToolsError) as caught:
        _ = client.jobs.start(
            ['hi'],
            job=HostedJobOptions(idempotency_key='k', max_steps=2, max_duration_seconds=30),
            options=RunOptions(max_expense_usd='0.10', thread_id='thr-1'),
        )
    assert caught.value.status_code == 422
    assert caught.value.tool_names == ('lookup_order',)
    assert 'lookup_order' in str(caught.value)
    assert 'registered agent' in str(caught.value)


@pytest.mark.parametrize('synchronous', [True, False])
def test_wait_timeout_interrupts_an_inflight_status_read(*, synchronous: bool) -> None:
    """Both wait methods stop their local GET at the deadline."""

    class SlowHttp(_Http):
        stopped = False

        async def get(self, _path: str) -> dict[str, Any]:
            self.gets += 1
            try:
                await asyncio.sleep(0.5)
                return _status('completed')
            finally:
                self.stopped = True

    http = SlowHttp([])
    client = _jobs(http)

    def wait() -> None:
        if synchronous:
            _ = client.wait(_SESSION, timeout=0.1)
        else:
            _ = asyncio.run(client.async_wait(_SESSION, timeout=0.1))

    with pytest.raises(TimeoutError, match=_SESSION):
        wait()
    assert http.gets == 1
    assert http.stopped
