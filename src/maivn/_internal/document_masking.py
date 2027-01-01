"""Cover values from the customer's own documents in anything this process sends out.

The platform never learns these values, so it can't recognize one that a tool result, an
error text or an answer repeats. Only this process can.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from heapq import merge
from io import StringIO
from itertools import chain
from typing import TYPE_CHECKING, cast

from maivn_contracts.runtime import PLACEHOLDER_PATTERN

from maivn._internal.compat.privacy import HIPAA_SAFE_HARBOR_CATEGORIES
from maivn._internal.errors import MaivnSDKError

if TYPE_CHECKING:
    from collections.abc import Iterator

#: From this length on a value is covered wherever it stands, also inside a longer text.
_ANYWHERE_LENGTH = 4
#: One letter or digit says nothing, and covering it would destroy ordinary text.
_MIN_LENGTH = 2
_MIN_NUMBER_DIGITS = 4
_MIN_PLAIN_DIGITS = 8
_SPACE = re.compile(r'\s+')
_SEPARATORS = re.compile(r'[\s().+/-]')
_NOT_NUMERIC = re.compile(r'[^0-9.]')
# Letters make digits part of an identifier or prose. Preserve that distinction in text.
_NUMBER_TEXT = re.compile(r"[0-9\s,.'()+/\-$\u00a3\u20ac\u00a5\u2212\u2013]+")
#: An amount with whatever stands around it, such as a currency, a minus sign or brackets.
_AMOUNT = re.compile(
    r"([^0-9]*)([0-9]+(?:[,.' \u00a0\u202f][0-9]{3})*(?:[.,][0-9]+)?)([^0-9]*)", re.DOTALL
)
_MINUS = ('-', '\u2212', '\u2013')
#: A dash behind a word belongs to a name, such as INV-12500, unless the word is a currency.
_MINUS_BEFORE = re.compile(r'(?:(?<!\w)|\b(?:USD|EUR|GBP|CAD|AUD|CHF))[-\u2212\u2013]')
#: What may stand between a minus sign and the first digit.
_AFTER_MINUS = re.compile(r'[^\w+()\-\u2212\u2013]*(?:[A-Z]{3})?[^\w+()\-\u2212\u2013]*')
#: Sent where putting the value back would show the wrong sign. It says nothing about the value.
_SIGN_NOTICE = '[private amount: its sign cannot be shown safely]'
_KINDS = HIPAA_SAFE_HARBOR_CATEGORIES | {
    'bank_account',
    'credit_card_split',
    'location',
    'passport_id',
}
_OF_ONE_FILE = r'(?:(?:doc|img)[0-9a-f]{16}_)?'
#: A name the platform or this SDK gives. It says nothing about a person.
_GIVEN_NAME = re.compile(
    rf'user_sdk_source_[0-9a-f]{{32}}|known_pii_{_OF_ONE_FILE}\d{{1,3}}|'
    rf'pii_{_OF_ONE_FILE}(?:{"|".join(sorted(_KINDS))})_\d{{1,3}}'
)
_RANDOM_PART = re.compile(r'[0-9a-f]{16,}')
#: A value this long in the random part of a name was put there. A shorter one may be chance,
#: and covering it would break a name that is needed to fill in another document's value.
_NEVER_BY_CHANCE = 8
#: The start of any other name. A value may be part of the rest, or begin with this.
_NAME_START = re.compile(r'(?:known_)?pii_|user_|')


class DocumentValueConflictError(MaivnSDKError):
    """Two entries of a result can't be told apart once their private names are covered."""

    sdk_error_code = 'sdk_document_result_refused'

    def __init__(self) -> None:
        """Say what the tool can do instead, without naming an entry."""
        super().__init__(
            'This result uses private values from a document as names, and two of them can '
            'not be told apart once covered. Return a list of records instead.'
        )


def _add_spellings(
    candidates: dict[str, str],
    without_sign: list[str],
    key: str,
    value: str,
    amount: str | None,
) -> None:
    for spelling in _spellings(value):
        if amount is None or not spelling.isdecimal():
            candidates.setdefault(spelling, key)
    if amount is not None:
        bare = tuple(_bare_spellings(amount))
        without_sign.extend(bare)
        for signed in chain.from_iterable(map(_signed_spellings, bare)):
            candidates.setdefault(signed, key)


class DocumentMask:
    """Replace the values of some documents by the keys the platform knows them under."""

    def __init__(self, values: Mapping[str, str]) -> None:
        """Prepare the values, longest first, so that a full name wins over a last name."""
        self._names = frozenset(values)
        #: The key of each number, by its digits and whether the document has it as negative.
        self._numbers: dict[tuple[str, bool], str] = {}
        self._takes_minus = {key for key, value in values.items() if _takes_minus(value)}
        candidates: dict[str, str] = {}
        normalized: dict[tuple[str, bool], str] = {}
        without_sign: list[str] = []
        for key, value in values.items():
            amount = _negative_amount(value)
            numeric_text = _is_numeric_text(value)
            _add_spellings(candidates, without_sign, key, value, amount)
            for digits in _number_digits(value):
                number = (digits, amount is not None)
                self._numbers.setdefault(number, key)
                if numeric_text:
                    for spelling in _normalized_number_text(digits):
                        normalized.setdefault((spelling, amount is not None), key)
        # An exact spelling wins over a normalized spelling of a different document value.
        for spelling, key in _normalized_aliases(normalized, self._takes_minus):
            candidates.setdefault(spelling, key)
        for spelling in without_sign:
            candidates.setdefault(spelling, '')
        self._candidates = sorted(candidates.items(), key=lambda item: -len(item[0]))
        self._folded = [_fold(_SPACE.sub(' ', text)) for text, _ in self._candidates]

    def cover(self, value: object) -> object:
        """Return the same structure with every known value covered, names included."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            covered: dict[object, object] = {}
            for key, item in cast('Mapping[object, object]', value).items():
                # A number as a name becomes text when it is sent, so it is covered as well.
                name = self.cover(key) if isinstance(key, (str, int, float)) else key
                if name in covered:
                    raise DocumentValueConflictError
                covered[name] = self.cover(item)
            return covered
        if isinstance(value, (list, tuple)):
            return [self.cover(item) for item in cast('list[object]', value)]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return self._number(value)
        return value

    def text(self, text: str) -> str:
        """Cover one text. What is already covered stays as it is."""
        found = self._found(text)
        if not found:
            return text
        parts: list[str] = []
        cursor = 0
        for known in PLACEHOLDER_PATTERN.finditer(text):
            if not self._is_name(known.group(1)):
                continue
            parts += (_covered(text[cursor : known.start()], found), known.group(0))
            cursor = known.end()
        parts.append(_covered(text[cursor:], found))
        return ''.join(parts)

    def _is_name(self, name: str) -> bool:
        """Tell a name for a value from a value that a tool put between the marks."""
        if name in self._names:
            return True
        if _GIVEN_NAME.fullmatch(name):
            return not any(
                end - start >= _NEVER_BY_CHANCE
                for part in _RANDOM_PART.findall(name)
                for start, end, _ in _spans(part, self._found(part))
            )
        start = cast('re.Match[str]', _NAME_START.match(name)).end()
        # A document that contains the word "user" does not change every such name.
        return all(end <= start for _, end, _ in _spans(name, self._found(name)))

    def _found(self, text: str) -> list[tuple[str, str]]:
        # Looking for each value first keeps a long text and many values fast.
        folded = _fold(_SPACE.sub(' ', text))
        return [
            (value, key)
            for (value, key), needle in zip(self._candidates, self._folded, strict=True)
            if needle in folded
        ]

    def _number(self, value: float) -> object:
        negative = value < 0
        spellings = tuple(_number_spellings(value))
        for text in spellings:
            if key := self._numbers.get((text, negative)):
                return _token(key)
        for text in spellings:
            if key := self._numbers.get((text, not negative)):
                return f'-{_token(key)}' if negative and key in self._takes_minus else _SIGN_NOTICE
        return value


def _covered(text: str, found: list[tuple[str, str]]) -> str:
    cursor = 0
    with StringIO() as output:
        for start, end, key in _spans(text, found):
            if start > cursor:
                output.write(text[cursor:start])
            output.write(_token(key))
            cursor = end
        output.write(text[cursor:])
        return output.getvalue()


def _spans(text: str, found: list[tuple[str, str]]) -> Iterator[tuple[int, int, str]]:
    """Merge sorted match streams so repeated text never needs a list of all matches."""
    folded = _fold(text)
    matches = merge(
        *(_matches(text, folded, value, key) for value, key in found),
        key=lambda span: (span[0], -span[1]),
    )
    covered = 0
    for start, end, key in matches:
        if end > covered:
            yield start, end, key
            covered = end


def _fold(text: str) -> str:
    """Compare case without ever moving a match away from its source offsets."""
    folded = text.casefold()
    if len(folded) != len(text):
        # Full case folding can expand a single letter. Keep the simple spelling
        # at that position, as in a case-insensitive single-character match.
        folded = ''.join(
            part if len(part := letter.casefold()) == 1 else letter.lower()[0] for letter in text
        )
    return folded.replace('\u0131', 'i')


def _word(char: str) -> bool:
    return char.isalnum() or char == '_'


def _end_of_phrase(text: str, offset: int, tail: list[str]) -> int | None:
    for part in tail:
        spacing = _SPACE.match(text, offset)
        if spacing is None or not text.startswith(part, spacing.end()):
            return None
        offset = spacing.end() + len(part)
    return offset


def _matches(text: str, folded: str, value: str, key: str) -> Iterator[tuple[int, int, str]]:
    # A dynamic regular expression would leave private spellings in the
    # interpreter's shared regex cache, even after this client is gone.
    short = len(value) < _ANYWHERE_LENGTH
    source = text if short else folded
    first, *tail = _SPACE.split(value if short else _fold(value))
    before, after = short and _word(value[0]), short and _word(value[-1])
    start = source.find(first)
    while start >= 0:
        stop = start + len(first)
        end = _end_of_phrase(source, stop, tail) if tail else stop
        if (
            end is not None
            and not (before and start and _word(text[start - 1]))
            and not (after and end < len(text) and _word(text[end]))
        ):
            yield start, end, key
        # Overlapping matches can extend beyond the characters already covered.
        start = source.find(first, start + 1)


def _spellings(value: str) -> Iterator[str]:
    text = value.strip()
    if len(text) < _MIN_LENGTH:
        return
    yield text
    # A tool may return JSON text, where quotes and other letters are written differently.
    for ascii_only in (True, False):
        yield json.dumps(text, ensure_ascii=ascii_only)[1:-1]
    # A tool often drops the dashes and spaces of a card, phone or social security number.
    digits = _SEPARATORS.sub('', text)
    if len(digits) >= _MIN_PLAIN_DIGITS and digits.isdecimal():
        yield digits


def _number_digits(value: str) -> Iterator[str]:
    """Yield how a number in this value may look once a tool returns it as a number."""
    for spelling in _spellings(value):
        if len(spelling) >= _MIN_PLAIN_DIGITS and spelling.isdecimal():
            yield spelling
            if len(plain := spelling.lstrip('0')) >= _MIN_NUMBER_DIGITS:
                yield plain
    digits = _NOT_NUMERIC.sub('', value).strip('.')
    if len(digits.replace('.', '')) >= _MIN_NUMBER_DIGITS:
        yield digits
        # A number never keeps the zeros it started with.
        if len(plain := digits.lstrip('0')) >= _MIN_NUMBER_DIGITS and plain.isdecimal():
            yield plain


def _negative_amount(value: str) -> str | None:
    """Return a negative amount without its sign, or None for anything else."""
    match = _AMOUNT.fullmatch(value.strip())
    if match is None:
        return None
    before, amount, after = match.groups()
    in_brackets = '(' in before and ')' not in before and after.lstrip().startswith(')')
    negative = _MINUS_BEFORE.search(before) or after.strip() in _MINUS or in_brackets
    return amount if negative else None


def _bare_spellings(amount: str) -> Iterator[str]:
    digits = _SEPARATORS.sub('', amount)
    if len(re.sub(r'[^0-9]', '', amount)) >= _MIN_NUMBER_DIGITS:
        yield amount
    if len(digits) >= _MIN_PLAIN_DIGITS and digits.isdecimal():
        yield digits


def _is_numeric_text(value: str) -> bool:
    if _NUMBER_TEXT.fullmatch(value) is None:
        return False
    digits = _NOT_NUMERIC.sub('', value).replace('.', '')
    # A short range such as 10-20 isn't the number 1020.
    return len(digits) >= _MIN_PLAIN_DIGITS or _AMOUNT.fullmatch(value.strip()) is not None


def _normalized_number_text(digits: str) -> Iterator[str]:
    if digits.isdecimal():
        yield digits
        return
    whole, _, fraction = digits.partition('.')
    if not whole.isdecimal() or not fraction.isdecimal():
        return
    yield digits
    whole = whole.lstrip('0') or '0'
    fraction = fraction.rstrip('0')
    if len(whole) + len(fraction) >= _MIN_NUMBER_DIGITS:
        yield f'{whole}.{fraction}' if fraction else whole


def _normalized_aliases(
    numbers: Mapping[tuple[str, bool], str], takes_minus: set[str]
) -> Iterator[tuple[str, str]]:
    wrong_sign: list[str] = []
    for (digits, negative), key in numbers.items():
        if negative:
            yield from ((signed, key) for signed in _signed_spellings(digits))
            wrong_sign.append(digits)
        else:
            yield digits, key
            if key not in takes_minus:
                wrong_sign.extend(_signed_spellings(digits))
    # Populate both signs' valid spellings before adding any sign mismatch.
    yield from ((spelling, '') for spelling in wrong_sign)


def _signed_spellings(digits: str) -> Iterator[str]:
    yield from (f'{minus}{digits}' for minus in _MINUS)
    yield f'({digits})'


def _takes_minus(value: str) -> bool:
    """Say whether a minus sign in front of this value reads as a negative amount."""
    before = re.split(r'[0-9]', value, maxsplit=1)[0]
    return _AFTER_MINUS.fullmatch(before) is not None


def _number_spellings(value: float) -> Iterator[str]:
    text = str(abs(value))
    yield text
    if text.endswith('.0'):
        yield text[:-2]
    elif isinstance(value, float):
        yield f'{abs(value):.2f}'
    else:
        yield f'{text}.00'


def _token(key: str) -> str:
    if not key:
        return _SIGN_NOTICE
    return '{_{' + key + '}_}'


__all__ = ['DocumentMask', 'DocumentValueConflictError']
