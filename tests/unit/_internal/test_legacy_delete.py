"""Resource deletion negotiates pending receipts without breaking old servers."""

import httpx
from pydantic import AnyUrl

from maivn import Client, ClientConfig


def test_sdk_requests_pending_and_accepts_legacy_success() -> None:
    """New clients request receipts but still parse older success-only replies."""
    seen: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={'success': True})

    client = Client(
        config=ClientConfig(api_key='test', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handle),
    )
    result = client.resources.delete('resource')
    assert result.success
    assert not result.pending
    assert seen == [{'include_pending': 'true'}]
