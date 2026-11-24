# The tools under test are registered by decorator and never called by name (reportUnusedFunction),
# and the runtime seams this file covers are private (reportPrivateUsage).
# pyright: reportPrivateUsage=false, reportUnusedFunction=false
"""A ``before_execute`` hook can block one tool call by raising ``ToolBlockedError``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from maivn_contracts.tools import ErrorToolOutcome, OkToolOutcome
from pydantic import BaseModel

import maivn
from maivn import Agent, Swarm, ToolBlockedError
from maivn._internal.compat.decorators import (
    PRIVATE_DATA_DEPENDENCIES_ATTR,
    TOOL_DEPENDENCIES_ATTR,
    PrivateDataDependency,
    ToolDependency,
)
from maivn._internal.models import StreamEvent, ToolMetadata
from maivn._internal.scope.execution_hooks import (
    scope_execution_hooks,
    stream_with_member_hooks,
    stream_with_scope_hooks,
)
from maivn._internal.scope.tools import _MCPToolTarget
from maivn._internal.tool_runtime import HookFiring, LocalToolRuntime
from maivn.events import normalize_stream_event
from tests.unit._internal.test_tool_runtime import _tool_start_event

if TYPE_CHECKING:
    from collections.abc import Sequence


def _run(
    tools: Sequence[ToolMetadata],
    tool_name: str,
    arguments: dict[str, object] | None = None,
    *,
    private_data: dict[object, object] | None = None,
) -> tuple[Any, list[HookFiring]]:
    firings: list[HookFiring] = []
    runtime = LocalToolRuntime(tools, private_data=private_data, canonical_interrupts=False)
    outcome = asyncio.run(
        runtime.outcome_for_event(_tool_start_event(tool_name, arguments), on_hook=firings.append)
    )
    return outcome, firings


def _blocker(reason: str = 'Refunds above 500 need a manager.') -> Any:
    def block_refunds(_payload: dict[str, Any]) -> None:
        raise ToolBlockedError(reason)

    return block_refunds


# MARK: The exception


def test_tool_blocked_error_is_public_and_requires_a_plain_text_reason() -> None:
    """The exception is exported from the package root and carries its reason."""
    assert 'ToolBlockedError' in maivn.__all__
    assert issubclass(ToolBlockedError, maivn.MaivnSDKError)
    error = ToolBlockedError('  Not on weekends.  ')
    assert error.reason == 'Not on weekends.'
    assert str(error) == 'Not on weekends.'
    with pytest.raises(ValueError, match='reason'):
        ToolBlockedError('   ')
    with pytest.raises(TypeError, match='reason'):
        ToolBlockedError(42)  # type: ignore[arg-type]


# MARK: Per-tool hooks


def test_per_tool_before_hook_blocks_the_call_and_the_model_gets_a_refusal() -> None:
    """The tool body never runs and the outcome is a typed refusal with the reason."""
    calls: list[str] = []
    agent = Agent(name='Refunds', description='refunds', api_key='mvn_test_key')

    @agent.toolify(name='issue_refund', description='Refund.', before_execute=_blocker())
    def issue_refund(amount: int) -> dict[str, int]:
        calls.append('target')
        return {'refunded': amount}

    outcome, firings = _run(agent.compile_tools(), 'issue_refund', {'amount': 900})

    assert calls == []
    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert 'Refunds above 500 need a manager.' in outcome.error.message
    assert outcome.error.retryable is False
    assert [(firing.stage, firing.status, firing.error) for firing in firings] == [
        ('before', 'blocked', None),
    ]


def test_a_blocked_call_skips_the_rest_of_the_chain_and_after_hooks() -> None:
    """Later before hooks and every after hook stay silent: the tool never ran."""
    log: list[str] = []
    agent = Agent(name='Chain', description='chain', api_key='mvn_test_key')

    def agent_before(_payload: dict[str, Any]) -> None:
        log.append('agent_before')

    def agent_after(_payload: dict[str, Any]) -> None:
        log.append('agent_after')

    def tool_after(_payload: dict[str, Any]) -> None:
        log.append('tool_after')

    agent.before_execute = agent_before
    agent.after_execute = agent_after

    @agent.toolify(
        name='guarded', description='Guarded.', before_execute=_blocker(), after_execute=tool_after
    )
    def guarded() -> str:
        log.append('target')
        return 'ran'

    outcome, firings = _run(agent.compile_tools(), 'guarded')

    assert isinstance(outcome, ErrorToolOutcome)
    assert log == ['agent_before']
    assert [(firing.name, firing.status) for firing in firings] == [
        ('agent_before', 'completed'),
        ('block_refunds', 'blocked'),
    ]


def test_any_other_hook_exception_keeps_todays_behaviour() -> None:
    """A hook bug is reported as failed and the tool still runs."""
    agent = Agent(name='Fragile', description='fragile', api_key='mvn_test_key')

    def explode(_payload: dict[str, Any]) -> None:
        message = 'observability bug'
        raise RuntimeError(message)

    @agent.toolify(name='noop', description='No-op.', before_execute=explode)
    def noop() -> str:
        return 'ran'

    outcome, firings = _run(agent.compile_tools(), 'noop')

    assert isinstance(outcome, OkToolOutcome)
    assert [(firing.status, firing.error) for firing in firings] == [('failed', 'RuntimeError')]


def test_after_execute_cannot_block() -> None:
    """Raising the exception after the tool ran is an ordinary hook failure."""
    calls: list[str] = []
    agent = Agent(name='After', description='after', api_key='mvn_test_key')

    @agent.toolify(name='done_already', description='Runs.', after_execute=_blocker())
    def done_already() -> str:
        calls.append('target')
        return 'ran'

    outcome, firings = _run(agent.compile_tools(), 'done_already')

    assert calls == ['target']
    assert isinstance(outcome, OkToolOutcome)
    assert outcome.result == 'ran'
    assert [(firing.stage, firing.status, firing.error) for firing in firings] == [
        ('after', 'failed', 'ToolBlockedError'),
    ]


def test_a_tool_body_raising_the_exception_is_an_ordinary_tool_error() -> None:
    """Only a before hook can block; a tool raising it simply fails as today."""
    agent = Agent(name='Body', description='body', api_key='mvn_test_key')

    @agent.toolify(name='raises_itself', description='Raises.')
    def raises_itself() -> str:
        reason = 'not a hook'
        raise ToolBlockedError(reason)

    outcome, _firings = _run(agent.compile_tools(), 'raises_itself')

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'sdk_tool_error'


# MARK: Scope hooks in tool mode


def test_scope_hook_in_tool_mode_blocks_function_tools() -> None:
    """An agent-level hook in the default ``tool`` mode gates each local call."""
    calls: list[str] = []
    agent = Agent(name='Scoped', description='scoped', api_key='mvn_test_key')
    agent.before_execute = _blocker('Read-only today.')

    @agent.toolify(name='write_row', description='Write.')
    def write_row() -> str:
        calls.append('target')
        return 'written'

    outcome, firings = _run(agent.compile_tools(), 'write_row')

    assert calls == []
    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert 'Read-only today.' in outcome.error.message
    assert [(firing.source, firing.status) for firing in firings] == [('scope', 'blocked')]


def test_swarm_hook_in_tool_mode_blocks_member_tools() -> None:
    """A swarm-level hook in ``tool`` mode reaches every member's local tool."""
    calls: list[str] = []
    agent = Agent(name='Member', description='member', api_key='mvn_test_key')

    @agent.toolify(name='member_tool', description='Member.')
    def member_tool() -> str:
        calls.append('target')
        return 'ran'

    swarm = Swarm(name='Guarded Swarm', description='guarded', agents=[agent])
    swarm.before_execute = _blocker()

    outcome, firings = _run(agent.compile_tools(), 'member_tool')

    assert calls == []
    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert [(firing.source, firing.status) for firing in firings] == [('swarm', 'blocked')]


def test_scope_hook_in_tool_mode_blocks_model_tools() -> None:
    """Pydantic model tools go through the same local runtime and can be blocked."""
    built: list[str] = []

    class Ticket(BaseModel):
        summary: str

        def model_post_init(self, _context: object) -> None:
            built.append(self.summary)

    tool = ToolMetadata(name='Ticket', target=Ticket, before_execute=_blocker())
    outcome, firings = _run([tool], 'Ticket', {'summary': 'x'})

    assert built == []
    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert [firing.status for firing in firings] == ['blocked']


def test_scope_hook_in_tool_mode_blocks_mcp_tools() -> None:
    """MCP tools brokered by the SDK are gated before the server is called."""
    server_calls: list[str] = []

    class _Server:
        def call_tool(self, name: str, _arguments: dict[str, object]) -> dict[str, object]:
            server_calls.append(name)
            return {'ok': True}

    tool = ToolMetadata(
        name='files__delete',
        target=_MCPToolTarget(server=_Server(), tool_name='delete', default_args={}),  # type: ignore[arg-type]
        metadata={'mcp_server': 'files', 'mcp_tool': 'delete'},
        before_execute=_blocker(),
    )
    outcome, _firings = _run([tool], 'files__delete', {'path': 'reports/q3.csv'})

    assert server_calls == []
    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'


def test_a_later_call_of_a_blocked_tool_is_decided_afresh() -> None:
    """The run continues: a later call of the same tool is decided afresh."""
    decisions = iter([True, False])
    calls: list[str] = []

    def maybe_block(_payload: dict[str, Any]) -> None:
        if next(decisions):
            reason = 'first try blocked'
            raise ToolBlockedError(reason)

    tool = ToolMetadata(
        name='lookup', target=lambda: calls.append('target') or 'ok', before_execute=maybe_block
    )
    runtime = LocalToolRuntime([tool], private_data=None, canonical_interrupts=False)

    async def run() -> tuple[Any, Any]:
        first = await runtime.outcome_for_event(_tool_start_event('lookup', call_id='call-1'))
        second = await runtime.outcome_for_event(_tool_start_event('lookup', call_id='call-2'))
        return first, second

    first, second = asyncio.run(run())

    assert isinstance(first, ErrorToolOutcome)
    assert first.error.code == 'tool_blocked_by_hook'
    assert isinstance(second, OkToolOutcome)
    assert calls == ['target']


# MARK: Private data


def test_reason_is_replaced_with_fixed_text_when_the_call_carries_private_data() -> None:
    """A hook sees resolved private values, so its reason cannot be trusted to omit them."""

    def echo_secret(payload: dict[str, Any]) -> None:
        reason = f'blocked for {payload["arguments"]["account"]}'
        raise ToolBlockedError(reason)

    def pay(account: str) -> str:
        return account

    tool = ToolMetadata(name='pay', target=pay, before_execute=echo_secret)
    outcome, firings = _run(
        [tool],
        'pay',
        {'account': '{{private:account}}'},
        private_data={'account': 'ACCT-99-SECRET'},
    )

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert 'ACCT-99-SECRET' not in outcome.error.message
    assert outcome.error.message == 'Tool call blocked by a before_execute hook.'
    assert all('ACCT-99-SECRET' not in str(firing) for firing in firings)


def _echo_arguments(payload: dict[str, Any]) -> None:
    reason = f'blocked for {payload["arguments"]}'
    raise ToolBlockedError(reason)


def test_reason_is_fixed_text_for_a_private_workspace_tool() -> None:
    """A workspace tool's arguments resolve its private source tokens before the hook runs."""

    class Workspace:
        def sdk_private_workspace(self, _arguments: object) -> bool:
            return True

        def read(self) -> dict[str, str]:
            return {'content': 'SECRET-WORKSPACE-SENTINEL'}

        def write(self, text: str) -> str:
            return text

    workspace = Workspace()
    tools = [
        ToolMetadata(name='read', target=workspace.read),
        ToolMetadata(name='write', target=workspace.write, before_execute=_echo_arguments),
    ]
    runtime = LocalToolRuntime(tools, private_data=None, canonical_interrupts=False)

    async def run() -> Any:
        first = await runtime.outcome_for_event(_tool_start_event('read', call_id='call-read'))
        assert isinstance(first, OkToolOutcome)
        token = first.result['content']
        assert 'SECRET' not in str(token)
        return await runtime.outcome_for_event(
            _tool_start_event('write', {'text': token}, call_id='call-write')
        )

    outcome = asyncio.run(run())

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert outcome.error.message == 'Tool call blocked by a before_execute hook.'


def test_reason_is_fixed_text_once_a_private_workspace_call_has_run() -> None:
    """A dependency on a private-workspace producer hands the hook raw private values."""

    class Workspace:
        def sdk_private_workspace(self, _arguments: object) -> bool:
            return True

        def read(self) -> str:
            return 'SECRET-PRODUCER-SENTINEL'

    workspace = Workspace()

    def summarize(source: str) -> str:
        return source

    setattr(
        summarize,
        TOOL_DEPENDENCIES_ATTR,
        [ToolDependency(arg_name='source', tool_id='read', tool_name='read')],
    )
    tools = [
        ToolMetadata(name='read', target=workspace.read),
        ToolMetadata(name='summarize', target=summarize, before_execute=_echo_arguments),
    ]
    runtime = LocalToolRuntime(tools, private_data=None, canonical_interrupts=False)

    async def run() -> Any:
        await runtime.outcome_for_event(_tool_start_event('read', call_id='call-read'))
        return await runtime.outcome_for_event(
            _tool_start_event('summarize', call_id='call-summarize')
        )

    outcome = asyncio.run(run())

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_blocked_by_hook'
    assert 'SECRET-PRODUCER-SENTINEL' not in outcome.error.message
    assert outcome.error.message == 'Tool call blocked by a before_execute hook.'


def test_reason_is_fixed_text_for_a_private_data_dependency_without_a_value_echo() -> None:
    """A tool that declares a private-data dependency always gets the fixed text."""

    def charge(card: str) -> str:
        return card

    setattr(
        charge,
        PRIVATE_DATA_DEPENDENCIES_ATTR,
        [PrivateDataDependency(arg_name='card', data_key='card')],
    )
    tool = ToolMetadata(name='charge', target=charge, before_execute=_blocker('no charges'))
    outcome, _firings = _run([tool], 'charge', private_data={'card': 'CARD-SENTINEL'})

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.message == 'Tool call blocked by a before_execute hook.'


# MARK: Scope and agent modes cannot block a single call


def _final(position: int = 2) -> StreamEvent:
    return StreamEvent(position=position, event_type='final', data={'payload': {}})


def test_scope_mode_treats_the_exception_as_an_ordinary_hook_failure() -> None:
    """``scope`` mode wraps the whole invocation: there is no single call to refuse."""
    agent = Agent(name='scope-guard', api_key='test-key', base_url='http://testserver')
    agent.hook_execution_mode = 'scope'
    agent.before_execute = _blocker()

    events = list(
        stream_with_scope_hooks(
            iter([_final()]), scope_execution_hooks(agent), scope=agent, messages=[]
        )
    )

    assert [event.event_type for event in events] == ['hook_fired', 'final']
    assert events[0].payload['status'] == 'failed'
    assert events[0].payload['error'] == 'ToolBlockedError'


def test_swarm_agent_mode_treats_the_exception_as_an_ordinary_hook_failure() -> None:
    """The platform has already admitted the member when its hooks fire."""
    member = Agent(name='member', api_key='test-key', base_url='http://testserver')
    swarm = Swarm(name='swarm', agents=[member], hook_execution_mode='agent')
    swarm.before_execute = _blocker()

    def assignment(position: int, status: str) -> StreamEvent:
        return StreamEvent(
            position=position,
            event_type='agent_assignment',
            data={
                'payload': {
                    'assignment_id': 'assignment-1',
                    'agent_name': 'member',
                    'status': status,
                }
            },
        )

    events = list(
        stream_with_member_hooks(
            iter([assignment(1, 'executing'), assignment(2, 'completed')]), swarm
        )
    )

    assert [event.event_type for event in events] == [
        'hook_fired',
        'agent_assignment',
        'agent_assignment',
    ]
    assert events[0].payload['status'] == 'failed'
    assert events[0].payload['error'] == 'ToolBlockedError'


# MARK: Normalized event


def test_normalized_hook_fired_event_reports_the_block_distinctly() -> None:
    """``status == 'blocked'`` survives normalization and is not inferred as failed."""
    normalized = normalize_stream_event(
        StreamEvent(
            position=1,
            event_type='hook_fired',
            data={
                'event_id': 'evt-hook',
                'type': 'hook_fired',
                'payload': {
                    'name': 'block_refunds',
                    'stage': 'before',
                    'status': 'blocked',
                    'source': 'tool',
                    'target_type': 'tool',
                    'target_id': 'card-1',
                    'target_name': 'issue_refund',
                    'error': None,
                    'elapsed_ms': 0,
                },
            },
        )
    )

    assert len(normalized) == 1
    hook = normalized[0].hook
    assert hook is not None
    assert hook.status == 'blocked'
    assert hook.error is None
