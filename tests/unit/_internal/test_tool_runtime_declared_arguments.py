"""Only a literal no-input action may use the old approval message."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from maivn_contracts.tools import ToolCall
from pydantic import BaseModel

from maivn._internal.models import ToolMetadata
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_runtime_tool_runtime_characterization import (
    _start,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import Callable


class _Empty(BaseModel):
    pass


class _Refund(BaseModel):
    amount: int


def _no_arguments() -> None:
    pass


def _variable(*args: object, **kwargs: object) -> None:
    del args, kwargs


def _one_argument(amount: int) -> int:
    return amount


class _UnreadableSignature:
    __signature__ = 42

    def __call__(self) -> None:
        return None


@pytest.mark.parametrize(
    ('target', 'schema', 'allowed'),
    [
        (_no_arguments, {'type': 'object', 'properties': {'amount': {'type': 'integer'}}}, False),
        (_Empty, {'type': 'object', 'properties': {}}, False),
        (_Refund, {'type': 'object'}, False),
        (_variable, {'type': 'object'}, False),
        (_one_argument, {'type': 'object'}, False),
        (_UnreadableSignature(), {'type': 'object'}, False),
        (_no_arguments, {'type': 'object', 'properties': {}}, True),
    ],
)
def test_only_a_literal_no_input_call_can_accept_legacy_consent(
    target: Callable[..., object] | type[BaseModel],
    schema: dict[str, object],
    allowed: bool,  # noqa: FBT001 - pytest parameter.
) -> None:
    """Reject a declared input, a constructor or a signature that could conceal an input."""
    tool = ToolMetadata(
        name='refund',
        target=target,
        input_schema=schema,
        metadata={'approval_policy': 'ask'},
    )
    runtime = LocalToolRuntime([tool], private_data=None)
    call = ToolCall.model_validate(_start('refund', {}).payload['tool_call'])
    assert bool(runtime.record_tool_approval(call)) is allowed
