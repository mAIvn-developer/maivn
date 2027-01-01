"""A run start refused at the concurrent-job limit is waited out, then raised.

The refusal admitted nothing, so the SDK sends the same request again after the
wait the platform asked for, within one wait budget. Every other refusal keeps
its old behaviour: raised on the first answer.
"""

# ruff: noqa: PLR2004 - explicit wait arithmetic is the point of these tests.
from __future__ import annotations

import asyncio
import json
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import AnyUrl, ValidationError

from maivn import (
    Agent,
    ApprovalDecision,
    Client,
    ClientConfig,
    ConcurrentJobsLimitError,
    HostedJobOptions,
    MaivnHTTPError,
    PlanLimitExceededError,
    RunOptions,
    Swarm,
)
from maivn._internal.plan_limits import PLAN_LIMIT_ERROR_CODE, is_plan_limit_error
from maivn._internal.retry_policy import is_transient
from maivn._internal.transport import http as http_module
from maivn._internal.transport.http import HttpJsonClient
from maivn.messages import HumanMessage

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_CODE = 'concurrent_jobs_limit_reached'
_CONTEXT = {'in_progress': 2, 'limit': 2, 'plan': 'starter'}
_ACCEPTED = {'thread_id': 'thr-sdk', 'session_id': 'ses-sdk', 'stream_position': 0}


def _refusal(
    *,
    body_retry_after: int | None = 5,
    header_retry_after: str | None = '5',
    context: dict[str, object] | None = None,
) -> httpx.Response:
    body: dict[str, object] = {
        'detail': 'Concurrent job limit reached: 2 of 2 jobs are in progress. Retry shortly.',
        'code': _CODE,
        'context': _CONTEXT if context is None else context,
    }
    if body_retry_after is not None:
        body['retry_after'] = body_retry_after
    headers = {'content-type': 'application/json'}
    if header_retry_after is not None:
        headers['retry-after'] = header_retry_after
    return httpx.Response(
        HTTPStatus.TOO_MANY_REQUESTS, content=json.dumps(body).encode(), headers=headers
    )


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record every wait instead of sleeping."""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(http_module, '_sleep', fake_sleep)
    return recorded


class _Script(httpx.AsyncBaseTransport):
    """Answer requests from a list, then repeat the last answer; keep every request."""

    def __init__(self, *answers: Callable[[], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._answers = list(answers)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Return the next scripted answer."""
        await request.aread()
        self.requests.append(request)
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return answer()


def _http(transport: _Script, *, wait_budget: float = 60.0) -> HttpJsonClient:
    return HttpJsonClient(
        base_url='http://testserver',
        api_key='test-key',
        timeout_seconds=5.0,
        transport=transport,
        run_start_wait_seconds=wait_budget,
    )


def _ok() -> httpx.Response:
    return httpx.Response(HTTPStatus.ACCEPTED, json=_ACCEPTED)


# --- the typed error ---------------------------------------------------------------


def test_the_refusal_raises_the_typed_error_with_its_counts() -> None:
    """The body's context becomes typed attributes; the wait stays on retry_after."""
    transport = _Script(_refusal)

    with pytest.raises(ConcurrentJobsLimitError) as caught:
        asyncio.run(_http(transport).post('/v1/invoke', {}))

    error = caught.value
    assert isinstance(error, MaivnHTTPError)
    assert error.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert error.code == _CODE
    assert (error.in_progress, error.limit, error.plan) == (2, 2, 'starter')
    assert error.retry_after == 5


def test_the_typed_error_is_not_a_plan_limit_and_stays_transient() -> None:
    """It is congestion, not a used-up allowance: the plan-limit predicate says no."""
    error = ConcurrentJobsLimitError(status_code=429, reason='busy', code=_CODE)

    assert not isinstance(error, PlanLimitExceededError)
    assert not is_plan_limit_error(error)
    assert is_transient(error)
    assert (error.in_progress, error.limit, error.plan) == (None, None, None)


def test_a_missing_body_retry_after_falls_back_to_the_header() -> None:
    """The header fills retry_after only when the body does not carry it."""
    transport = _Script(lambda: _refusal(body_retry_after=None, header_retry_after='7'))

    with pytest.raises(ConcurrentJobsLimitError) as caught:
        asyncio.run(_http(transport).post('/v1/invoke', {}))

    assert caught.value.retry_after == 7


def test_unusable_context_values_become_none() -> None:
    """A body that lacks or mistypes a count leaves that attribute unset."""
    transport = _Script(lambda: _refusal(context={'in_progress': 'two', 'plan': ''}))

    with pytest.raises(ConcurrentJobsLimitError) as caught:
        asyncio.run(_http(transport).post('/v1/invoke', {}))

    assert (caught.value.in_progress, caught.value.limit, caught.value.plan) == (None, None, None)


# --- waiting and retrying -------------------------------------------------------------


def _pending_save() -> httpx.Response:
    return httpx.Response(
        HTTPStatus.SERVICE_UNAVAILABLE,
        json={
            'code': 'checkpoint_storage_unavailable',
            'context': {'checkpoint_save_pending': True},
        },
    )


def test_save_and_capacity_share_the_original_wait_budget(waits: list[float]) -> None:
    """The one extra second must not restart the customer's concurrent job wait."""
    transport = _Script(_refusal, _pending_save, _refusal, _ok)
    with pytest.raises(ConcurrentJobsLimitError):
        asyncio.run(
            _http(transport, wait_budget=10).post_run_start('/response', {}, saved_answer=True)
        )
    assert waits == [5, 1]
    assert len(transport.requests) == 3


def test_save_delay_cannot_retry_a_new_run(waits: list[float]) -> None:
    """A new run is never part of a question handoff."""
    transport = _Script(_pending_save, _ok)
    with pytest.raises(MaivnHTTPError):
        asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))
    assert not waits
    assert len(transport.requests) == 1


def test_a_run_start_waits_and_resends_the_same_request(waits: list[float]) -> None:
    """Two refusals, then admission: two waits and three identical requests."""
    transport = _Script(_refusal, _refusal, _ok)

    result = asyncio.run(_http(transport).post_run_start('/v1/invoke', {'run_config': {'a': 1}}))

    assert result == _ACCEPTED
    assert waits == [5, 5]
    assert len(transport.requests) == 3
    assert len({request.content for request in transport.requests}) == 1


@pytest.mark.parametrize(
    ('body_retry_after', 'header_retry_after', 'expected'),
    [
        (2, '9', 2),  # the body wins
        (None, '3', 3),  # then the header
        (None, None, 5),  # then five seconds
        (None, 'Wed, 21 Oct 2026 07:28:00 GMT', 5),  # a date header is not seconds
        (100, None, 30),  # clamped high
        (0, None, 1),  # clamped low
    ],
)
def test_each_wait_comes_from_body_then_header_then_five_clamped(
    waits: list[float],
    body_retry_after: int | None,
    header_retry_after: str | None,
    expected: float,
) -> None:
    """The platform's wait is honoured within 1..30 seconds."""
    transport = _Script(
        lambda: _refusal(body_retry_after=body_retry_after, header_retry_after=header_retry_after),
        _ok,
    )

    asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))

    assert waits == [expected]


def test_the_default_budget_is_sixty_seconds(waits: list[float]) -> None:
    """Twelve five-second waits fit in sixty; the thirteenth refusal is raised."""
    transport = _Script(_refusal)

    with pytest.raises(ConcurrentJobsLimitError):
        asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))

    assert waits == [5] * 12
    assert len(transport.requests) == 13


def test_a_wait_that_would_overrun_the_budget_is_not_taken(waits: list[float]) -> None:
    """With seven seconds, one five-second wait fits and the second does not."""
    transport = _Script(_refusal)

    with pytest.raises(ConcurrentJobsLimitError):
        asyncio.run(_http(transport, wait_budget=7).post_run_start('/v1/invoke', {}))

    assert waits == [5]
    assert len(transport.requests) == 2


def test_a_zero_budget_raises_at_once(waits: list[float]) -> None:
    """Zero means no waiting at all."""
    transport = _Script(_refusal)

    with pytest.raises(ConcurrentJobsLimitError):
        asyncio.run(_http(transport, wait_budget=0).post_run_start('/v1/invoke', {}))

    assert waits == []
    assert len(transport.requests) == 1


def test_each_wait_is_logged_once(waits: list[float], caplog: pytest.LogCaptureFixture) -> None:
    """One plain line per wait on the SDK logger."""
    transport = _Script(_refusal, _refusal, _ok)

    with caplog.at_level(logging.INFO, logger='maivn'):
        asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith('Concurrent job limit')
    ]
    assert len(lines) == len(waits) == 2
    assert lines[0].startswith('Concurrent job limit reached (2 of 2 in progress); retrying in 5')


@pytest.mark.parametrize(
    'refusal',
    [
        lambda: httpx.Response(HTTPStatus.TOO_MANY_REQUESTS, json={'detail': 'slow down'}),
        lambda: httpx.Response(
            HTTPStatus.TOO_MANY_REQUESTS,
            json={'detail': 'busy', 'code': 'rate_limited', 'retry_after': 1},
        ),
        lambda: httpx.Response(HTTPStatus.SERVICE_UNAVAILABLE, json={'detail': 'down'}),
        lambda: httpx.Response(
            HTTPStatus.TOO_MANY_REQUESTS,
            json={'detail': 'over', 'code': 'hosted_job_project_limit', 'retry_after': 5},
        ),
    ],
)
def test_other_refusals_are_raised_on_the_first_answer(
    waits: list[float], refusal: Callable[[], httpx.Response]
) -> None:
    """No other 429, and no other status, is waited out."""
    transport = _Script(refusal)

    with pytest.raises(MaivnHTTPError) as caught:
        asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))

    assert not isinstance(caught.value, ConcurrentJobsLimitError)
    assert waits == []
    assert len(transport.requests) == 1


def test_a_plan_limit_is_still_raised_once(waits: list[float]) -> None:
    """The used-up allowance keeps its type and is never retried."""
    transport = _Script(
        lambda: httpx.Response(
            HTTPStatus.TOO_MANY_REQUESTS,
            json={'detail': 'Plan limit reached.', 'code': PLAN_LIMIT_ERROR_CODE},
        )
    )

    with pytest.raises(PlanLimitExceededError):
        asyncio.run(_http(transport).post_run_start('/v1/invoke', {}))

    assert waits == []
    assert len(transport.requests) == 1


def test_a_plain_post_never_waits(waits: list[float]) -> None:
    """Only run starts wait; every other POST raises the refusal as it is."""
    transport = _Script(_refusal)

    with pytest.raises(ConcurrentJobsLimitError):
        asyncio.run(_http(transport).post('/v1/sessions/ses-1/cancel', {}))

    assert waits == []
    assert len(transport.requests) == 1


# --- the setting ------------------------------------------------------------------------


def test_the_setting_defaults_to_sixty_and_is_bounded() -> None:
    """Seconds, default 60, 0 allowed, negatives and more than 600 refused."""
    assert ClientConfig(api_key='k').concurrent_jobs_wait_seconds == 60
    assert (
        ClientConfig(api_key='k', concurrent_jobs_wait_seconds=0).concurrent_jobs_wait_seconds == 0
    )
    assert (
        ClientConfig(api_key='k', concurrent_jobs_wait_seconds=600).concurrent_jobs_wait_seconds
        == 600
    )
    for bad in (-1, 600.5):
        with pytest.raises(ValidationError):
            _ = ClientConfig(api_key='k', concurrent_jobs_wait_seconds=bad)


def test_the_setting_reaches_the_client_from_every_source() -> None:
    """Constructor keyword, explicit config, and from_sources all carry it."""
    assert Client(api_key='k', concurrent_jobs_wait_seconds=12).concurrent_jobs_wait_seconds == 12
    configured = ClientConfig(api_key='k', concurrent_jobs_wait_seconds=3)
    assert Client(config=configured).concurrent_jobs_wait_seconds == 3
    assert (
        Client(config=configured, concurrent_jobs_wait_seconds=0).concurrent_jobs_wait_seconds == 0
    )
    assert (
        ClientConfig.from_sources(
            api_key='k', concurrent_jobs_wait_seconds=9
        ).concurrent_jobs_wait_seconds
        == 9
    )
    assert Client(api_key='k').concurrent_jobs_wait_seconds == 60


# --- every run-start and resume path uses the setting ----------------------------------


_RUN_START_PATHS = {'/v1/invoke', '/v1/threads', '/v1/jobs'}


def _is_run_start(request: httpx.Request) -> bool:
    """Report whether a request starts a run or answers a paused one."""
    path = request.url.path
    return request.method == 'POST' and (
        path in _RUN_START_PATHS
        or path.endswith(('/messages', '/time-travel', '/responses'))
        or '/approvals/' in path
    )


def _refusing_client(wait_budget: float) -> tuple[Client, list[httpx.Request]]:
    starts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if _is_run_start(request):
            starts.append(request)
            return _refusal()
        return httpx.Response(HTTPStatus.NOT_FOUND, json={'detail': 'unexpected'})

    client = Client(
        config=ClientConfig(
            api_key='test-key',
            base_url=AnyUrl('http://testserver'),
            concurrent_jobs_wait_seconds=wait_budget,
        ),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )
    return client, starts


def _message() -> list[HumanMessage]:
    return [HumanMessage(message_id='msg-user', content='hello')]


def _consume(events: Iterator[object]) -> None:
    for _ in events:
        pass


async def _aconsume(client: Client) -> None:
    async for _ in client.astream(_message(), options=RunOptions(thread_id='thr-sdk')):
        pass


_PATHS: dict[str, Callable[[Client], object]] = {
    'invoke': lambda c: c.invoke(_message(), options=RunOptions(thread_id='thr-sdk')),
    'ainvoke': lambda c: asyncio.run(
        c.ainvoke(_message(), options=RunOptions(thread_id='thr-sdk'))
    ),
    'stream': lambda c: _consume(c.stream(_message(), options=RunOptions(thread_id='thr-sdk'))),
    'astream': lambda c: asyncio.run(_aconsume(c)),
    'start_thread': lambda c: c.start_thread(_message(), options=RunOptions(thread_id='thr-sdk')),
    'post_thread_message': lambda c: c.post_thread_message('thr-sdk', _message()),
    'time_travel_thread': lambda c: c.time_travel_thread(
        'thr-sdk', checkpoint_id='ses-1', message=_message()
    ),
    'time_travel_thread_stream': lambda c: _consume(
        c.time_travel_thread_stream('thr-sdk', checkpoint_id='ses-1', message=_message())
    ),
    'jobs.start': lambda c: c.jobs.start(
        _message(),
        job=HostedJobOptions(idempotency_key='once', max_steps=4, max_duration_seconds=30),
        options=RunOptions(max_expense_usd='1.00'),
    ),
    'jobs.astart': lambda c: asyncio.run(
        c.jobs.astart(
            _message(),
            job=HostedJobOptions(idempotency_key='once', max_steps=4, max_duration_seconds=30),
            options=RunOptions(max_expense_usd='1.00'),
        )
    ),
    # Answers that resume a paused run.
    'submit_approval': lambda c: c.submit_approval('thr-sdk', 'int-1', decision=_decision()),
    'asubmit_approval': lambda c: asyncio.run(
        c.asubmit_approval('thr-sdk', 'int-1', decision=_decision())
    ),
    'submit_interrupt_response': lambda c: c.submit_interrupt_response(
        'thr-sdk', 'int-1', answer='US East', responded_by='usr-sdk'
    ),
    'asubmit_interrupt_response': lambda c: asyncio.run(
        c.asubmit_interrupt_response('thr-sdk', 'int-1', answer='US East', responded_by='usr-sdk')
    ),
    'Agent.submit_approval': lambda c: Agent(name='assistant', client=c).submit_approval(
        'thr-sdk', 'int-1', decision=_decision()
    ),
    'Agent.asubmit_approval': lambda c: asyncio.run(
        Agent(name='assistant', client=c).asubmit_approval('thr-sdk', 'int-1', decision=_decision())
    ),
    'Swarm.submit_approval': lambda c: Swarm(name='team', client=c).submit_approval(
        'thr-sdk', 'int-1', decision=_decision()
    ),
    'Swarm.asubmit_approval': lambda c: asyncio.run(
        Swarm(name='team', client=c).asubmit_approval('thr-sdk', 'int-1', decision=_decision())
    ),
}


def _decision() -> ApprovalDecision:
    return ApprovalDecision(approved=True, decided_by='usr-sdk', reason='ok')


@pytest.mark.parametrize('name', sorted(_PATHS))
def test_every_run_start_path_waits_within_the_configured_budget(
    waits: list[float], name: str
) -> None:
    """Ten seconds of budget: two five-second waits, three identical starts, then raise."""
    client, starts = _refusing_client(10)

    with pytest.raises(ConcurrentJobsLimitError):
        _PATHS[name](client)

    assert waits == [5, 5]
    assert len(starts) == 3
    assert len({request.content for request in starts}) == 1


@pytest.mark.parametrize('name', sorted(_PATHS))
def test_every_run_start_path_raises_at_once_with_a_zero_budget(
    waits: list[float], name: str
) -> None:
    """Zero budget: one start, no wait."""
    client, starts = _refusing_client(0)

    with pytest.raises(ConcurrentJobsLimitError):
        _PATHS[name](client)

    assert waits == []
    assert len(starts) == 1


def test_a_stream_refused_then_admitted_yields_its_events(waits: list[float]) -> None:
    """The refusal comes before the first event; after the wait the stream runs normally."""
    attempts: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            attempts.append(request.content)
            if len(attempts) == 1:
                return _refusal()
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': 'ses-sdk', 'stream_position': 0}
            )
        assert request.url.path == '/v1/sessions/ses-sdk/events'
        return httpx.Response(
            HTTPStatus.OK,
            headers={'content-type': 'text/event-stream'},
            content=(
                'id: 1\nevent: final\n'
                'data: {"event_id":"evt-2","ordinal":"ord-2","type":"final",'
                '"session_id":"ses-sdk","root_event_id":"evt-root",'
                '"payload":{"message":{"message_id":"msg-final","role":"assistant",'
                '"content":"done","ts":"2026-07-04T12:00:00Z"},'
                '"assistant_id":"orchestrator_agent","stop_reason":"end_turn",'
                '"tool_calls":{"count":0,"names":[]}},'
                '"ts":"2026-07-04T12:00:00Z"}\n\n'
            ),
        )

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )

    response = client.invoke(_message(), options=RunOptions(thread_id='thr-sdk'))

    assert response.response == 'done'
    assert waits == [5]
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


def test_an_answer_refused_then_admitted_is_recorded_once(waits: list[float]) -> None:
    """A refused answer is resent unchanged after the wait and then accepted."""
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/v1/threads/thr-sdk/interrupts/int-1/responses'
        bodies.append(request.content)
        if len(bodies) == 1:
            return _refusal()
        return httpx.Response(HTTPStatus.ACCEPTED, json=_ACCEPTED)

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )

    accepted = client.submit_interrupt_response(
        'thr-sdk', 'int-1', answer='US East', responded_by='usr-sdk'
    )

    assert accepted.session_id == 'ses-sdk'
    assert waits == [5]
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]


def test_cancel_is_not_waited_out(waits: list[float]) -> None:
    """Cancelling neither starts nor resumes a run, so its refusal is raised as it is."""
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return _refusal()

    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
        private_data_store=None,
    )

    with pytest.raises(ConcurrentJobsLimitError):
        client.cancel('ses-sdk')

    assert waits == []
    assert len(attempts) == 1
