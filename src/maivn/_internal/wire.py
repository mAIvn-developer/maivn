"""Wire constants and payload builders."""

from __future__ import annotations

import copy
import warnings
from collections.abc import Callable, Mapping, Sequence
from inspect import Parameter, signature, unwrap
from typing import TYPE_CHECKING, Literal, NoReturn, TypeAlias, cast, get_args, get_type_hints
from uuid import uuid4

from maivn_contracts.runtime.customer_scope import memory_owner_user_id
from maivn_contracts.tools.review_scope import review_surface
from pydantic import BaseModel, TypeAdapter

from maivn._internal.approval_groups import validate_groups
from maivn._internal.approval_spending import read_limit
from maivn._internal.compat._tool_schemas import SCHEMA_FALLBACK_ERRORS
from maivn._internal.compat.decorators import (
    ARGUMENT_PRODUCER_REQUIREMENTS_ATTR,
    COMPOSE_ARGUMENT_POLICIES_ATTR,
    EXECUTION_CONTROLS_ATTR,
    INTERRUPT_DEPENDENCIES_ATTR,
    TOOL_DEPENDENCIES_ATTR,
    AgentDependency,
    ArgumentProducerRequirement,
    ComposeArgumentPolicy,
    ExecutionControl,
    InterruptDependency,
    ToolDependency,
)
from maivn._internal.compat.options import SystemToolsConfig
from maivn._internal.config import DEFAULT_TOOL_EXECUTION_TIMEOUT
from maivn._internal.errors import ConfigurationError
from maivn._internal.live_choice import approval_question, marked_choice
from maivn._internal.local_action_review import accepts_review, optional_agent_argument
from maivn._internal.models import ModelDirective
from maivn._internal.tool_authority import registration_safety_labels
from maivn.messages import to_contract_messages

if TYPE_CHECKING:
    from maivn_contracts.tools.authorization import ToolSafetyLabels

    from maivn._internal.models import JsonObject, RunOptions, ToolMetadata
    from maivn.messages import SdkMessagesInput

_MAX_AGENT_SERIALIZATION_DEPTH = 16

INVOKE_PATH = '/v1/invoke'
ARTIFACTS_PATH = '/v1/artifacts'
ARTIFACT_PATH = '/v1/artifacts/{artifact_id}'
ARTIFACT_DOWNLOAD_PATH = '/v1/artifacts/{artifact_id}/download'
ARTIFACT_PREVIEW_PATH = '/v1/artifacts/{artifact_id}/revisions/{revision}/preview'
SESSION_EVENTS_PATH = '/v1/sessions/{session_id}/events'
SESSION_CANCEL_PATH = '/v1/sessions/{session_id}/cancel'
SESSION_USAGE_PATH = '/v1/sessions/{session_id}/usage'
TOOL_RESULT_BATCH_PATH = '/v1/sessions/{session_id}/tools/results'
THREADS_PATH = '/v1/threads'
THREAD_MESSAGES_PATH = '/v1/threads/{thread_id}/messages'
THREAD_TIME_TRAVEL_PATH = '/v1/threads/{thread_id}/time-travel'
THREAD_EVENTS_PATH = '/v1/threads/{thread_id}/events'
THREAD_APPROVALS_PATH = '/v1/threads/{thread_id}/approvals/{interrupt_id}'
THREAD_INTERRUPT_CANCEL_PATH = '/v1/threads/{thread_id}/interrupts/{interrupt_id}/cancel'
THREAD_INTERRUPT_RESPONSES_PATH = '/v1/threads/{thread_id}/interrupts/{interrupt_id}/responses'
THREAD_INTERRUPT_REVIEW_PATH = '/v1/threads/{thread_id}/interrupts/{interrupt_id}/review'
THREAD_STATE_PATH = '/v1/threads/{thread_id}'
SKILLS_PATH = '/v1/skills'
SKILL_PATH = '/v1/skills/{skill_id}'
SKILL_SETS_PATH = '/v1/skill-sets'
SKILL_SET_INDEX_PATH = '/v1/skill-sets/{set_id}/index'
SKILL_SET_SKILLS_COLLECTION_PATH = '/v1/skill-sets/{set_id}/skills'
SKILL_SET_SKILLS_PATH = '/v1/skill-sets/{set_id}/skills/{skill_id}'
SKILL_SET_CHILD_SET_PATH = '/v1/skill-sets/{set_id}/skill-sets/{child_set_id}'
MEMORY_SKILLS_PATH = '/v1/memory/skills'
MEMORY_ENRICHMENTS_PATH = '/v1/memory/enrichments/{session_id}'
MEMORY_SKILL_PATH = '/v1/memory/skills/{memory_id}'
MEMORY_USER_PATH = '/v1/memory/users/{user_id}'
MEMORY_INSIGHTS_PATH = '/v1/memory/insights'
MEMORY_INSIGHT_PATH = '/v1/memory/insights/{memory_id}'
MEMORY_INSIGHT_PROMOTE_PATH = '/v1/memory/insights/{memory_id}/promote'
RESOURCES_PATH = '/v1/resources'
RESOURCE_PATH = '/v1/resources/{resource_id}'
OWN_GENERATED_BY_SLOT_PATH = '/v1/resources/own-vault/generated-files/by-slot'
OWN_GENERATED_CAPABILITY_PATH = '/v1/resources/own-vault/generated-files/capability'
OWN_GENERATED_FILE_PATH = '/v1/resources/own-vault/generated-files/{artifact_id}'
OWN_VAULT_LOCATION_PATH = '/v1/resources/own-vault/location'
OWN_VAULT_PREPARE_PATH = '/v1/resources/own-vault/prepare'
OWN_VAULT_PUBLISH_PATH = '/v1/resources/own-vault/publish'
RESOURCE_BIND_PATH = '/v1/resources/{resource_id}/bind'
RESOURCE_REPROCESS_PATH = '/v1/resources/{resource_id}/process-again'
RESOURCE_RESTORE_PATH = '/v1/resources/{resource_id}/restore'
RESOURCE_REBIND_PATH = '/v1/resources/{resource_id}/rebind'
DEFAULT_USER_ID = 'sdk-user'
DEFAULT_MODEL = 'auto'


def message_payloads(messages: SdkMessagesInput) -> list[JsonObject]:
    """Dump SDK messages to wire JSON objects."""
    return [
        message.model_dump(mode='json', exclude_none=True)
        for message in to_contract_messages(messages)
    ]


def run_config_payload(options: RunOptions) -> JsonObject:
    """Build a RunConfig JSON payload.

    Carries who the run executes as. Skills are invocation-local, like tools, and are
    sent by ``skill_selection_payload`` instead: RunConfig forbids unknown fields, so
    putting them here made every skill-bearing invoke fail validation at the server.
    """
    owner = memory_owner_user_id(options.user_id)
    memory_enabled = options.memory is None or (
        options.memory.get('enabled', True) and options.memory.get('level') != 'none'
    )
    if owner is None and memory_enabled:
        warnings.warn(
            'Private memory is disabled for the default/absent customer subject. '
            'Set user_id from an authenticated customer session on your trusted backend; '
            'the platform does not independently verify end-user identity.',
            UserWarning,
            stacklevel=2,
        )
    payload: JsonObject = {
        'user_id': options.user_id,
        'thread_id': options.thread_id or _new_id('thr'),
    }
    _set_optional(payload, 'session_id', options.session_id)
    _set_optional(payload, 'redaction_preview_id', options.redaction_preview_id)
    _set_optional(payload, 'invocation_id', options.invocation_id)
    _set_optional(payload, 'project_id', options.project_id)
    _set_optional(payload, 'agent_id', options.agent_id)
    _set_optional(payload, 'agent_name', options.agent_name)
    _set_optional(payload, 'swarm_id', options.swarm_id)
    _set_optional(payload, 'client_timezone', options.client_timezone)
    _set_optional(payload, 'sdk_deployment_timezone', options.sdk_deployment_timezone)
    # The service also accepts legacy payloads whose model is only a default.
    # Pin exact SDK choices explicitly, just as a per-call model override does.
    directive = options.model_directive
    if directive is None and options.model not in get_args(ModelDirective):
        directive = 'force'
    _set_optional(payload, 'model_directive', directive)
    _set_optional(payload, 'routing_preference', options.routing_preference)
    _set_optional(payload, 'max_expense_usd', options.max_expense_usd)
    _set_optional(payload, 'system_model_choices', options.system_model_choices)
    if options.planning is not None:
        payload['planning'] = options.planning.model_dump(mode='json', exclude_none=True)
    _set_optional(payload, 'origin', options.origin)
    _set_optional(payload, 'max_cycles', options.max_cycles)
    return payload


def skill_selection_payload(options: RunOptions) -> JsonObject:
    """Build the invocation-local skill selection fields for an invoke body."""
    payload: JsonObject = {}
    if options.attached_skill_ids:
        payload['attached_skill_ids'] = list(options.attached_skill_ids)
    if options.auto_skills:
        payload['auto_skills'] = True
    _set_optional(payload, 'auto_skills_query', options.auto_skills_query)
    _set_optional(payload, 'auto_skills_limit', options.auto_skills_limit)
    _set_optional(payload, 'auto_skills_skill_set', options.auto_skills_skill_set)
    return payload


def optional_run_options(options: RunOptions) -> JsonObject:
    """Build optional model, reasoning, response-streaming, and max-output fields."""
    payload: JsonObject = {'model': options.model}
    _set_optional(payload, 'reasoning', options.reasoning)
    if options.max_output is not None:
        payload['max_output'] = options.max_output
    if options.output_schema is not None:
        payload['output_schema'] = options.output_schema
    if options.memory is not None:
        payload['memory'] = options.memory
    if options.system_tools_config is not None:
        payload['system_tools_config'] = options.system_tools_config
    if options.followup_questions is not None:
        payload['followup_questions'] = options.followup_questions
    if options.stream_response:
        payload['stream_response'] = True
    if options.stream_deltas is False:
        payload['stream_deltas'] = False
    return payload


def invocation_options(
    tools: Sequence[ToolMetadata],
    *,
    private_data: Mapping[object, object] | None,
    force_final_tool: bool,
    swarm_members: Sequence[object] = (),
    tool_timeout_seconds: float | None = None,
) -> JsonObject:
    """Build invocation-local tool and private-data wire fields.

    ``tool_timeout_seconds`` is the run's resolved tool timeout; every tool spec,
    a delegate's included, carries it as ``timeout_ms``.
    """
    if not tools and not private_data and not force_final_tool:
        return execution_control_payload(tools, swarm_members)
    timeout_ms = tool_timeout_ms(tool_timeout_seconds)
    payload: JsonObject = {}
    if tools:
        payload['tools'] = [_function_tool_spec(tool, timeout_ms=timeout_ms) for tool in tools]
        payload.update(execution_control_payload(tools, swarm_members))
        final_tool_ids = [tool.name for tool in tools if tool.final_tool]
        if final_tool_ids:
            payload['final_tool_ids'] = final_tool_ids
        payload.update(_agent_delegation(tools, timeout_ms=timeout_ms))
    if private_data:
        payload['private_data'] = {str(key): value for key, value in private_data.items()}
    if force_final_tool:
        payload['force_final_tool'] = True
    return payload


def _agent_delegation(
    tools: Sequence[ToolMetadata],
    *,
    ancestors: tuple[int, ...] = (),
    timeout_ms: int | None = None,
) -> JsonObject:
    """Build the agents this run may delegate to, and the tool arguments they satisfy.

    A tool declaring `depends_on_agent` holds a live Agent object. The server cannot import
    a customer's Python, so what crosses the wire is the agent's executable definition - its
    persona, its model, the tools it may reach - and the edge saying which argument it fills.

    Until this existed the server saw only flat function tools and could not know an agent
    was involved, which is why the SDK ended up doing the delegating: it was the only place
    that still knew.
    """
    agents: dict[str, JsonObject] = {}
    edges: list[JsonObject] = []
    for tool in tools:
        for dependency in _agent_dependencies(tool):
            agent = dependency.agent_ref
            name = _agent_name(agent, dependency.agent_id)
            if name not in agents:
                agents[name] = _agent_spec(agent, name, ancestors=ancestors, timeout_ms=timeout_ms)
            edges.append(
                {
                    'tool_id': tool.name,
                    'agent_name': name,
                    'arg_name': dependency.arg_name,
                    # The declaring tool's own schema is the authority on
                    # optionality; the server presents optional edges as a
                    # model-visible toggle instead of always delegating.
                    'optional': optional_agent_argument(tool, dependency.arg_name),
                },
            )
    if not edges:
        return {}
    return {'agents': list(agents.values()), 'agent_tool_dependencies': edges}


def _agent_dependencies(tool: ToolMetadata) -> list[AgentDependency]:
    raw = getattr(tool.target, TOOL_DEPENDENCIES_ATTR, None)
    if not isinstance(raw, list):
        return []
    return [item for item in cast('list[object]', raw) if isinstance(item, AgentDependency)]


def _agent_name(agent: object, fallback: str) -> str:
    name = getattr(agent, 'name', None)
    return name if isinstance(name, str) and name else fallback


def _agent_path(agent: object, ancestors: tuple[int, ...]) -> tuple[int, ...]:
    if id(agent) in ancestors:
        message = 'Agent dependency cycle cannot be serialized'
        raise ValueError(message)
    if len(ancestors) >= _MAX_AGENT_SERIALIZATION_DEPTH:
        message = 'Agent dependency serialization exceeds maximum depth 16'
        raise ValueError(message)
    return (*ancestors, id(agent))


def _agent_spec(
    agent: object,
    name: str,
    *,
    ancestors: tuple[int, ...] = (),
    timeout_ms: int | None = None,
) -> JsonObject:
    path = _agent_path(agent, ancestors)
    spec: JsonObject = {'name': name}
    # A developer-set id travels beside the name: the delegated run executes under it.
    _set_optional(spec, 'agent_id', _string_attr(agent, 'agent_id'))
    system_tools = getattr(agent, 'system_tools_config', None)
    if isinstance(system_tools, SystemToolsConfig):
        policy = system_tools.to_metadata_patch()
        if policy:
            spec['system_tools_config'] = policy
    _set_optional(spec, 'system_prompt', _string_attr(agent, 'system_prompt'))
    _set_optional(spec, 'model', _string_attr(agent, 'model'))
    _set_optional(spec, 'description', _string_attr(agent, 'description'))
    if getattr(agent, 'use_as_final_output', False) is True:
        spec['use_as_final_output'] = True
    nested_synthesis = getattr(agent, 'included_nested_synthesis', 'auto')
    if nested_synthesis in (True, False):
        spec['included_nested_synthesis'] = nested_synthesis
    compiled = _compiled_agent_tools(agent)
    if compiled:
        spec['tool_ids'] = [tool.name for tool in compiled]
        # The specs travel whole: the server runs the delegate, and tool ids alone name
        # tools the server has never seen - which is how a delegate once arrived with an
        # empty tool list.
        spec['tools'] = [_function_tool_spec(tool, timeout_ms=timeout_ms) for tool in compiled]
        spec.update(_agent_delegation(compiled, ancestors=path, timeout_ms=timeout_ms))
        final_tool_ids = [tool.name for tool in compiled if tool.final_tool]
        if final_tool_ids:
            spec['final_tool_ids'] = final_tool_ids
    peer_dependencies = _peer_dependencies(agent)
    if peer_dependencies:
        spec['peer_dependencies'] = peer_dependencies
    return spec


def _peer_dependencies(agent: object) -> list[JsonObject]:
    """Serialize the edges declared on a swarm member: peer agents and tools it needs.

    These were recorded by `swarm.member.depends_on_agent/depends_on_tool` and, until now,
    read by nothing - the member DAG existed only in the developer's code.
    """
    raw = getattr(agent, TOOL_DEPENDENCIES_ATTR, None)
    if not isinstance(raw, list):
        return []
    dependencies: list[JsonObject] = []
    for item in cast('list[object]', raw):
        if isinstance(item, AgentDependency):
            dependencies.append(
                {
                    'kind': 'agent',
                    'name': _agent_name(item.agent_ref, item.agent_id),
                    'arg_name': item.arg_name,
                },
            )
        elif isinstance(item, ToolDependency):
            dependencies.append(
                {
                    'kind': 'tool',
                    'name': item.tool_name,
                    'arg_name': item.arg_name,
                },
            )
    return dependencies


def swarm_roster_payload(
    members: Sequence[object],
    *,
    tool_timeout_seconds: float | None = None,
) -> JsonObject:
    """Build the swarm roster wire fields: every member as an executable agent spec.

    The server plans over this roster and runs each planned member as a child session.
    Without it a swarm run collapses to a single scoped run over the swarm's own tools -
    which is exactly what every v2 swarm did before this existed.
    """
    if not members:
        return {}
    timeout_ms = tool_timeout_ms(tool_timeout_seconds)
    agents: list[JsonObject] = []
    for index, member in enumerate(members):
        name = _agent_name(member, f'member-{index + 1}')
        agents.append(_agent_spec(member, name, timeout_ms=timeout_ms))
    return {'agents': agents, 'swarm_roster': True}


def _register_tool(collected: dict[str, ToolMetadata], tool: ToolMetadata) -> None:
    existing = collected.get(tool.name)
    if existing is not None and existing.target is not tool.target:
        message = f'Conflicting local tool registration for {tool.name!r}: different targets'
        raise ValueError(message)
    if existing is not None:
        previous = registration_safety_labels(existing.metadata)
        current = registration_safety_labels(tool.metadata)
        if (previous.approval_policy is not None or current.approval_policy is not None) and (
            previous != current
            or existing.metadata.get('approval_limit') != tool.metadata.get('approval_limit')
            or existing.metadata.get('approval_group') != tool.metadata.get('approval_group')
            or existing.metadata.get('approval_group_handler')
            is not tool.metadata.get('approval_group_handler')
            or existing.metadata.get('approval_handler')
            is not tool.metadata.get('approval_handler')
        ):
            message = (
                'Conflicting local tool approval policy; '
                'register each owner with a distinct tool name.'
            )
            raise ValueError(message)
    collected.setdefault(tool.name, tool)


def _check_review_surface(tools: Sequence[ToolMetadata]) -> None:
    """Inspect the complete local broker before dispatch, including nested members."""
    validate_groups(tools)
    entries: list[tuple[str, ToolSafetyLabels, bool, bool]] = []
    for tool in tools:
        labels = registration_safety_labels(tool.metadata)
        if 'approval_limit' in tool.metadata:
            if labels.approval_policy != 'ask' or not accepts_review(
                tool.metadata.get('approval_handler')
            ):
                message = (
                    'approval_limit needs an explicit ask rule and a handler '
                    'that can show the action.'
                )
                raise ValueError(message)
            read_limit(tool.metadata['approval_limit'])
        if labels.approval_policy == 'ask':
            handler = tool.metadata.get('approval_handler')
            if callable(handler) and not accepts_review(handler):
                message = f'Tool {tool.name!r} requires an approval_handler that accepts arguments.'
                raise ValueError(message)
        named = any(
            item.get('approval_choice') is not None for item in interrupt_declarations(tool)
        )
        if named:
            question = marked_choice(tool)
            if question is None or not accepts_review(question.input_handler):
                message = (
                    f'Tool {tool.name!r} needs one approval choice with a handler '
                    'that accepts arguments.'
                )
                raise ValueError(message)
        constructor = isinstance(tool.target, type) and issubclass(tool.target, BaseModel)
        entries.append((tool.name, labels, constructor, named))
    _, missing = review_surface(entries)
    if missing:
        message = (
            f'Approval needed for these tools: {", ".join(missing)}. '
            "Set approval_policy='ask' or mark tools that only read with permissions=['read']."
        )
        raise ValueError(message)


def invocation_tools(
    tools: Sequence[ToolMetadata],
    members: Sequence[object],
) -> list[ToolMetadata]:
    """Validate and collect the single broker namespace before starting an invoke."""
    collected: dict[str, ToolMetadata] = {}
    for tool in (*tools, *delegate_tools(tools), *swarm_member_tools(members)):
        _register_tool(collected, tool)
    resolved = list(collected.values())
    _check_review_surface(resolved)
    return resolved


def swarm_member_tools(members: Sequence[object]) -> list[ToolMetadata]:
    """Return every member's compiled tools, for local execution registration.

    Member runs happen server-side, but their tools are the developer's callables in this
    process: the child sessions' tool calls broker back over this client's stream.
    """
    collected: dict[str, ToolMetadata] = {}
    for member in members:
        for compiled in _reachable_agent_tools(member, ()):
            _register_tool(collected, compiled)
    return list(collected.values())


def _string_attr(agent: object, attribute: str) -> str | None:
    value = getattr(agent, attribute, None)
    return value if isinstance(value, str) and value else None


def _compiled_agent_tools(agent: object) -> list[ToolMetadata]:
    compile_tools = getattr(agent, 'compile_tools', None)
    if not callable(compile_tools):
        return []
    return list(cast('Sequence[ToolMetadata]', compile_tools()))


def _reachable_agent_tools(agent: object, ancestors: tuple[int, ...]) -> list[ToolMetadata]:
    path = _agent_path(agent, ancestors)
    compiled = _compiled_agent_tools(agent)
    nested = [
        child
        for tool in compiled
        for dependency in _agent_dependencies(tool)
        for child in _reachable_agent_tools(dependency.agent_ref, path)
    ]
    return [*compiled, *nested]


def delegate_tools(tools: Sequence[ToolMetadata]) -> list[ToolMetadata]:
    """Return every delegate agent's compiled tools, for local execution registration.

    The server runs a delegate as a nested session, but the delegate's tools are still the
    developer's own callables living in this process. The local tool runtime must know them
    by name, or the child's brokered tool calls arrive for tools nobody registered.
    """
    collected: dict[str, ToolMetadata] = {}
    for tool in tools:
        for dependency in _agent_dependencies(tool):
            for compiled in _reachable_agent_tools(dependency.agent_ref, ()):
                _register_tool(collected, compiled)
    return list(collected.values())


# The server uses this verbatim as its broker wait deadline, and the SDK withholds a
# layer's outcomes until the slowest tool in that layer finishes. A hardcoded 30s
# therefore expired whole layers server-side on slower graphs, ended the run, and left
# the late result batch rejected with 409 invoke_not_running.
# The contract caps timeout_ms at 600000 (maivn_contracts.tools.model.TimeoutMs), so the
# configured budget is clamped rather than sent whole - an over-cap value is rejected
# with 422 before the run starts.
_MAX_CONTRACT_TIMEOUT_MS = 600_000


def tool_timeout_ms(seconds: float | None) -> int:
    """Return the wire tool timeout for a configured budget in seconds.

    ``None`` means the SDK default. The result is clamped to the contract range,
    1 to 600,000 milliseconds.
    """
    budget = DEFAULT_TOOL_EXECUTION_TIMEOUT if seconds is None else seconds
    return max(1, min(int(budget * 1000), _MAX_CONTRACT_TIMEOUT_MS))


def _function_tool_spec(tool: ToolMetadata, *, timeout_ms: int | None = None) -> JsonObject:
    labels = registration_safety_labels(tool.metadata)
    payload: JsonObject = {
        'tool_id': tool.name,
        'namespace': 'sdk',
        'version': 'v1',
        'idempotency': 'non_idempotent' if tool.metadata.get('destructive') else 'unknown',
        'timeout_ms': tool_timeout_ms(None) if timeout_ms is None else timeout_ms,
        'kind': 'function',
        'name': tool.name,
        'description': tool.description or f'Execute {tool.name}.',
        'input_schema': copy.deepcopy(tool.input_schema),
    }
    payload.update(labels.model_dump(mode='json', exclude_none=True))
    if 'approval_group' in tool.metadata:
        payload['approval_group'] = tool.metadata['approval_group']
    if isinstance(tool.output_schema, dict):
        payload['output_schema'] = dict(cast('Mapping[str, object]', tool.output_schema))
    if isinstance(tool.target, type) and issubclass(tool.target, BaseModel):
        payload['model_constructor'] = True
    if tool.always_execute:
        # Preserve the developer's deterministic execution declaration on the wire.
        payload['always_execute'] = True
    tool_edges = _tool_dependencies(tool)
    if tool_edges:
        payload['tool_dependencies'] = tool_edges
    producer_requirements = _argument_producer_requirements(tool)
    if producer_requirements:
        payload['argument_producer_requirements'] = producer_requirements
    _apply_compose_argument_policies(payload, tool)
    interrupt_edges = interrupt_declarations(tool)
    if interrupt_edges:
        payload['interrupt_dependencies'] = interrupt_edges
    return payload


def _tool_dependencies(tool: ToolMetadata) -> list[JsonObject]:
    """Serialize tool->tool argument edges declared via depends_on_tool.

    Each edge says that this tool's `arg_name` is produced by `tool_name`'s
    result, preserving the developer-authored dependency contract.
    """
    raw = getattr(tool.target, TOOL_DEPENDENCIES_ATTR, None)
    if not isinstance(raw, list):
        return []
    edges: list[JsonObject] = []
    for item in cast('list[object]', raw):
        if not isinstance(item, ToolDependency):
            continue
        edge: JsonObject = {'tool_name': item.tool_name, 'arg_name': item.arg_name}
        if item.revision_policy is not None:
            edge['revision_policy'] = item.revision_policy
        if item.result_scope != 'invocation':
            edge['result_scope'] = item.result_scope
        edges.append(edge)
    return edges


def _argument_producer_requirements(tool: ToolMetadata) -> list[JsonObject]:
    """Serialize caller-authored reference requirements without result injection."""
    raw = getattr(tool.target, ARGUMENT_PRODUCER_REQUIREMENTS_ATTR, None)
    if not isinstance(raw, list):
        return []
    return [
        {
            'argument_path': item.argument_path,
            'producer_tool_name': item.producer_tool_name,
            'reference_kind': item.reference_kind,
        }
        for item in cast('list[object]', raw)
        if isinstance(item, ArgumentProducerRequirement)
    ]


def _apply_compose_argument_policies(payload: JsonObject, tool: ToolMetadata) -> None:
    """Project composition policy beside the argument schema it governs."""
    raw = getattr(tool.target, COMPOSE_ARGUMENT_POLICIES_ATTR, None)
    if not isinstance(raw, list):
        return
    schema = payload.get('input_schema')
    if not isinstance(schema, dict):
        return
    typed_schema = cast('dict[str, object]', schema)
    raw_properties = typed_schema.get('properties')
    if not isinstance(raw_properties, dict):
        return
    properties = cast('dict[str, object]', raw_properties)
    for item in cast('list[object]', raw):
        if not isinstance(item, ComposeArgumentPolicy):
            continue
        raw_argument_schema = properties.get(item.argument_path)
        if not isinstance(raw_argument_schema, dict):
            message = f"compose_argument target '{item.argument_path}' has no argument schema"
            raise TypeError(message)
        argument_schema = cast('dict[str, object]', raw_argument_schema)
        argument_schema['x-maivn-compose-argument-policy'] = {
            'mode': item.mode,
            'approval': item.approval,
        }


def interrupt_declarations(tool: ToolMetadata) -> list[JsonObject]:
    """Only ordinary details and named list choices need a separate question on the wire."""
    gate = approval_question(tool)
    raw = getattr(tool.target, INTERRUPT_DEPENDENCIES_ATTR, None)
    if not isinstance(raw, list):
        return []
    return [
        {
            'arg_name': dependency.arg_name,
            'prompt_source': dependency.prompt_source,
            'question': _interrupt_question(dependency),
            'response_schema': _interrupt_response_schema(tool, dependency),
            **(
                {'approval_choice': dependency.approval_choice}
                if dependency.approval_choice is not None
                else {}
            ),
        }
        for dependency in cast('list[object]', raw)
        if isinstance(dependency, InterruptDependency) and dependency is not gate
    ]


def _interrupt_question(dependency: InterruptDependency) -> str:
    if dependency.prompt_source == 'agent_generated':
        return ''
    if dependency.prompt_source == 'fallback':
        return f'{dependency.arg_name}: '
    return dependency.prompt


def _interrupt_response_schema(
    tool: ToolMetadata,
    dependency: InterruptDependency,
) -> JsonObject:
    annotation: object | None = None
    try:
        annotation = get_type_hints(tool.target).get(dependency.arg_name)
    except (NameError, TypeError):
        try:
            annotation = signature(tool.target).parameters[dependency.arg_name].annotation
        except (KeyError, TypeError, ValueError):
            annotation = None
    if annotation is not None and annotation is not Parameter.empty:
        try:
            schema = TypeAdapter(annotation).json_schema()
        except SCHEMA_FALLBACK_ERRORS:
            schema = _fallback_interrupt_schema(dependency)
    else:
        schema = _fallback_interrupt_schema(dependency)
    declared_schema = _fallback_interrupt_schema(dependency)
    if dependency.input_type != 'text' and schema.get('type') != declared_schema['type']:
        # PARALLEL-BENCHMARK-NOTE(2026-08-16): explicit interrupt UI semantics
        # are authoritative even when the runtime callback still receives a
        # broad string value. Otherwise ``input_type='boolean'`` compiles back
        # to ``{'type': 'string'}`` and Studio can only offer free text.
        schema = declared_schema
    if dependency.choices:
        # Choices are strings, and a single choice renders only as a string enum; keep just
        # the presentation keys of whatever the annotation produced.
        labels = {key: schema[key] for key in ('title', 'description') if key in schema}
        schema = {**labels, 'type': 'string', 'enum': list(dependency.choices)}
    return schema


def _fallback_interrupt_schema(dependency: InterruptDependency) -> JsonObject:
    schema_type = {
        'boolean': 'boolean',
        'number': 'number',
        'choice': 'string',
        'text': 'string',
    }[dependency.input_type]
    return {'type': schema_type}


_ControlKind: TypeAlias = Literal['await_for', 'reevaluate']
_CONTROL_KINDS: tuple[_ControlKind, ...] = ('reevaluate', 'await_for')


def execution_control_payload(
    tools: Sequence[ToolMetadata],
    swarm_members: Sequence[object] = (),
) -> JsonObject:
    """Build the await-for and reevaluate wire fields for every agent in the run.

    Each control names its tools as they were registered, resolved within the agent that
    declares it: the run's own tools, each delegate agent, and each swarm member. The
    server enforces a control inside the run that executes that agent's tools, so a
    reference no tool of the same agent satisfies is refused here rather than sent.
    """
    scopes = _control_scopes(tools, swarm_members)
    payload: JsonObject = {}
    for kind in _CONTROL_KINDS:
        controls = [
            control
            for scope in scopes
            for tool in scope
            for control in _resolved_controls(tool, kind, scope, scopes)
        ]
        if controls:
            payload[f'{kind}_controls'] = controls
    return payload


def _control_scopes(
    tools: Sequence[ToolMetadata],
    swarm_members: Sequence[object],
) -> list[Sequence[ToolMetadata]]:
    """Return each agent's own tools: the run's, then delegates' and members', once each."""
    scopes: list[Sequence[ToolMetadata]] = [tools]
    seen: set[int] = set()

    def visit(agent: object) -> None:
        if agent is None or id(agent) in seen:
            return
        seen.add(id(agent))
        compiled = _compiled_agent_tools(agent)
        scopes.append(compiled)
        for tool in compiled:
            for dependency in _agent_dependencies(tool):
                visit(dependency.agent_ref)

    for tool in tools:
        for dependency in _agent_dependencies(tool):
            visit(dependency.agent_ref)
    for member in swarm_members:
        visit(member)
    return scopes


def _resolved_controls(
    tool: ToolMetadata,
    kind: _ControlKind,
    scope: Sequence[ToolMetadata],
    scopes: Sequence[Sequence[ToolMetadata]],
) -> list[JsonObject]:
    controls: list[JsonObject] = []
    for tool_id, tool_name, timing, instance_control, ref in _declared_controls(tool, kind):
        referenced = _referenced_tool(scope, tool_id, tool_name, ref)
        if referenced is None:
            _raise_unresolved_control(tool, kind, tool_name, ref, scopes)
        controls.append(
            {
                'kind': kind,
                'dependent_tool_id': tool.name,
                'dependent_tool_name': tool.name,
                'tool_id': referenced.name,
                'tool_name': referenced.name,
                'timing': timing,
                'instance_control': instance_control,
            }
        )
    return controls


def _declared_controls(
    tool: ToolMetadata,
    kind: _ControlKind,
) -> list[tuple[str, str, str, str, object | None]]:
    """Read well-formed declarations, pairing each with its decorator reference."""
    execution_controls = tool.metadata.get('execution_controls')
    if not isinstance(execution_controls, Mapping):
        return []
    declared = cast('Mapping[str, object]', execution_controls).get(kind)
    if not isinstance(declared, list):
        return []
    raw_refs = getattr(tool.target, EXECUTION_CONTROLS_ATTR, None)
    decorated = [
        control
        for control in cast('list[object]', raw_refs if isinstance(raw_refs, list) else [])
        if isinstance(control, ExecutionControl) and control.kind == kind
    ]
    controls: list[tuple[str, str, str, str, object | None]] = []
    for raw_control in cast('list[object]', declared):
        if not isinstance(raw_control, Mapping):
            continue
        control_mapping = cast('Mapping[str, object]', raw_control)
        tool_id = control_mapping.get('tool_id')
        tool_name = control_mapping.get('tool_name')
        timing = control_mapping.get('timing')
        instance_control = control_mapping.get('instance_control')
        if not (
            isinstance(tool_id, str)
            and isinstance(tool_name, str)
            and isinstance(timing, str)
            and isinstance(instance_control, str)
        ):
            continue
        source = next(
            (
                control
                for control in decorated
                if (control.tool_id, control.tool_name, control.timing, control.instance_control)
                == (tool_id, tool_name, timing, instance_control)
            ),
            None,
        )
        if source is not None:
            decorated.remove(source)
        ref = None if source is None else source.tool_ref
        controls.append((tool_id, tool_name, timing, instance_control, ref))
    return controls


def _referenced_tool(
    scope: Sequence[ToolMetadata],
    tool_id: str,
    tool_name: str,
    ref: object | None,
) -> ToolMetadata | None:
    if ref is not None:
        for candidate in scope:
            if _same_target(candidate.target, ref):
                return candidate
    for candidate in scope:
        if candidate.name in {tool_name, tool_id}:
            return candidate
    return None


def _same_target(target: object, ref: object) -> bool:
    """Whether a registered target is the referenced callable, model or method."""
    if target is ref or getattr(target, '__func__', None) is ref:
        return True
    try:
        return bool(target == ref) or unwrap(cast('Callable[..., object]', target)) is ref
    except (TypeError, ValueError):
        return False


def _raise_unresolved_control(
    tool: ToolMetadata,
    kind: _ControlKind,
    tool_name: str,
    ref: object | None,
    scopes: Sequence[Sequence[ToolMetadata]],
) -> NoReturn:
    decorator = f'depends_on_{kind}'
    elsewhere = next(
        (
            found
            for other in scopes
            if (found := _referenced_tool(other, tool_name, tool_name, ref)) is not None
        ),
        None,
    )
    if elsewhere is not None:
        message = (
            f"{decorator} on tool '{tool.name}' references '{elsewhere.name}', which belongs "
            'to a different agent. A control must reference a tool of the same agent, '
            'because each agent runs its tools in its own run.'
        )
    else:
        message = (
            f"{decorator} on tool '{tool.name}' references '{tool_name}', which is not a "
            'registered tool of the same agent. Register that tool, or reference it by '
            'its registered name.'
        )
    raise ConfigurationError(message)


def resume_params(options: RunOptions) -> Mapping[str, int] | None:
    """Build SSE resume query parameters."""
    if options.resume_from_position <= 0:
        return None
    return {'from_position': options.resume_from_position}


def _set_optional(payload: JsonObject, key: str, value: object | None) -> None:
    if value is not None:
        payload[key] = value


def _new_id(prefix: str) -> str:
    return f'{prefix}-{uuid4().hex}'


__all__ = [
    'ARTIFACTS_PATH',
    'ARTIFACT_DOWNLOAD_PATH',
    'ARTIFACT_PATH',
    'ARTIFACT_PREVIEW_PATH',
    'DEFAULT_MODEL',
    'DEFAULT_USER_ID',
    'INVOKE_PATH',
    'MEMORY_INSIGHTS_PATH',
    'MEMORY_INSIGHT_PATH',
    'MEMORY_INSIGHT_PROMOTE_PATH',
    'MEMORY_SKILLS_PATH',
    'MEMORY_SKILL_PATH',
    'MEMORY_USER_PATH',
    'OWN_GENERATED_BY_SLOT_PATH',
    'OWN_GENERATED_CAPABILITY_PATH',
    'OWN_GENERATED_FILE_PATH',
    'OWN_VAULT_LOCATION_PATH',
    'OWN_VAULT_PREPARE_PATH',
    'OWN_VAULT_PUBLISH_PATH',
    'RESOURCES_PATH',
    'RESOURCE_BIND_PATH',
    'RESOURCE_PATH',
    'RESOURCE_REBIND_PATH',
    'RESOURCE_REPROCESS_PATH',
    'RESOURCE_RESTORE_PATH',
    'SESSION_CANCEL_PATH',
    'SESSION_EVENTS_PATH',
    'SESSION_USAGE_PATH',
    'SKILLS_PATH',
    'SKILL_PATH',
    'SKILL_SETS_PATH',
    'SKILL_SET_CHILD_SET_PATH',
    'SKILL_SET_INDEX_PATH',
    'SKILL_SET_SKILLS_COLLECTION_PATH',
    'SKILL_SET_SKILLS_PATH',
    'THREADS_PATH',
    'THREAD_APPROVALS_PATH',
    'THREAD_EVENTS_PATH',
    'THREAD_INTERRUPT_CANCEL_PATH',
    'THREAD_INTERRUPT_RESPONSES_PATH',
    'THREAD_INTERRUPT_REVIEW_PATH',
    'THREAD_MESSAGES_PATH',
    'THREAD_STATE_PATH',
    'THREAD_TIME_TRAVEL_PATH',
    'TOOL_RESULT_BATCH_PATH',
    'delegate_tools',
    'invocation_options',
    'invocation_tools',
    'message_payloads',
    'optional_run_options',
    'resume_params',
    'run_config_payload',
    'skill_selection_payload',
    'swarm_member_tools',
    'swarm_roster_payload',
    'tool_timeout_ms',
]
