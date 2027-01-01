"""A mixed team must identify actors and negotiate before sending a reviewed run."""

import asyncio

import httpx
import pytest
from pydantic import BaseModel

from maivn._internal.errors import MaivnHTTPError
from maivn._internal.models import ToolMetadata
from maivn._internal.transport.http import HttpJsonClient
from maivn._internal.wire import invocation_tools

HEADER = 'X-Maivn-Action-Review'
VERSION = 'exact-v1'


def _review(_prompt: str, **_offered: object) -> bool:
    return False


def _tool(name: str, **metadata: object) -> ToolMetadata:
    return ToolMetadata(name=name, target=lambda: None, metadata=metadata)


def test_activation_needs_an_explicit_review_and_names_all_other_unclassified_actions() -> None:
    """A normal tool is fine on its own, but cannot act unnoticed beside a reviewed tool."""
    send = _tool('send', approval_policy='ask', approval_handler=_review)
    lookup = _tool('lookup', permissions=['read'])
    unmarked = _tool('write')
    changes = _tool('purge', permissions=['read'], destructive=True)
    ordinary = [lookup, unmarked, changes]
    assert invocation_tools(ordinary, []) == ordinary
    with pytest.raises(ValueError, match=r'purge.*write'):
        invocation_tools([lookup, unmarked, changes, send], [])


def test_marked_readers_and_constructors_are_independent_of_approval() -> None:
    """An opt-out applies only to its own registered actor."""

    class Form(BaseModel):
        field: str

    tools = [
        _tool('send', approval_policy='ask', approval_handler=_review),
        _tool('read', permissions=['read']),
        _tool('allowed', approval_policy='allow'),
        _tool('blocked', approval_policy='deny'),
        ToolMetadata(name='form', target=Form),
    ]
    assert invocation_tools(tools, []) == tools


def test_prompt_only_approval_handler_is_refused_before_invocation() -> None:
    """A prompt without the action values cannot gather informed approval."""

    def prompt_only(prompt: str) -> bool:
        return bool(prompt)

    tool = _tool('send', approval_policy='ask', approval_handler=prompt_only)
    with pytest.raises(ValueError, match=r'send.*arguments'):
        invocation_tools([tool], [])


def test_nested_approval_covers_a_parent_writer() -> None:
    """An approval required by another member also activates the rule in the parent."""

    class Member:
        @staticmethod
        def compile_tools() -> list[ToolMetadata]:
            return [_tool('send', approval_policy='ask', approval_handler=_review)]

    with pytest.raises(ValueError, match='record_change'):
        invocation_tools([_tool('record_change')], [Member()])


def _attempt(
    path: str, *, guarded: bool, advertise: str | None, acknowledge: str | None, sent: list[str]
) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        assert request.headers[HEADER] == VERSION
        version = advertise if request.method == 'HEAD' else acknowledge
        records: list[tuple[str, str]] = [] if version is None else [(HEADER, version)]
        if version == 'twice':
            records = [(HEADER, VERSION), (HEADER, VERSION)]
        if request.method == 'HEAD':
            assert request.url.path == '/v1/invoke'
            assert not request.content
            return httpx.Response(204, headers=records)
        assert request.url.path == path
        return httpx.Response(202, headers=records, json={'ok': True})

    client = HttpJsonClient(
        base_url='https://example.invalid',
        api_key='test',
        timeout_seconds=2,
        transport=httpx.MockTransport(respond),
    )
    tools = (
        [{'approval_policy': 'ask'}]
        if guarded
        else [{'interrupt_dependencies': [{'response_schema': {'type': 'boolean'}}]}]
    )
    result = asyncio.run(client.post_run_start(path, {'agents': [{'agents': [{'tools': tools}]}]}))
    assert result == {'ok': True}


@pytest.mark.parametrize('version', [None, 'old', 'twice'])
def test_missing_or_ambiguous_preflight_never_sends_a_protected_request(
    version: str | None,
) -> None:
    """A new client does not entrust a reviewed workflow to an older server."""
    sent: list[str] = []
    with pytest.raises(MaivnHTTPError, match='approval'):
        _attempt('/v1/invoke', guarded=True, advertise=version, acknowledge=VERSION, sent=sent)
    assert sent == ['HEAD']


@pytest.mark.parametrize(
    'path', ['/v1/invoke', '/v1/threads', '/v1/threads/t/messages', '/v1/threads/t/time-travel']
)
def test_answer_requires_confirmation_on_the_actual_request(path: str) -> None:
    """A mismatched server after preflight cannot release the SDK broker."""
    sent: list[str] = []
    with pytest.raises(MaivnHTTPError, match='approval'):
        _attempt(path, guarded=True, advertise=VERSION, acknowledge=None, sent=sent)
    assert sent == ['HEAD', 'POST']
    sent.clear()
    _attempt(path, guarded=True, advertise=VERSION, acknowledge=VERSION, sent=sent)
    assert sent == ['HEAD', 'POST']


def test_ordinary_boolean_question_needs_no_negotiation_round_trip() -> None:
    """An older server remains usable for ordinary preferences."""
    sent: list[str] = []
    _attempt('/v1/invoke', guarded=False, advertise=None, acknowledge=None, sent=sent)
    assert sent == ['POST']
