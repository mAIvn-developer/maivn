"""Contract rejections remain actionable when clients display their exception."""

import asyncio

import httpx
import pytest

from maivn import MaivnHTTPError
from maivn._internal.transport.http import HttpJsonClient

_UNPROCESSABLE = 422
_RETRY_AFTER_SECONDS = 3


def test_safety_error_does_not_repeat_free_text_from_the_wire() -> None:
    """Keep the machine code and give a safe next step on direct HTTP refusals."""
    body = {
        'code': 'provider_safety_hold',
        'detail': 'sensitive content. Support reference not-a-valid-reference.',
        'fields': [{'field': 'input', 'message': 'sensitive value'}],
        'context': {'text': 'sensitive'},
    }
    client = HttpJsonClient(
        base_url='https://example.invalid',
        api_key='test',
        timeout_seconds=1,
        transport=httpx.MockTransport(lambda _: httpx.Response(403, json=body)),
    )
    with pytest.raises(MaivnHTTPError) as raised:
        asyncio.run(client.post('/v1/invoke', {}))
    assert raised.value.code == 'provider_safety_hold'
    assert 'on hold' in raised.value.reason
    assert 'sensitive' not in str(raised.value)
    assert 'not-a-valid-reference' not in str(raised.value)
    assert raised.value.fields == []
    assert raised.value.detail is None


def test_validation_error_displays_field_and_reason_without_raw_input() -> None:
    """Plain exception displays identify the rejected field without dumping input."""
    field = {'field': 'model', 'message': 'Value error, unknown model: test-unavailable-model'}
    error = MaivnHTTPError(
        status_code=_UNPROCESSABLE,
        reason='Request validation failed.',
        code='validation_failed',
        fields=[field],
    )
    assert 'model: Value error, unknown model: test-unavailable-model' in str(error)
    assert error.fields == [field]


def test_other_error_details_are_not_implicitly_disclosed() -> None:
    """Unstructured payloads are retained for explicit callers, not printed."""
    error = MaivnHTTPError(
        status_code=500,
        reason='Internal Server Error',
        detail={'credential': 'synthetic-sensitive-input'},
    )
    assert str(error) == 'mAIvn API returned 500: Internal Server Error'


def test_every_envelope_member_reaches_the_exception() -> None:
    """The transport maps detail, code, fields, retry_after and context exactly."""
    body = {
        'detail': 'Request validation failed.',
        'code': 'validation_failed',
        'fields': [{'field': 'messages.0.content', 'message': 'Field required'}],
        'retry_after': _RETRY_AFTER_SECONDS,
        'context': {'hint': 'value'},
    }

    async def scenario() -> MaivnHTTPError:
        client = HttpJsonClient(
            base_url='http://api.test',
            api_key='key',
            timeout_seconds=5.0,
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(_UNPROCESSABLE, json=body),
            ),
        )
        try:
            await client.get('/v1/x')
        except MaivnHTTPError as error:
            return error
        raise AssertionError

    error = asyncio.run(scenario())
    assert error.status_code == _UNPROCESSABLE
    assert error.reason == 'Request validation failed.'
    assert error.code == 'validation_failed'
    assert error.fields == [{'field': 'messages.0.content', 'message': 'Field required'}]
    assert error.retry_after == _RETRY_AFTER_SECONDS
    assert error.detail == {'hint': 'value'}
    assert 'messages.0.content: Field required' in str(error)


def test_a_body_that_is_not_the_envelope_falls_back_to_the_status_phrase() -> None:
    """A proxy page or empty body still raises a typed error, never a parse failure."""

    async def scenario() -> MaivnHTTPError:
        client = HttpJsonClient(
            base_url='http://api.test',
            api_key='key',
            timeout_seconds=5.0,
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(502, content=b'<html>bad gateway</html>'),
            ),
        )
        try:
            await client.get('/v1/x')
        except MaivnHTTPError as error:
            return error
        raise AssertionError

    error = asyncio.run(scenario())
    assert error.reason == 'Bad Gateway'
    assert error.code is None


def test_a_server_too_old_for_await_for_says_so() -> None:
    """A 422 rejecting the await-for field names the cause instead of a bare field error."""
    body = {
        'detail': 'Request validation failed.',
        'code': 'validation_failed',
        'fields': [{'field': 'await_for_controls', 'message': 'Extra inputs are not permitted'}],
    }

    async def scenario() -> MaivnHTTPError:
        client = HttpJsonClient(
            base_url='http://api.test',
            api_key='key',
            timeout_seconds=5.0,
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(_UNPROCESSABLE, json=body),
            ),
        )
        try:
            await client.post('/v1/invoke', {'await_for_controls': []})
        except MaivnHTTPError as error:
            return error
        raise AssertionError

    error = asyncio.run(scenario())

    assert error.status_code == _UNPROCESSABLE
    assert error.code == 'validation_failed'
    assert 'too old for depends_on_await_for' in error.reason
    assert error.fields == body['fields']


def test_http_budget_error_distinguishes_quote_from_bill() -> None:
    """Keep the same safe advice when a forced model exceeds the entire cap."""
    context = {
        'session_id': 'session-123',
        'budget': {'max_expense_usd': '2', 'reservation_usd': '21.0204'},
    }
    body = {
        'code': 'request_budget_exhausted',
        'detail': 'private provider text',
        'context': context,
    }
    client = HttpJsonClient(
        base_url='https://example.invalid',
        api_key='test',
        timeout_seconds=1,
        transport=httpx.MockTransport(lambda _: httpx.Response(409, json=body)),
    )
    with pytest.raises(MaivnHTTPError) as raised:
        asyncio.run(client.post('/v1/invoke', {}))
    assert raised.value.detail == context
    assert '$21.0204 reservation' in raised.value.reason
    assert 'less expensive model' in raised.value.reason
    assert 'private' not in str(raised.value)
    assert 'available' not in raised.value.reason
