"""SDK 3.0.0: every accepted setting reaches a real control, and removed ones fail loudly.

Owner ruling 2026-11-20: the SDK keeps no setting that has no effect. Five settings were
wired to the controls they named; every other dead setting was removed, and a removed
name now fails with what to use instead.
"""

from __future__ import annotations

import asyncio
import json
from http import HTTPStatus
from typing import Any, TypeAlias, cast

import httpx
import pytest
from pydantic import AnyUrl, ValidationError

import maivn
from maivn import (
    Agent,
    Client,
    ClientBuilder,
    ClientConfig,
    ConfigurationBuilder,
    MaivnConfiguration,
    MCPAutoSetup,
    MCPServer,
    MemoryConfig,
    MemoryInsightExtractionConfig,
    MemoryRetrievalConfig,
    MemorySkillExtractionConfig,
    RunOptions,
    Swarm,
)

JsonObject: TypeAlias = dict[str, Any]

_FINAL_SSE = (
    'id: 1\nevent: final\n'
    'data: {"event_id":"evt-1","ordinal":"ord-1","type":"final",'
    '"session_id":"ses-settings","root_event_id":"evt-root",'
    '"payload":{"message":{"message_id":"msg-final","role":"assistant",'
    '"content":"done","ts":"2026-11-20T12:00:00Z"},'
    '"assistant_id":"orchestrator_agent","usage":{},"stop_reason":"end_turn",'
    '"tool_calls":{"count":0,"names":[]}},'
    '"ts":"2026-11-20T12:00:00Z"}\n\n'
)


class _Recorder:
    """Answer one invoke and keep every JSON body the SDK sent."""

    def __init__(self) -> None:
        self.bodies: list[JsonObject] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            self.bodies.append(cast('JsonObject', json.loads(request.content.decode('utf-8'))))
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': 'ses-settings', 'stream_position': 0}
            )
        return httpx.Response(
            HTTPStatus.OK, headers={'content-type': 'text/event-stream'}, content=_FINAL_SSE
        )

    @property
    def body(self) -> JsonObject:
        assert len(self.bodies) == 1
        return self.bodies[0]


def _client(recorder: _Recorder, **settings: Any) -> Client:
    return Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(recorder),
        auto_detect_timezone=False,
        **settings,
    )


def _lookup(value: str) -> str:
    """Return the value."""
    return value


def _agent_with_tool(client: Client, **settings: Any) -> Agent:
    agent = Agent(name='settings-agent', client=client, **settings)
    _ = agent.add_tool(_lookup, name='lookup')
    return agent


def _tool_timeouts(body: JsonObject) -> set[int]:
    return {cast('int', tool['timeout_ms']) for tool in cast('list[JsonObject]', body['tools'])}


_OPTIONS = RunOptions(user_id='usr-settings', thread_id='thr-settings')


# --- 1. Tool timeout -------------------------------------------------------------------


def test_the_tool_timeout_default_is_the_contract_cap() -> None:
    """The default is 600 s, which is the most a tool spec can carry."""
    assert ClientConfig(api_key='key').tool_execution_timeout == 600.0  # noqa: PLR2004
    recorder = _Recorder()
    _agent_with_tool(_client(recorder)).invoke('hi', options=_OPTIONS)
    assert _tool_timeouts(recorder.body) == {600_000}


def test_a_configured_tool_timeout_is_sent_on_every_tool() -> None:
    """A short client timeout ends a slow tool, so it must reach the server."""
    recorder = _Recorder()
    client = _client(recorder, tool_execution_timeout=45)
    assert client.tool_execution_timeout == 45  # noqa: PLR2004
    _agent_with_tool(client).invoke('hi', options=_OPTIONS)
    assert _tool_timeouts(recorder.body) == {45_000}


def test_a_per_call_tool_timeout_wins_over_the_client_value() -> None:
    """RunOptions.tool_execution_timeout applies to that run alone."""
    recorder = _Recorder()
    agent = _agent_with_tool(_client(recorder, tool_execution_timeout=45))
    agent.invoke('hi', options=_OPTIONS.model_copy(update={'tool_execution_timeout': 2.5}))
    assert _tool_timeouts(recorder.body) == {2500}


def test_a_tool_timeout_over_the_cap_is_sent_as_the_cap() -> None:
    """The contract refuses more than 600,000 ms, so a longer budget is clamped."""
    recorder = _Recorder()
    _agent_with_tool(_client(recorder, tool_execution_timeout=3600)).invoke('hi', options=_OPTIONS)
    assert _tool_timeouts(recorder.body) == {600_000}


def test_the_compat_configuration_tool_timeout_reaches_the_client() -> None:
    """MaivnConfiguration.execution.tool_execution_timeout_seconds is the same setting."""
    configuration = MaivnConfiguration.from_dict(
        {'security': {'api_key': 'key'}, 'execution': {'tool_execution_timeout_seconds': 12}},
    )
    assert ClientBuilder.from_configuration(configuration).tool_execution_timeout == 12  # noqa: PLR2004


# --- 2. close() ------------------------------------------------------------------------


class _Runtime:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def test_agent_close_closes_its_mcp_servers_and_is_safe_twice() -> None:
    """An MCP server the agent started is stopped by close(), and a second close is a no-op."""
    recorder = _Recorder()
    server = MCPServer(name='docs', command='unused')
    runtime = _Runtime()
    server._runtime = cast('Any', runtime)  # pyright: ignore[reportPrivateUsage] # noqa: SLF001 - started runtime stand-in.
    agent = Agent(name='closing', client=_client(recorder), mcp_servers=[server])
    agent.close()
    agent.close()
    assert runtime.closed == 1


def _record_releases(monkeypatch: pytest.MonkeyPatch) -> list[Client]:
    released: list[Client] = []

    def release(self: Client) -> None:
        released.append(self)

    monkeypatch.setattr(Client, '_release_transports', release)
    return released


def test_close_never_releases_a_client_that_was_passed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared client belongs to whoever made it."""
    released = _record_releases(monkeypatch)
    shared = _client(_Recorder())
    Agent(name='borrower', client=shared).close()
    Swarm(name='borrowers', client=shared).close()
    Swarm(name='members', agents=[Agent(name='member', client=shared)]).close()
    assert released == []


def test_close_releases_a_client_the_scope_created(monkeypatch: pytest.MonkeyPatch) -> None:
    """A scope that built its own client from a key releases that client's pools."""
    monkeypatch.delenv('MAIVN_API_KEY', raising=False)
    released = _record_releases(monkeypatch)
    agent = Agent(name='owner', api_key='test-key')
    swarm = Swarm(name='owners', api_key='test-key')
    agent.close()
    swarm.close()
    agent.close()
    assert released == [agent.client, swarm.client, agent.client]


# --- 3. Per-call allow_private_in_system_tools -------------------------------------------


@pytest.mark.parametrize(('scope_value', 'call_value'), [(False, True), (True, False)])
def test_a_per_call_private_data_switch_wins_over_the_scope(
    *, scope_value: bool, call_value: bool
) -> None:
    """Studio sends this per call; it used to be discarded."""
    recorder = _Recorder()
    agent = Agent(
        name='private', client=_client(recorder), allow_private_in_system_tools=scope_value
    )
    agent.invoke('hi', options=_OPTIONS, allow_private_in_system_tools=call_value)
    assert recorder.body['system_tools_config']['allow_private_data_in_system_tools'] is call_value


def test_a_per_call_private_data_switch_reaches_a_swarm_run() -> None:
    """Swarm invocations honor the same per-call switch."""
    recorder = _Recorder()
    client = _client(recorder)
    swarm = Swarm(name='private-swarm', client=client, agents=[Agent(name='m', client=client)])
    asyncio.run(swarm.ainvoke('hi', options=_OPTIONS, allow_private_in_system_tools=True))
    assert recorder.body['system_tools_config']['allow_private_data_in_system_tools'] is True


# --- 4. Memory relevance floor -----------------------------------------------------------


def test_the_insight_relevance_floor_is_sent_as_the_recall_similarity_floor() -> None:
    """A set floor reaches the wire policy; an unset one stays absent."""
    recorder = _Recorder()
    agent = Agent(name='memory', client=_client(recorder))
    agent.invoke(
        'hi',
        options=_OPTIONS,
        memory_config=MemoryConfig(retrieval=MemoryRetrievalConfig(insight_relevance_floor=0.4)),
    )
    agent.invoke('hi', options=_OPTIONS, memory_config=MemoryConfig(level='focus'))
    first, second = recorder.bodies
    assert first['memory']['retrieval']['minimum_similarity'] == pytest.approx(0.4)
    assert 'minimum_similarity' not in second['memory']['retrieval']


@pytest.mark.parametrize('floor', [-0.1, 1.1])
def test_the_insight_relevance_floor_is_a_value_between_zero_and_one(floor: float) -> None:
    """The floor is a similarity."""
    with pytest.raises(ValidationError):
        MemoryRetrievalConfig(insight_relevance_floor=floor)


# --- 5. max_cycles -----------------------------------------------------------------------


def test_max_cycles_is_absent_from_the_run_config_unless_set() -> None:
    """A new SDK that does not use the option still works against an older server."""
    recorder = _Recorder()
    Agent(name='cycles', client=_client(recorder)).invoke('hi', options=_OPTIONS)
    assert 'max_cycles' not in recorder.body['run_config']


def test_max_cycles_resolves_call_over_options_over_scope() -> None:
    """The most specific value wins: per-call keyword, then RunOptions, then the scope."""
    recorder = _Recorder()
    agent = Agent(name='cycles', client=_client(recorder), max_cycles=9)
    agent.invoke('hi', options=_OPTIONS)
    agent.invoke('hi', options=_OPTIONS.model_copy(update={'max_cycles': 6}))
    agent.invoke('hi', options=_OPTIONS.model_copy(update={'max_cycles': 6}), max_cycles=3)
    assert [body['run_config']['max_cycles'] for body in recorder.bodies] == [9, 6, 3]


def test_a_swarm_scope_cycle_cap_reaches_the_run_config() -> None:
    """Swarm(max_cycles=...) caps its runs the same way."""
    recorder = _Recorder()
    client = _client(recorder)
    swarm = Swarm(
        name='cycles-swarm', client=client, agents=[Agent(name='m', client=client)], max_cycles=4
    )
    swarm.invoke('hi', options=_OPTIONS)
    assert recorder.body['run_config']['max_cycles'] == 4  # noqa: PLR2004


@pytest.mark.parametrize('cap', [0, -1, 1001])
def test_max_cycles_outside_one_to_a_thousand_is_refused(cap: int) -> None:
    """The contract range is 1 to 1000; the server caps at 20 anyway."""
    with pytest.raises(ValidationError):
        RunOptions(max_cycles=cap)


# --- Removed settings fail loudly and say what replaced them ------------------------------


def test_removed_scope_settings_name_their_replacement() -> None:
    """Agent and Swarm refuse the removed constructor settings."""
    client = _client(_Recorder())
    with pytest.raises(TypeError, match='max_cycles'):
        Agent(name='old', client=client, orchestration_config={'max_cycles': 3})  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match="'max_results'"):
        Agent(name='old', client=client, max_results=5)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_cycles'):
        Swarm(name='old', client=client, orchestration_config={})  # pyright: ignore[reportCallIssue]


def test_removed_per_call_settings_fail() -> None:
    """Per-call metadata and orchestration_config are refused before any request."""
    recorder = _Recorder()
    agent = Agent(name='old', client=_client(recorder))
    with pytest.raises(TypeError, match="'metadata'"):
        agent.invoke('hi', metadata={'a': 1})  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_cycles'):
        asyncio.run(agent.ainvoke('hi', orchestration_config={'max_cycles': 2}))  # pyright: ignore[reportCallIssue, reportUnknownArgumentType]
    with pytest.raises(TypeError, match="'metadata'"):
        agent.astream('hi', metadata={'a': 1})  # pyright: ignore[reportCallIssue]
    assert recorder.bodies == []


def test_removed_run_time_limits_point_to_hosted_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client, ClientConfig, builders and RunOptions refuse the removed timeouts."""
    monkeypatch.setenv('MAIVN_API_KEY', 'test-key')
    with pytest.raises(TypeError, match='max_duration_seconds'):
        Client(total_execution_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_duration_seconds'):
        Client(dependency_wait_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='max_duration_seconds'):
        ClientConfig(api_key='key', total_execution_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_duration_seconds'):
        ClientConfig.from_sources(total_execution_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_duration_seconds'):
        ConfigurationBuilder.from_environment(dependency_wait_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(TypeError, match='max_duration_seconds'):
        ClientBuilder.from_environment(total_execution_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='max_duration_seconds'):
        RunOptions(total_execution_timeout=60)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match="'max_results'"):
        RunOptions(max_results=3)  # pyright: ignore[reportCallIssue]


def test_removed_memory_settings_are_refused() -> None:
    """Memory fields the platform never read now fail."""
    with pytest.raises(ValidationError, match='summarization_enabled'):
        MemoryConfig(summarization_enabled=True)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='candidate_limit'):
        MemoryRetrievalConfig(candidate_limit=4)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='confidence_threshold'):
        MemorySkillExtractionConfig(confidence_threshold=0.5)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='insight_relevance_floor'):
        MemoryInsightExtractionConfig(min_relevance_score=0.5)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='sharing_scope'):
        MemoryInsightExtractionConfig(sharing_scope='agent')  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize(
    ('section', 'field'),
    [
        ('server', 'mock_base_url'),
        ('server', 'deployment_timezone'),
        ('execution', 'max_parallel_tools'),
        ('execution', 'total_execution_timeout_seconds'),
        ('logging', 'level'),
        ('server', 'a_field_that_never_existed'),
    ],
)
def test_the_compat_configuration_refuses_unknown_and_removed_fields(
    section: str, field: str
) -> None:
    """Unknown fields used to be ignored, which would have hidden every removal."""
    with pytest.raises(ValidationError):
        MaivnConfiguration.from_dict({section: {field: 'x'}})


def test_removed_mcp_settings_are_refused() -> None:
    """MCP settings with no reader fail; the working directory lives on MCPServer."""
    with pytest.raises(ValidationError, match='tool_overrides'):
        MCPServer(name='mcp', command='run', tool_overrides={})  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match='raise_on_tool_error'):
        MCPServer(name='mcp', command='run', raise_on_tool_error=True)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match=r'MCPServer\.working_dir'):
        MCPAutoSetup(package='pkg', working_dir='.')  # pyright: ignore[reportCallIssue]
    assert MCPServer(name='mcp', command='run', working_dir='.').working_dir == '.'


@pytest.mark.parametrize(
    'name',
    [
        'SessionOrchestrationConfig',
        'SessionExecutionConfig',
        'SwarmConfig',
        'StructuredOutputConfig',
        'MCPSoftErrorHandling',
        'ToolOverride',
        'MemoryAssetsConfig',
        'MemorySkillConfig',
        'MemoryResourceConfig',
        'SwarmAgentConfig',
        'OrchestrationMode',
        'FinalOutputMode',
        'StopStrategy',
    ],
)
def test_removed_exports_are_gone(name: str) -> None:
    """Classes that were exported and never sent are no longer importable."""
    assert not hasattr(maivn, name)
    assert name not in maivn.__all__
