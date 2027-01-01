# pyright: reportPrivateUsage=false
"""Approval groups must be complete, exact, and deliverable to the original run."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
from maivn_contracts.runtime import SingleChoiceInterruptResponse
from maivn_contracts.tools import ToolCall

from maivn._internal.choice_stream import InterruptFrame
from maivn._internal.client_stream import _answer_approval
from maivn._internal.models import RunOptions, ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from maivn._internal.wire import _function_tool_spec, invocation_tools
from tests.unit._internal.test_runtime_tool_runtime_characterization import _call_payload
from tests.unit._internal.test_tool_approval_context import _delivered_approval

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from maivn._internal.client import Client
    from maivn._internal.local_action_review import LocalAction


def _prompt_only(prompt: str) -> bool:
    return bool(prompt)


def _approve(_prompt: str, **_fields: object) -> bool:
    return True


def _refuse(_prompt: str, **_fields: object) -> bool:
    return False


def _send(amount: int) -> None:
    del amount


def _tool(name: str, handler: object, **overrides: object) -> ToolMetadata:
    return ToolMetadata(
        name=name,
        target=_send,
        metadata={
            'approval_policy': 'ask',
            'approval_handler': _refuse,
            'approval_group': 'invoice',
            'approval_group_handler': handler,
            **overrides,
        },
    )


@pytest.mark.parametrize(
    'overrides',
    [
        {'approval_group': None},
        {'approval_group': ' '},
        {'approval_group_handler': None},
        {'approval_group_handler': _prompt_only},
        {'approval_handler': _prompt_only},
        {'approval_policy': 'allow'},
        {'approval_policy': 'deny'},
        {'approval_policy': None},
    ],
)
def test_bad_group_registration_is_rejected_before_dispatch(overrides: dict[str, object]) -> None:
    """Every member must have an individual and a complete group review."""
    with pytest.raises((TypeError, ValueError)):
        invocation_tools([_tool('pay', _refuse, **overrides)], [])


def test_one_group_has_one_handler_and_each_name_has_one_registration() -> None:
    """Reject conflicting handlers or names across team members."""
    pay = _tool('pay', _refuse)
    for tool in (
        _tool('pay', _refuse, approval_group='other'),
        _tool('pay', _approve),
        _tool('record', _approve),
    ):
        with pytest.raises(ValueError, match=r'Conflicting local|share one'):
            invocation_tools([pay, tool], [])
    spec = _function_tool_spec(pay)
    assert spec['approval_group'] == 'invoice'
    assert 'approval_group_handler' not in spec
    assert 'approval_handler' not in spec


@dataclass
class _Question:
    response: object = True
    receipt: str = field(default_factory=lambda: str(uuid4()))
    answers: list[object] = field(default_factory=list)
    shown: list[Sequence[Mapping[str, object]]] = field(default_factory=list)
    failed_delivery: bool = False
    during: Callable[[], None] | None = None
    tools: list[ToolMetadata] = field(init=False)
    runtime: LocalToolRuntime = field(init=False)
    members: list[dict[str, Any]] = field(init=False)
    values: list[dict[str, object]] = field(
        default_factory=lambda: [{'amount': 30}, {'amount': 40}]
    )

    def __post_init__(self) -> None:
        handler = self.ask
        self.tools = invocation_tools([_tool(name, handler) for name in ('pay', 'record')], [])
        self.runtime = LocalToolRuntime(self.tools, private_data=None, canonical_interrupts=True)
        self.members = [
            {'call': _call_payload(t.name), 'review_id': uuid4().hex, 'sources': None}
            for t in self.tools
        ]

    def ask(self, _prompt: str, *, actions: Sequence[Mapping[str, object]]) -> object:
        self.shown.append(actions)
        if self.during is not None:
            self.during()
        return self.response

    async def asubmit_interrupt_response(self, *_args: object, **kwargs: object) -> None:
        self.answers.append(kwargs['answer'])
        if self.failed_delivery:
            raise ConnectionError

    @property
    def grants(self) -> set[str]:
        return self.runtime._tool_approvals  # noqa: SLF001 - verify the complete one-use set.

    async def show(self) -> None:
        first = self.members[0]
        primary = ToolCall.model_validate(first['call'])
        invite = dict(_delivered_approval(primary, None).payload['interrupt'])
        invite['checkpoint_id'] += '-review-' + first['review_id']
        invite['response_schema'] = {
            'anyOf': [{'const': False}, {'type': 'string', 'format': 'uuid'}]
        }
        frame = InterruptFrame(
            invite,
            {'actions': self.values},
            'interrupt_required',
            {'group': {'name': 'invoice', 'receipt': self.receipt, 'members': self.members}},
        )
        await _answer_approval(frame, cast('Client', self), self.tools, RunOptions(), self.runtime)


@pytest.mark.parametrize('field', ['session_id', 'invocation_id', 'agent_id'])
def test_foreign_member_stops_the_whole_group_before_presentation(field: str) -> None:
    """A second tool from another origin cannot join an existing question."""
    group = _Question()
    group.members[1]['call']['lineage'][field] = 'other'
    asyncio.run(group.show())
    assert not group.shown
    assert group.answers == [False]
    assert not group.grants


@pytest.mark.parametrize(
    'error',
    ['receipt', 'missing', 'repeated', 'reused', 'extra', 'version', 'name', 'values', 'callback'],
)
def test_unusable_groups_never_become_partial_approvals(error: str) -> None:
    """Reject mismatched input lists, missing identities and changed registrations."""
    group = _Question()
    first, last = group.members
    if error == 'receipt':
        group.receipt = 'no'
    elif error == 'missing':
        group.members.pop()
    elif error == 'repeated':
        last['call']['call_id'] = first['call']['call_id']
    elif error == 'reused':
        last['review_id'] = first['review_id']
    elif error == 'extra':
        last['extra'] = 'hidden'
    elif error == 'version':
        last['call']['spec_ref']['version'] = 'v2'
    elif error == 'name':
        last['call']['spec_ref']['tool_id'] = 'another'
    elif error == 'values':
        group.values.pop()
    else:
        group.tools[1].metadata['approval_group_handler'] = _refuse
    asyncio.run(group.show())
    assert not group.shown
    assert group.answers == [False]
    assert not group.grants


@pytest.mark.parametrize('value', [None, 'yes', 1, ['yes'], {'ok': True}])
def test_only_a_real_boolean_approval_counts(value: object) -> None:
    """A string or another truthy answer never grants a group."""
    group = _Question(response=value)
    asyncio.run(group.show())
    assert len(group.shown) == 1
    assert group.answers == [False]
    assert not group.grants


def test_changed_registration_while_waiting_cancels_every_grant() -> None:
    """Recheck all members once the prompt returns."""
    group = _Question()
    group.during = lambda: group.tools[1].metadata.update(approval_group_handler=_refuse)
    asyncio.run(group.show())
    assert len(group.shown) == 1
    assert group.answers == [False]
    assert not group.grants


def test_lost_acknowledgement_withdraws_both_and_a_duplicate_cannot_grant_again() -> None:
    """A failed delivery frees both reservations, and a duplicate cannot overwrite grants."""
    group = _Question(failed_delivery=True)
    with pytest.raises(ConnectionError):
        asyncio.run(group.show())
    assert not group.grants
    group.failed_delivery = False
    asyncio.run(group.show())
    issued = group.grants
    assert len(issued) == len(group.members)
    asyncio.run(group.show())
    assert group.grants == issued
    receipt = SingleChoiceInterruptResponse(kind='single_choice', value=group.receipt)
    assert group.answers == [receipt, receipt, False]
    assert len(group.shown) == len(group.answers) - 1


def test_an_explicit_no_also_blocks_a_repeated_question() -> None:
    """No applies to every action the person saw."""
    group = _Question(response=False)
    asyncio.run(group.show())
    group.response = True
    asyncio.run(group.show())
    assert len(group.shown) == 1
    assert group.answers == [False, False]
    assert not group.grants


def test_an_unanswered_group_releases_every_reservation() -> None:
    """A timeout is an unanswered question and a fresh review remains possible."""

    def timeout() -> None:
        raise TimeoutError

    group = _Question(during=timeout)
    asyncio.run(group.show())
    assert group.answers == [False]
    assert not group.grants
    group.during = None
    asyncio.run(group.show())
    assert len(group.grants) == len(group.members)


@pytest.mark.parametrize('failure', ['first', 'last'])
def test_refused_member_never_leaves_a_partial_grant(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Lose one member at acceptance and release every earlier approval."""
    group = _Question()
    answer = group.runtime.answer_action
    attempted: list[str] = []
    refused = 'pay' if failure == 'first' else 'record'

    def interrupted(action: LocalAction, *, approved: bool) -> str | None:
        attempted.append(action.tool.name)
        if action.tool.name == refused:
            return None
        return answer(action, approved=approved)

    monkeypatch.setattr(group.runtime, 'answer_action', interrupted)
    asyncio.run(group.show())
    assert attempted[-1] == refused
    assert group.answers == [False]
    assert not group.grants


def test_group_is_checked_before_anyone_sees_the_amounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing registration at presentation must cancel both requests."""
    group = _Question()

    def changed(_pairs: object) -> bool:
        return False

    monkeypatch.setattr(group.runtime, 'can_review_together', changed)
    asyncio.run(group.show())
    assert not group.shown
    assert group.answers == [False]
    assert not group.grants
