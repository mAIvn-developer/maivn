# pyright: reportPrivateUsage=false
"""A finished tool is reported once, typed from its start or the scope's own metadata."""

from __future__ import annotations

import pytest

from maivn.events._models import NormalizedStreamState
from maivn.events._normalize.context import NormalizationOptions
from maivn.events._normalize.system_events import _already_finished, _finished_tool_type


def test_started_type_wins_over_metadata() -> None:
    """The type observed at start is used and consumed."""
    state = NormalizedStreamState(started_system_tools={'call-1': 'func'})
    options = NormalizationOptions(tool_metadata_map={'call-1': {'tool_type': 'mcp'}})

    assert _finished_tool_type('call-1', 'lookup', state, options) == 'func'
    assert state.started_system_tools == {}


@pytest.mark.parametrize(
    ('metadata_map', 'tool_type'),
    [
        ({'lookup': {'tool_type': ' MCP '}}, 'mcp'),
        ({'call-1': {'tool_type': 'Model'}}, 'model'),
        ({'lookup': 'not a mapping'}, 'system'),
        ({'lookup': {'tool_type': '   '}}, 'system'),
        ({'lookup': {'description': 'no type'}}, 'system'),
        ({}, 'system'),
        (None, 'system'),
    ],
)
def test_unstarted_tool_type_comes_from_metadata_or_falls_back_to_system(
    metadata_map: dict[str, object] | None, tool_type: str
) -> None:
    """Metadata keyed by call id or tool name types the call; anything unusable means system."""
    options = NormalizationOptions(tool_metadata_map=metadata_map)  # pyright: ignore[reportArgumentType]

    assert _finished_tool_type('call-1', 'lookup', NormalizedStreamState(), options) == tool_type


def test_result_bearing_completion_follows_a_bare_one_but_echoes_are_dropped() -> None:
    """A bare finish is reported, a later result still is, and nothing after that."""
    state = NormalizedStreamState()

    assert _already_finished('call-1', state, with_result=False) is False
    assert _already_finished('call-1', state, with_result=False) is True
    assert _already_finished('call-1', state) is False
    assert _already_finished('call-1', state) is True
    assert _already_finished('call-1', state, with_result=False) is True
