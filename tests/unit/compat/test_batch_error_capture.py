"""Per-item error capture and shared concurrency defaults for batch invocation."""

from __future__ import annotations

import asyncio
import os
import threading

import pytest

from maivn._internal.compat.invocation import (
    DEFAULT_BATCH_CONCURRENCY,
    resolve_max_concurrency,
    run_abatch,
    run_batch,
)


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
