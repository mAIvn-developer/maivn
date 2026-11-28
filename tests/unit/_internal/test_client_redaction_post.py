# pyright: reportPrivateUsage=false
"""Only a bare 503 from a redaction preview is explained as deployment configuration."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

import pytest

from maivn._internal.client import _redaction_post
from maivn._internal.errors import MaivnHTTPError

if TYPE_CHECKING:
    from maivn._internal.transport.http import HttpJsonClient


class _FailingHttp:
    def __init__(self, error: MaivnHTTPError) -> None:
        self.error = error

    async def post(self, path: str, body: dict[str, object]) -> dict[str, object]:
        del path, body
        raise self.error


def _post(error: MaivnHTTPError) -> None:
    http = cast('HttpJsonClient', _FailingHttp(error))
    _ = asyncio.run(_redaction_post(http, '/v1/redaction/preview', {'text': 'x'}))


@pytest.mark.parametrize(
    'error',
    [
        MaivnHTTPError(status_code=400, reason='Bad Request'),
        MaivnHTTPError(status_code=503, reason='Service Unavailable', code='overloaded'),
    ],
)
def test_other_failures_are_raised_unchanged(error: MaivnHTTPError) -> None:
    """A non-503, or a 503 the server already explained with a code, is not rewritten."""
    with pytest.raises(MaivnHTTPError) as raised:
        _post(error)

    assert raised.value is error


def test_bare_503_gains_a_deployment_hint() -> None:
    """A 503 without a code keeps its status but explains the likely configuration gap."""
    error = MaivnHTTPError(status_code=503, reason='Service Unavailable')

    with pytest.raises(MaivnHTTPError) as raised:
        _post(error)

    assert raised.value is not error
    assert raised.value.status_code == 503  # noqa: PLR2004 - HTTP status under test.
    assert raised.value.reason.startswith('Service Unavailable - ')
    assert raised.value.__cause__ is error
