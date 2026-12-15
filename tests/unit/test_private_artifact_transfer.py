"""Private transfers close workers and keep failed writes out of the destination."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event, Thread
from typing import TYPE_CHECKING, cast

import pytest

from maivn._internal import _private_artifact_transfer as transfer
from maivn._internal.concurrency import run_file_io
from maivn._internal.private_artifacts import (
    PrivateArtifactError,
    _sync_byte_stream,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator
    from pathlib import Path

_WAIT_SECONDS = 3.0
_VALUE = 'synthetic-private-value'


@pytest.mark.parametrize('where', ['factory', 'cleanup'])
def test_sync_private_stream_reports_a_value_free_terminal_failure(where: str) -> None:
    """Producer startup and closure failures reach the waiter without private detail."""
    completed = Event()
    errors: list[BaseException] = []

    class Chunks:
        def __aiter__(self) -> Chunks:
            return self

        async def __anext__(self) -> bytes:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            raise RuntimeError(_VALUE)

    def factory() -> AsyncIterator[bytes]:
        if where == 'factory':
            raise RuntimeError(_VALUE)
        return Chunks()

    def consume() -> None:
        try:
            list(_sync_byte_stream(factory))
        except BaseException as error:  # noqa: BLE001 - capture across the worker boundary.
            errors.append(error)
        finally:
            completed.set()

    consumer = Thread(target=consume, daemon=True)
    consumer.start()
    assert completed.wait(timeout=_WAIT_SECONDS)
    consumer.join(timeout=_WAIT_SECONDS)
    assert len(errors) == 1
    error = errors[0]
    assert type(error) is PrivateArtifactError
    assert _VALUE not in str(error)
    assert error.__context__ is None
    assert error.__cause__ is None


def test_sync_private_stream_close_cancels_an_inflight_read() -> None:
    """Closing a partially read stream cancels the next read and releases the source."""
    reading = Event()
    closed = Event()

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            yield b'fixture'
            reading.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    stream = cast('Generator[bytes, None, None]', _sync_byte_stream(chunks))
    try:
        assert next(stream) == b'fixture'
        assert reading.wait(timeout=_WAIT_SECONDS)
    finally:
        stream.close()
    assert closed.is_set()


@pytest.mark.parametrize('blocked_operation', [1, 3], ids=['write', 'fsync'])
def test_cancelled_private_save_waits_for_disk_and_keeps_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    blocked_operation: int,
) -> None:
    """Repeated cancellation keeps the private file open until its worker releases it."""
    destination = tmp_path / 'private.download'
    destination.write_bytes(b'existing')
    entered = Event()
    release = Event()
    source_closed = Event()
    calls = 0
    finish_operation = transfer._finish_file_operation  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            yield b'fixture'
        finally:
            source_closed.set()

    async def block_one_operation(callback: Callable[[], object]) -> None:
        nonlocal calls
        calls += 1
        if calls != blocked_operation:
            await finish_operation(callback)
            return

        def operation() -> object:
            entered.set()
            if not release.wait(timeout=_WAIT_SECONDS):
                message = 'synthetic disk operation timed out'
                raise RuntimeError(message)
            return callback()

        await finish_operation(operation)

    monkeypatch.setattr(transfer, '_finish_file_operation', block_one_operation)

    async def scenario() -> None:
        writing = asyncio.create_task(transfer.save_private_stream(destination, chunks()))
        try:
            assert await asyncio.to_thread(entered.wait, _WAIT_SECONDS)
            writing.cancel()
            await asyncio.sleep(0)
            writing.cancel()
            await asyncio.sleep(0)
            assert not writing.done()
            assert await asyncio.to_thread(lambda: bool(list(tmp_path.glob('.*.tmp'))))
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(writing, timeout=_WAIT_SECONDS)

    asyncio.run(scenario())

    assert source_closed.is_set()
    assert destination.read_bytes() == b'existing'
    assert list(tmp_path.iterdir()) == [destination]


def test_private_writes_progress_with_a_saturated_tool_pool(tmp_path: Path) -> None:
    """Cancellation-safe writes have independent capacity and inherit the caller context."""
    destination = tmp_path / 'private.download'
    caller = ContextVar('fixture_caller', default='unknown')

    async def chunks() -> AsyncGenerator[bytes, None]:
        yield b'fixture'

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = Event()
        started = asyncio.Event()

        def occupy_worker() -> None:
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=_WAIT_SECONDS * 2)

        worker = loop.run_in_executor(None, occupy_worker)
        try:
            await asyncio.wait_for(started.wait(), _WAIT_SECONDS)
            caller.set('owner')
            assert await run_file_io(caller.get) == 'owner'
            saving = asyncio.create_task(transfer.save_private_stream(destination, chunks()))
            done, _ = await asyncio.wait({saving}, timeout=_WAIT_SECONDS)
        finally:
            release.set()
            await worker
        assert await saving == destination
        assert done, 'file publication waited for the sync tool pool to clear'

    asyncio.run(exercise())
    assert destination.read_bytes() == b'fixture'


def test_failed_private_write_closes_source_and_keeps_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disk error after one received chunk releases the source and staging file."""
    destination = tmp_path / 'private.download'
    destination.write_bytes(b'existing')
    closed = Event()

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            yield b'fixture'
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def fail_write(_operation: Callable[[], object]) -> None:
        raise OSError(_VALUE)

    monkeypatch.setattr(transfer, '_finish_file_operation', fail_write)
    with pytest.raises(OSError, match=_VALUE):
        asyncio.run(transfer.save_private_stream(destination, chunks()))

    assert closed.is_set()
    assert destination.read_bytes() == b'existing'
    assert list(tmp_path.iterdir()) == [destination]
