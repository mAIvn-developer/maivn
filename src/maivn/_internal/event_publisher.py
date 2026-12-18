"""Developer-hosted adapters. No provider credentials cross the receiver boundary."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING

from maivn._internal.connection_events import RETRYABLE_STATUSES, SEND_ATTEMPTS, SignedSender

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_MAX_ID = 512
_MAX_STATUS = 128
_MAX_BYTES = 128 * 1024
_MAX_FEED = 2 * 1024 * 1024


def _valid_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _feed_digest(body: object) -> str:
    if not isinstance(body, bytes) or len(body) > _MAX_FEED:
        message = 'Expected at most 2 MiB of feed bytes'
        raise ValueError(message)
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class ChangeCursor:
    """Persist per feed after a successful poll, alongside its configured URL."""

    digest: str
    revision: int
    etag: str | None = None


class TriggerPublisher(SignedSender):
    """Publish only verified changes, using stable, provider-scoped identities."""

    def _publish(self, event: str, key: tuple[str, ...], data: Mapping[str, object]) -> str:
        if not all(_valid_text(part, _MAX_ID) for part in key):
            message = 'A stable nonempty source, record and revision are required'
            raise ValueError(message)
        identity = json.dumps([event, *key], separators=(',', ':')).encode()
        delivery = hashlib.sha256(identity).hexdigest()
        body = json.dumps(
            {
                'format': 'maivn.trigger.v1',
                'event_type': event,
                'delivery_id': delivery,
                'data': data,
            },
            allow_nan=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode()
        if len(body) > _MAX_BYTES:
            message = 'Event exceeds the 128 KiB publisher limit'
            raise ValueError(message)
        status = None
        for attempt in range(SEND_ATTEMPTS):
            try:
                status = self._send(body, require_dispatch=True)
            except (OSError, http.client.HTTPException):
                status = None
            if status == HTTPStatus.ACCEPTED:
                return delivery
            if status is not None and status not in RETRYABLE_STATUSES:
                break
            if attempt + 1 < SEND_ATTEMPTS:
                time.sleep(0.2 * (attempt + 1))
        message = f'Delivery not confirmed (status {status}). Keep the original event for retry.'
        raise RuntimeError(message)

    def approval(self, thread_id: str, interrupt_id: str, *, approved: bool) -> str:
        """Notify after an authorized decision. Never grant authority from a webhook."""
        if type(approved) is not bool:
            message = 'An explicit approval decision is required'
            raise ValueError(message)
        return self._publish(
            'approval.decided',
            (thread_id, interrupt_id),
            {
                'thread_id': thread_id,
                'interrupt_id': interrupt_id,
                'approved': approved,
            },
        )

    def external_file(self, bucket: str, object_id: str, version: str) -> str:
        """Publish a versioned object reference without file bytes or download URLs."""
        return self._publish(
            'storage.changed',
            (bucket, object_id, version),
            {
                'bucket': bucket,
                'object_id': object_id,
                'version': version,
            },
        )

    def calendar_event(
        self,
        calendar_id: str,
        event_id: str,
        revision: str,
        *,
        cancelled: bool = False,
        removed: bool = False,
    ) -> str:
        """Publish one change from a verified calendar sync page, including cancellations."""
        if type(cancelled) is not bool or type(removed) is not bool:
            message = 'Cancellation must be a boolean'
            raise ValueError(message)
        return self._publish(
            'calendar.changed',
            (calendar_id, event_id, revision),
            {
                'calendar_id': calendar_id,
                'event_id': event_id,
                'revision': revision,
                'cancelled': cancelled,
                **({'removed': True} if removed else {}),
            },
        )

    def ticket(self, desk: str, ticket_id: str, revision: str, *, status: str) -> str:
        """Publish a verified ticket or incident status transition."""
        if not _valid_text(status, _MAX_STATUS):
            message = 'Ticket status must be between 1 and 128 characters'
            raise ValueError(message)
        return self._publish(
            'ticket.changed',
            (desk, ticket_id, revision),
            {
                'desk': desk,
                'ticket_id': ticket_id,
                'revision': revision,
                'status': status,
            },
        )

    def queue_message(
        self,
        queue: str,
        message_id: str,
        fields: Mapping[str, object],
        *,
        acknowledge: Callable[[], object],
    ) -> str:
        """Acknowledge the source lease only after durable dispatch or exact replay."""
        delivery = self._publish(
            'queue.message',
            (queue, message_id),
            {
                'queue': queue,
                'message_id': message_id,
                'fields': dict(fields),
            },
        )
        acknowledge()
        return delivery

    def poll(
        self,
        feed_id: str,
        cursor: ChangeCursor | None,
        *,
        fetch: Callable[[str | None], tuple[bytes, str | None] | None],
    ) -> ChangeCursor:
        """Check one trusted URL/API/feed. Fetch receives the prior ETag, None means HTTP 304."""
        if not _valid_text(feed_id, _MAX_ID):
            message = 'A stable feed ID is required'
            raise ValueError(message)
        result = fetch(cursor.etag if cursor else None)
        if result is None:
            if cursor is None:
                message = 'A first poll needs a complete response'
                raise ValueError(message)
            return cursor
        body, etag = result
        digest = _feed_digest(body)
        revision = cursor.revision if cursor else 0
        if cursor and cursor.digest != digest:
            revision += 1
            self.feed_change(feed_id, digest, revision)
        return ChangeCursor(digest, revision, etag)

    def feed_change(self, feed_id: str, digest: str, revision: int) -> str:
        """Replay an observed change from a durable poller without fetching it again."""
        if type(revision) is not int or revision < 1 or not re.fullmatch(r'[0-9a-f]{64}', digest):
            message = 'A positive revision and a SHA-256 digest are required'
            raise ValueError(message)
        return self._publish(
            'feed.changed',
            (feed_id, str(revision), digest),
            {'feed_id': feed_id, 'digest': digest, 'revision': revision},
        )
