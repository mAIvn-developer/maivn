"""Verbose terminal reporting wrapped around a scope's event stream."""

from __future__ import annotations

from typing import TYPE_CHECKING

from maivn._internal.api.async_stream import close_async_iterator
from maivn._internal.compat.invocation import response_from_stream_events
from maivn._internal.stream_response import StreamResponse

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator, Iterator

    from maivn._internal.models import InvokeResponse, StreamEvent
    from maivn._internal.reporting.terminal_reporter.base import BaseReporter


def reported_stream(
    events: Iterator[StreamEvent],
    reporter: BaseReporter,
) -> Generator[StreamEvent, None, None]:
    """Yield an event stream while rendering its v1-visible verbose report."""
    try:
        for event in events:
            yield report_event(event, reporter)
    finally:
        close = getattr(events, 'close', None)
        if callable(close):
            close()


async def reported_response(
    events: AsyncIterator[StreamEvent], reporter: BaseReporter | None
) -> InvokeResponse:
    """Report progress live and retain only what the final response needs."""
    response = StreamResponse()
    try:
        async for event in events:
            response.add(report_event(event, reporter))
    finally:
        await close_async_iterator(events)
    return response.finish()


def report_event(event: StreamEvent, reporter: BaseReporter | None) -> StreamEvent:
    """Render one event and finalize the report without mutating canonical event fields.

    Only the run's own ``final`` prints the answer and execution summary. A
    delegated sub-agent or swarm member finishing is a step inside the run, so its
    ``final`` (stamped with ``parent_session_id``) must not print a second answer
    and a summary of its own.
    """
    if reporter is None:
        return event
    reporter.report_event(event)
    if event.event_type == 'final' and not event.data.get('parent_session_id'):
        reporter.report_response(response_from_stream_events((event,)))
    return event
