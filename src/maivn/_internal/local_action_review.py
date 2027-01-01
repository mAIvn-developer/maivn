"""Single-use reviews kept in the SDK process that will perform the action."""

from __future__ import annotations

import copy
import hmac
import inspect
import json
import secrets
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, cast, get_type_hints

from pydantic import BaseModel

from maivn._internal.approval_spending import SpendingGuard, read_limit
from maivn._internal.choice_review import canonical_choice_arguments
from maivn._internal.compat.mcp import MCPToolTarget, is_credential_arg_name
from maivn._internal.decisions.dependencies import dependency_arg_names, execute_decision_call
from maivn._internal.live_choice import approval_question, choice_binding
from maivn._internal.private_model_inputs import validate_private_models

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from maivn_contracts.tools import ToolCall

    from maivn._internal.models import ToolMetadata


def optional_agent_argument(tool: ToolMetadata, arg_name: str, *, saved: bool = False) -> bool:
    """Use the declared default for delegation and review, even though it is absent on the wire.

    Live review shows the default before anyone answers. A saved omission
    can only mean no value. Never add new text to an earlier decision.
    """
    target = tool.target
    if isinstance(target, type) and issubclass(target, BaseModel):
        field = target.model_fields.get(arg_name)
        return not saved and field is not None and not field.is_required()
    try:
        parameter = inspect.signature(cast('Callable[..., object]', target)).parameters.get(
            arg_name
        )
    except (TypeError, ValueError):
        return False
    if parameter is None or parameter.default is inspect.Parameter.empty:
        return False
    return not saved or parameter.default is None


def accepts_review(handler: object) -> bool:
    """Require a prompt and the reviewed arguments."""
    if not callable(handler):
        return False
    try:
        signature = inspect.signature(handler)
        parameters = signature.parameters
        accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in parameters.values())
        context = {
            k: object()
            for k in ('tool_name', 'arguments', 'call_id')
            if accepts_kwargs
            or (
                k in parameters
                and parameters[k].kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            )
        }
        if 'arguments' not in context:
            return False
        signature.bind('Review this action', **context)
    except (ValueError, TypeError):
        return False
    return True


def _copy(value: object) -> object:
    # Decision results include immutable mappings, which deepcopy cannot pickle.
    if isinstance(value, MappingProxyType):
        return MappingProxyType(
            {k: _copy(v) for k, v in cast('Mapping[str,object]', value).items()}
        )
    if type(value) is dict:
        return {k: _copy(v) for k, v in cast('dict[str,object]', value).items()}
    return copy.deepcopy(value)


def _project(value: object, *, reveal: bool) -> object:
    if isinstance(value, BaseModel):
        # A custom serializer may omit fields or transform them. Read the actual
        # values before displaying or comparing the action.
        if value.__pydantic_private__:
            raise ValueError
        value = {**vars(value), **(value.model_extra or {})}
    if type(value) in (dict, MappingProxyType):
        return {
            k: (
                '[credential]'
                if not reveal and is_credential_arg_name(k)
                else _project(v, reveal=reveal)
            )
            for k, v in cast('Mapping[str,object]', value).items()
        }
    if type(value) in (list, tuple):
        return [_project(x, reveal=reveal) for x in cast('list[object]', value)]
    return value


def _complete(target: Callable[..., object], values: Mapping[str, object]) -> dict[str, object]:
    signature = inspect.signature(target)
    bound = signature.bind(**values)
    bound.apply_defaults()
    final: dict[str, object] = {}
    for name, value in bound.arguments.items():
        parameter = signature.parameters[name]
        if parameter.kind is parameter.VAR_KEYWORD:
            final.update(cast('dict[str,object]', value))
        elif parameter.kind is not parameter.VAR_POSITIONAL:
            final[name] = value
    signature.bind(**final)
    return final


async def prepare_arguments(
    tool: ToolMetadata, arguments: Mapping[str, object], private: Mapping[str, object]
) -> dict[str, object]:
    """Materialize the same inputs as dispatch, stopping before any tool effect."""
    target = tool.target
    if isinstance(target, MCPToolTarget):
        return target.prepare(arguments)
    if dependency_arg_names(target) & arguments.keys():
        raise ValueError
    hints = get_type_hints(target, include_extras=True)
    inputs = {
        k: validate_private_models(hints[k], v, private) if k in hints else v
        for k, v in arguments.items()
    }

    async def complete(prepared: Mapping[str, object]) -> object:
        return _complete(target, prepared)

    outcome = await execute_decision_call(target, inputs, complete)
    if outcome.status != 'completed':
        raise ValueError
    return cast('dict[str,object]', outcome.value)


def _stamp(key: bytes, value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
    return hmac.digest(key, encoded, 'sha256').hex()


def _registration(tool: ToolMetadata) -> list[object]:
    return [
        tool.name,
        tool.input_schema,
        {
            k: v
            for k, v in tool.metadata.items()
            if k not in {'approval_handler', 'approval_group_handler'}
        },
        id(tool.metadata.get('approval_handler')),
        id(tool.metadata.get('approval_group_handler')),
        id(tool.target),
        id(getattr(tool.target, '__code__', None)),
        choice_binding(tool),
        id(tool.before_execute),
        id(tool.after_execute),
    ]


def _binding(call: ToolCall) -> list[object]:
    return [call.model_dump(mode='json'), call._dependency_sources, call._review_id]  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


@dataclass(frozen=True, slots=True, repr=False)
class LocalAction:
    """The complete inputs are never sent back to the platform or stored in events."""

    tool: ToolMetadata
    call_key: str
    content_key: str
    token: str
    _values: dict[str, object] = field(repr=False)

    def shown(self) -> Mapping[str, object]:
        shown = cast('dict[str,object]', _project(self._values, reveal=False))
        question = approval_question(self.tool)
        if question is not None and shown.pop(question.arg_name, None) is not True:
            raise ValueError
        return MappingProxyType(shown)


@dataclass(slots=True, repr=False)
class LocalReviews:
    """Every grant belongs to one runtime and is spent on the first matching start attempt."""

    _key: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    _approved: dict[str, LocalAction] = field(default_factory=dict)
    _spent: set[str] = field(default_factory=set)
    _declined: set[str] = field(default_factory=set)
    _spending: SpendingGuard = field(default_factory=SpendingGuard)
    _presenting: dict[str, str] = field(default_factory=dict)

    def key(self, call: ToolCall) -> str:
        line = call.lineage
        return _stamp(self._key, [line.session_id, line.invocation_id, line.agent_id, call.call_id])

    def seal(self, call: ToolCall, tool: ToolMetadata, arguments: dict[str, object]) -> LocalAction:
        values = cast('dict[str,object]', _copy(arguments))
        projected = cast('dict[str,object]', _project(values, reveal=True))
        content = canonical_choice_arguments(projected)
        if content is None:
            raise ValueError
        registration = _registration(tool)
        fingerprint = _stamp(self._key, [tool.name, content])
        token = _stamp(self._key, [_binding(call), registration, fingerprint])
        return LocalAction(tool, self.key(call), fingerprint, token, values)

    def available(self, action: LocalAction) -> bool:
        return (
            action.call_key not in self._spent
            and action.call_key not in self._approved
            and action.content_key not in self._declined
        )

    def begin(self, action: LocalAction, *, conditional: bool) -> bool | None:
        """Block a second concurrent review. Hold amounts until use, withdrawal or refusal."""
        if action.call_key in self._presenting or not self.available(action):
            return None
        self._presenting[action.call_key] = action.token
        if 'approval_limit' not in action.tool.metadata:
            return False
        try:
            limit = read_limit(action.tool.metadata['approval_limit'])
        except ValueError:
            # A registration altered since admission is no longer the registered rule.
            self._presenting.pop(action.call_key, None)
            return None
        known = self._spending.reserve(action.token, limit, action.shown())
        return known and conditional

    def close(self, action: LocalAction) -> None:
        """Release an unanswered reservation. An accepted one lasts until its first start."""
        if self._presenting.get(action.call_key) == action.token:
            self._presenting.pop(action.call_key)
            if self._approved.get(action.call_key) is not action:
                self._spending.cancel(action.token)

    def decline(self, action: LocalAction) -> None:
        self._declined.add(action.content_key)
        # A corrected attempt can reuse a call id but needs its own question.
        self._approved.pop(action.call_key, None)

    def accept(self, action: LocalAction) -> str | None:
        if not self.available(action):
            return None
        self._approved[action.call_key] = action
        return action.token

    def tokens(self) -> set[str]:
        return {action.token for action in self._approved.values()}

    def withdraw(self, token: str) -> None:
        self._spending.cancel(token)
        self._approved = {k: a for k, a in self._approved.items() if a.token != token}

    def matches(self, call: ToolCall, tool: ToolMetadata | None, action: LocalAction) -> bool:
        """Recheck the complete registration before granting or spending approval."""
        if action.tool is not tool or tool is None:
            return False
        try:
            expected = _stamp(self._key, [_binding(call), _registration(tool), action.content_key])
        except (ValueError, TypeError, RecursionError):
            return False
        return hmac.compare_digest(expected, action.token)

    def consume(self, call: ToolCall, tool: ToolMetadata | None) -> dict[str, object] | None:
        key = self.key(call)
        action = self._approved.pop(key, None)
        self._spent.add(key)
        if action is None:
            return None
        if not self.matches(call, tool, action):
            self._spending.cancel(action.token)
            return None
        self._spending.commit(action.token)
        return action._values  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
