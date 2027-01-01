"""Retained dependency results stay scoped and never override fresh execution."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from maivn_contracts.tools import ErrorToolOutcome, OkToolOutcome, ToolCall

from maivn import depends_on_tool
from maivn._internal.models import StreamEvent, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime


def _event(name: str, retained: dict[str, Any] | None = None) -> StreamEvent:
    return StreamEvent(
        position=1,
        event_type='system_tool_start',
        data={
            'payload': {
                'tool_call': {
                    'call_id': f'new-{name}',
                    'spec_ref': {'tool_id': name, 'namespace': 'sdk', 'version': 'v1'},
                    'arguments': {},
                    'lineage': {'session_id': 'new-session', 'invocation_id': 'new-invocation'},
                    'retained_dependencies': retained,
                }
            }
        },
    )


def _binding(value: object = 'Taylor') -> dict[str, Any]:
    return {
        'name': {
            'thread_id': 'thread-A',
            'source_session_id': 'prior-session',
            'source_call_id': 'prior-call',
            'producer': {'namespace': 'sdk', 'tool_id': 'collect_name', 'version': 'v1'},
            'result': value,
        }
    }


@pytest.mark.parametrize('fresh', [False, True])
def test_retained_dependency_fills_only_an_unexecuted_producer(*, fresh: bool) -> None:
    """A fresh None result is authoritative too; no truthiness fallback to old data."""

    def collect_name() -> None:
        return None

    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def summary(name: object) -> object:
        return name

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='collect_name', target=collect_name),
            ToolMetadata(name='summary', target=summary),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    if fresh:
        assert isinstance(
            asyncio.run(runtime.outcome_for_event(_event('collect_name'))), OkToolOutcome
        )
    result = asyncio.run(runtime.outcome_for_event(_event('summary', _binding())))
    assert isinstance(result, OkToolOutcome)
    assert result.result == (None if fresh else 'Taylor')


@pytest.mark.parametrize(
    'invalid', ['thread', 'producer', 'version', 'session', 'argument', 'scope']
)
def test_invalid_retained_dependency_cannot_execute_the_consumer(invalid: str) -> None:
    """A carried value needs the authored policy, producer identity, and owning thread."""
    called: list[object] = []

    @depends_on_tool(
        'collect_name', 'name', result_scope='invocation' if invalid == 'scope' else 'conversation'
    )
    def summary(name: object) -> object:
        called.append(name)
        return name

    retained = _binding()
    if invalid == 'thread':
        retained['name']['thread_id'] = 'thread-B'
    elif invalid == 'producer':
        retained['name']['producer']['tool_id'] = 'another_tool'
    elif invalid == 'version':
        retained['name']['producer']['version'] = 'old-version'
    elif invalid == 'session':
        retained['name']['source_session_id'] = 'new-session'
    elif invalid == 'argument':
        retained['unexpected'] = retained.pop('name')
    runtime = LocalToolRuntime(
        [ToolMetadata(name='summary', target=summary)],
        private_data=None,
        thread_id='thread-A',
    )
    result = asyncio.run(runtime.outcome_for_event(_event('summary', retained)))
    assert isinstance(result, ErrorToolOutcome)
    assert result.error.code == 'sdk_retained_dependency_invalid'
    assert called == []


def test_failed_fresh_producer_does_not_fall_back_to_stale_success() -> None:
    """An attempted refresh failure must remain a failure."""

    def collect_name() -> None:
        message = 'refresh failed'
        raise ValueError(message)

    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def summary(name: object) -> object:
        return name

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='collect_name', target=collect_name),
            ToolMetadata(name='summary', target=summary),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    asyncio.run(runtime.outcome_for_event(_event('collect_name')))
    result = asyncio.run(runtime.outcome_for_event(_event('summary', _binding())))
    assert isinstance(result, ErrorToolOutcome)
    assert 'dependency failed' in result.error.message


@pytest.mark.parametrize('available', [False, True])
def test_retained_private_placeholder_requires_current_local_custody(*, available: bool) -> None:
    """The provider-side placeholder is resolved locally or refused, never used literally."""

    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def summary(name: object) -> object:
        return name

    runtime = LocalToolRuntime(
        [ToolMetadata(name='summary', target=summary)],
        private_data={'customer': 'PRIVATE-TEST'} if available else None,
        thread_id='thread-A',
    )
    result = asyncio.run(runtime.outcome_for_event(_event('summary', _binding('{_{customer}_}'))))
    if available:
        assert isinstance(result, OkToolOutcome)
        assert result.result == 'PRIVATE-TEST'
    else:
        assert isinstance(result, ErrorToolOutcome)
        assert result.error.code == 'sdk_retained_dependency_unavailable'


@pytest.mark.parametrize('field', ['agent_id', 'invocation_id', 'session_id'])
def test_foreign_lookup_cannot_replace_a_conversation_value(field: str) -> None:
    """A fresh value in somebody else's conversation scope cannot take this slot."""

    def collect_name() -> str:
        return 'Unrelated customer'

    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def summary(name: str) -> str:
        return name

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='collect_name', target=collect_name),
            ToolMetadata(name='summary', target=summary),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    peer = _event('collect_name')
    peer.payload['tool_call']['lineage'][field] = 'other'
    assert isinstance(asyncio.run(runtime.outcome_for_event(peer)), OkToolOutcome)
    outcome = asyncio.run(runtime.outcome_for_event(_event('summary', _binding())))
    assert isinstance(outcome, OkToolOutcome)
    assert outcome.result == 'Taylor'


@pytest.mark.parametrize('fresh', ['missing', 'other', 'same'])
def test_review_cannot_guess_a_second_input_from_a_conversation_value(fresh: str) -> None:
    """A saved name cannot remove the need to identify the address lookup."""

    def address() -> str:
        return 'Example address'

    @depends_on_tool('address', 'street')
    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def send(name: str, street: str) -> None:
        pytest.fail(f'unapproved action {name!r} {street!r}')

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='address', target=address),
            ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'}),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    if fresh != 'missing':
        peer = _event('address')
        if fresh == 'other':
            peer.payload['tool_call']['lineage']['agent_id'] = 'other'
        assert isinstance(asyncio.run(runtime.outcome_for_event(peer)), OkToolOutcome)
    call = ToolCall.model_validate(_event('send', _binding()).payload['tool_call'])
    assert asyncio.run(runtime.review_action(call)) is None


@pytest.mark.parametrize('fresh', ['missing', 'other', 'same'])
def test_review_with_only_a_saved_input_requires_no_matching_refresh(fresh: str) -> None:
    """A new attempt here withdraws the old result until a named replacement arrives."""

    def collect_name() -> str:
        return 'New customer'

    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def send(name: str) -> None:
        pytest.fail(f'unapproved action {name!r}')

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='collect_name', target=collect_name),
            ToolMetadata(name='send', target=send, metadata={'approval_policy': 'ask'}),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    if fresh != 'missing':
        peer = _event('collect_name')
        if fresh == 'other':
            peer.payload['tool_call']['lineage']['agent_id'] = 'other'
        assert isinstance(asyncio.run(runtime.outcome_for_event(peer)), OkToolOutcome)
    call = ToolCall.model_validate(_event('send', _binding()).payload['tool_call'])
    action = asyncio.run(runtime.review_action(call))
    if fresh == 'same':
        assert action is None
    else:
        assert action is not None
        assert action.shown() == {'name': 'Taylor'}


@pytest.mark.parametrize('fresh', ['missing', 'other', 'same'])
def test_a_named_address_combines_with_only_a_current_conversation_value(fresh: str) -> None:
    """A named source for one field cannot authorize a stale or unrelated second field."""
    seen: list[tuple[str, str]] = []

    def address() -> str:
        return 'Example address'

    def collect_name() -> str:
        return 'New customer'

    @depends_on_tool('address', 'street')
    @depends_on_tool('collect_name', 'name', result_scope='conversation')
    def summary(name: str, street: str) -> None:
        seen.append((name, street))

    runtime = LocalToolRuntime(
        [
            ToolMetadata(name='collect_name', target=collect_name),
            ToolMetadata(name='address', target=address),
            ToolMetadata(name='summary', target=summary),
        ],
        private_data=None,
        thread_id='thread-A',
    )
    if fresh != 'missing':
        peer = _event('collect_name')
        if fresh == 'other':
            peer.payload['tool_call']['lineage']['agent_id'] = 'other'
        assert isinstance(asyncio.run(runtime.outcome_for_event(peer)), OkToolOutcome)
    assert isinstance(asyncio.run(runtime.outcome_for_event(_event('address'))), OkToolOutcome)
    event = _event('summary', _binding())
    payload = {
        **event.payload,
        'sdk_dependency_sources': {
            'street': {
                'session_id': 'new-session',
                'invocation_id': 'new-invocation',
                'call_id': 'new-address',
                'tool_id': 'address',
            }
        },
    }
    result = asyncio.run(
        runtime.outcome_for_event(event.model_copy(update={'data': {'payload': payload}}))
    )
    if fresh == 'same':
        assert isinstance(result, ErrorToolOutcome)
        assert result.error.code == 'tool_dependency_unavailable'
        assert not seen
    else:
        assert isinstance(result, OkToolOutcome)
        assert seen == [('Taylor', 'Example address')]
