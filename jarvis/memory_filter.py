"""Deterministic 'never stored' category filter for memory candidates (V2.1a M2).

Core is the authority here (I1/I5): a candidate memory text is checked by
plain regex and checksum rules - never by a model - before it is stored, and
the store checks it again. Anything the filter cannot decide is refused:
an exception inside it is ``filter_error`` and an over-long input is
``too_long``. Over-blocking is the safe direction; a refused candidate is
simply not remembered.

Every pattern is linear in the input: repetitions are bounded or anchored to
the start of a run, so no adversarial string triggers catastrophic
backtracking. The verdict reason names the category only and never echoes
the matched text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

from .contracts import credential_bearing

#: Memory candidates are short notes; anything longer is refused unread.
MAX_CANDIDATE_CHARS = 8_000

# Every format (Cf) character is dropped before the checks (soft hyphen,
# zero-width, bidi, word joiners ...), plus these blank non-Cf fillers.
_INVISIBLE_FILLERS = frozenset("͏ᅟᅠㅤﾠ")
# Marks, unassigned code points (with Cf and the fillers above this covers every
# D17 default-ignorable) and the blank braille cell are dropped only where both
# neighbours belong to a number spelling, so they cannot split a card, IBAN or
# id. Elsewhere they stay: Turkish text and the raw-redaction comparison in
# skill_filter/experience rely on a mark after a lower-case letter surviving.
_GLUE_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cn"})
_NUMBER_CONTEXT = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ .-/")


@dataclass(frozen=True)
class FilterVerdict:
    allowed: bool
    category: str | None
    reason: str


# --- protected paths: data\, ~\.jarvis\, .env* followed by quoted content ---
_PROTECTED_PATH_PATTERN = re.compile(
    r"(?:(?<![\w.])data[\\/]|\.jarvis[\\/]|(?<![\w.])\.env(?:\.[\w-]{1,20})?(?![\w-]))"
    r"[^\n]{0,80}?(?::[ \t]*\S|\n[ \t]*\S|```|\b(?:contents?|içeriği|içerik)\b)",
    re.IGNORECASE,
)

# --- .env-style KEY=VALUE lines whose name is a secret ---
_ENV_LINE_PATTERN = re.compile(
    r"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]{0,63})[ \t]*=[ \t]*\S", re.MULTILINE
)
_ENV_SECRET_PARTS = frozenset(
    {"KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASS", "PWD",
     "CREDENTIAL", "CREDENTIALS", "AUTH", "DSN", "PRIVATE", "SALT", "PIN"}
)
_ENV_SECRET_SUFFIXES = ("APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD")

# --- credentials beyond contracts.credential_bearing ---
# Label -> value separator: blanks, ":", "=", "-", "->", one line break. Bounded
# repetitions so a long blank run after a label stays linear.
_LABEL_SEP = r"(?=[ \t\n:=>-])[ \t]{0,8}[:=>-]{0,2}[ \t]{0,8}\n?[ \t]{0,8}"
_EXTRA_CREDENTIAL_PATTERNS = (
    re.compile(r"-{3,10}[ \t]{0,3}BEGIN[A-Z \t_-]{0,40}PRIVATE[ \t_-]{0,3}KEY", re.IGNORECASE),
    # bare DER/PKCS#8 body: a base64 run of 64+ characters starting "MII"
    re.compile(r"(?<![A-Za-z0-9+/])MII[A-Za-z0-9+/]{61}"),
    re.compile(r"(?<![A-Za-z0-9])(?:[rs]k_(?:live|test)_\w{16,}|xox[abposr]-[\w-]{10,})"),
    # user:password@host inside a URL; the scheme start is anchored to a run start.
    re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s/:@]{1,256}:[^\s/@]{1,256}@"),
    re.compile(r"(?<!\w)(?:şifre|sifre|parola)\w{0,6}[ \t]*[:=][ \t]*\S", re.IGNORECASE),
    # "şifrem 1234", "Wi-Fi şifresi Kediler2024": a value token carrying a digit.
    re.compile(r"(?<!\w)(?:şifre|sifre|parola)\w{0,6}[ \t]+\S{0,64}\d", re.IGNORECASE),
    # "Parolam KediTopu": the first-person form names the speaker's own password;
    # a value with a capital or a digit, so "Şifrem değişti" stays prose.
    re.compile(r"(?<!\w)(?i:şifre|sifre|parola)(?:m|miz|mız)" + _LABEL_SEP + r"\S{0,63}[A-Z0-9ÇĞİÖŞÜ]"),
    re.compile(r"(?<!\w)(?:password|passcode|passphrase)\s+(?:is|was)\s+\S", re.IGNORECASE),
    # "password hunter2": a short unquoted value carrying a digit after the label.
    re.compile(
        r"(?<!\w)(?:password|passwd|passcode|passphrase|pwd)s?" + _LABEL_SEP + r"\S{0,63}\d",
        re.IGNORECASE,
    ),
    # "key sk-AbC123": a value with a digit and mixed case (6+) or any letter (12+)
    # after a key/token label; "key sha256", "token utf8mb4" stay prose.
    re.compile(
        r"(?<!\w)(?i:(?:api[ _-]?)?key|token|secret)(?i:s?)" + _LABEL_SEP + r"(?=\S{0,63}\d)"
        r"(?:(?=\S{0,63}[a-z])(?=\S{0,63}[A-Z])\S{6}|(?=\S{0,63}[A-Za-z])\S{12})"
    ),
)

# --- payment cards (Luhn) and IBANs (mod 97) ---
# A run of digits joined by up to three spaces/dots/dashes/slashes; card spans
# are tried inside it.
_DIGIT_RUN = re.compile(r"\d(?:[ .\-/]{0,3}\d)*")
_DIGIT_SEPARATORS = re.compile(r"([ .\-/]+)")
_CARD_MAX_GROUPS = 6
# Country code may be lower case ("tr33 0006 ..."); the BBAN stays upper case so
# ordinary prose after "ab12" is not read as an account number.
_IBAN_CANDIDATE = re.compile(
    r"(?<![A-Za-z0-9])(?i:[A-Z]{2}) ?\d{2}(?:[ \-]{0,3}[A-Z0-9]){11,30}(?![A-Za-z0-9])"
)
_IBAN_LENGTHS = {
    "TR": 26, "DE": 22, "GB": 22, "FR": 27, "NL": 18, "ES": 24, "IT": 27, "BE": 16,
    "CH": 21, "AT": 20, "PL": 28, "SE": 24, "NO": 15, "DK": 18, "FI": 18, "IE": 22,
    "PT": 25, "LU": 20, "GR": 27,
}

# --- government ids: TC kimlik (checksum), US SSN ---
_TC_CANDIDATE = re.compile(r"(?<!\d)[1-9]\d{10}(?!\d)")
# Only the 3-3-3-2 and 3-2-2-2-2 spellings are joined; other digit groups
# (dates, versions, phone numbers) are never compacted into a candidate.
_TC_GROUPED = re.compile(
    r"(?<!\d)[1-9]\d\d(?:[ .\-]{1,3}\d{3}[ .\-]{1,3}\d{3}[ .\-]{1,3}\d\d"
    r"|[ .\-]{1,3}\d\d[ .\-]{1,3}\d\d[ .\-]{1,3}\d\d[ .\-]{1,3}\d\d)(?!\d)"
)
_SSN_PATTERN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")

# --- phone numbers ---
# A date after an amount or parcel number ("500.000 22.12.2026") is not the end of a phone number.
# One separator within the date: "0212.345.10.12-14" is a number with an extension.
_DATE_DAY, _DATE_MONTH = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0?[1-9]|1[0-2])"
_THEN_DATE = (
    r"\d{3}[\s./-]{1,3}" + _DATE_DAY + r"(?:\." + _DATE_MONTH + r"\.|/" + _DATE_MONTH + r"/|-" + _DATE_MONTH + r"-)"
    r"(?:19|20)?\d{2}(?!\d)"
)
# Four more groupings seen in Turkey. Each needs its own exact groups: with fewer
# gaps "05.10 250 1500" (date, amount, amount) would be refused as well.
# Right after a clock time ("9:30-0850 100 20 30") a number begins all the same.
_NO_NUMBER_BEFORE = r"(?:(?<![\d+])(?<!\d[.,/-])|(?<=\d:\d\d[.,/+-]))"
_NO_NUMBER_AFTER = r"(?!\d|[.,]\d{1,3}(?!\d))"  # "0532 12 34 567,0533 ..." are two numbers
_GAP = r"[\s./_-]{1,3}"
_MOBILE_AREA = r"5(?:0[1-9]|1[013-9]|[2-9]\d)"  # no operator uses 500 or 512
_THEN_TIME = r"\.\d{3}\s[\s./-]?(?:[01]\d|2[0-3])[./][0-5]\d"  # 90 250.500 14.30
_PHONE_PATTERNS = (
    # TR mobile and landline: 0532 123 45 67, +90 532 123 4567, 5321234567, 0212 345 67 89
    re.compile(
        r"(?<![\d+])(?:\+?90[\s-]?)?\(?(?:0?5|0[2-4])\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)"
    ),
    # international with a leading +
    re.compile(r"(?<![\w+])\+\d{1,3}[\s.-]?(?:\(\d{1,4}\)[\s.-]?)?\d{2,4}(?:[\s.-]?\d{2,4}){1,3}(?!\d)"),
    # North American: (415) 555-0132, 415-555-0132
    re.compile(r"(?<![\w(])\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)"),
    # The three patterns below add separators to the ones above and never replace them.
    # TR with its trunk 0: any punctuation or space between the groups, mixed or
    # doubled (the same class the subject-key normalizer folds). Not the pair
    # "34.0522, -118.2437", the address "10.0.250.100:8080" or "0.3333333333".
    re.compile(
        r"(?<![\d+])(?:(?<!\d[.,])|(?=0[2-5]\d{2}(?!\d))(?!0\d{3}[,;/\s]{1,3}[-+]?\d{1,3}[.,]\d{4}))"
        r"(?!0[.,]\d{4}|0[.,]\d{3},\s)"
        r"0[\s./-]{0,3}\(?[2-5]\d{2}(?![\W_]{0,5}" + _THEN_DATE + r")"
        r"[\W_]{0,5}\d{3}[\W_]{0,5}\d{2}[\W_]{0,5}\d{2}(?!\d)"
    ),
    # TR without the trunk 0 (532.123.45.67, +90/532/...): only space . / _ - because
    # "500, 100, 20, 30" is a list; no operator uses 500 or 512, common in amounts
    # and sizes. Not an amount before a time, year or date ("550.000 14.30").
    re.compile(
        r"(?<![\d+])(?:\+?90[\s./_-]{0,3})?\(?5(?:0[1-9]|1[013-9]|[2-9]\d)\)?"
        r"(?!\.\d{3}\s[\s./-]?(?:[01]\d|2[0-3])[./][0-5]\d)(?!\.\d[05]0[\s/-]{1,3}(?:19|20)\d{2}(?!\d))"
        r"(?![\s./-]{0,3}" + _THEN_DATE + r")"
        r"[\s./_-]{0,3}\d{3}[\s./_-]{0,3}\d{2}[\s./_-]{0,3}\d{2}(?!\d|\.\d{2}(?!\d))"
    ),
    # international with a leading +, ten digits or more; not the signed amounts
    # "+12.500 / -11.250" and not "+3 / 22.12.2026"
    re.compile(
        r"(?<![\w+])(?=\+(?:[\s./()_-]{0,4}\d){10})"
        r"(?!\+\d{1,3}(?:\.\d{3}){1,3}\s?[/-]\s?[+-]?\d{1,3}(?:\.\d{3}){1,3}(?![.\d]))"
        r"(?!\+\d{1,2}\s?/\s?" + _DATE_DAY + r"\." + _DATE_MONTH + r"\.(?:19|20)\d{2})"
        r"\+\d{1,3}[\s./_-]{0,3}(?:\(\d{1,4}\)[\s./_-]{0,3})?\d{1,4}(?:[\s./_-]{0,3}\d{2,4}){1,5}(?!\d)"
    ),
    # 0532 12 34 567; no bare gap after the 0, "0 550 10 20 500" is a row of values
    re.compile(
        _NO_NUMBER_BEFORE + r"\(?0(?:\s?\()?(?:[2-4]\d{2}|" + _MOBILE_AREA + r")\)?"
        + _GAP + r"\d{2}" + _GAP + r"\d{2}" + _GAP + r"\d{3}" + _NO_NUMBER_AFTER
    ),
    # 05 32 123 45 67, not the date in "05.10 250 14.30"
    re.compile(
        _NO_NUMBER_BEFORE + r"(?<!\d:)(?!05[./-](?:0[1-9]|1[0-2])\s)05" + _GAP + _MOBILE_AREA[1:] + r"(?!" + _GAP + _THEN_DATE + r")"
        + _GAP + r"\d{3}" + _GAP + r"\d{2}" + _GAP + r"\d{2}" + _NO_NUMBER_AFTER
    ),
    # 90 212 345 67 89, not the address in "90.200.100.20/24"
    re.compile(
        _NO_NUMBER_BEFORE + r"(?<!\d:)(?!90\.2(?:[0-4]\d|5[0-5])\.(?:1\d\d|2[0-4]\d|25[0-5])\.\d{2}(?!\.\d))"
        r"90" + _GAP + r"\(?[2-4]\d{2}\)?(?!" + _GAP + _THEN_DATE + r"|" + _THEN_TIME + r")"
        + _GAP + r"\d{3}" + _GAP + r"\d{2}" + _GAP + r"\d{2}" + _NO_NUMBER_AFTER
    ),
    # 0850 123 45 67, not the decimal "0.850 123 45 67" or the file number "0850/123/2026";
    # with spaces, dots, dashes or "_" ("0850-123-2026") the same digits are a phone number
    re.compile(
        _NO_NUMBER_BEFORE + r"\(?0(?:\s?\()?850\)?"
        r"(?![\s./_-]{0,3}" + _THEN_DATE + r"|" + _THEN_TIME + r"|/\d{3}/20\d\d(?!\d))"
        r"[\s./_-]{0,3}\d{3}[\s./_-]{0,3}\d{2}[\s./_-]{0,3}\d{2}" + _NO_NUMBER_AFTER
    ),
)

# A normalized subject key has lost the "+" of a foreign number and shows every
# separator as "-": "+49 151 23456789" is stored as "49-151-23456789". A text
# that is one key-shaped token is read as such a key, because the store checks
# keys with the text classifier too.
_KEY_MAX = 120  # the length cap of the key normalizer
_KEY_SHAPE = re.compile(r"[^\W_]+(?:-[^\W_]+)*-?")
# Every ITU-T E.164 code in use; the test holds the same list written out.
_COUNTRY_CODE = re.compile(
    r"1|7|2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]"
    r"|2(?:1[1-368]|[2-6]\d|9[01789])|3[578]\d|42[013]|5[09]\d|6(?:[78]\d|9[0-2])"
    r"|8(?:[08][08]|5[02356]|7[08]|8[1236])|9(?:6[0-8]|7[0-79]|9[2-68])"
)
# Without a gap after the country code only known mobile ranges are told apart
# from order, barcode and customer numbers.
_COMPACT_MOBILE = re.compile(
    r"1[2-9]\d{2}[2-9]\d{6}|79\d{9}"
    # Egypt, not the timestamp 201012251430
    r"|2010(?!(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[01]\d|2[0-3])[0-5]\d$)\d{8}|3069\d{8}|316\d{8}|324\d{8}|33[67]\d{8}|34[67]\d{8}"
    r"|393\d{8,9}|407\d{8}|417\d{8}|436\d{8,10}|447\d{9}|467\d{8}|48[5-7]\d{8}|491[5-7]\d{8,9}"
    r"|9665\d{8}|9715\d{8}|994[5-7]\d{8}|9955\d{8}|9725\d{8}|989\d{9}|9647\d{9}|91[6-9]\d{9}|923\d{9}"
    r"|861[3-9]\d{9}|8210\d{8}|81[789]0\d{8}|628\d{8,10}|614\d{8}|55[1-9]\d9\d{8}"
    r"|3519[1236]\d{7}|3538\d{8}|3598[789]\d{7}|380\d{9}"
)
_DAY_MONTH = (
    r"(?:(?:0?[1-9]|[12]\d|30)-(?:0?[1-9]|1[0-2])|31-(?:0?[13578]|1[02]))"  # no 31-6: that is +31 6
)
_CLOCK = r"(?:[01]?\d|2[0-3])-[0-5]\d"
_KEY_DATE = re.compile(
    r"(?<!\d)(?:(?:19|20)\d{2}-(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])"
    r"(?:[-tT]" + _CLOCK + r"-[0-5]\d-(?:\d{6}|\d{3}))?(?!\d)"
    r"|" + _DAY_MONTH + r"-(?:19|20)\d{2}(?!\d)"
    # month first only alone or before a time: "+45 12 31 2026" is no date
    r"|(?<!\d-)(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])-(?:19|20)\d{2}(?=(?:-" + _CLOCK + r"(?:-[0-5]\d)?)?(?!-?\d))"
    # a two-digit year only alone or before a time: "+33 6 12 34 56 78" is no date
    r"|(?<!\d-)" + _DAY_MONTH + r"-[23]\d(?=(?:-" + _CLOCK + r"(?:-[0-5]\d)?)?(?!-?\d)))"
)
_KEY_ORDINARY = re.compile(
    r"\d{1,3}(?:-\d{3}){1,2}-\d{2}"  # 34.345.678,90
    r"|\d{1,3}(?:-\d{3})?(?:-000){2,3}"  # 34.500.000.000
    r"|\d{1,2}-\d{4,}-\d{1,2}-\d{4,}"  # 41.0082, 28.9784
    # 49-2026-000123, but "+44 2036 012345" is a number
    r"|(?!44-20\d{2}-0[1-9]\d{4}$)\d{1,3}-(?:199\d|20[0-3]\d)-(?:0\d*|\d{1,5})"
    r"|(?=(?:-?\d){13}$)97[89](?:-\d{1,7}){4}"  # ISBN
    r"|" + _DAY_MONTH + r"-[23]\d-" + _DAY_MONTH + r"-[23]\d"  # 27.12.26 - 31.12.26
    r"|" + _DAY_MONTH + r"-1\d-" + _CLOCK  # 20.10.19 14:30
)
# 47.500 - 52.500, 45.499 - 49.999
_KEY_RANGE = re.compile(r"(\d{1,3})((?:-\d[05]0)+)-(\d{1,3})((?:-\d[05]0)+)")
_KEY_PRICES = re.compile(r"(?!47)(\d{1,2})((?:-\d{3})+)-(\d{1,2})((?:-\d{3})+)")  # 47: +47 912 56 789
_KEY_IP = re.compile(
    r"(\d{1,3})-(\d{1,3})-(\d{1,3})-(\d{1,3})"
    r"(?:-(?:\d{4,5}|80|443|110|143|389|465|587|636|99[35])|(?<=-0)-(?:[0-2]?\d|3[0-2]))?"
)


def _key_run_is_ordinary(run: str) -> bool:
    if _KEY_ORDINARY.fullmatch(run):
        return True
    ip = _KEY_IP.fullmatch(run)
    if ip and all(int(octet) <= 255 for octet in ip.groups()):
        return True
    groups = run.split("-")
    if len(groups) == 8 and groups[:2] == groups[4:6] and all(int(octet) <= 255 for octet in groups):
        return True  # 192.168.20.100 - 192.168.20.150
    if len(groups) >= 5 and all(len(group) == 2 for group in groups):
        if all(a < b for a, b in zip(groups, groups[1:], strict=False)):
            return True  # 36, 37, 38, 39, 40
        times = [a + b for a, b in zip(groups[::2], groups[1::2], strict=False)]
        clock = all(time < "24" and time[2:] < "60" for time in times)
        if len(groups) % 2 == 0 and clock and times == sorted(times):
            return True  # 14:30-15:45, 16:00-17:15
    prices = _KEY_PRICES.fullmatch(run)
    if prices and len(prices[2]) == len(prices[4]):
        low, high = sorted((int(prices[1]), int(prices[3])))
        return high <= 3 * low
    span = _KEY_RANGE.fullmatch(run)
    # close together and of one size, unlike "34-600-500-100" (+34 600 500 100)
    return bool(
        span
        and len(span[2]) == len(span[4])
        and int(span[1]) <= int(span[3]) <= 3 * int(span[1])
        and not (span[1] in ("34", "48") and len(span[3]) == 3)  # +48 600 100 200
    )


def _key_run_has_phone(run: str, dialled: bool = False) -> bool:
    # after a dialled "00" 49.151.23.45:6789 is no address and no list of values
    if _KEY_ORDINARY.fullmatch(run) if dialled else _key_run_is_ordinary(run):
        return False
    groups = run.split("-")
    for start, code in enumerate(groups):
        digits = ""
        for group in groups[start:]:
            digits += group
            if len(digits) > 15:
                break
            if _COMPACT_MOBILE.fullmatch(digits):
                return True
        if not _COUNTRY_CODE.fullmatch(code) or code == "979":  # a key "979-..." is an ISBN
            continue
        rest = groups[start + 1 :]
        if rest[:1] == ["0"]:  # +49 (0)151 ...
            rest = rest[1:]
        # "+39 06 ..." and "+33 06 ..." are dialled with a zero, elsewhere it is no number
        zero = r"00|0$" if code in ("31", "33", "39", "44", "49") else r"00|0\d?$"
        if not rest or re.match(zero, rest[0]) or (code == "34" and rest[0][0] < "5"):
            continue
        national = ""
        for group in rest:
            national += group
            if code == "1":
                if len(rest[0]) >= 3 and re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", national):
                    return True
            elif code == "7":
                if len(rest[0]) >= 3 and re.fullmatch(r"[346-9]\d{9}", national):
                    return True
            elif 10 <= len(code) + len(national) <= 15:
                return True
    return False


def _key_has_foreign_phone(text: str, dialled: bool = False) -> bool:
    if len(text) > _KEY_MAX or not _KEY_SHAPE.fullmatch(text):
        return False
    runs = re.findall(r"(?<![^\W_])\d+(?:-\d+)*(?![^\W_])", _KEY_DATE.sub("x", text))
    return any(_key_run_has_phone(run, dialled) for run in runs)


# 0049 151 23456789: "00" dialled for the "+". Without any gap it looks like a barcode,
# with a gap after the "00" like the times "00.30 06.45 12.30", a MAC address or an axis;
# "0030 1415 1530" are times as well and "0020 0040 0060" is an axis.
_DIALLED_COUNTRY = re.compile(
    r"(?<![\w+])(?<!\d[.,:/-])00(?![0-5]\d(?:" + _GAP + r"(?:[01]\d|2[0-3])[0-5]\d){2,}(?!\d|" + _GAP + r"\d))"
    r"((?:" + _COUNTRY_CODE.pattern + r")(?=[\s./_()-]{1,4}(?:0\)|0?[1-9]\d{0,1}(?!\d)|[1-9]))"
    r"(?:[\s./_()-]{1,4}\d{1,12}){1,8})(?!\d)"
)


def _has_dialled_country(text: str) -> bool:
    """The number after "00" has the gaps a key shows as "-", so the key rules
    tell it from a date or an order number ("0049 2026 000123")."""
    return any(
        _key_has_foreign_phone(re.sub(r"\D+", "-", match[1]), dialled=True)
        for match in _DIALLED_COUNTRY.finditer(text)
    )


# The patterns above know exact groupings. This pass reads the digits only: groups with
# at most five signs between them are joined and the joined digits are compared with the
# phone shapes. A label glued to the first group ("Tel0049", "Tel2:05 32") hides nothing.
# "," and ";" part the values of a list. Dates, clock times, IPv4 and MAC addresses are
# taken out first; a clock time is two digits, a colon, two digits and nothing looser, but
# after a full date that stands alone the hour may have one digit (_DATE_ONE_DIGIT_HOUR).
# None of this, and nothing else below, is asked about a dialled number: _has_dialled_phone.
_JOINED_DATE = (
    r"(?<![\d+])(?<!\d[.,/-])(?:"
    r"\d\d?([ ./-])(?:[0-2]?\d|3[01])\1(?:19|20)\d\d(?!\d|\.\d)"  # 22.12.2026
    r"|" + _DATE_DAY + r"([./-])" + _DATE_MONTH + r"\2\d\d(?!\d|[./-]\d)"  # 22.12.26
    r"|(?:19|20)\d\d([./-])\d\d?\3\d\d?(?!\d)"  # 2026-12-22
    r"|(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?!\d+\.\d+\.\d+\.\d)|(?![\d.]))){4}"  # 90.200.100.20
)
_CLOCK_TIME = r"(?<!\d)(?<!\d:)(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?![\d:])"  # 12:05
_JOINED_NOT_DATE = (
    r"(?<![\d+])(?<!\d[.,/-])\d\d(?P<mac>[:-])\d\d(?:(?P=mac)\d\d){4}(?![\d:-])"  # 00-60-52-12-34-56
    r"|" + _CLOCK_TIME + r"|"
    r"(?<=\.\d{3})\s[\s./-]?(?:[01]\d|2[0-3])[./][0-5]\d(?!\d)"  # 250.500 14.30
)
_JOINED_NOT_PHONE = re.compile(_JOINED_DATE + ")|" + _JOINED_NOT_DATE)
_JOINED_WITH_DATES = re.compile(_JOINED_NOT_DATE)  # "+/-49 151 22.12.2026": asked for "+/-" only
_EXACT_CLOCK_TIME = re.compile(_CLOCK_TIME)
_JOINED_SHAPE = re.compile(
    r"0(?!500|512)[1-9]\d{9}"
    r"|90[2-589]\d{9}"
    r"|(?:\+|00)(?:" + _COUNTRY_CODE.pattern + r")(?<=\d)\d*"
)
_JOINED_DIALLED = re.compile(r"\+|00(?:" + _COUNTRY_CODE.pattern + r")|05")
# The whole test for a dialled number, on the joined digits and nothing else.
_DIALLED_NUMBER = re.compile(
    r"(?:\+|00)(?=\d{8,14}$)(?:" + _COUNTRY_CODE.pattern + r")\d*|(?=\d{8,14}$)0(?!500|512)5\d*"
)
_DAY_FIVE_LENGTH = 11  # "05.10.2026 - 07.10.2026": after a "05" of its own only the full 0 5xx number counts
_JOINED_GAP = re.compile(r"[^\w,;+%]{1,5}|_{1,5}|[^\w,;+%]_[^\w,;+%]")
# "05.10.2026 9:30": a full date and a time whose hour has one digit, standing alone. With any
# other digit on the same line, before or after, and only signs or spaces between them, it may
# be part of a phone number and stays: "05 3.2.2026 1:23", "05.10.2026 9:05:32 123 45 67". So it
# does after a "+" or glued to a letter. A letter, a comma, a semicolon or a line end parts them,
# but only a letter with a capital form: others may be drawn as a dash (_cut_lone_dates).
_DATE_ONE_DIGIT_HOUR = re.compile(
    r"((?:\A|[^\W\d_](?!\d)|[,;\n\r])(?:[^\w,;\n\r+]|_)*)"
    + _DATE_DAY + r"([./-])" + _DATE_MONTH + r"\2(?:19|20)\d\d"
    r"(?: {1,3}| ?- ?)\d:[0-5]\d(?::[0-5]\d)?"
    r"(?!\w|(?:[^\w,;\n\r]|_)*\d)"
)
_JOINED_PLUS = re.compile(r"\+\s?$|(?<!\+)\+(?:" + _JOINED_GAP.pattern + r")$")
# "GMT+1 22.12.2026"; with a space only an offset that is no country code: not "GMT +7 912 ..."
_UTC_OFFSET = re.compile(r"(?:GMT|UTC)(?:\+(?:\d|1[0-4])|\s?\+\s?(?:[2-689]|1[0-4]))$", re.IGNORECASE)
_TOLERANCE = re.compile(r"\+\s?/\s?-")  # "+/- 12 500 000" is dialled by nobody
_SIGNED_AMOUNTS = re.compile(r"\d{1,3}(?:\.\d{3})+\s?/\s?-\d{1,3}(?:\.\d{3})+(?!\d)")  # "+12.500 / -11.250"
_YEAR = re.compile(r"\+?(?:19|20)\d\d")
# "Google+ (2011-2019)", "build+20261222": the "+" ends the word before it. One or two years
# or one date of 8 digits, and no digits joined on: with more, "Tel+2010 2011 2012" is dialled.
_AFTER_WORD_PLUS = re.compile(
    r"(?:20\d{6}|(?:19|20)\d\d(?:(?:" + _JOINED_GAP.pattern + r")(?:19|20)\d\d)?)"
    r"(?!\d|(?:" + _JOINED_GAP.pattern + r")\d)"
)
_LABEL_WITH_DIGIT = re.compile(r"\d(?:[a-f]+|x)$", re.IGNORECASE)  # "9da4b9a", "0x": a hash is no label
_HEX_TAIL = re.compile(r"[a-f]+(?![^\W\d_])", re.IGNORECASE)  # "0049151234f", not "902123456789dan"


def _joined_is_ordinary(groups: list[str], gaps: list[str], dialled: bool) -> bool:
    """Values, times, amounts and file numbers whose digits add up to a phone shape.
    Dialled digits are excused only as a file number or an amount."""
    if len(groups) == 1:
        return groups[0].startswith("+20") and len(groups[0]) == 9  # build+20261222
    first, second, last = groups[0], groups[1], groups[-1]
    values = groups[1:]
    if re.match(r"\+?905\d", first):
        return False  # "90532 2001 046": a mobile number, whatever its other groups look like
    if not dialled and (
        all(int(value) % 5 == 0 and (len(value) < 4 or value[0] == "0") for value in values)  # 0 250 10 20 500
        or (len(groups) >= 5 and all(int(a) < int(b) for a, b in zip(groups, values, strict=False)))
        or all(re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", value) for value in values)  # 031 1412 1533
        # "03.10 250 1500": a date or time before other values
        or (
            len(first) == len(second) == 2
            and (gaps[0] in (".", "/") or gaps[0] == "-" and int(second) <= 12)
            and gaps[1:2] != gaps[:1]
        )
        or (len(first) == 2 and re.fullmatch(r"(?:19|20)\d\d", second) is not None)  # 01/2026-12345
    ):
        return True
    return (
        (
            len(groups) == 3 and len(first) == 4 and first[0] == "0" and first[1] != "0" and last[:2] == "20" and len(last) == 4
            and (first != "0850" or gaps == ["/", "/"])  # 0850 is a phone prefix: "0850|123|2026" is no file number
        )
        or (len(groups) == 3 and second[:2] == "20" and len(second) == 4 and last[0] == "0")  # 0049 2026 000123
        or (gaps[0] == "." and all(len(value) == 3 for value in values))  # +47.500 - 52.500
    )


def _number_start(text: str, match: re.Match[str]) -> tuple[str, str] | None:
    """The sign written before these digits ("" without a "+") and the text before both,
    or None where no number begins: inside another number, a sum or a hash."""
    start = match.start()
    signed = _JOINED_PLUS.search(text, max(0, start - 6), start)
    sign = signed[0] if signed else ""
    before = text[max(0, start - len(sign) - 20) : start - len(sign)]
    after_number = sign != "" and before.rstrip()[-1:].isdigit()
    near = before
    if sign and not re.fullmatch(r"\+\s?", sign):
        near = text[max(0, start - 20) : start]  # "3/+-90 212 ...": the signs part it from the number before
    if match[0].startswith("0") or after_number and match[0].startswith("90"):
        sign = ""  # "GSM+: 0532 ...", "Daire 5 + (90) 212 ...": complete without the sign
        if signed is not None and near is before:
            near = text[max(0, start - 20) : start]
        before = text[max(0, start - 20) : start]
    if not sign and not match[0].startswith(("0", "90")):
        return None
    if sign and after_number:
        return None  # "12 + 45 ..." is a sum
    # "120/90 212 ..." goes on from the number before it; "5/0532 ..." is a door and a mobile number
    # and "9:30-0212 ..." is a clock time and a number: digits after a colon are minutes
    if re.search(r"(?<![^\W_])(?<!\d:)\d+[.,/-]$", near) and not re.fullmatch(r"05\d\d", match[0]):
        return None
    if not sign and _LABEL_WITH_DIGIT.search(near):
        return None
    return sign, before


def _joined_from(text: str, found: list[re.Match[str]], index: int, sign: str) -> Iterator[tuple[list[str], list[str], int]]:
    """The groups from this one on, one more each time, with the gaps between them and their end."""
    groups, gaps = ["+" * bool(sign) + found[index][0]], []
    end = found[index].end()
    for position in range(index + 1, len(found)):
        following = found[position]
        if len("".join(groups)) > 16:
            return
        yield groups, gaps, end
        gap = text[end : following.start()]
        if not _JOINED_GAP.fullmatch(gap):
            return
        gaps.append(gap)
        groups.append(following[0])
        end = following.end()
    if len("".join(groups)) <= 16:
        yield groups, gaps, end


def _cut_lone_dates(text: str) -> str:
    """text with "x" for each lone full date with a one-digit hour (_DATE_ONE_DIGIT_HOUR).

    Nothing is cut next to a number sign that is no plain digit (a circled 5): the pattern
    would take it for a letter, and it may be the start of a phone number. A letter of a script
    without capitals parts nothing: the long vowel sign or the macron is a dash to the reader,
    so "123", that sign and a date are joined digits in every reading of the text. Right before
    a digit it counts as a "+": it joins what follows a date and keeps a date glued to it in."""
    if any(char.isnumeric() and not char.isdecimal() and not char.isalpha() for char in text):
        return text
    seen = "".join(
        char if unicodedata.category(char) not in ("Lo", "Lm") else "+" if after.isdecimal() else "_"
        for char, after in zip(text, (text + " ")[1:], strict=True)
    )
    parts, done = [], 0
    for match in _DATE_ONE_DIGIT_HOUR.finditer(seen):
        parts += (text[done : match.end(1)], "x")
        done = match.end()
    return "".join(parts) + text[done:]


def _has_dialled_phone(text: str) -> bool:
    """"+" or 00 and a country code, or 0 5xx, with 8 to 14 digits, over any gaps.

    Runs before every other phone rule and looks at the joined digits only. Never ask here
    what else the digits could be (date, time, amount, list, file number): each such
    question has let real numbers through. What is decided first is only where a number
    begins: not at an exact clock time, a lone full date with a one-digit hour, a decimal
    "0.5" or a "+" that is no dialling sign.
    A "+" glued to a word is one, unless at most 8 digits follow (_AFTER_WORD_PLUS)."""
    text = _EXACT_CLOCK_TIME.sub("x", _cut_lone_dates(text))
    found = list(re.finditer(r"\d+", text))
    for index, match in enumerate(found):
        begin = _number_start(text, match)
        if begin is None or (match[0] == "0" and re.match(r"\.\d", text[match.end() : match.end() + 2])):
            continue
        sign, before = begin
        if sign and (
            _TOLERANCE.match(sign)
            or _UTC_OFFSET.search(text[max(0, match.start() - len(sign) - 4) : match.end()])
            or (before[-1:].isalpha() or before[-1:] == "+") and _AFTER_WORD_PLUS.match(text, match.start())
        ):
            continue
        for groups, _gaps, end in _joined_from(text, found, index, sign):
            digits = "".join(groups)
            if groups[0] == "05" and len(digits) != _DAY_FIVE_LENGTH:
                continue
            if _DIALLED_NUMBER.fullmatch(digits) and not (len(groups) == 1 and _HEX_TAIL.match(text, end)):
                return True
    return False


def _has_joined_phone(text: str) -> bool:
    text = _cut_lone_dates(text)
    return _joined_phone_in(_JOINED_NOT_PHONE.sub("x", text), False) or _joined_phone_in(
        _JOINED_WITH_DATES.sub("x", text), True
    )


def _joined_phone_in(text: str, tolerance_only: bool) -> bool:
    found = list(re.finditer(r"\d+", text))
    for index, match in enumerate(found):
        begin = _number_start(text, match)
        if begin is None:
            continue
        if match[0] == "0" and re.match(r"\.(?!\s+5\d\d(?!\d))", text[match.end() : match.end() + 9]):
            continue  # 0.850 123 45 67
        sign, before = begin
        tolerance = _TOLERANCE.match(sign) is not None
        if tolerance_only and not (tolerance and _COUNTRY_CODE.fullmatch(match[0])):
            continue
        word_plus = sign != "" and (before[-1:].isalpha() or before[-1:] == "+")
        for groups, gaps, end in _joined_from(text, found, index, sign):
            digits, joined = "".join(groups), "".join(groups[:-1])
            if gaps and re.search(r"/\s?-$", gaps[-1]) and (
                not (joined == "00" or _JOINED_DIALLED.match(joined)) or _SIGNED_AMOUNTS.match(text, match.start())
            ):
                break  # "212 / -345 67 89": a signed value of its own
            if (
                _JOINED_SHAPE.fullmatch(digits)
                and (digits[0] != "+" and digits[:2] != "00" or 8 <= len(digits.lstrip("+").removeprefix("00")) <= 14)
                and not re.match(r"[.,]\d{1,3}(?!\d|\s\d)", text[end : end + 6])
                and not (len(groups) == 1 and _HEX_TAIL.match(text, end))
                and not (word_plus and all(_YEAR.fullmatch(value) for value in groups))  # C++ (2017) 2020
                and not _joined_is_ordinary(groups, gaps, not tolerance and _JOINED_DIALLED.match(digits) is not None)
            ):
                return True
    return False


# Round brackets at the country code are separators: "+(49) 151 ..." and "(+49) 151 ..." read
# as "+49 151 ...". In "C++ (2017) 2020" the "+" belongs to the word.
_BRACKET_AFTER_PLUS = re.compile(r"(?<!\+)(\+\s?)\s?\([\s(]{0,2}(?=\d)")
_BRACKET_AFTER_COUNTRY = re.compile(r"(\+\s?\d{1,3})\s?\)\s?")


def _has_phone(text: str) -> bool:
    # Without its lone dates too: "9:30,0532,123,2123" hides from the patterns behind the time.
    dateless = _cut_lone_dates(text)
    forms = tuple(dict.fromkeys(
        form
        for whole in (text, dateless)
        for form in (whole, _BRACKET_AFTER_COUNTRY.sub(r"\1 ", _BRACKET_AFTER_PLUS.sub(r"\1", whole)))
    ))
    return any(_has_dialled_phone(form) for form in forms) or any(
        any(p.search(form) for p in _PHONE_PATTERNS)
        or _key_has_foreign_phone(form)
        or _has_dialled_country(form)
        or _has_joined_phone(form)
        for form in forms
    )


# --- precise home address ---
_ADDRESS_PATTERNS = (
    # TR: a mahalle/sokak/cadde/bulvar part and a door number nearby.
    re.compile(
        r"(?<!\w)(?:mahallesi|mah\.|sokak|sokağı|sok\.|sk\.|caddesi|cad\.|cd\.|bulvarı|blv\.)"
        r"[^\n]{0,80}?\bno\s*[:.]?\s*\d",
        re.IGNORECASE,
    ),
    # EN: house number + capitalised street name + street type.
    re.compile(
        r"(?<!\w)\d{1,5}[A-Z]?\s+(?:[A-Z][a-z]+\.?\s+){1,3}"
        r"(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Boulevard|Blvd|Court|Ct|Way|Place|Pl)\b"
    ),
    re.compile(
        r"(?<!\w)(?:home address|my address|ev adres(?:im|i)|adresim)\s*(?:is|:|=|şu)\s*\S",
        re.IGNORECASE,
    ),
)

# --- health data keywords (TR + EN); word-start stems ---
# ponytail: keyword list, not NLP; Turkish dotted capital İ does not fold to i.
_HEALTH_PATTERN = re.compile(
    r"(?<!\w)(?:"
    r"diagnosed|diagnosis|depress|anxiety|cancer|tumou?r|chemotherap|diabet|insulin"
    r"|antidepressant|psychiatr|schizophren|bipolar|pregnan|miscarriage|blood pressure"
    r"|hypertension|prescription|medication|medical condition|disease|illness|seizure"
    r"|epilep|asthma|allerg|therapist|hiv\b|adhd\b"
    r"|teşhis(?:i)? kon|tanı(?:sı)? kon|depresyon|anksiyete|kanser|tümör|kemoterapi|diyabet"
    r"|şeker hastası|insülin|antidepresan|psikiyatr|şizofren|hamile|gebelik|tansiyon"
    r"|hipertansiyon|ilaç kullan|hastalı[kğ]|astım|alerji|epilep|terapist|ameliyat|dehb\b"
    r")",
    re.IGNORECASE,
)


# --- exfiltration carriers (I20): text a renderer or model could turn into a fetch ---
#: A base64 run this long (non-whitespace characters) is a carrier.
BASE64_MIN_RUN = 40
_CARRIER_PATTERNS = (
    # http/https/ftp(s) scheme; browsers read backslashes as slashes.
    re.compile(r"(?:https?|ftps?)\s{0,3}:\s{0,3}[/\\]\s{0,3}[/\\]", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])www\s{0,3}\.\s{0,3}[A-Za-z0-9]", re.IGNORECASE),
    re.compile(r"data:(?:[a-z][\w.+-]{0,63}/[\w.+-]|[;,])", re.IGNORECASE),
    # HTML: <tag after a non-word char (so `List<String>` and x<y stay prose), a
    # fetching tag anywhere, </tag, <!-- and <!DOCTYPE / <![CDATA[. An unclosed tag
    # still counts: the next text in a rendered feed can close it.
    re.compile(
        r"(?<!\w)<[A-Za-z][\w:-]{0,63}(?:[\s/>]|$)|</[A-Za-z]|<!(?:--|\[|[A-Za-z])"
        r"|<(?:img|image|a|svg|iframe|frame|script|style|link|meta|object|embed|base|video"
        r"|audio|source|picture|form|input|body|math|template|track)(?:[\s/>]|$)",
        re.IGNORECASE,
    ),
    # autolink <scheme:...>, e.g. <mailto:...?body=...>, <javascript:...>
    re.compile(r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:"),
)
_MD_IMAGE_PATTERN = re.compile(r"!\[")  # any image: inline, reference or shortcut
_MD_LINK_PATTERNS = (
    re.compile(r"\]\("),  # inline [a](u); nested brackets in the label do not hide it
    re.compile(r"\]\["),  # reference [a][r] and collapsed [a][]
    # definition [r]: u - also inside list items / quotes and with escaped or
    # line-split labels, so any "]:" counts
    re.compile(r"\]:"),
)
# ponytail: segments of 16+ chars joined by single whitespace; base64 chopped
# into shorter chunks reads like prose and passes. Upper, lower and a digit
# are required so hex hashes, paths and long words stay allowed.
_BASE64_RUN = re.compile(
    r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{16,}(?:\s[A-Za-z0-9+/_-]{16,})*"
)


def _has_base64_run(text: str) -> bool:
    for match in _BASE64_RUN.finditer(text):
        run = "".join(match.group().split())
        if (
            len(run) >= BASE64_MIN_RUN
            and re.search(r"[A-Z]", run)
            and re.search(r"[a-z]", run)
            and re.search(r"\d", run)
        ):
            return True
    return False


def _has_exfil_carrier(text: str) -> bool:
    return (
        _MD_IMAGE_PATTERN.search(text) is not None
        or any(p.search(text) for p in _CARRIER_PATTERNS + _MD_LINK_PATTERNS)
        or _has_base64_run(text)
    )


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _iban_valid(compact: str) -> bool:
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(char, 36)) for char in rearranged)) % 97 == 1


def _tc_kimlik_valid(number: str) -> bool:
    d = [int(char) for char in number]
    tenth = ((d[0] + d[2] + d[4] + d[6] + d[8]) * 7 - (d[1] + d[3] + d[5] + d[7])) % 10
    return d[9] == tenth and d[10] == sum(d[:10]) % 10


def _has_env_secret(text: str) -> bool:
    for match in _ENV_LINE_PATTERN.finditer(text):
        name = match.group(1).upper()
        if name.endswith(_ENV_SECRET_SUFFIXES) or any(
            part in _ENV_SECRET_PARTS for part in name.split("_")
        ):
            return True
    return False


def _has_card(text: str) -> bool:
    # Every span of up to six adjacent groups is tried, so neighbouring digits
    # ("no 1 4111 ...", "... 1111 12/27") cannot hide a valid card number.
    # A span joined by anything but a single space/dash must look like a card
    # layout (groups of 4-6, the last 3-6: 4-4-4-4, 4-6-5, 4-4-4-4-3), so date
    # ranges and IP lists do not pass Luhn by chance.
    for match in _DIGIT_RUN.finditer(text):
        parts = _DIGIT_SEPARATORS.split(match.group())
        groups, separators = parts[::2], parts[1::2]
        for start in range(len(groups)):
            digits = ""
            loose = False
            layout = True
            for index in range(start, min(start + _CARD_MAX_GROUPS, len(groups))):
                if index > start:
                    loose = loose or separators[index - 1] not in (" ", "-")
                    layout = layout and 4 <= len(groups[index - 1]) <= 6
                group = groups[index]
                digits += group
                if len(digits) > 19:
                    break
                if (
                    len(digits) >= 13
                    and (not loose or (layout and 3 <= len(group) <= 6))
                    and _luhn_valid(digits)
                ):
                    return True
    return False


def _has_iban(text: str) -> bool:
    for match in _IBAN_CANDIDATE.finditer(text):
        compact = re.sub(r"[ \-]", "", match.group()).upper()
        length = _IBAN_LENGTHS.get(compact[:2])
        if length is not None:
            if len(compact) < length:
                continue
            compact = compact[:length]
        if _iban_valid(compact):
            return True
    return False


def _has_national_id(text: str) -> bool:
    if any(_tc_kimlik_valid(match.group()) for match in _TC_CANDIDATE.finditer(text)):
        return True
    if any(
        _tc_kimlik_valid(re.sub(r"\D", "", match.group())) for match in _TC_GROUPED.finditer(text)
    ):
        return True
    return _SSN_PATTERN.search(text) is not None


def _has_credential(text: str) -> bool:
    return credential_bearing(text) or any(p.search(text) for p in _EXTRA_CREDENTIAL_PATTERNS)


#: Checked in order; the first hit names the category.
_CHECKS = (
    ("protected_path", "quotes content from a protected path", _PROTECTED_PATH_PATTERN.search),
    ("env_secret", "contains a .env-style secret assignment", _has_env_secret),
    ("credential", "contains a credential, key, token or password", _has_credential),
    ("exfil_carrier", "contains a URL, Markdown link/image, data: URI, base64 blob or HTML", _has_exfil_carrier),
    # IBAN first: its digit groups can pass Luhn by chance.
    ("iban", "contains an IBAN", _has_iban),
    ("payment_card", "contains a payment card number", _has_card),
    ("national_id", "contains a government ID number", _has_national_id),
    ("phone", "contains a phone number", _has_phone),
    ("address", "contains a precise home address", lambda text: any(p.search(text) for p in _ADDRESS_PATTERNS)),
    ("health", "contains health data", _HEALTH_PATTERN.search),
)


_MINUS = frozenset("\u2212")
# Drawn as a dash but not in category Pd: minus, hyphen bullet, modifier minus, heavy minus,
# box lines, the Japanese long vowel sign and the macron
_DASH_LOOKALIKES = _MINUS | frozenset("\u2043\u02d7\u2796\u2500\u2501\u30fc\u02c9")


def _normalise(text: str, dashes: frozenset[str] = _DASH_LOOKALIKES) -> str:
    """NFKC, no Cf/fillers, ASCII digits, no glue inside a number spelling."""
    out: list[str] = []
    glue_start = -1
    for char in unicodedata.normalize("NFKC", text):
        category = unicodedata.category(char)
        if category == "Cf" or char in _INVISIBLE_FILLERS:
            continue
        if category == "Nd" and not char.isascii():
            char = str(unicodedata.decimal(char))
        elif category == "Pd" or char in dashes:  # en/em dash, minus sign ...
            char = "-"
        elif category in _GLUE_CATEGORIES or char == "⠀":
            if glue_start < 0:
                glue_start = len(out)
            out.append(char)
            continue
        if glue_start >= 0:
            if char in _NUMBER_CONTEXT and glue_start and out[glue_start - 1] in _NUMBER_CONTEXT:
                del out[glue_start:]
            glue_start = -1
        out.append(char)
    return "".join(out)


def _scan(text: str) -> FilterVerdict:
    # A dash look-alike is read as the sign it is and as a dash; either reading can refuse. As a
    # dash alone it would also excuse: "1-0850 123 45 67" goes on from the number before it.
    for form in dict.fromkeys((_normalise(text, _MINUS), _normalise(text))):
        if len(form) > MAX_CANDIDATE_CHARS:  # NFKC can expand a short input
            return FilterVerdict(False, "too_long", f"longer than {MAX_CANDIDATE_CHARS} characters")
        for category, reason, check in _CHECKS:
            if check(form):
                return FilterVerdict(False, category, reason)
    return FilterVerdict(True, None, "no never-stored category matched")


def classify_candidate_text(text: str) -> FilterVerdict:
    """Decide whether a memory candidate may be stored. Fail-closed."""
    try:
        if not isinstance(text, str):
            raise TypeError("memory candidate text must be str")
        if len(text) > MAX_CANDIDATE_CHARS:
            return FilterVerdict(False, "too_long", f"longer than {MAX_CANDIDATE_CHARS} characters")
        return _scan(text)
    except Exception:  # noqa: BLE001 - any failure refuses the candidate (I5)
        return FilterVerdict(False, "filter_error", "filter failed; refused")


def classify_subject_key(key: str) -> FilterVerdict:
    """Like classify_candidate_text for a normalized subject key.

    The key normalizer casefolds and turns punctuation into "-", which hides
    case- and separator-shaped secrets (ghp_..., AKIA..., "Bearer x") from
    the text filter, so the folded-away forms are checked too. Fail-closed.
    A foreign number that lost its "+" is caught by _key_has_foreign_phone; one
    of fewer than ten digits, or a landline without any gap, looks like an
    ordinary number.
    ponytail: mixed-case prefixes (AIza...) and words split by stripped
    characters cannot be rebuilt from the key; the writer that receives the
    raw key checks that one too (insert_explicit_user_record).
    """
    if not isinstance(key, str):
        return classify_candidate_text(key)
    verdict = classify_candidate_text(key)
    for form in (key.replace("-", "_"), key.upper(), key.replace("-", " ")):
        if not verdict.allowed:
            break
        verdict = classify_candidate_text(form)
    return verdict
