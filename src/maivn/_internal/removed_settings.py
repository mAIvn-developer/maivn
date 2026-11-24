"""Settings removed in maivn 3.0.0, and the errors that say what replaced them.

Each of these was accepted and had no effect: nothing sent it to the platform, or the
platform had nothing to apply it to. A removed name now fails, and a known one says
what to use instead, so an upgrade surfaces every place that relied on it.
"""

from __future__ import annotations

import functools
import inspect
from typing import TYPE_CHECKING, TypeVar, cast

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

_Function = TypeVar('_Function', bound='Callable[..., object]')

_RUN_TIME_LIMIT = (
    'for a run time limit, run it as a hosted job with HostedJobOptions(max_duration_seconds=...)'
)
_ORCHESTRATION = (
    "use max_cycles=N to cap a run's model-loop cycles; the other orchestration fields "
    'have no replacement (re-run a tool with @depends_on_reevaluate)'
)

REMOVED_CALL_SETTINGS: Mapping[str, str] = {
    'metadata': 'per-call metadata was never sent to the platform; it has no replacement',
    'orchestration_config': _ORCHESTRATION,
}
REMOVED_SCOPE_SETTINGS: Mapping[str, str] = {
    'max_results': 'the platform has no tool-search result bound; it has no replacement',
    'orchestration_config': _ORCHESTRATION,
}
REMOVED_CLIENT_SETTINGS: Mapping[str, str] = {
    'dependency_wait_timeout': f'the platform has no dependency wait timeout; {_RUN_TIME_LIMIT}',
    'total_execution_timeout': _RUN_TIME_LIMIT,
}
REMOVED_RUN_OPTIONS: Mapping[str, str] = {**REMOVED_SCOPE_SETTINGS, **REMOVED_CLIENT_SETTINGS}


def removed_setting_message(owner: str, name: str, hint: str) -> str:
    """Return the one message every removed setting uses."""
    return f'{owner} no longer accepts {name!r} (removed in maivn 3.0.0): {hint}.'


def refuse_removed_fields(owner: str, removed: Mapping[str, str], data: object) -> object:
    """Refuse a removed field in a model's raw input before validation.

    For a model's ``mode='before'`` validator: pydantic would refuse the unknown
    field anyway, but only this message says what replaced it.
    """
    raw = data
    if isinstance(raw, dict):
        supplied = cast('dict[str, object]', raw)
        for name, hint in removed.items():
            if name in supplied:
                raise ValueError(removed_setting_message(owner, name, hint))
    return data


def refuse_removed_keywords(
    owner: str,
    removed: Mapping[str, str],
) -> Callable[[_Function], _Function]:
    """Wrap a callable so a removed keyword fails at the call with its replacement.

    The wrapper keeps the original signature visible through ``__wrapped__``. A
    coroutine function stays one. Any other callable, an async generator function
    included, is checked when called and returns what the original returns.
    """

    def check(kwargs: Mapping[str, object]) -> None:
        for name, hint in removed.items():
            if name in kwargs:
                raise TypeError(removed_setting_message(owner, name, hint))

    def decorate(function: _Function) -> _Function:
        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def async_wrapper(*args: object, **kwargs: object) -> object:
                check(kwargs)
                return await cast('Callable[..., Awaitable[object]]', function)(*args, **kwargs)

            return cast('_Function', async_wrapper)

        @functools.wraps(function)
        def wrapper(*args: object, **kwargs: object) -> object:
            check(kwargs)
            return function(*args, **kwargs)

        return cast('_Function', wrapper)

    return decorate


__all__ = [
    'REMOVED_CALL_SETTINGS',
    'REMOVED_CLIENT_SETTINGS',
    'REMOVED_RUN_OPTIONS',
    'REMOVED_SCOPE_SETTINGS',
    'refuse_removed_fields',
    'refuse_removed_keywords',
    'removed_setting_message',
]
