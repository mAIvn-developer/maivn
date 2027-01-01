"""Spending checks use the resolved values and one total for a whole invocation."""

from typing import cast

import pytest

from maivn._internal.approval_spending import SpendingGuard, read_limit


def _terms() -> dict[str, object]:
    return {'amount_field': 'total', 'currency': 'USD', 'limit': '500.00'}


def test_splitting_an_amount_between_members_still_requires_a_review() -> None:
    """Two different tools share the total, even at the exact threshold."""
    checks = SpendingGuard()
    limit = read_limit(_terms())
    assert checks.reserve('a', limit, {'total': '300.05'})
    assert checks.reserve('b', read_limit({**_terms(), 'amount_field': 'sum'}), {'sum': '199.95'})
    assert not checks.reserve('c', limit, {'total': '0.01'})
    assert not checks.reserve('a', limit, {'total': '1.00'})
    assert not SpendingGuard().reserve('d', limit, {'total': '500.01'})
    assert SpendingGuard().reserve('e', limit, {'total': 500})


@pytest.mark.parametrize(
    'amount', [False, None, '', '$14', '1e-2', '500.001', '-4.00', 'NaN', 'Infinity', {}, 1.01]
)
def test_unpriced_or_inexact_actions_cannot_spend_silently(amount: object) -> None:
    """If the caller manually allows an uncertain amount, later payments need review too."""
    checks = SpendingGuard()
    limit = read_limit(_terms())
    assert not checks.reserve('a', limit, {'total': amount})
    assert not checks.reserve('b', limit, {'total': 2})


def test_pending_actions_hold_capacity_and_only_unsubmitted_ones_can_release_it() -> None:
    """A second request can arrive before the first answer is delivered."""
    checks = SpendingGuard()
    limit = read_limit(_terms())
    assert checks.reserve('a', limit, {'total': 300})
    assert not checks.reserve('b', limit, {'total': 300})
    checks.cancel('a')
    checks.cancel('b')
    assert checks.reserve('a', limit, {'total': 300})
    checks.commit('a')
    checks.cancel('a')
    assert not checks.reserve('c', limit, {'total': 201})


def test_no_conversion_or_missing_currency_is_guessed() -> None:
    """A run may not aggregate unlike currencies or rely on a model to choose the unit."""
    checks = SpendingGuard()
    limit = read_limit({**_terms(), 'currency_field': 'unit'})
    assert checks.reserve('a', limit, {'unit': 'USD', 'total': 40})
    assert not checks.reserve('b', limit, {'unit': 'EUR', 'total': 1})
    checks.cancel('b')
    assert not checks.reserve('c', limit, {'total': 1})
    checks.cancel('c')
    assert not checks.reserve('d', read_limit({**_terms(), 'currency': 'EUR'}), {'total': '1'})


@pytest.mark.parametrize(
    'bad',
    [
        None,
        {},
        {'limit': True},
        {'currency': 'usd'},
        {'amount_field': ''},
        {'other': 1},
        {'limit': '-5'},
    ],
)
def test_invalid_limits_fail_during_registration(bad: object) -> None:
    """A broken rule cannot silently disable review."""
    values = {**_terms(), **cast('dict[str,object]', bad)} if bad else bad
    with pytest.raises(ValueError, match='approval_limit'):
        read_limit(values)
