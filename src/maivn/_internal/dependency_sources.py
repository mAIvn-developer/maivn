"""Resolve engine-selected tool results inside this SDK process only."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from maivn_contracts.tools import ToolCall
    from maivn_contracts.tools.model import RetainedToolResult

    from maivn._internal.compat.decorators import ToolDependency


class ResultSource(BaseModel):
    """The invocation, member, tool and particular attempt that supplied an input."""

    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)

    session_id: str = Field(min_length=1)
    invocation_id: str = Field(min_length=1)
    agent_id: str | None = Field(default=None, min_length=1)
    call_id: str = Field(min_length=1)
    tool_id: str = Field(min_length=1)

    @classmethod
    def from_call(cls, call: ToolCall) -> ResultSource:
        """Capture the producer's identity before an application callback sees it."""
        return cls(
            session_id=call.lineage.session_id,
            invocation_id=call.lineage.invocation_id,
            agent_id=call.lineage.agent_id,
            call_id=call.call_id,
            tool_id=call.spec_ref.tool_id,
        )

    def belongs_to(self, call: ToolCall) -> bool:
        """Handoffs need a separate server declaration. A name never implies one."""
        return (
            self.session_id == call.lineage.session_id
            and self.invocation_id == call.lineage.invocation_id
            and self.agent_id == call.lineage.agent_id
            and self.call_id != call.call_id
        )


class SourceUnavailableError(ValueError):
    """No eligible result was produced at the named coordinate."""

    sdk_retryable = True
    sdk_error_code = 'tool_dependency_unavailable'
    message = 'Look up the required inputs again before retrying.'


class NamedResults:
    """Retain only local dependency producers, without an alternate name-based lookup."""

    def __init__(self) -> None:
        """Store only successful results and track ambiguous attempts."""
        self._values: dict[ResultSource, object] = {}
        self._repeated: set[ResultSource] = set()
        self._files: dict[ResultSource, object] = {}
        self._attempts: dict[tuple[str, str, str | None, str], ResultSource] = {}

    def begin(self, call: ToolCall, name: str) -> None:
        """Withdraw only this member's saved value, even on cancellation."""
        coord = ResultSource.from_call(call)
        if coord in self._values or coord in self._files:
            self._repeated.add(coord)
        for key in {name, coord.tool_id}:
            self._attempts[(coord.session_id, coord.invocation_id, coord.agent_id, key)] = coord

    def conversation(
        self,
        call: ToolCall,
        dependencies: Sequence[ToolDependency],
        retained: Mapping[str, RetainedToolResult],
        *,
        exact: bool,
    ) -> dict[str, object]:
        """Require a named refresh for reviews and scope legacy reads to this member."""
        values: dict[str, object] = {}
        line = call.lineage
        for edge in dependencies:
            saved = retained.get(edge.arg_name)
            if saved is None:
                continue
            key = (line.session_id, line.invocation_id, line.agent_id)
            current = self._attempts.get((*key, edge.tool_id)) or self._attempts.get(
                (*key, edge.tool_name)
            )
            if current is None:
                values[edge.arg_name] = saved.result
            elif exact or current in self._repeated:
                raise SourceUnavailableError
            elif current not in self._values:
                message = f'tool dependency failed: {edge.tool_name}'
                raise RuntimeError(message)
            else:
                values[edge.arg_name] = self._copy(current)
        return values

    def publish(self, call: ToolCall, result: object, *, pending_file: bool) -> None:
        """Hold a generated file until the server accepts it."""
        coord = ResultSource.from_call(call)
        if coord in self._values or coord in self._files:
            self._repeated.add(coord)
        if pending_file:
            self._files[coord] = result
        else:
            self._values[coord] = result

    def finish_file(self, call: ToolCall, *, accepted: bool) -> None:
        """File validation belongs to this attempt, including failed admission."""
        coord = ResultSource.from_call(call)
        if coord in self._files:
            result = self._files.pop(coord)
            if accepted:
                self._values[coord] = result

    def select(
        self,
        call: ToolCall,
        dependencies: Sequence[ToolDependency],
        identities: Mapping[str, object],
        retained: set[str],
    ) -> dict[str, object]:
        """Require exactly one local source per declared, non-retained input."""
        required = {edge.arg_name: edge for edge in dependencies if edge.arg_name not in retained}
        if identities.keys() != required.keys() or len(required) + len(retained) != len(
            dependencies
        ):
            raise SourceUnavailableError
        values: dict[str, object] = {}
        for name, edge in required.items():
            try:
                coord = ResultSource.model_validate(identities[name])
            except ValidationError:
                raise SourceUnavailableError from None
            if (
                not coord.belongs_to(call)
                or coord.tool_id not in {edge.tool_name, edge.tool_id}
                or coord in self._repeated
                or coord not in self._values
            ):
                raise SourceUnavailableError
            values[name] = self._copy(coord)
        return values

    def _copy(self, coord: ResultSource) -> object:
        # A consumer may mutate an argument. Never change what another consumer reviews.
        try:
            return copy.deepcopy(self._values[coord])
        except Exception:  # noqa: BLE001 - a failed copy must leave the source private
            raise SourceUnavailableError from None
