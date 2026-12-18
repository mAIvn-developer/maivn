"""The six connected presets share one authenticated, retry-safe delivery boundary."""

from __future__ import annotations

import json
from typing import Any

import pytest

from maivn import Agent
from maivn._internal.connection_events import SEND_ATTEMPTS
from maivn.connection_events import TriggerPublisher


class Capture(TriggerPublisher):
    """Capture signed delivery inputs without a provider."""

    def __init__(self) -> None:
        """Start with an accepting receiver."""
        super().__init__(
            receiver_url='http://localhost/v1/connections/c/events',
            connection_id='c',
            secret='fixture',  # noqa: S106 - Synthetic fixture.
        )
        self.bodies: list[dict[str, Any]] = []
        self.status = 202

    def _send(self, body: bytes, *, require_dispatch: bool = False) -> int:
        assert require_dispatch
        self.bodies.append(json.loads(body))
        return self.status


def test_all_presets_and_repeated_delivery() -> None:
    """Match each preset to its publisher and verify stable delivery keys."""
    agent = Agent('triage', api_key='fixture')
    publisher = Capture()
    first = publisher.approval('thread', 'decision', approved=False)
    assert first == publisher.approval('thread', 'decision', approved=False)
    assert publisher.bodies.pop() == publisher.bodies[0]
    publisher.external_file('bucket', 'file', 'v1')
    publisher.calendar_event('calendar', 'meeting', '3', cancelled=True)
    cursor = publisher.poll('rss', None, fetch=lambda _: (b'first', 'v1'))
    assert (
        publisher.poll('rss', cursor, fetch=lambda tag: None if tag == 'v1' else (b'bad', None))
        == cursor
    )
    assert publisher.poll('rss', cursor, fetch=lambda _: (b'first', 'v2')).revision == 0
    assert publisher.poll('rss', cursor, fetch=lambda _: (b'second', 'v3')).revision == 1
    publisher.ticket('desk', 'ticket', 'v2', status='open')
    ack: list[bool] = []
    publisher.queue_message('queue', 'message', {'ref': 3}, acknowledge=lambda: ack.append(True))
    assert ack == [True]
    builders = [
        agent.on_approval('c'),
        agent.on_external_file('c'),
        agent.on_calendar_event('c'),
        agent.on_feed_change('c'),
        agent.on_ticket('c'),
        agent.on_queue_message('c'),
    ]
    for builder, body in zip(builders, publisher.bodies, strict=True):
        assert body['event_type'] == builder.source.model_dump()['event_type']
        assert body['format'] == 'maivn.trigger.v1'
        assert builder.source.model_dump()['connection_id'] == 'c'
    assert len({body['delivery_id'] for body in publisher.bodies}) == len(builders)
    assert agent.on_handoff('parent').source.model_dump()['origin_trigger_id'] == 'parent'
    assert (
        agent.on_missing_event('paid', deadline_seconds=300).source.model_dump()['fire_when']
        == 'condition_missing'
    )
    with pytest.raises(ValueError, match='origin trigger'):
        agent.on_handoff('')


def test_failed_delivery_keeps_lease_and_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep work retryable across a receiver failure."""

    def skip_wait(_seconds: float) -> None:
        return

    monkeypatch.setattr('maivn._internal.event_publisher.time.sleep', skip_wait)
    publisher = Capture()
    publisher.status = 503
    with pytest.raises(RuntimeError, match='503'):
        publisher.queue_message('q', 'id', {}, acknowledge=lambda: pytest.fail('early ack'))
    assert publisher.bodies == [publisher.bodies[0]] * 3
    cursor = publisher.poll('rss', None, fetch=lambda _: (b'initial', None))
    with pytest.raises(RuntimeError):
        publisher.poll('rss', cursor, fetch=lambda _: (b'changed', None))
    original = publisher.bodies[-1]
    publisher.status = 202
    publisher.poll('rss', cursor, fetch=lambda _: (b'changed', None))
    assert original == publisher.bodies[-1]
    with pytest.raises(ValueError, match='2 MiB'):
        publisher.poll('rss', cursor, fetch=lambda _: (bytes(2097153), None))
    with pytest.raises(ValueError, match='stable'):
        publisher.queue_message('q', '', {}, acknowledge=lambda: pytest.fail('invalid ack'))


def test_saved_feed_replay_and_calendar_removal_are_distinct() -> None:
    """Keep a replayable digest and distinguish a window exit from a cancellation."""
    publisher = Capture()
    initial = publisher.poll('feed', None, fetch=lambda _: (b'a', None))
    changed = publisher.poll('feed', initial, fetch=lambda _: (b'b', None))
    publisher.feed_change('feed', changed.digest, changed.revision)
    assert publisher.bodies[0] == publisher.bodies[1]
    with pytest.raises(ValueError, match='digest'):
        publisher.feed_change('feed', 'bad', 1)
    with pytest.raises(ValueError, match='positive'):
        publisher.feed_change('feed', changed.digest, 0)
    publisher.calendar_event('cal', 'evt', 'v', removed=True)
    data = publisher.bodies[-1]['data']
    assert data['removed'] is True
    assert data['cancelled'] is False


def test_publisher_validation_and_non_retryable_delivery_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate publisher inputs, non-retryable statuses, and transport failures."""
    sleeps: list[float] = []
    monkeypatch.setattr('maivn._internal.event_publisher.time.sleep', sleeps.append)

    publisher = Capture()
    with pytest.raises(ValueError, match='128 KiB'):
        publisher.queue_message('q', 'id', {'big': 'x' * 135_000}, acknowledge=lambda: None)
    with pytest.raises(ValueError, match='explicit approval decision'):
        publisher.approval('thread', 'interrupt', approved=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='Cancellation must be a boolean'):
        publisher.calendar_event('cal', 'evt', '1', cancelled=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='Ticket status'):
        publisher.ticket('desk', 'ticket', '1', status='   ')
    with pytest.raises(ValueError, match='stable feed ID'):
        publisher.poll('', None, fetch=lambda _: (b'x', None))
    with pytest.raises(ValueError, match='first poll needs a complete response'):
        publisher.poll('feed', None, fetch=lambda _: None)

    publisher.status = 400
    with pytest.raises(RuntimeError, match='status 400'):
        publisher.external_file('bucket', 'obj', 'v1')
    assert len(publisher.bodies) == 1
    assert sleeps == []

    class BrokenSender(Capture):
        def _send(self, body: bytes, *, require_dispatch: bool = False) -> int:
            assert require_dispatch
            assert body
            raise OSError

    broken = BrokenSender()
    with pytest.raises(RuntimeError, match='status None'):
        broken.external_file('bucket', 'obj', 'v1')
    assert len(sleeps) == SEND_ATTEMPTS - 1
