"""Document adjustment results hand back messages and bytes without touching the originals."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Literal

import pytest

from maivn._internal.compat.privacy import Attachment, DocumentAdjustmentResponse
from maivn.messages import Message

_PIXELS = b'adjusted pixels'


def _message(role: str, message_id: str) -> dict[str, object]:
    return {'message_id': message_id, 'role': role, 'content': 'text', 'ts': '2026-12-20T00:00:00Z'}


def _attachment_wire(attachment_id: str) -> dict[str, object]:
    return {
        'attachment_id': attachment_id,
        'filename': f'{attachment_id}.png',
        'mime_type': 'image/png',
        'size_bytes': len(_PIXELS),
        'inline_base64': base64.b64encode(_PIXELS).decode(),
        'content_hash': '0' * 64,
    }


def _response(**fields: object) -> DocumentAdjustmentResponse:
    return DocumentAdjustmentResponse.model_validate(fields)


def _item(base64_value: str | None) -> dict[str, object]:
    return {
        'attachment_id': 'a1',
        'filename': 'scan.png',
        'status': 'adjusted' if base64_value else 'unchanged',
        'media_type': 'image/png',
        'adjusted_base64': base64_value,
    }


def test_messages_are_unavailable_when_the_platform_sent_no_adjusted_request() -> None:
    """Messages are unavailable when the platform sent no adjusted request."""
    with pytest.raises(ValueError, match='document_adjustment_messages_unavailable'):
        _response(items=[]).adjusted_messages()


def test_messages_come_back_unchanged_when_nothing_was_adjusted() -> None:
    """Messages come back unchanged when nothing was adjusted."""
    result = _response(adjusted_request=[_message('user', 'm1')]).adjusted_messages()
    assert [m.message_id for m in result] == ['m1']
    assert result[0].attachments is None


def test_adjusted_attachments_ride_on_the_last_user_message() -> None:
    """Adjusted attachments ride on the last user message."""
    response = _response(
        adjusted_request=[
            _message('user', 'm1'),
            _message('user', 'm2'),
            _message('assistant', 'm3'),
        ],
        adjusted_attachments=[_attachment_wire('a1')],
    )
    result = response.adjusted_messages()
    assert [m.attachments is not None for m in result] == [False, True, False]
    assert result[1].attachments is not None
    assert [a.attachment_id for a in result[1].attachments] == ['a1']


def test_existing_attachments_stay_ahead_of_the_adjusted_ones() -> None:
    """Existing attachments stay ahead of the adjusted ones."""
    first = _message('user', 'm1')
    first['attachments'] = [_attachment_wire('old')]
    response = _response(adjusted_request=[first], adjusted_attachments=[_attachment_wire('new')])
    attachments = response.adjusted_messages()[0].attachments
    assert attachments is not None
    assert [a.attachment_id for a in attachments] == ['old', 'new']


def test_without_a_user_message_the_adjusted_attachments_ride_on_the_last_message() -> None:
    """Without a user message the adjusted attachments ride on the last message."""
    response = _response(
        adjusted_request=[_message('system', 'm1'), _message('assistant', 'm2')],
        adjusted_attachments=[_attachment_wire('a1')],
    )
    result = response.adjusted_messages()
    assert result[0].attachments is None
    assert result[1].attachments is not None


def test_returned_messages_are_independent_copies() -> None:
    """Returned messages are independent copies."""
    response = _response(
        adjusted_request=[_message('user', 'm1')], adjusted_attachments=[_attachment_wire('a1')]
    )
    first, second = response.adjusted_messages(), response.adjusted_messages()
    assert first == second
    assert first[0] is not second[0]
    assert response.adjusted_request is not None
    assert response.adjusted_request[0].attachments is None


def test_adjusted_bytes_decode_the_png_of_an_adjusted_item() -> None:
    """Adjusted bytes decode the png of an adjusted item."""
    response = _response(items=[_item(base64.b64encode(_PIXELS).decode()), _item(None)])
    assert response.adjusted_bytes(0) == _PIXELS
    assert response.adjusted_bytes(1) is None


def test_adjusted_bytes_for_a_missing_item_is_an_index_error() -> None:
    """Adjusted bytes for a missing item is an index error."""
    with pytest.raises(IndexError):
        _response(items=[]).adjusted_bytes(0)


def test_a_malformed_adjusted_payload_is_refused_rather_than_guessed() -> None:
    """A malformed adjusted payload is refused rather than guessed."""
    with pytest.raises(ValueError, match=r'base64|padding|Incorrect|Invalid'):
        _response(items=[_item('not base64!')]).adjusted_bytes(0)


def _preview_with(
    inputs: list[dict[str, object]], roles: list[Literal['user', 'assistant', 'system', 'tool']]
) -> object:
    from maivn._internal.compat.privacy import RedactionPreviewResponse  # noqa: PLC0415

    messages = [
        Message(role=role, content='x', message_id=f'm{i}', ts='t') for i, role in enumerate(roles)
    ]
    extra = [
        Attachment(
            attachment_id='att-1',
            filename='n.txt',
            mime_type='text/plain',
            inline_base64='TWFyaWEgTGVl',
            size_bytes=9,
            content_hash='0' * 64,
        )
    ]
    return RedactionPreviewResponse.model_validate(
        {
            'inputs': inputs,
            'items': [
                {
                    'key': 'k',
                    'placeholder': 'p',
                    'pii_type': 'person',
                    'source': 'detected',
                    'input_index': 0,
                    'spans': [{'start': 0, 'end': 5, 'redacted_start': 0, 'redacted_end': 6}],
                }
            ],
        },
        context={'messages': messages, 'attachments': extra},
    )


def test_request_level_attachments_do_not_attach_to_a_later_message() -> None:
    """Entries on a message that is neither 0 nor the first non-system one find no originals."""
    preview = _preview_with(
        [
            {
                'kind': 'attachment',
                'status': 'redacted',
                'message_index': 2,
                'attachment_id': 'att-1',
                'redacted_text': '[name]',
            }
        ],
        ['system', 'user', 'user'],
    )
    assert preview.local_values() == {}  # type: ignore[attr-defined]


def test_stored_resources_have_no_local_original() -> None:
    """Stored resources have no local original."""
    preview = _preview_with(
        [{'kind': 'resource', 'status': 'redacted', 'message_index': 0, 'resource_id': 'r1'}],
        ['user'],
    )
    assert preview.local_values() == {}  # type: ignore[attr-defined]
