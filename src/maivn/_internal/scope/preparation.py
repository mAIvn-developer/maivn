"""Shared scope defaults and per-call configuration resolution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from maivn._internal.compat.options import (
    MemoryConfig,
    SystemToolsConfig,
)
from maivn._internal.scope.normalization import coerce_system_tools_config
from maivn._internal.scope.options import scope_options

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from maivn._internal.models import RoutingPreference, RunOptions
    from maivn._internal.scope.types import (
        AutoSkills,
        ReasoningEffort,
        RuntimeModelChoice,
        ScopeResourceBindingType,
    )


def merge_system_tools_config(
    defaults: object,
    override: object = None,
    *,
    allow_private: bool = False,
    allow_private_override: bool | None = None,
) -> SystemToolsConfig:
    """Resolve both scope types' system-tool defaults without mutating either input.

    ``allow_private`` is the scope's switch. ``allow_private_override`` is the
    per-call switch: when set it wins over the scope's and over any
    ``allow_private_data`` in either system-tools config.
    """
    base = coerce_system_tools_config(defaults)
    if allow_private:
        base = base.model_copy(update={'allow_private_data': True})
    if override is not None:
        payload = base.model_dump(exclude_none=True)
        payload.update(coerce_system_tools_config(override).model_dump(exclude_none=True))
        base = SystemToolsConfig.model_validate(payload)
    if allow_private_override is not None:
        base = base.model_copy(update={'allow_private_data': allow_private_override})
    return base


@dataclass(frozen=True, slots=True)
class ScopeDefaults:
    """Snapshot current scope settings for one invocation, stream, or thread request."""

    scope_id: str
    binding_type: ScopeResourceBindingType
    model: str
    attached_skill_ids: list[str]
    auto_skills: AutoSkills | None
    resolve_memory: Callable[[object], MemoryConfig | None]
    resolve_system_tools: Callable[..., SystemToolsConfig]
    timeout: float | None = None
    max_cycles: int | None = None
    display_name: str | None = None

    def options(  # noqa: PLR0913 - mirrors existing public run overrides without changing them.
        self,
        options: RunOptions | None,
        *,
        thread_id: str | None = None,
        model: RuntimeModelChoice | None = None,
        memory_config: MemoryConfig | Mapping[str, object] | None = None,
        reasoning: ReasoningEffort | None = None,
        routing_preference: RoutingPreference | None = None,
        system_tools_config: SystemToolsConfig | Mapping[str, object] | None = None,
        allow_private_in_system_tools: bool | None = None,
        max_cycles: int | None = None,
        stream_response: bool | None = None,
        origin: str | None = None,
    ) -> RunOptions:
        """Apply scope defaults and call overrides using the existing precedence rules."""
        return scope_options(
            options,
            self.model,
            self.attached_skill_ids,
            self.auto_skills,
            scope_name=self.scope_id,
            scope_binding_type=self.binding_type,
            thread_id=thread_id,
            model=model,
            memory_config=self.resolve_memory(memory_config),
            reasoning=reasoning,
            routing_preference=routing_preference,
            system_tools_config=self.resolve_system_tools(
                system_tools_config, allow_private=allow_private_in_system_tools
            ),
            stream_response=stream_response,
            timeout=self.timeout,
            max_cycles=max_cycles,
            default_max_cycles=self.max_cycles,
            origin=origin,
            display_name=self.display_name,
        )
