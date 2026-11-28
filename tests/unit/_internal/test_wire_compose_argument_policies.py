# pyright: reportPrivateUsage=false
"""Composition policy is projected only onto an argument schema that exists."""

from __future__ import annotations

import pytest

from maivn._internal.compat.decorators import COMPOSE_ARGUMENT_POLICIES_ATTR, ComposeArgumentPolicy
from maivn._internal.models import JsonObject, ToolMetadata
from maivn._internal.wire import _apply_compose_argument_policies


def _search(query: str) -> str:
    return query


def _tool(policies: object) -> ToolMetadata:
    def target(query: str) -> str:
        return query

    setattr(target, COMPOSE_ARGUMENT_POLICIES_ATTR, policies)
    return ToolMetadata(name='search', target=target)


POLICY = ComposeArgumentPolicy('query', mode='require', approval='explicit')


@pytest.mark.parametrize(
    'payload',
    [
        {'name': 'search'},
        {'name': 'search', 'input_schema': {'type': 'object'}},
        {'name': 'search', 'input_schema': {'type': 'object', 'properties': ['query']}},
    ],
)
def test_payload_without_argument_properties_is_left_unchanged(payload: JsonObject) -> None:
    """Without a schema or its properties there is nothing to annotate."""
    before = repr(payload)

    _apply_compose_argument_policies(payload, _tool([POLICY]))

    assert repr(payload) == before


def test_only_policy_entries_annotate_their_argument() -> None:
    """Foreign entries in the policy list are ignored; real policies annotate the schema."""
    query: JsonObject = {'type': 'string'}
    payload: JsonObject = {'input_schema': {'type': 'object', 'properties': {'query': query}}}

    _apply_compose_argument_policies(payload, _tool(['not a policy', POLICY]))

    assert query['x-maivn-compose-argument-policy'] == {'mode': 'require', 'approval': 'explicit'}


def test_policy_for_an_undeclared_argument_is_a_registration_error() -> None:
    """A policy naming an argument the schema lacks fails loudly instead of vanishing."""
    payload: JsonObject = {'input_schema': {'type': 'object', 'properties': {}}}

    with pytest.raises(TypeError, match="compose_argument target 'query' has no argument schema"):
        _apply_compose_argument_policies(payload, _tool([POLICY]))


def test_target_without_policies_is_left_unchanged() -> None:
    """A plain tool carries no policy attribute at all."""
    payload: JsonObject = {'input_schema': {'type': 'object', 'properties': {'query': {}}}}

    _apply_compose_argument_policies(payload, ToolMetadata(name='search', target=_search))

    assert payload == {'input_schema': {'type': 'object', 'properties': {'query': {}}}}
