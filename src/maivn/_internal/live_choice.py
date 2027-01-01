"""Validate a one-use list offer from the SDK-only part of a live approval request."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import UUID

from maivn._internal.compat.decorators import (
    INTERRUPT_DEPENDENCIES_ATTR,
    PRIVATE_DATA_DEPENDENCIES_ATTR,
    TOOL_DEPENDENCIES_ATTR,
    InterruptDependency,
)
from maivn._internal.compat.interrupts import call_input_handler, is_agent_generated_prompt
from maivn._internal.tool_authority import registration_safety_labels, runs_without_approval

if TYPE_CHECKING:
    from collections.abc import Mapping

    from maivn._internal.local_action_review import LocalAction
    from maivn._internal.models import ToolMetadata


_RECEIPT_VERSION = 4


def _questions(tool: ToolMetadata) -> list[InterruptDependency]:
    raw = getattr(tool.target, INTERRUPT_DEPENDENCIES_ATTR, None)
    if not isinstance(raw, list):
        return []
    return [q for q in cast('list[object]', raw) if isinstance(q, InterruptDependency)]


def choice_binding(tool: ToolMetadata) -> list[object]:
    """Include the declaration and handler in the reviewed registration."""
    return [
        (
            q.arg_name,
            q.prompt,
            q.input_type,
            q.choices,
            q.approval_choice,
            q.approval,
            id(q.input_handler),
        )
        for q in _questions(tool)
    ]


def approval_question(tool: ToolMetadata) -> InterruptDependency | None:
    """Validate an explicit yes/no authorization before omitting its local argument."""
    questions = _questions(tool)
    gates = [item for item in questions if item.approval]
    if not gates:
        return None
    question = gates[0]
    name = question.arg_name
    if (
        len(gates) != 1
        or not name
        or name == '__tool_approval__'
        or any(item.approval_choice is not None for item in questions)
        or sum(item.arg_name == name for item in questions) != 1
        or any(
            getattr(edge, 'arg_name', None) == name
            for attr in (TOOL_DEPENDENCIES_ATTR, PRIVATE_DATA_DEPENDENCIES_ATTR)
            for edge in getattr(tool.target, attr, ())
        )
        or registration_safety_labels(tool.metadata).approval_policy != 'ask'
        or tool.metadata.get('approval_handler') is not question.input_handler
        or 'approval_limit' in tool.metadata
    ):
        message = (
            f'Tool {tool.name!r} needs one explicit approval, its own input and '
            "the same handler for approval_policy='ask'."
        )
        raise ValueError(message)
    return question


def marked_choice(tool: ToolMetadata) -> InterruptDependency | None:
    """Return one locally registered decision with an unambiguous input name."""
    labels = registration_safety_labels(tool.metadata)
    if labels.approval_policy != 'ask' and not runs_without_approval(labels):
        return None
    questions = _questions(tool)
    named = [q for q in questions if q.approval_choice is not None]
    if len(named) != 1 or len({q.arg_name for q in questions}) != len(questions):
        return None
    return named[0] if named[0].arg_name != '__tool_approval__' else None


async def ask_reviewed_choice(
    dependency: InterruptDependency,
    tool_name: str,
    call_id: str,
    arguments: Mapping[str, object],
) -> str | None:
    """Ask for one exact caption with the completed action, without guessing a default."""
    prompt = dependency.prompt
    if not prompt or is_agent_generated_prompt(prompt):
        prompt = 'Review this action.'
    answer = await call_input_handler(
        dependency.input_handler,
        f'{prompt.rstrip()}\nChoose {dependency.approval_choice!r} to approve {tool_name}. '
        f'Any other choice stops it.\n{list(dependency.choices)} ',
        {'tool_name': tool_name, 'call_id': call_id, 'arguments': arguments},
        review=True,
    )
    return answer if type(answer) is str and answer in dependency.choices else None


@dataclass(frozen=True, slots=True, repr=False)
class LiveChoice:
    """Match the local choices exactly. The service learns only the one-use receipt or refusal."""

    question: InterruptDependency
    receipt: str

    @classmethod
    def read(cls, question: InterruptDependency, data: object) -> LiveChoice | None:
        if not isinstance(data, dict):
            return None
        record = cast('dict[str,object]', data)
        receipt = record.get('receipt')
        if not isinstance(receipt, str) or record != {
            'receipt': receipt,
            'label': question.approval_choice,
            'argument': question.arg_name,
            'options': list(question.choices),
        }:
            return None
        try:
            value = UUID(receipt)
        except ValueError:
            return None
        if value.version != _RECEIPT_VERSION or str(value) != receipt:
            return None
        return cls(question, receipt)

    async def choose(self, action: LocalAction, call_id: str) -> bool | None:
        """Collect the exact string with no boolean coercion, label trimming or case conversion."""
        dependency = self.question
        if marked_choice(action.tool) is not dependency:
            return None
        shown = action.shown()
        if shown.get(dependency.arg_name) != dependency.approval_choice:
            return None
        answer = await ask_reviewed_choice(dependency, action.tool.name, call_id, shown)
        if answer is None:
            return None
        return answer == dependency.approval_choice
