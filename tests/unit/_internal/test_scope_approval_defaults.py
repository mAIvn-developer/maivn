"""A member can join two teams without carrying approval settings between them."""

from typing import TYPE_CHECKING, cast

import pytest

from maivn._internal.models import ToolMetadata
from maivn._internal.scope.agent import Agent
from maivn._internal.scope.swarm import Swarm
from maivn._internal.tool_authority import registration_safety_labels, runs_without_approval
from maivn._internal.wire import swarm_member_tools

if TYPE_CHECKING:
    from maivn._internal.client import Client


def _review(_prompt: str, **_reviewed: object) -> bool:
    return True


def _agent(**metadata: object) -> Agent:
    return Agent(
        name='member',
        client=cast('Client', object()),
        tools=[ToolMetadata(name='act', target=lambda: None, metadata=metadata)],
    )


def _member_tool(group: Swarm) -> ToolMetadata:
    return swarm_member_tools(group._invocation_members())[0]  # pyright: ignore[reportPrivateUsage] # noqa: SLF001


def test_nearest_setting_is_bound_for_each_invoking_team() -> None:
    """A new team cannot relax the first team's defaults or affect a solo run."""
    member = _agent()
    first = Swarm(name='one', agents=[member], approval_policy='deny')
    second = Swarm(name='two', agents=[member], approval_policy='ask', approval_handler=_review)
    assert _member_tool(first).metadata['approval_policy'] == 'deny'
    assert _member_tool(second).metadata['approval_policy'] == 'ask'
    assert _member_tool(second).metadata['approval_handler'] is _review
    assert 'approval_policy' not in member.compile_tools()[0].metadata
    member.approval_policy = 'ask'
    first.approval_handler = _review
    assert _member_tool(first).metadata['approval_policy'] == 'ask'
    member.approval_policy = 'deny'
    assert _member_tool(second).metadata['approval_policy'] == 'deny'
    member.approval_policy = None
    assert _member_tool(first).metadata['approval_policy'] == 'deny'


def test_tool_precedence_and_fallback_handler_do_not_mutate_registration() -> None:
    """Use an explicit policy first and inherit a handler only if it was missing."""
    member = _agent(approval_policy='ask')
    member.approval_policy = 'deny'
    member.approval_handler = _review
    compiled = member.compile_tools()[0]
    assert compiled.metadata['approval_policy'] == 'ask'
    assert compiled.metadata['approval_handler'] is _review
    member.approval_handler = None
    assert 'approval_handler' not in member.compile_tools()[0].metadata
    explicit = _agent(approval_policy='deny')
    explicit.approval_policy = 'allow'
    assert explicit.compile_tools()[0].metadata['approval_policy'] == 'deny'


@pytest.mark.parametrize(
    'metadata', [{'destructive': True}, {'permissions': ['delete']}, {'permissions': ['invalid']}]
)
def test_wide_allow_never_releases_a_privileged_or_invalid_tool(
    metadata: dict[str, object],
) -> None:
    """Only a tool-specific opt-out can release a privileged tool."""
    member = _agent(**metadata)
    group = Swarm(name='team', agents=[member], approval_policy='allow')
    assert not runs_without_approval(registration_safety_labels(_member_tool(group).metadata))
    member.approval_policy = 'allow'
    assert not runs_without_approval(registration_safety_labels(member.compile_tools()[0].metadata))


def test_team_owned_tools_get_the_same_default_and_changes_do_not_stick() -> None:
    """A cached tool graph must use the current default for each run."""
    group = Swarm(
        name='team',
        tools=[ToolMetadata(name='act', target=lambda: None)],
        approval_policy='ask',
        approval_handler=_review,
    )
    assert group.compile_tools()[0].metadata['approval_policy'] == 'ask'
    group.approval_policy = 'deny'
    assert group.compile_tools()[0].metadata['approval_policy'] == 'deny'
    group.approval_policy = None
    assert 'approval_policy' not in group.compile_tools()[0].metadata


def test_unknown_defaults_fail_before_the_tool_is_offered() -> None:
    """Catch a misspelled registration as well as a later invalid assignment."""
    with pytest.raises(ValueError, match='approval_policy'):
        Swarm(name='team', approval_policy='sometimes')  # pyright: ignore[reportArgumentType]
    item = _agent()
    item.approval_policy = 'never'  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValueError, match='approval_policy'):
        item.compile_tools()
