"""Private values from the customer's documents are covered before anything is sent."""

from __future__ import annotations

import json
import re
from typing import cast
from unittest.mock import Mock

import pytest

from maivn._internal.document_masking import (
    DocumentMask,
    DocumentValueConflictError,
    _spans,  # pyright: ignore[reportPrivateUsage] - verify bounded match consumption.
)

_VALUES = {
    'full': 'Ada Lovelace',
    'last': 'Lovelace',
    'short': 'Bo',
    'amount': '12500',
    'price': '1,250.75',
    'account': 'user_48291',
    'age': '94',
    'quoted': 'Say "hi" Zoë',
}


def _token(key: str) -> str:
    return '{_{' + key + '}_}'


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('Ada Lovelace and Lovelace', f'{_token("full")} and {_token("last")}'),
        ('ADA\n  lovelace', _token('full')),
        ('mail to ada.lovelace@x.io', f'mail to ada.{_token("last")}@x.io'),
        ('Bo met Bob and bo', f'{_token("short")} met Bob and bo'),
        ('IBAN12500X', f'IBAN{_token("amount")}X'),
        (f'{_token("full")} is Lovelace', f'{_token("full")} is {_token("last")}'),
        # Marks a tool put around a value hide nothing; names the platform gave stay.
        ('{_{Ada Lovelace}_}', '{_{' + _token('full') + '}_}'),
        ('{_{pii_lovelace_1}_}', '{_{pii_' + _token('last') + '_1}_}'),
        ('{_{user_lovelace}_}', '{_{user_' + _token('last') + '}_}'),
        ('{_{pii_12500}_}', '{_{pii_' + _token('amount') + '}_}'),
        ('{_{pii_doc0000000012500abc_person_1}_}', '{_{pii_doc0000000012500abc_person_1}_}'),
        ('{_{user_48291}_}', '{_{' + _token('account') + '}_}'),
        ('{_{94}_}', '{_{' + _token('age') + '}_}'),
        ('{_{pii_person_94}_} {_{user_id}_}', '{_{pii_person_94}_} {_{user_id}_}'),
        ('{_{known_pii_3}_} {_{customer_name}_}', '{_{known_pii_3}_} {_{customer_name}_}'),
        ('nothing here', 'nothing here'),
        ('', ''),
    ],
)
def test_text_is_covered_longest_value_first(text: str, expected: str) -> None:
    """Long values are found anywhere, short ones as a word, covered text stays."""
    assert DocumentMask(_VALUES).text(text) == expected


@pytest.mark.parametrize(
    ('values', 'text', 'expected'),
    [
        (
            {'name': 'Ada Lovelace', 'street': 'Lovelace Street 5'},
            'at Ada Lovelace Street 5.',
            'at {_{name}_}{_{street}_}.',
        ),
        ({'word': 'user', 'account': 'er_48291'}, 'user_48291', '{_{word}_}{_{account}_}'),
        (
            {'word': 'user', 'account': 'er_48291'},
            '{_{user_48291}_}',
            '{_{{_{word}_}{_{account}_}}_}',
        ),
        ({'word': 'user'}, '{_{user_claim_id}_}', '{_{user_claim_id}_}'),
        # Only a name we give may hold these digits by chance, down to its last part.
        (
            {'card': '1234567890123456'},
            '{_{pii_ref1234567890123456_note}_} {_{pii_doc1234567890123456_note}_}',
            '{_{pii_ref{_{card}_}_note}_} {_{pii_doc{_{card}_}_note}_}',
        ),
        (
            {'word': 'Card', 'other': 'split'},
            '{_{pii_credit_card_split_1}_} {_{known_pii_img0123456789abcdef_2}_}',
            '{_{pii_credit_card_split_1}_} {_{known_pii_img0123456789abcdef_2}_}',
        ),
        (
            {'ssn': '219099999', 'pin': '4321'},
            '{_{pii_doc2190999990abcdef_person_1}_} {_{pii_doc4321000000abcdef_person_1}_}',
            '{_{pii_doc{_{ssn}_}0abcdef_person_1}_} {_{pii_doc4321000000abcdef_person_1}_}',
        ),
        (
            {'ssn': '219099999'},
            '{_{user_sdk_source_219099999' + '0' * 23 + '}_}',
            '{_{user_sdk_source_{_{ssn}_}' + '0' * 23 + '}_}',
        ),
        (
            {'ssn': '219-09-9999', 'phone': '(212) 555-0148', 'range': '10-20'},
            'ssn=219099999 tel:2125550148 219-09-9999 1020',
            'ssn={_{ssn}_} tel:{_{phone}_} {_{ssn}_} 1020',
        ),
        (
            {'ssn': '219-09-9999'},
            '{_{pii_doc2190999990abcdef_person_1}_}',
            '{_{pii_doc{_{ssn}_}0abcdef_person_1}_}',
        ),
        ({'code': '1212'}, '121212', '{_{code}_}{_{code}_}'),
        ({'long': 'abcdefgh', 'inner': 'cdef', 'end': 'ghij'}, 'abcdefghij', '{_{long}_}{_{end}_}'),
    ],
)
def test_values_that_overlap_are_both_covered(
    values: dict[str, str], text: str, expected: str
) -> None:
    """The rest of a second value never stays readable next to the first."""
    assert DocumentMask(values).text(text) == expected


def test_private_spellings_never_become_process_cached_regular_expressions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The interpreter retains compiled patterns even after the client goes away."""
    compile_pattern = Mock(wraps=re.compile)
    monkeypatch.setattr(re, 'compile', compile_pattern)
    value = 'SyntheticNameForPrivacy'
    mask = DocumentMask({'person': value})
    assert mask.text('Dear ' + value) == 'Dear ' + _token('person')
    assert all(value not in str(call) for call in compile_pattern.call_args_list)


@pytest.mark.parametrize(
    ('written', 'text', 'expected'),
    [
        ('İpek', 'Before İPEK after', f'Before {_token("name")} after'),
        ('Ipek', 'İpek and \u0131pek', f'{_token("name")} and {_token("name")}'),
        ('Olivia Wells', 'İ and ß before OLIVIA\t \n WELLS.', f'İ and ß before {_token("name")}.'),
        ('Straße', 'Die STRAẞE und Straße', f'Die {_token("name")} und {_token("name")}'),
        ('Bo', 'BO Bo Bo2 Bo_Bo', f'BO {_token("name")} Bo2 Bo_Bo'),
        ('a B', 'a\tB xa B a Ba', f'{_token("name")} xa B a Ba'),
        ('a[3]', 'aa[3]b a3', f'a{_token("name")}b a3'),
    ],
)
def test_literal_matches_keep_the_source_positions(written: str, text: str, expected: str) -> None:
    """Whitespace and case changes must not move a replacement onto adjacent characters."""
    assert DocumentMask({'name': written}).text(text) == expected


def test_first_match_can_be_consumed_without_collecting_every_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first cover is available while the remaining match stream is still unread."""
    text = '0' * 1000
    reads = Mock(wraps=text)

    def track_text(word: str) -> str | Mock:
        return reads if word == text else word

    monkeypatch.setattr('maivn._internal.document_masking._fold', track_text)
    spans = _spans(text, [('0000', 'code')])
    assert next(spans) == (0, 4, 'code')
    assert reads.find.call_count == 1


def test_many_overlapping_matches_keep_every_cover() -> None:
    """A long repeated value can extend the covered text at every position."""
    written = '0' * 20_000
    assert DocumentMask({'code': '0000'}).text(f'A {written} Z') == (
        f'A {_token("code") * (len(written) - 3)} Z'
    )


def test_json_text_is_covered_in_either_spelling() -> None:
    """A tool may return its result as JSON text."""
    mask = DocumentMask(_VALUES)
    for ascii_only in (True, False):
        text = json.dumps({'a': 'Say "hi" Zoë'}, ensure_ascii=ascii_only)
        assert json.loads(mask.text(text)) == {'a': _token('quoted')}


def test_structures_numbers_and_names_are_covered_but_not_true_or_false() -> None:
    """Every place a value can stand is covered, and the shape stays."""
    mask = DocumentMask({**_VALUES, 'flag': 'True', 'small': '123'})
    assert mask.cover(
        {'Lovelace': [12500, 12500.0, -1250.75, True, None, 123, ('Bo',)], 'other': 7}
    ) == {
        _token('last'): [
            _token('amount'),
            _token('amount'),
            f'-{_token("price")}',
            True,
            None,
            123,
            [_token('short')],
        ],
        'other': 7,
    }


def test_a_long_number_is_covered_without_its_separators() -> None:
    """A tool may return a phone number as a plain number, however it was written."""
    mask = DocumentMask({'phone': '212.555.0148'})
    assert mask.cover([2125550148, 1020]) == ['{_{phone}_}', 1020]


def test_names_that_become_equal_refuse_the_result() -> None:
    """Dropping one of two entries silently would be a wrong answer."""
    with pytest.raises(DocumentValueConflictError, match='list of records'):
        DocumentMask(_VALUES).cover({'Lovelace': 1, 'LOVELACE': 2})


def test_a_number_that_lost_its_first_zero_is_covered() -> None:
    """A tool that returns 012-34-5678 as a number returns 12345678."""
    mask = DocumentMask({'pii_doc0123456789abcdef_ssn_1': '012-34-5678'})
    assert mask.cover(12345678) == '{_{pii_doc0123456789abcdef_ssn_1}_}'
    assert mask.cover([87654321]) == [87654321]
    assert mask.text('ID 12345678; other 87654321') == (
        'ID {_{pii_doc0123456789abcdef_ssn_1}_}; other 87654321'
    )


@pytest.mark.parametrize('written', ['012.345.6789', '012 345.6789', '+012.345.6789'])
def test_a_number_written_with_dots_is_covered_without_its_first_zero(written: str) -> None:
    """Dots between groups of digits are separators, not the start of cents."""
    assert DocumentMask({'phone': written}).cover([123456789, 987654321]) == [
        '{_{phone}_}',
        987654321,
    ]


def test_exact_number_text_wins_over_another_normalized_number() -> None:
    """A literal amount in text keeps its own key even when an alias is added first."""
    mask = DocumentMask({'formatted': '01,234', 'literal': '1234', 'code': 'INV-4567'})
    assert mask.text('1234 4567 01,234') == f'{_token("literal")} 4567 {_token("formatted")}'


_HIDDEN = '[private amount: its sign cannot be shown safely]'


def _sent_and_read(values: dict[str, str], result: object) -> tuple[object, object]:
    """Return what the model gets, and what the person reads once values are filled in."""
    sent = DocumentMask(values).cover(result)
    read = sent
    if isinstance(sent, str):
        for key, value in values.items():
            read = cast('str', read).replace(_token(key), value)
    return sent, read


@pytest.mark.parametrize(
    ('written', 'result', 'sent', 'read'),
    [
        # The document has a positive amount.
        ('12500', 12500, '{_{a}_}', '12500'),
        ('12500', -12500, '-{_{a}_}', '-12500'),
        ('12500', -12500.0, '-{_{a}_}', '-12500'),
        ('1250.75', -1250.75, '-{_{a}_}', '-1250.75'),
        ('12,500', -12500, '-{_{a}_}', '-12,500'),
        ('1,250.70', -1250.7, '-{_{a}_}', '-1,250.70'),
        ('$1,250.75', -1250.75, '-{_{a}_}', '-$1,250.75'),
        ('USD 12,500', -12500, '-{_{a}_}', '-USD 12,500'),
        ('12500000', -12500000, '-{_{a}_}', '-12500000'),
        ('+12500', 12500, '{_{a}_}', '+12500'),
        ('+12500', -12500, _HIDDEN, _HIDDEN),
        # The document has a negative amount with a minus sign.
        ('-12500', -12500, '{_{a}_}', '-12500'),
        ('-12500', 12500, _HIDDEN, _HIDDEN),
        ('-1,250.75', -1250.75, '{_{a}_}', '-1,250.75'),
        ('-1,250.75', 1250.75, _HIDDEN, _HIDDEN),
        ('\u221212,500', -12500, '{_{a}_}', '\u221212,500'),
        ('\u221212,500', 12500, _HIDDEN, _HIDDEN),
        ('$-12,500', 12500, _HIDDEN, _HIDDEN),
        ('USD-12,500', 12500, _HIDDEN, _HIDDEN),
        ('12,500-', -12500, '{_{a}_}', '12,500-'),
        ('12,500-', 12500, _HIDDEN, _HIDDEN),
        ('-12500000', -12500000, '{_{a}_}', '-12500000'),
        ('-12500000', 12500000, _HIDDEN, _HIDDEN),
        # The document has a negative amount in parentheses.
        ('(12,500)', -12500, '{_{a}_}', '(12,500)'),
        ('(12,500)', 12500, _HIDDEN, _HIDDEN),
        ('($1,250.75)', -1250.75, '{_{a}_}', '($1,250.75)'),
        ('($1,250.75)', 1250.75, _HIDDEN, _HIDDEN),
        # The same amounts as text, also inside a sentence or JSON.
        ('12500', 'due: -12500', 'due: -{_{a}_}', 'due: -12500'),
        ('-12500', '{"due": -12500}', '{"due": {_{a}_}}', '{"due": -12500}'),
        ('-12500', '{"due": 12500}', '{"due": ' + _HIDDEN + '}', '{"due": ' + _HIDDEN + '}'),
        ('-12500', '(12500)', '{_{a}_}', '-12500'),
        ('(12,500)', '-12,500', '{_{a}_}', '(12,500)'),
        ('(12,500)', '12,500', _HIDDEN, _HIDDEN),
        ('-12500000', '12500000', _HIDDEN, _HIDDEN),
        ('(12500000)', '-12500000', '{_{a}_}', '(12500000)'),
        ('12,500', '12500', '{_{a}_}', '12,500'),
        ('12,500', '-12500', '-{_{a}_}', '-12,500'),
        ('+12,500', '-12500', _HIDDEN, _HIDDEN),
        ('-12,500', '12500', _HIDDEN, _HIDDEN),
        ('-12,500', '-12500', '{_{a}_}', '-12,500'),
        ('1,250.70', '1250.7', '{_{a}_}', '1,250.70'),
        ('-1,250.70', '-1250.7', '{_{a}_}', '-1,250.70'),
        ('-1,250.70', '1250.7', _HIDDEN, _HIDDEN),
        # A dash or bracket that belongs to a name or a phone number is no minus sign.
        ('INV-12500', 12500, '{_{a}_}', 'INV-12500'),
        ('(212) 555-0148', 2125550148, '{_{a}_}', '(212) 555-0148'),
        ('(212) 555-0148 (home)', 2125550148, '{_{a}_}', '(212) 555-0148 (home)'),
        ('219-09-9999', 219099999, '{_{a}_}', '219-09-9999'),
    ],
)
def test_an_amount_never_changes_its_sign(
    written: str, result: object, sent: str, read: str
) -> None:
    """A refund never reads as a charge, and the amount stays covered either way."""
    assert _sent_and_read({'a': written}, result) == (sent, read)


@pytest.mark.parametrize('order', [('charge', 'refund'), ('refund', 'charge')])
def test_a_charge_and_its_refund_are_told_apart(order: tuple[str, str]) -> None:
    """A document may hold the same amount with both signs, in either order."""
    written = {'charge': '12500', 'refund': '-12500'}
    mask = DocumentMask({name: written[name] for name in order})
    assert mask.cover([12500, -12500, '12500', '-12500']) == [
        _token('charge'),
        _token('refund'),
        _token('charge'),
        _token('refund'),
    ]
