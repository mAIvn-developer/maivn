"""Per-item error capture and shared concurrency defaults for batch invocation."""

from __future__ import annotations

import asyncio
import os
import threading
from contextvars import ContextVar

import pytest

from maivn._internal.compat.invocation import (
    DEFAULT_BATCH_CONCURRENCY,
    resolve_max_concurrency,
    run_abatch,
    run_batch,
)
from maivn._internal.concurrency import cancel_and_drain


class _FlakyScope:
    """Scope double that fails for the input ``'bad'`` and tracks peak concurrency."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def invoke(self, item: object, **_kwargs: object) -> object:
        if item == 'bad':
            message = 'boom'
            raise RuntimeError(message)
        return item

    async def ainvoke(self, item: object, **_kwargs: object) -> object:
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        with self._lock:
            self.active -= 1
        if item == 'bad':
            message = 'boom'
            raise RuntimeError(message)
        return item


def test_run_batch_return_exceptions_keeps_the_other_results() -> None:
    """A failing item yields its exception in place; the rest still return."""
    results = run_batch(
        _FlakyScope(),
        ['a', 'bad', 'c'],
        max_concurrency=2,
        invoke_kwargs={},
        return_exceptions=True,
    )
    assert results[0] == 'a'
    assert isinstance(results[1], RuntimeError)
    assert results[2] == 'c'


def test_run_batch_raises_by_default() -> None:
    """Without ``return_exceptions`` the first failure propagates as before."""
    with pytest.raises(RuntimeError, match='boom'):
        _ = run_batch(_FlakyScope(), ['a', 'bad'], max_concurrency=None, invoke_kwargs={})


def test_run_abatch_return_exceptions_keeps_the_other_results() -> None:
    """Async batches capture per-item failures the same way."""
    results = asyncio.run(
        run_abatch(
            _FlakyScope(),
            ['a', 'bad', 'c'],
            max_concurrency=None,
            invoke_kwargs={},
            return_exceptions=True,
        ),
    )
    assert results[0] == 'a'
    assert isinstance(results[1], RuntimeError)
    assert results[2] == 'c'


def test_run_abatch_raises_by_default() -> None:
    """Without ``return_exceptions`` the async batch raises the item's error."""
    with pytest.raises(RuntimeError, match='boom'):
        _ = asyncio.run(
            run_abatch(_FlakyScope(), ['bad', 'a'], max_concurrency=None, invoke_kwargs={}),
        )


def test_default_concurrency_matches_thread_pool_default_and_is_shared() -> None:
    """``None`` resolves to one shared default for batch and abatch, capped by input count."""
    assert min(32, (os.cpu_count() or 1) + 4) == DEFAULT_BATCH_CONCURRENCY
    assert resolve_max_concurrency(None, 1) == 1
    assert resolve_max_concurrency(None, 1000) == DEFAULT_BATCH_CONCURRENCY


def test_run_abatch_default_concurrency_is_bounded() -> None:
    """Abatch with ``max_concurrency=None`` no longer starts every input at once."""
    scope = _FlakyScope()
    count = DEFAULT_BATCH_CONCURRENCY + 10
    _ = asyncio.run(
        run_abatch(scope, [str(i) for i in range(count)], max_concurrency=None, invoke_kwargs={}),
    )
    assert scope.peak <= DEFAULT_BATCH_CONCURRENCY


def test_agent_and_swarm_batch_forward_return_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """``Agent.batch``/``Swarm.abatch`` accept ``return_exceptions`` and keep other results."""
    from maivn import Agent, Swarm  # noqa: PLC0415 - keep the public import local to this test.

    agent = Agent(name='member', api_key='test-key', base_url='http://testserver')
    swarm = Swarm(name='batch-swarm', agents=[agent])

    def fake_invoke(_self: object, item: object, **_kwargs: object) -> object:
        if item == 'bad':
            message = 'boom'
            raise RuntimeError(message)
        return item

    async def fake_ainvoke(self: object, item: object, **kwargs: object) -> object:
        return fake_invoke(self, item, **kwargs)

    monkeypatch.setattr(Agent, 'invoke', fake_invoke)
    monkeypatch.setattr(Swarm, 'ainvoke', fake_ainvoke)

    results = agent.batch(['a', 'bad'], return_exceptions=True)
    assert results[0] == 'a'
    assert isinstance(results[1], RuntimeError)
    async_results = asyncio.run(swarm.abatch(['bad', 'b'], return_exceptions=True))
    assert isinstance(async_results[0], RuntimeError)
    assert async_results[1] == 'b'


def test_abatch_keeps_only_a_window_of_isolated_tasks() -> None:
    """Each call has its own context, and a large batch has no task per pending input."""
    marker: ContextVar[int] = ContextVar('batch_marker', default=-1)
    limit = 3
    count = 120
    peak = 0

    class Probe:
        async def ainvoke(self, value: int) -> int:
            nonlocal peak
            peak = max(peak, len(asyncio.all_tasks()))
            assert marker.get() == -1
            marker.set(value)
            await asyncio.sleep(0)
            return marker.get()

    results = asyncio.run(
        run_abatch(Probe(), range(count), max_concurrency=limit, invoke_kwargs={})
    )
    assert results == list(range(count))
    assert peak <= limit + 1


def test_abatch_failure_drains_running_calls_without_starting_waiters() -> None:
    """A failed invocation cannot leave detached work or dispatch the rest of the input."""
    started: list[int] = []
    stopped: list[int] = []

    async def exercise() -> None:
        ready = asyncio.Event()

        class Probe:
            async def ainvoke(self, value: int) -> None:
                started.append(value)
                try:
                    if value == 0:
                        await ready.wait()
                        message = 'first failure'
                        raise LookupError(message)
                    ready.set()
                    await asyncio.Event().wait()
                finally:
                    stopped.append(value)

        with pytest.raises(LookupError, match='first failure'):
            await asyncio.wait_for(
                run_abatch(Probe(), range(50), max_concurrency=2, invoke_kwargs={}), timeout=3
            )
        assert sorted(started) == [0, 1]
        assert sorted(stopped) == [0, 1]
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(exercise())


def test_abatch_caller_cancellation_never_becomes_an_item_result() -> None:
    """Even with return_exceptions, cancellation belongs to the caller."""

    async def exercise() -> None:
        started = asyncio.Event()
        closed = asyncio.Event()

        class Probe:
            async def ainvoke(self, _value: int) -> None:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    closed.set()

        task = asyncio.create_task(
            run_abatch(
                Probe(), range(10), max_concurrency=1, invoke_kwargs={}, return_exceptions=True
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()

    asyncio.run(exercise())


def test_batch_failure_order_is_independent_of_thread_completion_order() -> None:
    """Blocking batches drain all submitted inputs and raise in input order."""
    finished = threading.Event()
    later = threading.Event()

    class Probe:
        def invoke(self, value: int) -> None:
            if value == 0:
                assert finished.wait(3)
                message = 'first input'
                raise ValueError(message)
            if value == 1:
                finished.set()
                message = 'earlier completion'
                raise LookupError(message)
            later.set()

    with pytest.raises(ValueError, match='first input'):
        run_batch(Probe(), range(5), max_concurrency=2, invoke_kwargs={})
    assert later.is_set()


def test_cancellation_during_cleanup_propagates_after_the_sibling_finishes() -> None:
    """A cancellation first delivered while draining must still reach the owner."""

    async def exercise() -> None:
        started, cleaning, release, finished = (asyncio.Event() for _ in range(4))

        async def sibling() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()
                finished.set()

        child = asyncio.create_task(sibling())
        await started.wait()
        owner = asyncio.create_task(cancel_and_drain([child]))
        await asyncio.wait_for(cleaning.wait(), 2)
        try:
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            owner.cancel()
            await asyncio.sleep(0)
            assert not finished.is_set()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert finished.is_set()
        assert child.cancelled()

    asyncio.run(exercise())


def test_boolean_concurrency_is_not_an_integer_limit() -> None:
    """Reject a misconfigured limit before either invocation path starts work."""
    with pytest.raises(ValueError, match='max_concurrency'):
        run_batch(_FlakyScope(), [1], max_concurrency=True, invoke_kwargs={})
    with pytest.raises(ValueError, match='max_concurrency'):
        asyncio.run(run_abatch(_FlakyScope(), [1], max_concurrency=True, invoke_kwargs={}))
