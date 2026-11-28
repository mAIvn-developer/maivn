"""Normalization helpers accept mappings and model-like objects, and nothing else."""

from __future__ import annotations

import pytest

from maivn.events._normalize.helpers import (
    coerce_mapping,
    compute_delta,
    model_result_as_mapping,
)


class _Model:
    def __init__(self, dumped: object) -> None:
        self._dumped = dumped

    def model_dump(self) -> object:
        return self._dumped


def test_model_like_objects_become_mappings_only_when_they_dump_to_a_dict() -> None:
    """A model whose dump is a dict is used; any other dump is treated as absent."""
    assert coerce_mapping(_Model({'a': 1})) == {'a': 1}
    assert coerce_mapping(_Model(['a', 1])) == {}
    assert coerce_mapping({'b': 2}) == {'b': 2}
    assert coerce_mapping('not a mapping') == {}

    assert model_result_as_mapping(_Model({'a': 1})) == {'a': 1}
    assert model_result_as_mapping(_Model('text')) is None
    assert model_result_as_mapping({'b': 2}) == {'b': 2}
    assert model_result_as_mapping(42) is None


@pytest.mark.parametrize(
    ('previous', 'current', 'delta'),
    [
        ('abc', '', ''),
        ('', 'abc', 'abc'),
        ('ab', 'abcd', 'cd'),
        ('abcd', 'ab', ''),
        ('abc', 'xyz', 'xyz'),
    ],
)
def test_compute_delta_returns_only_new_text(previous: str, current: str, delta: str) -> None:
    """Growth yields the suffix, a shrink yields nothing, and a rewrite yields the new text."""
    assert compute_delta(previous, current) == delta
