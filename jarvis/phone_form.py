"""Turkish phone numbers, read from the digits alone.

A pattern of digit groups and separators always leaves one more way to write the same
number. Here it is the other way round: the digits are joined first, over anything that
is no cased letter, and every place in a joined run where a Turkish number can be read is
a phone number unless the forms in ALLOWED_FORMS explain its digits:

- a reading written in the groups of a phone number is one, whatever else fits;
- a reading made of allowed forms alone is none;
- a short rest beside a form (a price without its currency, a door number, a year) and an
  item of a list are explained too: across them a number is read only if it is written
  digit by digit or with the 0 or the 90 of a phone number before it.

Pure: text in, yes or no out. A doubt is a yes.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left

MAX_CHARS = 8_000  # as long as a memory candidate may be; a longer text is a doubt
MAX_GAP = 3  # signs between two digits that still belong to one run

# At any place in the joined digits, each one looked at. The country code ("+90", "0090") and
# the trunk 0 stand before these digits and change nothing; only an area code needs a 0 before
# it, its own or the one of "90", to be told from any other digits.
_NUMBER = re.compile(r"(?=5[0-9]{9}|850[0-9]{7}|0[2-4][0-9]{9})")
_PREFIXES = ("", "0", "90", "090", "0090", "900", "00900")
# Where the groups of a phone number begin: 532 123 45 67 (or joined in part), 532 12 34 567, 5 32 123 45 67.
_PHONE_GROUPS = tuple(frozenset(c) for c in ((), (3,), (6,), (8,), (3, 6), (3, 8), (6, 8), (3, 6, 8), (3, 5, 7), (1, 3, 6, 8)))

_DAY, _MONTH, _YEAR = r"(?:0?[1-9]|[12][0-9]|3[01])", r"(?:0?[1-9]|1[0-2])", r"(?:19|20)[0-9]{2}"
_DATE_YEAR = r"(?:1[89]|2[01])[0-9]{2}"
_MM, _DD, _HOUR, _MINUTE = r"(?:0[1-9]|1[0-2])", r"(?:0[1-9]|[12][0-9]|3[01])", r"(?:[01]?[0-9]|2[0-3])", r"[0-5][0-9]"
_CLOCK = _HOUR + ":" + _MINUTE
_DASH = r"[-\u2013\u2014]"
# At most 999.999.999,99: with one more group the whole number of a mobile phone would fit.
_AMOUNT = r"(?:[1-9](?:[0-9]{0,2}(?:\.[0-9]{3}){1,2}|[0-9]{0,8})(?:,[0-9]{1,2})?|0,[0-9]{1,2})"
_AMOUNTS = _AMOUNT + r"(?:\s?" + _DASH + r"\s?[₺€$£]?" + _AMOUNT + r")?"  # one price or "50.000 - 75.000"
_LETTER = r"[^\W\d_]"
# "liraya", "dolardan", "TL'lik": a closed list, for "Eurostar" is no currency.
_ENDING = (
    r"(?i:y?[aeıiuü]|n?[ıiuü]n|[dt][ae]n?|l[ıiuü]k|s[ıiuü](?:n[aeıiuü]|nd[ae]n?)?|l[ae]r|yl[ae]|yd[ıiuü]|d[ıiuü]r)"
)
_CURRENCY_AFTER = (
    r"\s?(?:[₺€$£]|(?i:TL|TRY|USD|EUR|GBP)(?:['\u2019]" + _ENDING + r"{1,2})?(?!" + _LETTER + r")"
    r"|(?i:lira|dolar|euro|avro|sterlin)(?:['\u2019]?" + _ENDING + r"{1,2})?(?!" + _LETTER + r"))"
)
_CURRENCY_BEFORE = r"(?:(?<=[₺€$£])|(?<=[₺€$£]\s)|(?<=\bTL\s)|(?<=\b(?:TRY|USD|EUR|GBP)\s))"
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
_ROUND_PRICE = r"[1-9][0-9]{0,2}\.[0-9][05]0"
_PRICE = r"(?:[1-9][0-9]{0,2}\.[0-9]{3},[0-9]{2}|[1-9][0-9]{0,2}(?:\.[0-9]{3}){1,2})"
_AND = r"(?:,\s?|\s[-\u2013\u2014]\s|\s)"  # between two facts of one sentence
_LIST = r"(?:,\s{0}){{2,20}}"  # three items or more; the end keeps the work linear

_DATE, _FOLDED, _FORM, _LISTED, _REST = "date", "folded", "form", "list", "rest"
_ADDRESS, _SURE = "address", "sure"
#: The only forms that explain the digits of a readable number. The first that fits and ends clearly counts.
#: A date and each item of a list are one piece: a reading that begins or ends inside is torn. A reading all
#: in "address" or "sure" digits is no number even in the groups of one ("10.0.250.100:8080"); with the 0 of
#: an area code before it an address is no excuse, for "90 212.206.90.34" is dialled.
ALLOWED_FORMS = (
    ("date d.m.yyyy", _DATE, re.compile(_DAY + r"\." + _MONTH + r"\." + _DATE_YEAR)),
    ("date d/m/yyyy", _DATE, re.compile(_DAY + "/" + _MONTH + "/" + _DATE_YEAR)),
    ("date d.m.yy", _DATE, re.compile(_DAY + r"\." + _MONTH + r"\.[0-9]{2}")),
    ("date yyyy-mm-dd", _DATE, re.compile(_DATE_YEAR + "-" + _MM + "-" + _DD)),
    ("date yyyy/mm/dd", _DATE, re.compile(_DATE_YEAR + "/" + _MM + "/" + _DD)),
    ("date yyyy.mm.dd", _DATE, re.compile(_DATE_YEAR + r"\." + _MM + r"\." + _DD)),
    ("date yyyymmdd", _DATE, re.compile(_YEAR + _MM + _DD + r"(?:-(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9](?![0-9]))?")),
    ("month mm/yyyy", _DATE, re.compile(_MONTH + "/" + _YEAR)),
    # A subject key folds every sign to one: "05-10-2026", "10-2026", "50-000-75-000".
    ("date in a key", _FOLDED, re.compile(
        "(?:" + _DAY + "([-_ ]))?" + _MONTH + r"(?(1)\1|[-_ ])" + _DATE_YEAR
        + "|" + _DATE_YEAR + "([-_ ])" + _MM + r"\2" + _DD)),
    ("amounts in a key", _FORM, re.compile(
        r"[1-9][0-9]{0,2}([-_ ])(?:[0-9]{3}\1)?000(?:\1[1-9][0-9]{0,2}\1(?:[0-9]{3}\1)?000)?")),
    ("address in a key", _FORM, re.compile(
        r"(?!0)" + _OCTET + "([-_ ])" + _OCTET + r"(?:\1" + _OCTET + r"){2}\1[0-9]{2,5}")),
    ("clock time hh:mm:ss", _FORM, re.compile(_CLOCK + r":[0-5][0-9](?:[.,][0-9]{1,6})?")),
    ("clock time hh:mm", _FORM, re.compile(_CLOCK)),
    ("price, then time or year", _SURE, re.compile(
        _ROUND_PRICE + r"(?:\s[\s./-]?(?:[01][0-9]|2[0-3])[./]" + _MINUTE + r"|[\s/-]{1,3}" + _YEAR + ")")),
    ("price, then a clock time or a year", _SURE, re.compile(
        _PRICE + "(?:" + _AND + _CLOCK + r"|,\s" + _YEAR + r"(?![./-]?[0-9]))")),
    ("file number, then another fact", _SURE, re.compile(
        _YEAR + "[/-][0-9]{1,6}(?:" + _AND + _CLOCK + r"|,\s?(?:" + _YEAR + "/[0-9]{1,6}|" + _AMOUNT + _CURRENCY_AFTER + "))")),
    ("amount before its currency", _FORM, re.compile(_AMOUNTS + _CURRENCY_AFTER)),
    ("amounts, a currency at the second", _FORM, re.compile(_AMOUNT + r"\s?" + _DASH + r"\s?[₺€$£]\s?" + _AMOUNT)),
    ("amount after its currency", _FORM, re.compile(_CURRENCY_BEFORE + _AMOUNTS)),
    ("file number yyyy/n", _FORM, re.compile(_YEAR + r"/[0-9]{1,6}")),
    ("file number yyyy-n", _FORM, re.compile(_YEAR + r"-[0-9]{1,6}")),
    ("network address", _ADDRESS, re.compile(
        r"(?!0)" + _OCTET + r"(?:\." + _OCTET + r"){3}(?:[:/][0-9]{1,5}|-[0-9]{1,3})?")),
    # Only with the signs and the ends the IBAN rules of the memory filter read: they refuse a valid one,
    # whatever stands before it, so here a digit is wrong.
    ("Turkish IBAN", _SURE, re.compile(
        r"(?<![^\W_]..)(?<=[Tt][Rr])[0-9]{2}(?P<sign>[- ]?)(?:[0-9]{4}(?P=sign)){5}[0-9]{2}(?![^\W_])")),
    ("place in degrees", _SURE, re.compile(r"[1-9][0-9]?\.[0-9]{4,6},\s-?[1-9][0-9]{0,2}\.[0-9]{4,6}")),
    ("list of round numbers", _FORM, re.compile(r"[1-9][0-9]{0,2}0" + _LIST.format(r"[1-9][0-9]{0,2}0"))),
    ("list of short numbers", _LISTED, re.compile(
        r"[0-9]{1,4}(?:[./][0-9]{1,4})?" + _LIST.format(r"[0-9]{1,4}(?:[./][0-9]{1,4})?"))),
)
# "50.000", "11.15-14.15", "512/34", "3": a word of its own.
_SHORT_REST = re.compile(
    r"(?<![^\s(\[])(?:" + _PRICE + "|" + _HOUR + r"\." + _MINUTE + "-" + _HOUR + r"\." + _MINUTE
    + r"|[0-9]{1,4}[./,-][0-9]{1,4}|[0-9]{1,6})"
)
# A date with such a year excuses only the readings that begin in a date: "5.10.1895 12:30" is kept, but
# "537.593 26.02.2193" is a phone number with digits after it, as it was before the table knew these years.
_FAR_YEAR = re.compile(r"(?<![0-9])(?:18|21)[0-9]{2}(?![0-9])")
_KEY_REST = re.compile(r"(?<![^\s_-])[0-9]{1,6}(?=[\s_-]|\Z)")  # the same in a subject key, all signs folded to one
# After a form, before the next digit: a space or line break somewhere, or one dash ("14:30-15:45", "₺5-₺6").
_SPACE_END = re.compile(r"\S*\s[\s\S]*")
_CLEAR_END = re.compile(_SPACE_END.pattern + "|_|" + _DASH + r"[₺€$£]?")
_SPACE = re.compile(r"\s")


def reads_as_phone(text: str) -> bool:
    """True if a Turkish phone number can be read in the text."""
    if len(text) > MAX_CHARS:
        return True
    digits: list[str] = []
    places: list[int] = []
    gap = 0
    for place, char in enumerate(text):
        value = unicodedata.decimal(char, None)
        if value is not None:
            digits.append(str(value))
            places.append(place)
            gap = 0
            continue
        gap += 1
        if places and (gap > MAX_GAP or _is_cased_letter(char)):
            if _run_is_phone(text, digits, places):
                return True
            digits, places = [], []
    return _run_is_phone(text, digits, places)


def _is_cased_letter(char: str) -> bool:
    # U+30FC, U+3161 and the like are letters too, but drawn as a dash: they have no capital form
    return char.isalpha() and (char.upper() != char or char.lower() != char)


def _run_is_phone(text: str, digits: list[str], places: list[int]) -> bool:
    joined = "".join(digits)
    if _NUMBER.search(joined) is None:
        return False
    kinds, begins, far = _explain(text, places)
    starts = [found.start() for found in _NUMBER.finditer(joined)]
    return any(_reading_is_phone(text, joined, places, kinds, begins, far, start) for start in starts)


def _reading_is_phone(
    text: str, joined: str, places: list[int], kinds: list[str | None], begins: list[int], far: list[bool], start: int
) -> bool:
    end = start + 10
    if set(kinds[start:end]) == {_ADDRESS}:  # with the 0 of an area code: "90 212.206.90.34" is no address
        return False
    if joined[start] == "0":
        start, end = start + 1, end + 1
    used = set(kinds[start:end])
    if used == {_SURE}:
        return False
    begins_whole, ends_whole = _starts_whole(joined, kinds, begins, start), end == len(joined) or begins[end] == end
    whole, groups = begins_whole and ends_whole, _groups(places, start, end)
    # the day or the year alone may be the last group of a number: "0850 123 2026/10/05", "532 123 45 22.12.2026"
    # and the day with the month too where an underscore, which parts no two facts, is among the signs
    date_begin = begins[end - 1] - start if kinds[end - 1] == _DATE else 0
    underscored = "_" in text[places[start]:places[end - 1]]
    ends_in_date = date_begin == max(groups, default=-1) or date_begin in groups and underscored
    if groups in _PHONE_GROUPS and (whole or begins_whole and ends_in_date and places[end] > places[end - 1] + 1):
        return not _is_list_of_no_operator(text, joined, places, begins, start)
    if None in used or any(far[start:end]) and kinds[start] not in (_DATE, _FOLDED):
        return True
    if not whole or not used & {_LISTED, _REST}:
        return False
    if used & {_DATE, _FOLDED} and (kinds[start] != _REST or begins[start] == start):
        return False
    return len(groups) == 9 or _LISTED not in used and _is_dialled(joined, kinds, begins, start)


def _starts_whole(joined: str, kinds: list[str | None], begins: list[int], start: int) -> bool:
    begin = begins[start]
    if begin == start and joined[start] in "234" and start:
        start -= 1  # the 0 of an area code stands in the piece before: "0 212", "+90 212"
        begin = begins[start]
        return joined[begin:start + 1] in _PREFIXES
    return begin == start or kinds[start] != _DATE and joined[begin:start] in _PREFIXES


def _is_dialled(joined: str, kinds: list[str | None], begins: list[int], start: int) -> bool:
    """The trunk 0 or the country code stands before the number, in its first piece or as the piece before it."""
    begin = begins[start] if begins[start] < start or not start else begins[start - 1]
    if kinds[begin] == _ADDRESS and joined[begin:start] == "0":  # the 0 of "10.0.5.245" is a part of the address
        return False
    return joined[begin:start] in _PREFIXES[1:]


def _is_list_of_no_operator(text: str, joined: str, places: list[int], begins: list[int], start: int) -> bool:
    """500 and 512 belong to no operator, so "512/256/64/32" is a list unless it is dialled or written as a number."""
    if joined[start:start + 3] not in ("500", "512") or begins[start] != start or joined[:start] in _PREFIXES[1:]:
        return False
    gaps = [text[places[i - 1] + 1:places[i]] for i in (start + 3, start + 6, start + 8)]
    return all(gaps[:2]) and any(gap and not re.fullmatch(r"[\s-]", gap) for gap in gaps)


def _groups(places: list[int], start: int, end: int) -> frozenset[int]:
    return frozenset(i - start for i in range(start + 1, end) if places[i] != places[i - 1] + 1)


def _explain(text: str, places: list[int]) -> tuple[list[str | None], list[int], list[bool]]:
    """For each digit its kind of form (None: no form), the first digit of its piece, and if its date has a far year."""
    kinds: list[str | None] = []
    begins: list[int] = []
    far: list[bool] = []
    while len(kinds) < len(places):
        first = index = len(kinds)
        kind, end = _end_of_form(text, places, first)
        is_far = kind in (_DATE, _FOLDED) and _FAR_YEAR.search(text, places[first], end) is not None
        while index < len(places) and places[index] < end:
            begin = index == first or places[index] != places[index - 1] + 1
            if begin and index > first:
                begin = kind != _DATE and (kind != _LISTED or text[places[index] - 1].isspace())
            begins.append(index if begin else begins[-1])
            kinds.append(kind)
            far.append(is_far)
            index += 1
    return kinds, begins, far


def _end_of_form(text: str, places: list[int], first: int) -> tuple[str | None, int]:
    """The kind and the end of the form that starts at this digit; without one, the end of the word."""
    start = places[first]
    for _name, kind, form in ALLOWED_FORMS:
        found = form.match(text, start)
        if found and _ends_clearly(text, places, first, found.end(), _CLEAR_END):
            return kind, found.end()
    found = _SHORT_REST.match(text, start)
    if found and _ends_clearly(text, places, first, found.end(), _SPACE_END):
        return _REST, found.end()
    found = _KEY_REST.match(text, start)
    if found:
        return _REST, found.end()
    space = _SPACE.search(text, start)
    return None, space.start() if space else len(text)


def _ends_clearly(text: str, places: list[int], first: int, end: int, clear: re.Pattern[str]) -> bool:
    following = bisect_left(places, end, first)
    return following == len(places) or clear.fullmatch(text, end, places[following]) is not None
