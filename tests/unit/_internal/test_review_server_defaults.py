"""Author-declared read access and exact argument preparation for registered servers."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from maivn_contracts.tools import ToolCall

from maivn import Agent, MCPServer
from maivn._internal.compat.mcp import MCPToolTarget
from maivn._internal.scope.tools import compile_mcp_tools
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import (
    _start,  # pyright: ignore[reportPrivateUsage]
)


class _Local(MCPServer):
    """Synthetic inventory. Never open a connection."""

    def list_tools(self) -> list[dict[str, Any]]:
        return [{'name': 'inspect'}, {'name': 'act', 'annotations': {'readOnlyHint': True}}]

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == 'act'
        assert arguments == {'quantity': 4, 'recipient': 'team', 'token': 'test-value'}
        return {'done': True}


def test_only_the_caller_can_declare_a_remote_tool_read_only() -> None:
    """Treat the server hint as insufficient to grant read access."""
    server = _Local(name='shelf', read_only_tools=('inspect',))
    look, write = compile_mcp_tools(SimpleNamespace(mcp_servers=[server]))
    assert look.metadata.get('permissions') == ['read']
    assert 'permissions' not in write.metadata


def _review(_prompt: str, *, tool_name: str, call_id: str, arguments: dict[str, Any]) -> bool:
    return tool_name == 'shelf__act' and bool(call_id) and 'quantity' in arguments


def test_server_policy_is_explicit_and_the_handler_stays_local() -> None:
    """Use a local decision for each discovered tool, even when a server claims it only reads."""
    server = _Local(name='shelf', approval_policy='ask', approval_handler=_review)
    tools = compile_mcp_tools(SimpleNamespace(mcp_servers=[server]))
    assert [tool.name for tool in tools] == ['shelf__inspect', 'shelf__act']
    for tool in tools:
        assert tool.metadata['approval_policy'] == 'ask'
        assert tool.metadata['approval_handler'] is _review
    saved = server.model_dump(mode='json')
    assert saved['approval_policy'] == 'ask'
    assert 'approval_handler' not in saved
    assert 'approval_handler' not in repr(server)
    assert 'approval_handler' not in MCPServer.model_json_schema()['properties']
    restored = _Local.model_validate(saved)
    for tool in compile_mcp_tools(SimpleNamespace(mcp_servers=[restored])):
        assert tool.metadata['approval_policy'] == 'ask'
        assert 'approval_handler' not in tool.metadata


def test_server_can_refuse_without_a_callback_or_a_live_connection() -> None:
    """Keep server refusal distinct from permission to read."""
    server = _Local(name='shelf', approval_policy='deny', read_only_tools=('inspect',))
    look, write = compile_mcp_tools(SimpleNamespace(mcp_servers=[server]))
    assert look.metadata.get('permissions') == ['read']
    assert [tool.metadata.get('approval_policy') for tool in (look, write)] == ['deny', 'deny']
    assert 'approval_policy' not in _Local(name='shelf').model_dump(mode='json')


def test_server_policy_changes_apply_to_cached_actions() -> None:
    """A later call must use current settings, without changing the earlier tool."""
    server = _Local(name='shelf', read_only_tools=('inspect',))
    agent = Agent(name='shop', api_key='test-only-offline')
    agent.register_mcp_servers(server)
    original, _ = agent.compile_tools()
    assert original.metadata['permissions'] == ['read']
    server.read_only_tools = ()
    server.approval_policy = 'deny'
    with patch.object(_Local, 'list_tools', side_effect=AssertionError('Repeated discovery')):
        closed, _ = agent.compile_tools()
    assert closed.metadata['approval_policy'] == 'deny'
    assert 'permissions' not in closed.metadata
    server.approval_policy = 'ask'
    server.approval_handler = _review
    current, _ = agent.compile_tools()
    assert current.metadata['approval_policy'] == 'ask'
    assert current.metadata['approval_handler'] is _review
    assert closed.metadata['approval_policy'] == 'deny'
    assert 'approval_policy' not in original.metadata
    server.approval_handler = None
    assert 'approval_handler' not in agent.compile_tools()[0].metadata
    server.approval_policy = 'allow'  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValueError, match='only require'):
        agent.compile_tools()
    server.approval_policy = None
    server.approval_handler = _review
    with pytest.raises(ValueError, match='approval_policy'):
        agent.compile_tools()


def test_the_server_receives_reviewed_defaults_without_merging_a_second_time() -> None:
    """Keep the original destination even after the server configuration changes."""
    server = _Local(
        name='shelf',
        approval_policy='ask',
        approval_handler=_review,
        tool_defaults={'act': {'recipient': 'team'}},
        injected_tool_args={'token': 'test-value'},
    )
    _, tool = compile_mcp_tools(SimpleNamespace(mcp_servers=[server]))
    runtime = LocalToolRuntime([tool], private_data=None)
    event = _start('shelf__act', {'quantity': 4, 'recipient': 'different'})
    call = ToolCall.model_validate(event.payload['tool_call'])

    async def run() -> None:
        review = await runtime.review_action(call)
        assert review is not None
        assert dict(review.shown()) == {'quantity': 4, 'recipient': 'team', 'token': '[credential]'}
        assert runtime.answer_action(review, approved=True)
        assert isinstance(tool.target, MCPToolTarget)
        cast('dict[str,object]', tool.target.injected_args)['recipient'] = 'after'
        outcome = await runtime.outcome_for_event(event)
        assert outcome is not None
        assert outcome.status == 'ok'

    asyncio.run(run())
