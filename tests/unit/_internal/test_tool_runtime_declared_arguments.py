# pyright: reportPrivateUsage=false
"""Whether a tool declares arguments decides if a stripped approval can be rebound."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel

from maivn._internal.models import ToolMetadata
from maivn._internal.tool_runtime import _declares_model_arguments

if TYPE_CHECKING:
    from collections.abc import Callable


class _Empty(BaseModel):
    pass


class _Refund(BaseModel):
    amount: int


def _no_arguments(*args: object, **kwargs: object) -> None:
    del args, kwargs


def _one_argument(amount: int) -> int:
    return amount


class _UnreadableSignature:
    __signature__ = 42

    def __call__(self) -> None:
        return None


def _tool(
    target: Callable[..., object] | type[BaseModel], schema: dict[str, object]
) -> ToolMetadata:
    return ToolMetadata(name='refund', target=target, input_schema=schema)


@pytest.mark.parametrize(
    ('target', 'schema', 'declares'),
    [
        (_no_arguments, {'type': 'object', 'properties': {'amount': {'type': 'integer'}}}, True),
        (_Empty, {'type': 'object', 'properties': {}}, False),
        (_Refund, {'type': 'object'}, True),
        (_no_arguments, {'type': 'object'}, False),
        (_one_argument, {'type': 'object'}, True),
        (_UnreadableSignature(), {'type': 'object'}, False),
    ],
)
def test_declared_arguments_come_from_schema_model_fields_or_signature(
    target: Callable[..., object] | type[BaseModel],
    schema: dict[str, object],
    declares: bool,  # noqa: FBT001 - pytest parameter.
) -> None:
    """Schema properties win; then model fields; then named, non-variadic parameters."""
    assert _declares_model_arguments(_tool(target, schema)) is declares
