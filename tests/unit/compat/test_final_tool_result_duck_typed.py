"""Final-tool typing must leave a response it cannot type untouched."""

from __future__ import annotations

from pydantic import BaseModel

from maivn._internal.compat.invocation import coerce_structured_response
from maivn._internal.models import ToolMetadata


class Verdict(BaseModel):
    """The final tool's result model."""

    label: str


def _final_tool() -> ToolMetadata:
    def decide(label: str) -> Verdict:
        return Verdict(label=label)

    return ToolMetadata(name='decide', target=decide, final_tool=True)


class _CustomResponse:
    """A caller's own response object without a ``result`` attribute."""

    response = 'proceed'


def test_a_response_without_a_result_attribute_is_returned_unchanged() -> None:
    """A response type with no ``result`` passes through untouched."""
    custom = _CustomResponse()

    returned = coerce_structured_response(custom, None, final_tools=[_final_tool()])  # type: ignore[arg-type]

    assert returned is custom
