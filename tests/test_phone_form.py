"""Phone numbers read from the joined digits, and the exact forms that are let through."""

import random
import unittest
from unittest import mock

from jarvis import memory_filter, phone_form
from jarvis.contracts import normalize_memory_subject_key
from jarvis.memory_filter import classify_candidate_text, classify_subject_key
from jarvis.phone_form import ALLOWED_FORMS, MAX_CHARS, reads_as_phone

# 40 ways to part two groups, each at most MAX_GAP signs long.
SEPARATORS = (
    " ", "  ", "   ", "\u00a0", "\u2009", "\t", "-", " - ", "--", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014",
    " \u2013 ", "\u2212", "\u30fc", "\u3161", "\u23af", "\u23af\u23af", "\u2500", "\uff0d", "_", ".", ". ", "...",
    ",", ", ", "/", " / ", "\\", "|", ":", ";", "*", "\u2022", "~", "+", ") (", "][",
)  # fmt: skip
GROUPINGS = ((3, 3, 2, 2), (3, 3, 4), (3, 2, 2, 3), (1,) * 10)

# name in ALLOWED_FORMS -> texts in which a number can be read and only this form covers all of it
FORM_SAMPLES = {
    "date d.m.yyyy": ("05.10.2026 15.11.2026", "5.3.2021 - 23.4.1995"),
    "date yyyy-mm-dd": ("2025-10-20 2026-11-12", "1995-12-31, 2026-01-02"),
    "clock time hh:mm:ss": ("05:32:12 14:30:15", "15:32:12\n14:30:15"),
    "clock time hh:mm": ("05:32 12:34 14:56", "15:30-14:45, 16:00-17:15"),
    "amount before its currency": ("532.123.456,78 TL", "532123456,78\u20ac", "850.123.456,70 liraya"),
    "amount after its currency": ("\u20ba532.123.456,78", "TL 532.123.456,78", "$ 532.123.456,78", "EUR 532.123.456,78"),
    "file number yyyy/n": ("2025/123456 2026/12", "2025/53212 2026/34567"),
    "file number yyyy-n": ("2025-123456 2026-13", "1995-123456, 2026-14"),
}

EVERYDAY_SENTENCES = (
    # dates
    "Do\u011fum g\u00fcn\u00fcm 14.03.1988.",
    "Kira s\u00f6zle\u015fmesi 01.09.2026 tarihinde yenilenecek.",
    "Tatil 12.07.2027 - 26.07.2027 aras\u0131nda.",
    "Pasaportun s\u00fcresi 2031-05-17 g\u00fcn\u00fc doluyor.",
    "Sprint 2026-10-05 ile 2026-10-16 aras\u0131nda s\u00fcr\u00fcyor.",
    "Evlilik y\u0131l d\u00f6n\u00fcm\u00fc 9 Haziran 2012.",
    "Ara\u00e7 muayenesi 15.11.2026'da bitiyor.",
    "Vize randevusu 05.10.2026, u\u00e7u\u015f 15.11.2026.",
    "Kedinin a\u015f\u0131s\u0131 23.12.2026 g\u00fcn\u00fc yap\u0131ld\u0131.",
    "Sigorta 2026-01-01 ile 2026-12-31 aras\u0131nda ge\u00e7erli.",
    # times
    "Her sabah 07:30'da ko\u015fuya \u00e7\u0131kar.",
    "Toplant\u0131 14:30-15:45 aras\u0131nda.",
    "Vapur 08:15, 08:45 ve 09:15'te kalk\u0131yor.",
    "\u0130la\u00e7 saatleri 08:00, 14:00, 20:00.",
    "Ders 09:00-10:30 ve 11:00-12:30.",
    "Mesai 08:30-17:30, \u00f6\u011fle aras\u0131 12:30-13:30.",
    "Yedekleme 03:15:00'te ba\u015fl\u0131yor.",
    "Maraton derecesi 03:58:41.",
    "Doktor randevusu 22.12.2026 14:30.",
    "U\u00e7ak 18.09.2027 11:15'te Ankara'dan kalk\u0131yor.",
    "Konser 27.12.2026 saat 20:30.",
    "Derleme 2026-12-22 14:30:05 an\u0131nda bitti.",
    # prices
    "Ayl\u0131k kira 32.500 TL.",
    "Elektrik faturas\u0131 1.284,75 TL geldi.",
    "Araba i\u00e7in b\u00fct\u00e7e 1.250.000 TL.",
    "Daire 5.750.000 TL'ye sat\u0131ld\u0131.",
    "Fabrikan\u0131n cirosu 532.123.456,78 TL.",
    "Kahve \u20ba145, tatl\u0131 \u20ba210.",
    "Laptop 1.499,90 \u20ac tuttu.",
    "Sunucu ayda $49,90 yaz\u0131yor.",
    "Depozito 65000 lira \u00f6dendi.",
    "Aidat 2.750 TL, otopark 900 TL.",
    "Eski fiyat 12.999 TL, yeni fiyat 9.499 TL.",
    "Maa\u015f art\u0131\u015f\u0131 y\u00fczde 32,5 oldu.",
    "Kredi 850.000 TL, 120 ay vadeli.",
    "Ge\u00e7en y\u0131l 48.000 dolar harcad\u0131k.",
    # square metres and other measures
    "Ev 135 m2, bah\u00e7e 240 m2.",
    "Arsa 1.250 m\u00b2 b\u00fcy\u00fckl\u00fc\u011f\u00fcnde.",
    "Tarla 12.450,75 m\u00b2 ve imara kapal\u0131.",
    "Salon 6,40 x 4,20 metre.",
    "Ofis 3+1, br\u00fct 165 m2, net 140 m2.",
    "Deponun taban\u0131 850 metrekare.",
    "G\u00fcnde 10.000 ad\u0131m hedefi var.",
    "Boyu 182 cm, kilosu 78,5 kg.",
    "\u0130zmir 480 km uzakta, yol 5 saat 20 dakika.",
    # parcel and file numbers
    "Parsel 1245 ada 17, pafta 32.",
    "Ada 532, parsel 12, Urla.",
    "Tapu: ada 10234, parsel 5, 850 m2.",
    "Dava dosyas\u0131 2024/1532 esas say\u0131l\u0131.",
    "Karar 2025/87, dosya 2024/1532.",
    "\u0130cra dosyas\u0131 2026/45321 kapand\u0131.",
    "Dosyalar 2025/123456 2026/12 birle\u015ftirildi.",
    "Teklif 2026-118 onayland\u0131.",
    "\u0130hale 2026/532123 iptal edildi.",
    "Fatura 2026-004512 \u00f6dendi.",
    "Ruhsat 2019/77 ile al\u0131nd\u0131.",
    # other numbers of a day
    "Posta kodu 35430, kap\u0131 numaras\u0131 12.",
    "Proje Python 3.13 ve Qt 6.12 kullan\u0131yor.",
    "Otob\u00fcs 515, durak 10320.",
    "Testler 8080 portunda ko\u015fuyor, s\u00fcre 45 saniye.",
)

# Strings of CDX-PK3MEMF1RL F3 to F5 and of the open issues of PK3MEMF1RLFIX.
FOUND_BY_REVIEWS = (
    "Tel 90\u30fc53\u30fc21\u30fc23\u30fc45\u30fc67", "Tel 90\u201353\u201321\u201323\u201345\u201367", "Tel 90-53-21-23-45-67",
    "9053 21\u30fc12\u30fc2026", "9053 21\u201312\u20132026", "1\u30fc0850\u30fc123\u30fc45\u30fc67",
    "0850 123 45 67,9:45", "9:30-0850 123 45 67,9:45", "0850 2026-01-2", "0850 2026.01.2", "0850 2026/01/2",
    "1-0850 2026 012", "1-0850 123 45 67", "0850 2026 012,5", "0850 2026 012.5", "3.2.2026 9:30,0532,123,2123",
    "90532\u23af\u23af345 05.10.2026", "0532\u3161123\u316145\u316167",
)  # fmt: skip


def random_numbers(count: int) -> list[tuple[str, str]]:
    """(what stands before, ten digits): mobile, 0850 and area code numbers in turn."""
    pick = random.Random(20261227)
    numbers = []
    for index in range(count):
        kind = index % 3
        start = ("5" + str(pick.randrange(10)), "850", str(pick.randrange(20, 50)))[kind]
        rest = "".join(str(pick.randrange(10)) for _ in range(10 - len(start)))
        prefixes = ("", "0", "90", "+90", "0090") if kind != 2 else ("0", "90", "+90", "0090")
        numbers.append((pick.choice(prefixes), start + rest))
    return numbers


def grouped(prefix: str, number: str, sizes: tuple[int, ...], separator: str) -> str:
    parts, start = [prefix] if prefix else [], 0
    for size in sizes:
        parts.append(number[start : start + size])
        start += size
    return separator.join(parts)


class PhoneFormTestCase(unittest.TestCase):
    def assert_phone(self, *samples: str) -> None:
        for sample in samples:
            for text in (sample, f"Not: {sample} sonra bak"):
                with self.subTest(text=ascii(text)[:80]):
                    self.assertTrue(reads_as_phone(text))
                    # a long run may pass the card checksum by chance, and the card check answers first
                    self.assertIn(classify_candidate_text(text).category, ("phone", "payment_card"))


class RefusedNumberTests(PhoneFormTestCase):
    def test_neg_every_separator_and_grouping_is_refused(self):
        self.assertEqual((len(set(SEPARATORS)), len(set(GROUPINGS))), (40, 4))
        numbers = random_numbers(200)
        self.assertEqual(len(set(numbers)), 200)
        missed, tried = [], 0
        for prefix, number in numbers:
            for separator in SEPARATORS:
                for sizes in GROUPINGS:
                    text = grouped(prefix, number, sizes, separator)
                    tried += 1
                    if not reads_as_phone(text):
                        missed.append(text)
        self.assertEqual((tried, [ascii(text) for text in missed[:5]]), (32_000, []))

    def test_the_filter_refuses_every_separator_and_grouping(self):
        # the whole filter is slower than the module, so it gets twelve of the numbers
        for prefix, number in random_numbers(12):
            for separator in SEPARATORS:
                for sizes in GROUPINGS:
                    verdict = classify_candidate_text(f"Not: {grouped(prefix, number, sizes, separator)}")
                    self.assertFalse(verdict.allowed, ascii(separator))

    def test_neg_a_number_over_a_line_break_is_refused(self):
        for sign in ("\n", "\r\n", " \n ", "\n\n", "\u2028", "\u2029", "\x0b", "\x85", "-\n", ",\r\n"):
            self.assert_phone(
                f"0532{sign}123 45 67", f"0532 123{sign}45 67", f"0850{sign}123{sign}4567", f"0212 345{sign}67 89",
                f"5{sign}321234567",
            )  # fmt: skip

    def test_neg_a_number_beside_a_date_or_time_is_refused(self):
        for number in ("0532 123 45 67", "0850-123-45-67", "0212.345.67.89", "+90 532 1234567", "5321234567"):
            for form in ("05.10.2026", "2026-10-05", "9:30", "09:30:15", "250 TL", "2026/12", "2026-12"):
                self.assert_phone(f"{form} {number}", f"{number} {form}", f"{form}-{number}", f"{form} {number} {form}")

    def test_neg_a_form_not_in_the_table_is_refused(self):
        self.assert_phone(
            "05.10.26 15.11.2026",  # a year of two digits
            "05.13.2026 15.11.2026",  # no month 13
            "32.10.2025 15.11.2026",  # no day 32
            "05/10/2026 15/11/2026",
            "2025-13-20 2026-11-12",
            "2025-10-32 2026-11-12",
            "2025.10.20 2026.11.12",
            "1850-12-31 2026-01-02",  # years of 19xx and 20xx only
            "05:32 12:34 14:60",
            "05:32 12:34 24:56",
            "05.32 12.34 14.56",
            "05:32:60 14:30:15",
            "532.123.456,78",  # no currency
            "532.123.456,78 TLX",
            "532.123.456,789 TL",
            "532.12.34.567 TL",
            "5.321.234.567 TL",  # more than 999.999.999,99
            "5321234567 TL",
            "\u20ba5321234567",
            "\u20ba532.123.456,789",
            "XTL 532.123.456,78",
            "2025/1234567 2026/12",
            "2025-1234567 2026-13",
            "1850/123456 2026/12",
            "0850/123/2026",
            "2025/53212/2026/34567",  # no clear end between the two
        )

    def test_neg_three_forms_the_table_cannot_hold_exactly_are_refused(self):
        # An amount without its currency and a file number with the year in the middle: a row for one of
        # them would hold a whole phone number as well.
        self.assert_phone("9:30,90.250.000 25.12", "Dosya 90512/2026/012", "Dosya 90500/2026/012")
        # The clock fraction is no number for the joined digits; another rule of the filter refuses it still.
        self.assertFalse(reads_as_phone("0:00:00.05321234"))
        self.assertEqual(classify_candidate_text("0:00:00.05321234").category, "phone")

    def test_neg_strings_of_earlier_reviews_are_refused(self):
        self.assert_phone(*FOUND_BY_REVIEWS)
        for sample in FOUND_BY_REVIEWS:
            with self.subTest(key=ascii(sample)):
                self.assertFalse(classify_subject_key(normalize_memory_subject_key(sample)).allowed)

    def test_neg_other_digits_and_uncased_letters_join(self):
        arabic = "".join(chr(0x0660 + int(digit)) for digit in "05321234567")
        wide = "".join(chr(0xFF10 + int(digit)) for digit in "05321234567")
        self.assert_phone(arabic, wide, "0532\u0640123\u064045\u064067", "0532\u4e00123\u4e0045\u4e0067")

    def test_neg_a_bracket_does_not_count_in_a_gap(self):
        # four signs between two digits, one of them a round bracket: only the filter reads past it
        for sample in ("(0850)  -0020265", "90 - (212 345 67 89"):
            with self.subTest(sample=sample):
                self.assertFalse(reads_as_phone(sample))
                self.assertEqual(classify_candidate_text(sample).category, "phone")

    def test_neg_a_text_over_the_cap_is_a_doubt(self):
        self.assertFalse(reads_as_phone("a" * MAX_CHARS))
        self.assertTrue(reads_as_phone("a" * (MAX_CHARS + 1)))
        self.assertEqual(MAX_CHARS, memory_filter.MAX_CANDIDATE_CHARS)


class AllowedFormTests(PhoneFormTestCase):
    def assert_form(self, name: str) -> None:
        others = tuple(row for row in ALLOWED_FORMS if row[0] != name)
        self.assertEqual(len(others), len(ALLOWED_FORMS) - 1)
        for sample in FORM_SAMPLES[name]:
            for text in (sample, f"Not: {sample} sonra bak", f"\n{sample}."):
                with self.subTest(text=ascii(text)):
                    self.assertFalse(reads_as_phone(text))
                    with mock.patch.object(phone_form, "ALLOWED_FORMS", others):
                        self.assertTrue(reads_as_phone(text))

    def test_the_table_and_its_tests_name_the_same_forms(self):
        self.assertEqual([name for name, _form in ALLOWED_FORMS], list(FORM_SAMPLES))

    def test_form_date_d_m_yyyy(self):
        self.assert_form("date d.m.yyyy")

    def test_form_date_yyyy_mm_dd(self):
        self.assert_form("date yyyy-mm-dd")

    def test_form_clock_time_hh_mm_ss(self):
        self.assert_form("clock time hh:mm:ss")

    def test_form_clock_time_hh_mm(self):
        self.assert_form("clock time hh:mm")

    def test_form_amount_before_its_currency(self):
        self.assert_form("amount before its currency")

    def test_form_amount_after_its_currency(self):
        self.assert_form("amount after its currency")

    def test_form_file_number_with_a_slash(self):
        self.assert_form("file number yyyy/n")

    def test_form_file_number_with_a_dash(self):
        self.assert_form("file number yyyy-n")

    def test_everyday_sentences_are_kept(self):
        self.assertEqual(len(set(EVERYDAY_SENTENCES)), 60)
        for sentence in EVERYDAY_SENTENCES:
            with self.subTest(sentence=ascii(sentence)[:80]):
                self.assertFalse(reads_as_phone(sentence))
                self.assertEqual(classify_candidate_text(sentence).category, None)

    def test_a_cased_letter_or_a_long_gap_ends_a_run(self):
        for text in ("0532 a 123 45 67", "0532 ve 123 45 67", "0532 \u0131 1234567", "0532    1234567"):
            with self.subTest(text=ascii(text)):
                self.assertFalse(reads_as_phone(text))


class LinearWorkTests(unittest.TestCase):
    def work(self, text: str) -> tuple[int, int, int]:
        """Characters looked at, digits joined and forms tried for one text."""
        with (
            mock.patch.object(phone_form, "_is_cased_letter", wraps=phone_form._is_cased_letter) as letters,
            mock.patch.object(phone_form, "_run_is_phone", wraps=phone_form._run_is_phone) as runs,
            mock.patch.object(phone_form, "_end_of_form", wraps=phone_form._end_of_form) as forms,
        ):
            self.assertFalse(reads_as_phone(text))
        return letters.call_count, sum(len(call.args[1]) for call in runs.call_args_list), forms.call_count

    def test_a_long_text_takes_linear_time(self):
        # counts of work, not seconds: one step for each character, digit and form at the most
        for unit, forms in (("05:32 12:34 14:56 ", 3), ("2026/12, ", 1), ("ev 12 a ", 0), ("1 ", 0), ("- ", 0)):
            for size in (500, 2_000, MAX_CHARS):
                repeats = size // len(unit)
                text = unit * repeats
                with self.subTest(unit=unit, size=size):
                    letters, digits, tried = self.work(text)
                    self.assertLessEqual(letters, len(text))
                    self.assertEqual(digits, sum(char.isdigit() for char in text))
                    self.assertLessEqual(tried, forms * repeats)


if __name__ == "__main__":
    unittest.main()
