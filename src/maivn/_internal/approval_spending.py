"""Apply an explicitly configured limit to a whole local run, including pending reviews."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast


@dataclass(frozen=True, slots=True)
class SpendingLimit:
    """Money is held as hundredths in one declared currency. No conversion or rounding."""

    amount_field: str
    currency: str
    cents: int
    currency_field: str | None


def _minor(value: object) -> int | None:
    if type(value) is int:
        return value * 100 if 0 <= value < 10**15 else None
    if type(value) is not str or not re.fullmatch(
        r'(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,2})?', value
    ):
        return None
    major, _, fraction = value.partition('.')
    return int(major) * 100 + int(fraction.ljust(2, '0'))


def read_limit(value: object) -> SpendingLimit:
    """Use explicit, developer-named fields. Fallible payment inputs require a person."""
    message = 'approval_limit needs an amount field, currency and nonnegative monetary limit'
    if not isinstance(value, Mapping):
        raise ValueError(message)  # noqa: TRY004 - invalid approval settings are value errors
    terms = cast('Mapping[str,object]', value)
    if set(terms) - {'amount_field', 'currency', 'currency_field', 'limit'}:
        raise ValueError(message)
    amount = terms.get('amount_field')
    currency = terms.get('currency')
    source = terms.get('currency_field')
    cents = _minor(terms.get('limit'))
    if (
        type(amount) is not str
        or not amount.isidentifier()
        or amount.startswith('_')
        or type(currency) is not str
        or not re.fullmatch('[A-Z]{3}', currency)
        or (
            source is not None
            and (
                type(source) is not str
                or not source.isidentifier()
                or source.startswith('_')
                or source == amount
            )
        )
        or cents is None
    ):
        raise ValueError(message)
    return SpendingLimit(amount, currency, cents, source)


@dataclass(slots=True, repr=False)
class SpendingGuard:
    """Hold the amount while the person answers. A failed submission can be withdrawn."""

    _pending: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    _committed: dict[str, tuple[str, int | None]] = field(default_factory=dict)

    def reserve(self, identity: str, rule: SpendingLimit, values: Mapping[str, object]) -> bool:
        """Return true only for a known amount inside the declared cumulative limit."""
        if identity in self._pending or identity in self._committed:
            return False
        cents = _minor(values.get(rule.amount_field))
        if rule.currency_field is not None:
            unit = values.get(rule.currency_field)
            if type(unit) is not str or unit != rule.currency:
                cents = None
        self._pending[identity] = (rule.currency, cents)
        total = 0
        for currency, value in (*self._pending.values(), *self._committed.values()):
            if currency != rule.currency or value is None:
                return False
            total += value
        return total <= rule.cents

    def cancel(self, identity: str) -> None:
        """Release an unaccepted request from the run total."""
        self._pending.pop(identity, None)

    def commit(self, identity: str) -> None:
        """Charge the guard once on consumption, before any side effect can start."""
        if (terms := self._pending.pop(identity, None)) is not None:
            self._committed[identity] = terms
