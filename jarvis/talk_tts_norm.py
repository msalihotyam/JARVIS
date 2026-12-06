"""Normalize written Turkish into spoken forms for any TTS engine."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Refused:
    reason: str


_DIGITS = ("sıfır", "bir", "iki", "üç", "dört", "beş", "altı", "yedi", "sekiz", "dokuz")
_TENS = ("", "on", "yirmi", "otuz", "kırk", "elli", "altmış", "yetmiş", "seksen", "doksan")
_SCALES = ("", "bin", "milyon", "milyar")
_MONTHS = (
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
)
_ABBREVIATIONS = {
    "vb.": "ve benzeri",
    "vs.": "vesaire",
    "örn.": "örneğin",
    "Dr.": "doktor",
    "Prof.": "profesör",
    "No.": "numara",
    "sn.": "saniye",
}
_CONTROLS = dict.fromkeys(range(32))
del _CONTROLS[ord("\n")]
_MONTH_PATTERN = "|".join(_MONTHS)
_ABBREVIATION_PATTERN = "|".join(re.escape(key) for key in _ABBREVIATIONS if key != "sn.")
_TOKEN = re.compile(
    rf"(?<!\w)(?<!\d[.,:])(?P<percent>%)?"
    rf"(?P<number>\d{{1,2}} +(?P<month>(?i:{_MONTH_PATTERN})) +\d{{4}}|\d+(?:[.,:]\d+)*)"
    rf"(?:['’](?P<suffix>[^\W\d_]+)|(?P<duration> +sn\.)(?!\w))?"
    rf"(?:(?!\w)|(?=TL\b))(?![.,:]\d)"
    rf"|(?P<money>₺|(?<![^\W\d])TL\b)"
    rf"|(?<!\w)(?P<abbreviation>{_ABBREVIATION_PATTERN})(?!\w)"
)
_DOTTED_DATE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_NUMBER = re.compile(r"(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d+))?")


def _say_digits(digits: str) -> str:
    return " ".join(_DIGITS[unicodedata.decimal(digit)] for digit in digits)


def _say_group(value: int) -> str:
    hundreds, rest = divmod(value, 100)
    tens, ones = divmod(rest, 10)
    words = []
    if hundreds:
        if hundreds > 1:
            words.append(_DIGITS[hundreds])
        words.append("yüz")
    if tens:
        words.append(_TENS[tens])
    if ones:
        words.append(_DIGITS[ones])
    return " ".join(words)


def _say_integer(digits: str) -> str:
    if len(digits) > 12:
        return _say_digits(digits)
    value = int(digits)
    if value == 0:
        return _DIGITS[0]
    groups = []
    for scale in _SCALES:
        value, group = divmod(value, 1000)
        if group:
            words = "" if group == 1 and scale == "bin" else _say_group(group)
            groups.append(f"{words} {scale}".strip())
    return " ".join(reversed(groups))


def _say_date(day: str, month: int, year: str) -> str | None:
    try:
        date(int(year), month, int(day))
    except ValueError:
        return None
    return f"{_say_integer(day)} {_MONTHS[month - 1]} {_say_integer(year)}"


def _say_number(number: str, month: str | None) -> str | None:
    if month:
        day, _, year = number.split()
        for index, name in enumerate(_MONTHS, 1):
            if re.fullmatch(name, month, re.IGNORECASE):
                return _say_date(day, index, year)
    if dotted := _DOTTED_DATE.fullmatch(number):
        day, month_digits, year = dotted.groups()
        return _say_date(day, int(month_digits), year)
    if time := _TIME.fullmatch(number):
        return " ".join(_say_integer(part) for part in time.groups())
    if decimal := _NUMBER.fullmatch(number):
        whole, fraction = decimal.groups()
        spoken = _say_integer(whole.replace(".", ""))
        if fraction:
            spoken += f" virgül {_say_digits(fraction)}"
        return spoken
    return None


def _replace(match: re.Match[str]) -> str:
    if match["money"]:
        before = match.string[match.start() - 1:match.start()]
        after = match.string[match.end():match.end() + 1]
        return (" " if before.isdecimal() else "") + "lira" + (" " if after.isdecimal() else "")
    if abbreviation := match["abbreviation"]:
        return _ABBREVIATIONS[abbreviation]
    spoken = _say_number(match["number"], match["month"])
    if spoken is None:
        return match[0]
    if match["percent"]:
        spoken = f"yüzde {spoken}"
    if match["duration"]:
        spoken += " " + _ABBREVIATIONS["sn."]
    return spoken + (match["suffix"] or "")


def normalize(text: str) -> str | Refused:
    """Expand supported written forms within the input and expansion limits."""
    if type(text) is not str or len(text) > 4000:
        return Refused("bad_text")
    spoken = _TOKEN.sub(_replace, text.translate(_CONTROLS))
    return text if len(spoken) > 6 * len(text) else spoken
