"""Characterization tests for the context-local v1 configuration accessors."""

from __future__ import annotations

import contextvars

import pytest
from pydantic import ValidationError

from maivn import MaivnConfiguration, get_configuration
from maivn._internal.compat.configuration import set_configuration


def test_get_configuration_creates_one_default_per_context() -> None:
    """The first read stores a default; later reads in that context reuse it."""

    def read_twice() -> tuple[MaivnConfiguration, MaivnConfiguration]:
        return get_configuration(), get_configuration()

    first, again = contextvars.copy_context().run(read_twice)
    assert first is again
    assert first == MaivnConfiguration()
    other, _ = contextvars.copy_context().run(read_twice)
    assert other == first


def test_set_configuration_replaces_the_context_value_only() -> None:
    """A configuration set in one context is what that context reads back."""
    custom = MaivnConfiguration.from_dict({'server': {'project_id': 'prj-1'}})

    def set_then_read() -> MaivnConfiguration:
        set_configuration(custom)
        return get_configuration()

    assert contextvars.copy_context().run(set_then_read) is custom
    assert contextvars.copy_context().run(get_configuration) is not custom


def test_to_dict_dumps_defaults_and_drops_unset_values() -> None:
    """``to_dict`` is the JSON dump without None values."""
    config = MaivnConfiguration.from_dict({'server': {'project_id': 'prj-1'}})
    assert config.to_dict() == {
        'server': {
            'base_url': 'https://api.maivn.io',
            'timeout_seconds': 30.0,
            'project_id': 'prj-1',
        },
        'execution': {'tool_execution_timeout_seconds': 600.0},
        'security': {},
    }


def test_unknown_keys_are_refused_rather_than_ignored() -> None:
    """A key with no reader fails, so a typo or a removed setting cannot pass silently."""
    with pytest.raises(ValidationError):
        _ = MaivnConfiguration.from_dict({'server': {'project_id': 'prj-1'}, 'legacy': True})
