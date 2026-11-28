"""A cycle cap is a whole number from 1 to 1000, checked wherever it is set."""

from __future__ import annotations

import pytest

from maivn._internal.scope.options import checked_max_cycles


@pytest.mark.parametrize('value', [None, 1, 20, 1000])
def test_unset_or_in_range_cap_is_kept(value: int | None) -> None:
    """None means no cap; any whole number in range passes through unchanged."""
    assert checked_max_cycles(value) == value


@pytest.mark.parametrize('value', [0, 1001, -1, True, 2.0, '3'])
def test_out_of_range_or_non_integer_cap_is_refused_with_its_owner(value: object) -> None:
    """Booleans, floats, strings and out-of-range numbers name the setting that is wrong."""
    with pytest.raises(ValueError, match='Agent max_cycles must be a whole number from 1 to 1000'):
        _ = checked_max_cycles(value, 'Agent max_cycles')
