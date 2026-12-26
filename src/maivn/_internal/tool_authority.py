"""Interpret caller-authored tool policy without accepting model-supplied grants.

Privileged tools default to denial. On any tool, ``approval_policy='deny'`` always
refuses and ``approval_policy='ask'`` needs a person's approval for each call, which
``approval_handler``, a boolean input callback, collects.
``approval_policy='allow'`` explicitly opts this tool out of the approval guard;
the declaration crosses the wire. Child tools each retain their own policy.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from maivn_contracts.tools.authorization import ToolSafetyLabels
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping

APPROVAL_PROMPT = 'Approve this tool call?'
APPROVAL_REQUIRED_MESSAGE = 'This tool needs an approval it does not have, so it did not run.'


def registration_safety_labels(metadata: Mapping[str, object]) -> ToolSafetyLabels:
    """Unknown labels become an explicit denied tool, preserving the rest of the invocation."""
    try:
        return ToolSafetyLabels.model_validate(
            {
                key: metadata[key]
                for key in ('permissions', 'destructive', 'approval_policy')
                if key in metadata
            }
        )
    except ValidationError:
        return ToolSafetyLabels(destructive=True)


def runs_without_approval(labels: ToolSafetyLabels) -> bool:
    """Whether a call may run with no person's approval.

    A stated policy decides alone, whatever the installed contracts package makes of it.
    """
    if labels.approval_policy is not None:
        return labels.approval_policy == 'allow'
    return not labels.requires_approval


def nobody_can_approve(metadata: Mapping[str, object]) -> bool:
    """Whether this registration asks for approval but names no one to ask."""
    return registration_safety_labels(metadata).approval_policy == 'ask' and not callable(
        metadata.get('approval_handler')
    )
