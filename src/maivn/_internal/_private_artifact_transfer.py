"""Bounded private-byte streaming and atomic local downloads."""

from __future__ import annotations

import os
import tempfile
from contextlib import aclosing, suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from maivn._internal.api.async_stream import stream_async_items
from maivn._internal.concurrency import run_owned_worker as _finish_file_operation

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
    from os import PathLike


def stream_private_bytes(
    factory: Callable[[], AsyncIterator[bytes]],
) -> Iterator[bytes]:
    """Bridge one privately authorized byte stream without collecting it."""
    return stream_async_items(
        factory,
        worker_name='maivn-private-artifact-stream',
        join_timeout=5.0,
    )


async def save_private_stream(
    path: str | PathLike[str],
    stream: AsyncGenerator[bytes, None],
) -> Path:
    """Close the source on every exit and publish the file only after all bytes are saved."""
    async with aclosing(stream):
        destination = Path(path)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='wb',
                dir=destination.parent,
                prefix=f'.{destination.name}.',
                suffix='.tmp',
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                async for chunk in stream:
                    await _finish_file_operation(partial(handle.write, chunk))
                await _finish_file_operation(handle.flush)
                await _finish_file_operation(partial(os.fsync, handle.fileno()))
            temporary_path.replace(destination)
        except BaseException:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)
            raise
    return destination
