"""Turkish phone numbers, read from the digits alone.

A pattern of digit groups and separators always leaves one more way to write the same
number. Here it is the other way round: the digits are joined first, over anything that
is no cased letter, and a joined run in which a Turkish number can be read is a phone
number unless the whole run is made of the few exact forms in ALLOWED_FORMS.

Pure: text in, yes or no out. A doubt is a yes.
"""

from __future__ import annotations

import re
import unicodedata

MAX_CHARS = 8_000  # as long as a memory candidate may be; a longer text is a doubt
MAX_GAP = 3  # signs between two digits that still belong to one run

# At any place in the joined digits. The country code ("+90", "0090") and the trunk 0 stand
# before these digits and change nothing; only an area code needs a 0 before it, its own or
# the one of "90", to be told from any other digits.
_NUMBER = re.compile(r"5[0-9]{9}|850[0-9]{7}|0[2-4][0-9]{9}")

_DAY, _MONTH, _YEAR = r"(?:0?[1-9]|[12][0-9]|3[01])", r"(?:0?[1-9]|1[0-2])", r"(?:19|20)[0-9]{2}"
_CLOCK = r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]"
# At most 999.999.999,99: with one more group the whole number of a mobile phone would fit.
_AMOUNT = r"[1-9](?:[0-9]{0,2}(?:\.[0-9]{3}){1,2}|[0-9]{0,8})(?:,[0-9]{1,2})?"
_LETTER = r"[^\W\d_]"
_CURRENCY_AFTER = (
    r"\s?(?:[₺€$£]|(?i:(?:TL|TRY|USD|EUR|GBP)(?!" + _LETTER + r")|(?:lira|dolar|euro|avro|sterlin)" + _LETTER + r"*))"
)
_CURRENCY_BEFORE = r"(?:(?<=[₺€$£])|(?<=[₺€$£]\s)|(?<=\bTL\s)|(?<=\b(?:TRY|USD|EUR|GBP)\s))"

#: The only forms a run with a readable number may be made of. The first that fits counts.
ALLOWED_FORMS = (
    ("date d.m.yyyy", re.compile(_DAY + r"\." + _MONTH + r"\." + _YEAR)),
    ("date yyyy-mm-dd", re.compile(_YEAR + r"-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])")),
    ("clock time hh:mm:ss", re.compile(_CLOCK + r":[0-5][0-9]")),
    ("clock time hh:mm", re.compile(_CLOCK)),
    ("amount before its currency", re.compile(_AMOUNT + _CURRENCY_AFTER)),
    ("amount after its currency", re.compile(_CURRENCY_BEFORE + _AMOUNT)),
    ("file number yyyy/n", re.compile(_YEAR + r"/[0-9]{1,6}")),
    ("file number yyyy-n", re.compile(_YEAR + r"-[0-9]{1,6}")),
)
# After a form, before the next digit: a space or line break somewhere, or one dash ("14:30-15:45").
_CLEAR_END = re.compile(r"\S*\s[\s\S]*|[-\u2013\u2014]")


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
    return _NUMBER.search("".join(digits)) is not None and not _is_all_allowed_forms(text, places)


def _is_all_allowed_forms(text: str, places: list[int]) -> bool:
    index = 0
    while True:
        end = _end_of_form(text, places[index])
        if end is None:
            return False
        while index < len(places) and places[index] < end:
            index += 1
        if index == len(places):
            return True
        if not _CLEAR_END.fullmatch(text, end, places[index]):
            return False


def _end_of_form(text: str, start: int) -> int | None:
    for _name, form in ALLOWED_FORMS:
        found = form.match(text, start)
        if found:
            return found.end()
    return None
