"""Serialization helpers for bridge SSE payloads.

Normalize rich values before encoding so strict clients always get valid
JSON. The bridge renders non-finite numbers as null and preserves its
integer, text and private-data boundaries even inside custom model dumps.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import logging
import math
from collections import UserString
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from logging import Logger as LoggerProtocol
from pathlib import PurePath
from types import SimpleNamespace
from typing import ClassVar, Protocol, TypeGuard, cast, runtime_checkable
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from maivn._internal.compat.privacy import PrivateData

from .redaction import bounded_items, private_data_descriptor, private_data_descriptors_only

logger: LoggerProtocol = cast(
    'LoggerProtocol',
    cast('object', logging.getLogger('maivn.events._bridge')),
)

# Only known scalar types may use their text representation.
_TEXT_VALUE_TYPES = (
    UUID,
    Decimal,
    time,
    timedelta,
    PurePath,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    Fraction,
    ZoneInfo,
)


# MARK: JSON Helpers


@runtime_checkable
class _SupportsModelDump(Protocol):
    def model_dump(self) -> object: ...


@runtime_checkable
class _SupportsDictMethod(Protocol):
    def dict(self) -> object: ...


class _DataclassInstance(Protocol):
    __dataclass_fields__: ClassVar[dict[str, dataclasses.Field[object]]]


def _is_dataclass_instance(value: object) -> TypeGuard[_DataclassInstance]:
    return not isinstance(value, type) and hasattr(type(value), '__dataclass_fields__')


def _bridge_default(o: object) -> object:
    """Convert a rich value to its event representation.

    Prefers structured representations over ``__str__`` so frontends keep typed
    data. Sets become sorted lists; bytes become a UTF-8 string (replace errors)
    so binary payloads don't crash the stream; other mappings, namespaces and
    sequences become dicts and lists. Anything else becomes its type name, never
    ``str(o)``: an unknown object's text may carry a private value. ``PrivateData``
    - on its own, inside a model, or produced while dumping one - becomes its
    descriptor and never its raw value, even when a payload bypasses ``UIEvent``.
    """
    if isinstance(o, PrivateData):
        return private_data_descriptor(o)
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, datetime | date):
        return o.isoformat()
    if isinstance(o, _TEXT_VALUE_TYPES):
        return str(o)
    if isinstance(o, set | frozenset):
        values = cast('set[object] | frozenset[object]', o)
        return sorted(values, key=repr)
    if isinstance(o, bytes | bytearray):
        return bytes(o).decode('utf-8', errors='replace')
    if _is_dataclass_instance(o):
        return cast('object', dataclasses.asdict(o))
    if isinstance(o, BaseModel):
        # Serialization runs inside private_data_descriptors_only(), so every PrivateData
        # this dump reaches becomes its descriptor.
        try:
            return cast('object', o.model_dump())
        except Exception:  # noqa: BLE001 - never fall back to the model's text.
            return type(o).__name__
    # Other model-like objects - try without importing their library.
    if isinstance(o, _SupportsModelDump):
        try:
            return o.model_dump()
        except Exception:  # noqa: BLE001 - model dumps are best-effort fallbacks.
            pass
    if isinstance(o, _SupportsDictMethod) and not isinstance(o, type):
        try:
            return o.dict()
        except Exception:  # noqa: BLE001 - legacy dict() dumps are best-effort fallbacks.
            pass
    structured = _structured(o)
    return type(o).__name__ if structured is None else structured


def _structured(o: object) -> object | None:
    """Return a container's items as a dict or list, or None when it has none to give."""
    try:
        if isinstance(o, UserString):
            return o.data
        if isinstance(o, Mapping):
            mapping = cast('Mapping[object, object]', o)
            return dict(bounded_items(mapping, mapping.items()))
        if isinstance(o, SimpleNamespace):
            return dict(vars(o))
        if isinstance(o, Sequence | AbstractSet) and not isinstance(o, range | memoryview):
            items = cast('Sequence[object]', o)
            return bounded_items(items, items)
    except Exception:  # noqa: BLE001 - an unreadable or endless container is emitted by type name.
        return None
    return None


def _wire_value(value: object, active: set[int]) -> object:
    """Keep the wire format strict before handing the tree to the standard encoder."""
    if value is None or isinstance(value, str | bool):
        return value
    if isinstance(value, int):
        if not -(2**63) <= value < 2**64:
            raise TypeError('Integer outside the event wire range')
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None

    # Track only ancestors. Two fields may legitimately share one object.
    identity = id(value)
    if identity in active:
        raise TypeError('Circular event payload')
    active.add(identity)
    try:
        if type(value) is dict:
            result: dict[str, object] = {}
            for key, item in cast('dict[object, object]', value).items():
                # JSON would silently turn an integer key into a string and
                # could send two entries with the same name.
                if not isinstance(key, str):
                    raise TypeError('Event keys must be strings')
                result[key] = _wire_value(item, active)
            return result
        if type(value) in (tuple, list):
            return [_wire_value(item, active) for item in cast('Sequence[object]', value)]
        return _wire_value(_bridge_default(value), active)
    finally:
        active.remove(identity)


def _encode(payload: dict[str, object]) -> str:
    """Serialize one compact, strictly UTF-8 event, including model-provided data."""
    with private_data_descriptors_only():
        normalized = _wire_value(payload, set())
    text = json.dumps(normalized, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        raise TypeError('Invalid UTF-8 in event payload') from None
    return text


def safe_json_dumps(payload: dict[str, object]) -> str:
    """Serialize payloads without breaking the SSE stream.

    Best-effort. If the payload itself is fundamentally unserializable
    (for example, contains circular references the encoder cannot break),
    returns a minimal error envelope. Use :func:`build_safe_event_payload`
    when you need to preserve the originating event's id/type so frontend
    cursors and dispatchers stay correct.
    """
    try:
        return _encode(payload)
    except Exception:
        logger.exception('Failed to serialize SSE payload')
        return '{"event":"error","message":"Failed to serialize event payload"}'


def wire_text(value: str) -> str:
    """Return ``value`` with any lone surrogate escaped, so it always encodes as UTF-8."""
    return value.encode('utf-8', 'backslashreplace').decode('utf-8')


def build_safe_event_payload(
    payload: dict[str, object],
    *,
    event_id: str,
    event_type: str,
    timestamp: str,
) -> str:
    """Serialize a UIEvent payload, preserving id/type on fallback.

    Frontends use the SSE event id for ``Last-Event-ID`` reconnection and
    the type for dispatch. When the data field is unserializable we still
    emit a stable envelope carrying those identifiers so:

    * ``Last-Event-ID`` resumption keeps working,
    * the frontend can route the event (or surface a typed error),
    * and a structured ``serialization_error`` field tells operators which
      payload misbehaved without leaking its contents to the wire.
    """
    try:
        return _encode(payload)
    except Exception as exc:
        event_id, event_type, timestamp = (
            wire_text(event_id),
            wire_text(event_type),
            wire_text(timestamp),
        )
        logger.exception(f'Failed to serialize SSE payload for event {event_id} ({event_type})')
        fallback = {
            'id': event_id,
            'type': event_type,
            'timestamp': timestamp,
            'data': {
                'serialization_error': True,
                'error_class': type(exc).__name__,
                'message': 'Event payload could not be serialized for transport.',
            },
        }
        return json.dumps(fallback, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


__all__ = [
    'build_safe_event_payload',
    'logger',
    'safe_json_dumps',
    'wire_text',
]
