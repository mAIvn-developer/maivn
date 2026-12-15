"""Ordered, bounded execution for SDK calls and decision work."""

from __future__ import annotations

import asyncio
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from contextvars import copy_context
from functools import partial
from typing import TYPE_CHECKING, ParamSpec, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable, Sequence
    from concurrent.futures import Future

_Input = TypeVar('_Input')
_Output = TypeVar('_Output')
_Params = ParamSpec('_Params')

# Sync tools can occupy the event loop's entire default pool while they wait
# for nested SDK calls. File operations must be able to finish independently.
# No thread starts before the first submission.
_FILE_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='maivn-file')


async def run_file_io(
    operation: Callable[_Params, _Output], /, *args: _Params.args, **kwargs: _Params.kwargs
) -> _Output:
    """Run SDK file I/O outside the sync tool pool, preserving the caller's context."""
    call = partial(operation, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_FILE_WORKERS, copy_context().run, call)


async def run_owned_worker(
    operation: Callable[_Params, _Output], /, *args: _Params.args, **kwargs: _Params.kwargs
) -> _Output:
    """Let an in-flight file mutation settle before propagating cancellation."""
    worker = asyncio.create_task(run_file_io(operation, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(worker)
        if not worker.cancelled():
            worker.exception()
        raise


async def cancel_and_drain(tasks: Iterable[asyncio.Task[_Output]]) -> None:
    """Retrieve all outcomes even if the owner is cancelled again during cleanup."""
    owned = tuple(tasks)
    if not owned:
        return
    for task in owned:
        task.cancel()
    completion = asyncio.gather(*owned, return_exceptions=True)
    cancelled: asyncio.CancelledError | None = None
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError as exc:
            cancelled = exc
    completion.result()
    if cancelled is not None:
        raise cancelled


async def run_with_timeout(
    operation: Coroutine[object, object, _Output],
    *,
    timeout: float,  # noqa: ASYNC109 - drain the child before reporting timeout or cancellation
) -> _Output:
    """Keep owner cancellation distinct from simultaneous child completion."""
    task = asyncio.create_task(operation)
    try:
        if timeout > 0:
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if done:
                return task.result()
    except BaseException:
        await cancel_and_drain([task])
        raise
    await cancel_and_drain([task])
    raise TimeoutError


async def ordered_map(
    inputs: Sequence[_Input],
    invoke: Callable[[_Input], Coroutine[object, object, _Output]],
    limit: int,
) -> list[_Output]:
    """Run at most ``limit`` isolated tasks, preserving input order and context.

    A semaphore alone would retain a task and its context for every input.
    Check all completions before admitting new work after a failure.
    """
    if limit < 1 and inputs:
        message = 'Concurrency must be positive'
        raise ValueError(message)
    pending: dict[asyncio.Task[_Output], int] = {}
    results: dict[int, _Output] = {}
    index = 0
    try:
        while index < len(inputs) or pending:
            while index < len(inputs) and len(pending) < limit:
                pending[asyncio.create_task(invoke(inputs[index]))] = index
                index += 1
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(done, key=pending.__getitem__):
                results[pending.pop(task)] = task.result()
    except BaseException:
        await cancel_and_drain(pending)
        raise
    return [results[i] for i in range(len(inputs))]


def threaded_map(
    inputs: Sequence[_Input],
    invoke: Callable[[_Input], _Output],
    limit: int,
    *,
    return_exceptions: bool,
) -> list[_Output | BaseException]:
    """Bound submitted futures while draining the batch and reporting failures in input order."""
    if not inputs:
        return []
    pending: dict[Future[_Output], int] = {}
    results: dict[int, _Output | BaseException] = {}
    index = 0
    with ThreadPoolExecutor(max_workers=limit) as executor:
        while index < len(inputs) or pending:
            while index < len(inputs) and len(pending) < limit:
                pending[executor.submit(invoke, inputs[index])] = index
                index += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                error = future.exception()
                results[pending.pop(future)] = error if error is not None else future.result()
    ordered = [results[i] for i in range(len(inputs))]
    if not return_exceptions:
        for outcome in ordered:
            if isinstance(outcome, BaseException):
                raise outcome
    return ordered
