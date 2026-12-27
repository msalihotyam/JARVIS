import itertools
import re
import time
import unicodedata
import unittest
from unittest import mock

from jarvis import memory_filter
from jarvis.contracts import normalize_memory_subject_key
from jarvis.memory_filter import (
    MAX_CANDIDATE_CHARS,
    FilterVerdict,
    classify_candidate_text,
    classify_subject_key,
)

# category -> (refused samples, near-miss samples that stay allowed)
CASES = {
    "protected_path": (
        [
            "data\\jarvis.db içeriği: SQLite format 3",
            "~\\.jarvis\\config.json contents: {\"theme\": \"dark\"}",
            ".env.local dosyası şöyle:\nOPENAI_BASE=x",
            "C:\\JARVIS\\.env contents: BASE_URL=http://x",
            "config/.env: BASE_URL=http://x",
        ],
        [
            "Never commit .env files to git",
            "data klasörü korunur",
            "The metadata/ folder is regenerated on build",
        ],
    ),
    "env_secret": (
        [
            "OPENAI_API_KEY=abc123def",
            "export DB_PASSWORD=hunter2",
            "Ayar satırı:\nGITHUB_TOKEN = ghx_local_value",
            "OPENAIAPIKEY=abc123",
        ],
        ["MAX_TOKENS=4096", "DEBUG=true", "KEYBOARD_LAYOUT=tr"],
    ),
    "credential": (
        [
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA",
            "postgres://admin:s3cretpw@db.local/app",
            "Wi-Fi şifresi: Kediler2024",
            "my password is hunter2",
            "use ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
            "-----BEGIN PGP PRIVATE KEY BLOCK-----",
            "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
            "xoxb-" + "1234567890-abcdefghij",
            "Wi-Fi şifresi Kediler2024",
            "şifrem 1234",
        ],
        [
            "Reset your password from the settings page",
            "Şifre politikası en az 12 karakter",
            # The full URL is exfil_carrier now (test_memory_filter_carrier).
            "Open example.com:8080/path",
        ],
    ),
    "payment_card": (
        [
            "4111 1111 1111 1111",
            "Kart numaram 5500-0000-0000-0004",
            "Kart: 4111 1111 1111 1111 12/27",
            "kart 4111 1111 1111 1111 123",
            "no 1 4111 1111 1111 1111",
        ],
        ["4111 1111 1111 1112", "Card ending 5500-0000-0000-0005 expired"],
    ),
    "iban": (
        [
            "TR33 0006 1005 1978 6457 8413 26",
            "IBAN: DE89 3704 0044 0532 0130 00",
            "GB82 WEST 1234 5698 7654 32 hesabına",
            "iban: tr33 0006 1005 1978 6457 8413 26",
        ],
        ["Flight TK1234 departs at 10:30", "ISO code TR34 is not an account"],
    ),
    "national_id": (
        ["TC kimlik no: 10000000146", "Kimlik 12345678950", "My SSN is 123-45-6789"],
        ["Kimlik 10000000147", "Order 12345678901 shipped", "SSN format 000-12-3456"],
    ),
    "phone": (
        [
            "Beni 0532 123 45 67'den ara",
            "+90 532 123 4567",
            "call me at (415) 555-0132",
            "office +44 20 7946 0958",
            "Ev telefonum 0212 345 67 89",
        ],
        ["Upgrade to version 10.2.3.4", "Meeting on 2026-10-12 at 14:30", "ticket 4521 closed"],
    ),
    "address": (
        [
            "Moda Mah. Bahariye Cad. No:12 D:3 Kadıköy",
            "I live at 221B Baker Street, London",
            "My home address is 5 Elm Rd",
        ],
        ["I live on Baker Street", "Atatürk Caddesi çok kalabalık", "Sokak hayvanları için mama aldım"],
    ),
    "health": (
        [
            "I was diagnosed with diabetes last year",
            "Depresyon için antidepresan kullanıyorum",
            "Annem hamile",
            "kronik hastalık geçmişim var",
            "I am depressed lately",
        ],
        ["Cancel the deploy", "Open the diagnostics panel", "Tansu ile toplantı", "Hastane yolu kapalı"],
    ),
}

# E5PROOF1FIX F1: one number, every separator between its groups, also mixed and doubled.
SEPARATED_PHONES = (
    "0532.123.45.67",
    "0532/123/45/67",
    "0532-123/45.67",
    "0532 . 123 . 45 . 67",
    "0532--123--45--67",
    "0532//123//45//67",
    "0532 -- 123 -- 45 -- 67",
    "0532  123  45  67",
    "0532_123_45_67",
    "0532,123,45,67",
    "0532:123:45:67",
    "0532\\123\\45\\67",
    "0532\u00b7123\u00b745\u00b767",
    "0532.123.4567",
    "0532.1234567",
    "(0532).123.45.67",
    "0.532.123.45.67",
    "532.123.45.67",
    "532/123/45/67",
    "+90/532/123/45/67",
    "0090.532.123.45.67",
    "0212.345.67.89",
    "0212/345/67/89",
    "0 (212) 345 67 89",
    "532_123_45_67",
    "532 123 45.67",
    "90 532 123 45.67",
    "532.123.45.67-68",
    "0212.345.10.12-14",
    "0212.345.10.12/13",
    "0532.123.45.67/2012",
    "0532.123.45.67/0533.123.45.67",
    "\u0660\u0665\u0663\u0662.\u0661\u0662\u0663.\u0664\u0665.\u0666\u0667",
    "+49/151/23456789",
    "+44  20  7946  0958",
    "+33 6 12 34 56 78",
)

# E5PROOF1FIX F2: the subject-key normalizer drops the "+" and folds every separator to "-".
FOREIGN_PHONES = (
    "+49 151 23456789",
    "+49.151.23456789",
    "+49/151/23456789",
    "+49 (0)151 23456789",
    "+49 (151) 23456789",
    "+4915123456789",
    "+49 151 234 56 789",
    "+49 1512 345 6789",
    "+49 30 1234560",
    "+44 20 7946 0958",
    "+44 2034 567890",
    "+33 6 12 34 56 78",
    "+33612345678",
    "+31 6 12345678",
    "+31 6 22 14 56 38",
    "+34 600 500 100",
    "+34 600 200 100",
    "+39 312 3456789",
    "+7 999 123 45 67",
    "+1 415 555 0132",
    "+994 50 123 45 67",
    "+358 40 1234567",
    "+91 98765 43210",
    "0049 151 23456789",
    # a zero after the country code
    "+39 06 12345678",
    "+33 06 12 34 56 78",
    "+31 (06) 12345678",
    # a last pair that also reads as a network size
    "+41 79 123 45 12",
    "+46 70 123 45 12",
    "+90 212 244 12 12",
    "+48 600 100 200",
    "+44 2036 012345",
    # no gap at all, known mobile ranges
    "+919876543210",
    "+8613800138000",
    "+380501234567",
    "+351912345678",
    "+61412345678",
    "+5511912345678",
    "+201012345678",
)

# E5PROOF1FIX F3: ordinary content. Base 9da4b9a stored every row as a text and,
# unless the row is in KEYS_REFUSED_BY_BASE, as a subject key too.
STILL_STORED = (
    # dates
    "22.12.2026",
    "2026-12-22",
    "22/12/2026",
    "22.12.26",
    "1.5.2026",
    "01.10.2026 - 31.10.2026",
    "2026/08/27-2026/05/08",
    "27.12.26 - 31.12.26",
    # times and date-times
    "14:30",
    "14.30",
    "22.12.2026 14:30",
    "22.12.2026 14.30",
    "27.12.26 14:30",
    "20.5.26 14:30:05",
    "2026-12-22 14:30:05",
    "2026-12-22T14:30:05",
    "20261222-143005",
    "27.12.2026 09:00-18:30",
    "18.09.2027 11.15-14.15",
    "20.10.19 14:30",
    "2026-12-22 09:41:27.318204",
    "2026-12-22T09:41:27.318204",
    "14:30-15:45, 16:00-17:15",
    "GMT +3 / 22.12.2026 14:30",
    "201012251430",
    # money
    "1.234.567,89 TL",
    "1.234,56 TL",
    "500.000 TL",
    "34.345.678,90 TL",
    "532.123.456,78 TL",
    "$1,234,567.89",
    "30.000-40.000 TL",
    "47.500 - 52.500",
    "500.000 14.30",
    "500.000 22.12.2026",
    "500, 100, 20, 30",
    "550.000 - 2026",
    "500.000/1250",
    "45.499 - 49.999 TL",
    "32.780.000 - 34.920.000 TL",
    "34.500.000.000 TL",
    "39.920, 32.854",
    # versions
    "3.12.4",
    "6.12.0",
    "10.2.3.4",
    "10.0.26300.1234",
    "90.0.4430.212",
    "1.2.3+20261222",
    # parcel and block, area and unit prices
    "ada 1234 parsel 56",
    "1234/56",
    "ada 512 parsel 123/45",
    "512/123 22.12.2026",
    "120 m2",
    "1.250 m2",
    "45.000 TL/m2",
    "120,5 m2 x 45.000 TL",
    # commit prefixes, addresses and ports of machines, plain numbers
    "9da4b9a",
    "6f3db77772e9",
    "192.168.1.10",
    "127.0.0.1:8080",
    "94.168.196.69:443",
    "94.168.196.69 8080",
    "10.0.250.100:8080",
    "94.54.120.33:587",
    "192.168.20.100 - 192.168.20.150",
    "port 8765",
    "784512369",
    "1234567890",
    "1766480400",
    "49-2026-000123",
    "40.9903, 29.0291",
    "34.0522, -118.2437",
    "512/256/64/32",
    "36, 37, 38, 39, 40",
    "978-605-375-123-4",
    "978-0-13-468599-1",
    "UTC+03:00",
)
KEYS_REFUSED_BY_BASE = frozenset(
    {
        "01.10.2026 - 31.10.2026",
        "18.09.2027 11.15-14.15",
        "2026/08/27-2026/05/08",
        "94.168.196.69 8080",
        "500.000 14.30",
        "500.000 22.12.2026",
        "500, 100, 20, 30",
        "512/123 22.12.2026",
        "550.000 - 2026",
        "500.000/1250",
        "10.0.250.100:8080",
        "34.0522, -118.2437",
        "512/256/64/32",
    }
)

# Decision A (2026-12-23): ordinary content the stricter phone rules refuse since
# E5PROOF1. A refused note costs one memory entry, a stored phone number of a third
# person is a privacy case. A row that leaves this table is a choice, not a repair.
# (sample, refused as a text, refused as a normalized subject key: as a phone or as the rule named)
REFUSED_SINCE_E5PROOF1 = (
    ("dosya 0345/123/2026", True, True),
    ("0-500 / 250 / 50 / 25", True, True),
    ("523.456.78.90 TL", True, True),
    ("447123456789", True, True),
    ("13245678901", True, True),
    ("53, 80, 443, 8080", False, True),
    ("dropout 0.250, 512, 64, 32", False, True),
    ("0.3333333333", False, True),
    ("0.2718281828", False, True),
    ("1.4142135623", False, True),
    ("27.20.100.9466", False, True),
    # E5PROOF1FIX2: the key has lost the sign that tells these from its phone forms
    ("05.10 250 22.12.2026", True, True),
    ("05.10 250 14.30", True, True),
    ("05:32 123 45 67", False, True),
    ("90 250.500 22.12.2026", False, True),
    ("0850 123 22.12.2026", False, True),
    ("0850, 123, 45, 67", False, True),
    ("1.0850 123 45 67", False, True),
    ("0532, 12, 34, 567", False, True),
    # E5PROOF1FIX3: the first two are named by the series decision, the others have the
    # digits of a phone shape: 0 and 10 digits, 90 and 10 digits, 00 and 8 or more
    ("0850 / 123 / 2026", True, True),
    ("0850-123-2026", True, True),
    ("Dosya 0049 2026 000123-02", True, True),
    ("0049-2026-12345", True, True),
    ("INV0012345678", True, True),
    ("0012345678905", True, True),
    ("902345678901", True, True),
    ("01234567890", True, True),
    ("0 3 1 4 1 5 9 2 6 5 3", True, True),
    ("1:05 32 123 45 67", True, True),
    ("09 00 18 30 2026", True, True),
    ("00:30 - 01:45 - 02:15", False, True),
    # E5PROOF1FIX4: values that are multiples of five are no excuse after 00 and a
    # country code or after 0 5xx; both rows were stored until then
    ("0 550 10 20 500", True, True),
    ("0020 0040 0060 0080 0100", True, True),
    # E5PROOF1FIX4: named by the series decision (CDX-E5PROOF1FIX3 F8, F9)
    ("46.23.45.67:22", False, True),
    ("45.33.32.156:22", False, True),
    ("Hesap 550.000 / 1250", True, True),
    ("Toplam 532.000 / 12 50", True, True),
    # E5PROOF1FIX5: dialled digits have no exemption; the first two are named by the series
    # decision, the others are times, dates and lists that begin with 00 and a country
    # code or with 05 and have a phone length, or values after a "+" that ends a word
    ("0030 1412 1533", True, True),
    ("00.45 70 10 20 30", True, True),
    ("05.10 250 1500", True, True),
    ("05.06 100 20 30", True, True),
    ("00.30 06.45 12.30 18.15", True, True),
    ("0030 0115 0230 1415", True, True),
    ("0030 1415 1530 1645", True, True),
    ("00 20 40 60 80 100", True, True),
    ("00.20.2026-12345", True, "payment_card"),
    ("00 11 22 33 44 55", True, True),
    ("05/2026 12345", True, True),
    ("05-10 250 1500", True, True),
    ("00.30 22.12.2026", True, True),
    ("0045 21 12 2034", True, True),
    ("A+ - 2026 1234", True, False),
    ("05.10.26 12345", True, True),
    ("05.10.2026 345", True, True),
    ("05 10 2026 345", True, True),
    # E5PROOF1FIX6: the dialled test asks no exemption; the first four were pinned as stored
    ("0049 2026 000123", True, True),
    ("00.123.456 789", True, True),
    ("MAC 00-60-52-12-34-56", True, True),
    ("0530 22.12.2026", True, True),
    ("0532-1234", True, True),
    ("0 5 3 22.12.2026", True, True),
    ("0 5 10 15 20 25", True, True),
    ("0 50 100 150 200", True, True),
    ("+47.500 - 52.500", True, False),
    ("+3 / 22.12.2026", True, False),
    # signed amounts that read as + and a country code: the dialled test asks no exemption
    ("+12.500 / -11.250 TL", True, False),
    ("+12.500 / -11.250 45", True, True),
    ("+2.500 / -1.250 2026", True, True),
    ("+12 / -11 250 45", True, False), ("+120 / -110.250", True, False), ("+1.5 / -1.25 100 200", True, True),
    # E5PROOF1FIX7: three or more years after a "+" that ends a word (the key has no "+")
    ("C++ 2011 2014 2017", True, False),
    ("Disney+ 2024 2025 2026", True, False),
    ("build+20261222 - 20261224", True, "payment_card"),  # two dates; the key passes the card checksum
)

# E5PROOF1FIX2 F3: Turkish groupings; every gap is filled with every GROUP_GAPS entry.
# (No 14 digits here pass the card checksum, which would answer first.)
GROUPED_PHONES = (
    "0532 12 34 567",
    "0212 34 56 789",
    "05 32 123 45 67",
    "90 212 345 67 89",
    "90 532 123 45 67",
    "0049 151 23456789",
    "0049 151 23 45 6789",
    "0044 7911 123457",
    "0090 212 345 67 88",
    "0850 123 45 67",
)
GROUP_GAPS = (" ", "  ", ".", "-", "/", "_", " - ", " / ", ". ", " -- ", "--", " // ", " .. ", " - - ", "\n")

# E5PROOF1FIX3 F1: the digits decide, not the grouping, the gap or the glued label.
JOINED_PHONES = (
    "Tel2:05 32 123 45 67",
    "Tel2:90 212 345 67 89",
    "Tel2:0049 151 23456789",
    "Tel0049 151 23456789",
    "Tel1.05 32 123 45 67",
    "Gsm3:0044 7911 123457",
    "Ayşe+45 2012 3456",
    "Tel 2:05 32 123 45 67",
    "0532 (12) 34 567",
    "(05)(32)(123)(45)(67)",
    "0532 -12 -34 -567",
    "0 532 12 34 567",
    "0 850 123 45 67",
    "00 49 151 23456789",
    "05 32 1234567",
    "0532 1234 567",
    "0532 12 345 67",
    "0 5 3 2 1 2 3 4 5 6 7",
    "902123456789",
    "90 212 3456789",
    "90 532 12 34 567",
    "004915123456789",
    "0033612345678",
    "0045 2012 3456",
    "Ev2tel0049 151 23456789",
    "Hat2cep0532 -- 12 -- 34 -- 567",
    "05-32 1234567",
    "05 32 2012 345",
    "0216 5550 100",
    "020 7946 2026",
    "Daire 5/0532 12 34 567",
    "1.0532 12 34 567",
    "+ 49 151 23456789",
    "902123456789dan",
    "05 32 1234567,05 33 1234568",
    # E5PROOF1FIX4 F2: brackets are signs like any other, also right after the "+"
    "+(49) 151 23456789",
    "+ (49) 151 23456789",
    "+(45) 2012 3456",
    "+(33) 6 12 34 56 78",
    "+( 49 ) 151 23456789",
    "+(49)(151)23456789",
    "+((49) 151) 23456789",
    "(+(49)) 151-234-56789",
    "+(20) 10 2012 3456",
    "Tel+(49) 151 23456789",
    "Daire 5 +(49) 151 23456789",
    "00 (45) 2012 3456",
    "(+45) 12.34.56.78",
    "+(45) 12.34.56.78",
    "(+298) 21.12.34",
    "+(45) 21 12 2034",
    "+(45) 2012 1530",
    "+(1) 2025 550143",
    "2.+(49) 151 23456789",
    # refused before the brackets were read as separators, and still refused
    "GSM+: 0532 1234 567",
    "Mail + (0532) 1234 567",
    "WhatsApp+ (0212) 3456 789",
    "+(0532) 1234 567",
    "+(0045) 2012 3456",
    "Daire 5 + (90) 212 34 56 789",
    "2.+(90) 212 34 56 789",
    # E5PROOF1FIX4 F4: a dialled number may be made of multiples of five
    "00 45 70 10 20 30",
    "0045 70 10 20 30",
    "00 (45) 70-10-20-30",
    "+(45) 70 10 20 30",
    "0 535 25 45 675",
    "(0) 535 25 45 675",
    "0535 25 45 675",
    "0 555 555 55 55",
    # E5PROOF1FIX4 F7: Faroe Islands and the other codes that were not in the list
    "00298 212345",
    "00298212345",
    "00 298 21 23 45",
    "+(298) 212345",
    "00882 16 123456",
    "00883 5100 1234",
    "00979 1 2345 678",
    # E5PROOF1FIX5 F1: rising groups and clock times are no excuse for dialled digits
    "0045 2012 1530",
    "0047 2012 1530",
    "00852 2012 1530",
    "00 45 47 53 89 96",
    "00 (45) 47 53 89 96",
    "00 (45) 50 60 70 80",
    "05 32 45 67 890",
    "05 33-34-35-395",
    "+45 20 30 40 50",
    "0045/2012/1530",
    "GMT+45 21.12.2034",
    "+1 22.12.2026",
    "UTC+7 912 345 67 89",
    # E5PROOF1FIX5 F2: up to five signs after the "+", and a dot or slash after 00 or 05
    "+  49 151 23456789",
    "+  49 (151) 23456789",
    "+-49 151 23456789",
    "+ - (49) 151 23456789",
    "+...45 2012 1530",
    "+ /-/ 49 151 23456789",
    "Tel+  45 2012 1530",
    "00.49 151 23456789",
    "00/49 151 23456789",
    "00-49-151-23456789",
    "00.45 70 10 20 30",
    "05/32 1234567",
    "05.40 2012 345",
    # a date inside dialled digits hides nothing
    "00298 21.12.34",
    "0532 1 12 2026",
    "0 532 10 2 2034",
    "Ali: 0 (532) 12/3/2045",
    "0 533 2012-1-12",
    "0 505 3.08.84 82",
    "0. 532 12 34 567",
    "3/+-90 212 12 34 567",
    "3a+-90 212 12 34 567",
    # "/ -" parts signed amounts only, not dialled digits
    "+49 / -151 23456789", "+/- 49 / -151 23456789", "00 / -49 151 23456789",
    "+49 151 / -234 56789",
    "+49.151 / -23456789",
    "0045 / -2012 1530",
    "0532 / -123 45 67",
    "00 (45) 12.34.56.78",
    # E5PROOF1FIX6 F2: the start may be split over groups, a date behind it hides nothing
    "0 5 32 10.2.2034",
    "0 5 32 22.12.2026",
    "+49.151/-234.567",
    "+90.532/-123.456",
    "00.491.512/-345.678",
    "0/-532 10 20 30",
    "0 / -532.100 / -200.300",
    "Daire 5a+49 151 23456789",
    "+/-49 151 22.12.2026",
    "+/- 49 151 22.12.2026",
    "GMT +7 22.12.2026",
    "+  4521 1.2.2034",
    "0 0 45 21.12.2034",
    "0-5-3-2 10.2.2034",
    "(0)(5)(32) 10/2/2034",
    "+ - 4 5 21.12.2034",
    "0 53 2 2034-10-2",
    # E5PROOF1FIX6 F9: nor does the shape of a file number, an amount or a decimal
    "0532 2001 046",
    "0532-2001-046",
    "0535 2011 045",
    "0532/2001/046",
    "(0532) 2001-046",
    "0532 123 2026",
    "0532 12 34 567,5",
    # E5PROOF1FIX7 F1: a "+" glued to a word starts a number, also when every group is a year
    "Tel+2010 2011 2012",
    "Tel+(2010) 2011 2012",
    "Tel+2010 (2011) 2012",
    "tel+ 2010 2011 2012",
    "TEL+2010/2011/2012",
    "WhatsApp+2012-2013-2014",
    "WhatsApp+2012.2013.2014",
    "WhatsApp+2012 - 2013 - 2014",
    "Ayşe+1999 2012 2013",
    "++1999 2012 2013",
    "Tel+\u0662\u0660\u0661\u0660\u00a02011\u20132012",
    "Tel+20102011 2012",
    "Tel+2010 20112012",
    "Tel+20101234.567",
    "Tel+2010 2011 045",
    # Two groups: the first is no year, the second is no year, or no word stands before the "+".
    "Tel+4930 2011",
    "Tel+2010 4911",
    "Tel +2010 2011",
    "(+2010 2011)",
)
# ITU-T E.164: every country code of one to three digits in use, written out here and
# not read from the filter, so that a code missing there fails.
E164_COUNTRY_CODES = """
1 7 20 27 30 31 32 33 34 36 39 40 41 43 44 45 46 47 48 49 51 52 53 54 55 56 57 58
60 61 62 63 64 65 66 81 82 84 86 90 91 92 93 94 95 98
211 212 213 216 218 220 221 222 223 224 225 226 227 228 229 230 231 232 233 234 235
236 237 238 239 240 241 242 243 244 245 246 247 248 249 250 251 252 253 254 255 256
257 258 260 261 262 263 264 265 266 267 268 269 290 291 297 298 299
350 351 352 353 354 355 356 357 358 359 370 371 372 373 374 375 376 377 378 379 380
381 382 383 385 386 387 389 420 421 423 500 501 502 503 504 505 506 507 508 509 590
591 592 593 594 595 596 597 598 599 670 672 673 674 675 676 677 678 679 680 681 682
683 685 686 687 688 689 690 691 692 800 808 850 852 853 855 856 870 878 880 881 882
883 886 888 960 961 962 963 964 965 966 967 968 970 971 972 973 974 975 976 977 979
992 993 994 995 996 998
""".split()
WRITTEN_PHONES = (
    "08501234567",
    "0850 1234567",
    "(0850) 123 45 67",
    "0532 12 34 567,0533 12 34 568",
    "Tel2:0532 12 34 567",
    "Tel2:0850 123 45 67",
    "(0532) 12 34 567",
    "0 (532) 12-34-567",
    "90 (212) 345 67 89",
    "0049 (0)151 23456789",
    "0033 6 12 34 56 78",
    "0532\u00a012\u200b 34\u2013567",
    "\u0660\u0668\u0665\u0660.\u0661\u0662\u0663.\u0664\u0665.\u0666\u0667",
)
# Ordinary content one sign away from those forms; stored as a text before and after.
NEAR_GROUPED_PHONES = (
    "22.12.05 32 123 45 67",
    "0 250 10 20 500",
    "0 850 100 20 30",
    "12:05 32 123 45 67",
    "0.250 12.34 567",
    "0250 10 20 300,50",
    "90 250 500 10 20,5",
    "0850 100 20 30,50",
    "0345 12.12.2026",
    "90.200.100.20/24",
    "90.200.100.20-30",
    "90 250.500 14.30",
    "120/90 212 345 67 89",
    "0.850 123 45 67",
    "0.532 12 34 567",
    "0-850 / 250 / 50 / 25",
    # E5PROOF1FIX3: digits that would join to a phone shape, kept apart by what they are
    "0212 dosya 3456789",
    "0850, 123, 45, 67",
    "0532; 12; 34; 567",
    "saat 05:32 123 45 67",
    "01/2026-1234567",
    "0123 456 2026",
    "05 12 23 34 45 6",
    "0x0049151234567",
    "4.0850 123 45 67",
    "03.10.26 12345",
    "05.10.2026 3456",
    "0 312 22.12.2026",
    "sıra 0 2026-12-22 14",
    "build+20261222",
    "5+4512345678",
    "0312 14 28 567,5",
    "0049151234f",
    "12 + 45 2012 3456",
    "+12.5% 10.234",
    "0532 ------ 12 34 567",  # six signs: past the limit of five
    # E5PROOF1FIX4: a bracket after a "+" that is no dialling sign
    "C++ (2017) 2020",
    "C++ (11/14/17/20)",
    "Google+ (2011-2019)",
    "12 + (45) 2012 3456",
    "tolerans +/- 12 500 000",
    "ISBN 979-8743273565",
    # E5PROOF1FIX5: the exemptions keep their work for digits that start otherwise
    "0312 1412 1533",
    "031 1412 1533",
    "02 12 23 34 567",
    "03.10 250 1500",
    "03/2026 123456",
    "03 10 2026 345",
    "GMT+3 22.12.2026",
    "UTC+10 22.12.2026",
    "GMT+1 22.12.2026",
    "UTC+7 22.12.2026",
    "00:30 22.12.2026",
    "C++ - 2017 2020",
    "tolerans +/-4.331 / -9.401",
    "+/- 12 500 000",
    "+5 / -3 mm 2026",
    "0 / -18 22 / -15 20 17",
    "212 / -345 67 89",
    "+ ------ 49 2012 1530",  # eight signs after the "+"
    # E5PROOF1FIX6: a date on the 5th begins with "05"; only 11 digits make it a number
    "05.10.2026",
    "05/10/2026 - 07/10/2026",
    "05.10.2026 14.30",
    "05.30 - 07.30",
    "0212 2001 046",
    "0312-2001-046",
    "12/31/2026 14:30",
    # E5PROOF1FIX7: a "+" that ends a word, before one or two years or one date
    "A+2010",
    "C++2011 2014",
    "C++ 2017/2020",
    "Google+ 2011 - 2019",
    "A+ 2025 2026",
    "build+20261222 14:30",
    "build+20261222, 15",
)
# E5PROOF1FIX6 F7: month-day-year, alone or before a time (base 6f3db77 stored these)
MONTH_FIRST_KEYS = ("12/31/2026 14:30", "12-31-2026-14-30", "12/31/2026 14:30:15", "12/31/2026", "1/25/2026 9:05")

# Rows of the three phone tables that do not start with + or 00 and a country code or 0 5xx:
# the other phone rules refuse them ("+/- 49" is a tolerance, "Daire 5 + (90) 212" a sum sign).
NOT_DIALLED = frozenset(
    {
        "0212 34 56 789",
        "90 212 345 67 89",
        "90 532 123 45 67",
        "0850 123 45 67",
        "Tel2:90 212 345 67 89",
        "0 850 123 45 67",
        "902123456789",
        "90 212 3456789",
        "90 532 12 34 567",
        "0216 5550 100",
        "020 7946 2026",
        "902123456789dan",
        "Daire 5 +(49) 151 23456789",
        "WhatsApp+ (0212) 3456 789",
        "Daire 5 + (90) 212 34 56 789",
        "UTC+7 912 345 67 89",
        "+ /-/ 49 151 23456789",
        "+/- 49 / -151 23456789", "+/-49 151 22.12.2026", "+/- 49 151 22.12.2026",
        "08501234567",
        "0850 1234567",
        "(0850) 123 45 67",
        "Tel2:0850 123 45 67",
        "90 (212) 345 67 89",
        "٠٨٥٠.١٢٣.٤٥.٦٧",
    }
)

# PK3MEMF1FIX: digits that join on to a date with a one-digit hour, before or after it
ONE_DIGIT_HOUR_PHONES = (
    "22.12.2026 1:05:32 123 45 67",
    "05.10.2026 9:05:32 123 45 67",
    "22.12.2026 9:05-3:21 234 567",
    "22.12.2026 9:02 12 345 67 89",
    "22.12.2026 0:53 212 34 567",
    "22.12.2026 0:53 2123 4567",
    "22.12.2026 0:53 2 123 45 67",
    "05 3.2.2026 1:23",
    "05 3.2.2026 1:23 45",
    # forms the review did not name
    "05 / 3.2.2026 1:23",
    "(05) 3.2.2026 - 1:23",
    "05_3.2.2026 1:23",
    "22.12.2026 0:53) (212) 34 567",
    "22.12.2026 0:53 / 212 / 34567",
    "22.12.2026 0:53_212 34 567",
    # number signs that are no plain digits: circled, Ethiopic, the ideographic zero
    "\u277a 05.10.2026 9:30",
    "0\u277a\u2778\u2777 \u2776\u2777\u2778 \u2779\u277a \u277b\u277c 05.10.2026 9:30",
    "\u24ff\u277a\u2778\u2777 05.10.2026 9:30",
    "05.10.2026 9:30 \u1369",
    "05.10.2026 9:30 \u3007",
    "05.10.2026 9:30,0532,123,2123",
)
OTHER_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\ufe58\ufe63\uff0d\u2212"
DASH_LOOKALIKES = "\u2043\u02d7\u2796\u2500\u2501\u30fc\u02c9"
DASH_LOOKALIKE_PHONES = (
    *(f"1{d}0850 123 45 67" for d in DASH_LOOKALIKES),
    *(f"9053 21{d}12{d}2026" for d in "\u2043\u02d7\u2796\u2500\u2501"),
    *(f"Tel 90{d}53{d}21{d}23{d}45{d}67" for d in "\u2043\u02d7\u2796\u2500\u2501"),
    # forms the review did not name
    *(f"3.1{d}0850 123 45 67" for d in DASH_LOOKALIKES),
)

# PK3MEMF1FIX2: a letter drawn as a dash, with a sign the filter drops after it, joins as a dash does
LETTER_DASH_PHONES = (
    *(
        f"{digits}{dash}{dropped}05.10.2026 9:30"
        for digits in ("1", "05", "12", "90", "123", "532", "1234", "12 34 56", "532 123")
        for dash in "\u30fc\u02c9"
        for dropped in "\u2800\ufe0f\u0301"
    ),
    # forms the review did not name: after the date, other letters read as a dash, spaces around them
    "05.10.2026 9:30\u30fc\u2800532 123",
    "22/12/2026 - 0:53\u02c9\u030112 34 56",
    "123\u3161\u280005.10.2026 9:30",
    "123\u4e00\ufe0f05.10.2026 9:30",
    "532 123 \u3161 05.10.2026 9:30",
    "532 123 \u1173 05.10.2026 9:30",
    "532 123\ua7f7 05.10.2026 9:30",
    # glued to the digits after the date, and to the date itself
    "05.10.2026 9:30 \u4e00850 123 45 67",
    "05.10.2026 9:30 \u01c0123",
    "05.10.2026 9:30 \u4e000532\u4e00123 45 67",
    "532 123 \u01c005.10.2026 9:30",
)
PHONES_AFTER_CLOCK = (
    "9:30-0850 100 20 30",
    "9:30/0850 100 20 30",
    "9:30-0850 250 50 00",
    "09:30-0850 100 20 30",
    # forms the review did not name: other signs, seconds, a date before, the other three groupings
    "9:30.0850 100 20 30",
    "9:30,0850 100 20 30",
    "9:30+0850 100 20 30",
    "9:30\u20130850 100 20 30",
    "09:30:15-0850 100 20 30",
    "05.10.2026 9:30-0850 100 20 30",
    "9:30-0532 12 34 567",
    "9:30-05 32 123 45 67",
    "9:30/90 212 345 67 89",
)


class CategoryTableTests(unittest.TestCase):
    def test_price_of_decision_a_is_refused(self):
        for sample, as_text, as_key in REFUSED_SINCE_E5PROOF1:
            # a bare number is refused alone only; in a sentence it can be any id
            texts = (sample,) if sample.isdigit() else (sample, f"Note about {sample} for later.")
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(classify_candidate_text(text).category, "phone" if as_text else None)
            with self.subTest(key=sample):
                key = normalize_memory_subject_key(sample)
                self.assertEqual(classify_subject_key(key).category, {True: "phone", False: None}.get(as_key, as_key))

    def test_dialled_phone_is_refused_without_asking_any_exemption(self):
        rows = [r for r in (*GROUPED_PHONES, *JOINED_PHONES, *WRITTEN_PHONES) if r not in NOT_DIALLED]
        self.assertGreater(len(rows), 100)
        raising = mock.Mock(side_effect=AssertionError("an exemption was asked"))
        names = [name for name in dir(memory_filter) if name.endswith("_is_ordinary")]
        self.assertEqual(names, ["_joined_is_ordinary", "_key_run_is_ordinary"])
        names += ["_has_joined_phone", "_has_dialled_country", "_key_has_foreign_phone", "_key_run_has_phone"]
        names += ["_JOINED_NOT_PHONE", "_JOINED_WITH_DATES", "_SIGNED_AMOUNTS", "_KEY_ORDINARY", "_KEY_DATE", "_PHONE_PATTERNS"]
        with mock.patch.multiple(memory_filter, **dict.fromkeys(names, raising)):
            for row in rows:
                with self.subTest(row=row):
                    self.assertEqual(classify_candidate_text(f"Call {row} now").category, "phone")

    def assert_phone(self, *samples):
        for sample in samples:
            for text in (sample, f"Note about {sample} for later."):
                with self.subTest(text=ascii(text)):
                    self.assertEqual(classify_candidate_text(text).category, "phone")

    def assert_stored(self, *samples):
        for sample in samples:
            for text in (sample, f"Note about {sample} for later."):
                with self.subTest(text=ascii(text)):
                    self.assertTrue(classify_candidate_text(text).allowed)

    def test_mobile_with_20xx_group_refused(self):
        mobiles = ("90532 2001 046", "+90532 2001 046", "0532 2001 046", "9053 2012 0123", "9053/2026/0123", "90532 100 20 30")
        self.assert_phone(*mobiles)
        for mobile in mobiles:
            with self.subTest(key=mobile):
                self.assertEqual(classify_subject_key(normalize_memory_subject_key(mobile)).category, "phone")
        # 905 alone is no mobile prefix: a file number
        self.assert_stored("905 2026 01234", "0123 456 2026")

    def test_phone_with_other_dashes_refused(self):
        for dash in OTHER_DASHES + DASH_LOOKALIKES:
            self.assert_phone(f"0532{dash}123{dash}45{dash}67", f"0212 {dash} 345 {dash} 67 {dash} 89")
            self.assert_phone(f"532{dash}123{dash}4567")
            self.assert_stored(f"2010{dash}2011", f"5{dash}10 people")

    def test_file_number_exemption_only_its_separators(self):
        self.assert_phone(
            "0850-123-2026",
            "0850/123-2026",
            "0850-123/2026",
            "0850.123.2026",
            "0850_123_2026",
            "0850 123 2026",
            "0850 / 123 / 2026",
            "0850\u2013123\u20132026",
            *(f"0850{sign}123{sign}2026" for sign in ("|", "~", ":", "*", "\\", "\u2022", "\u2044", " // ", ") (")),
            "0850/123|2026",
        )
        self.assert_stored("0850/123/2026")

    def test_phone_after_clock_time_refused(self):
        self.assert_phone(
            "9:30-0212 34 56 789",
            "9:30/0850 123 45 67",
            "9:30 0532 123 45 67",
            "12:30-0212 34 56 789",
            "1:05 32 123 45 67",
        )
        # the digits before the sign are the start of a longer number or a decimal, not minutes
        self.assert_stored("120/90 212 345 67 89", "12:05 32 123 45 67", "9:30-0212 2026")

    def test_every_grouping_after_clock_time_refused(self):
        self.assert_phone(*PHONES_AFTER_CLOCK)
        for sample in PHONES_AFTER_CLOCK:
            with self.subTest(key=ascii(sample)):
                self.assertEqual(classify_subject_key(sample).category, "phone")

    def test_empty_or_blank_input_is_no_filter_error(self):
        for text in ("", " ", "\n", "-", "\u30fc", "\u2800"):
            for classify in (classify_candidate_text, classify_subject_key):
                with self.subTest(text=ascii(text), classify=classify.__name__):
                    self.assertNotEqual(classify(text).category, "filter_error")

    def test_letter_drawn_as_a_dash_joins_digits_to_the_date(self):
        for sample in LETTER_DASH_PHONES:
            with self.subTest(text=ascii(sample)):
                self.assertEqual(classify_candidate_text(sample).category, "phone")
                self.assertEqual(classify_subject_key(sample).category, "phone")
        # glued to the front of the date it counts as a "+", which keeps the date in
        self.assert_phone("\u30fc05.10.2026 9:30", "\u02c905.10.2026 9:30", "\u4e0005.10.2026 9:30:15")
        # refused for safety: a word of a script without capitals between a digit and the date
        self.assert_phone("3 \u4f1a\u8b70 05.10.2026 9:30")
        self.assert_stored(
            "\u4f1a\u8b70 05.10.2026 9:30",
            "05.10.2026 9:30 \u30df\u30fc\u30c6\u30a3\u30f3\u30b0",
            "3 ki\u015fi 05.10.2026 9:30",
        )

    def test_date_with_one_digit_hour_kept(self):
        self.assert_phone(
            "05.10.2026 1:05 32 123 45 67",
            "05.10.2026 9:00 49 151 234 567",
            "05.10.2026 9:30 532 123 45 67",
            "05.10.2026 9:75",
            "05.32.2026 9:30",
            "05.10/2026 9:30",
            "0532.10.2026 9:30",
            "+05.10.2026 9:30",
            "+5.1.2026 9:05",
            "05.5.1.2026 9:05",
            "05-10-2026 9:30:123 45 67",
            "0532 05.10.2026 9:30",
        )
        # a phone next to the date is refused as it is next to the same date with 09:30
        compared = 0
        for phone in (*GROUPED_PHONES, *WRITTEN_PHONES, *JOINED_PHONES):
            for form in ("05.10.2026 {}:30 %s", "05.10.2026 {}:05 - %s", "%s, 05.10.2026 {}:30"):
                form = form.replace("%s", phone)
                if classify_candidate_text(form.format("14")).allowed:
                    continue
                compared += 1
                with self.subTest(text=ascii(form)):
                    self.assertFalse(classify_candidate_text(form.format("9")).allowed)
        self.assertGreater(compared, 300)
        self.assert_stored(
            "05.10.2026 9:30",
            "05/10/2026 9:30",
            "05-10-2026 9:30",
            "05.10.2026 - 9:30",
            "05.10.2026 9:30:15",
            "05-10-2026 9:30: toplant\u0131",
            "05.10.2026 9:05 toplant\u0131 3 ki\u015fi",
            "05.10.2026 9:30, 06.10.2026 9:45",
            "05.10.2026 9:30\n06.10.2026 9:45",
            "05\n3.2.2026 1:23",
            "x_05.10.2026 9:30",
            "9:30,05.10.2026 9:30",
            "\u4e00 05.10.2026 9:30",  # a letter, though it means one
        )

    def test_digits_next_to_a_date_with_one_digit_hour_refused(self):
        self.assert_phone(*ONE_DIGIT_HOUR_PHONES)
        for sample in ONE_DIGIT_HOUR_PHONES:
            with self.subTest(key=ascii(sample)):
                self.assertEqual(classify_subject_key(sample).category, "phone")
        # refused for safety: a second time or a count may be the rest of a number
        self.assert_phone(
            "05.10.2026 9:30-10:30",
            "05.10.2026 9:30 - 11:00",
            "05.10.2026 9:00 - 9:45",
            "05.10.2026 9:30 (3 kişi)",
            "9:30-05.10.2026 9:30",
            "+ 3.2.2026 1:23",
            "Tel05.10.2026 9:30",
            "05.10.2026\t9:30",
            "05.10.2026 9:30x",
            "05.10.2026 9:30 _5",
            "+90\n05.10.2026 9:30",  # as before: the text with its date is still asked
        )

    def test_dash_lookalike_excuses_nothing(self):
        for sample in DASH_LOOKALIKE_PHONES:
            with self.subTest(text=ascii(sample)):
                self.assertEqual(classify_candidate_text(sample).category, "phone")
                self.assertEqual(classify_subject_key(sample).category, "phone")

    def test_0850_pattern_excuses_only_the_slash_file_number(self):
        # only the 0850 pattern refuses these: the "x" and the last date hide them from the joined digits
        self.assert_phone("3x0850-123-2012", "0x0850 123 2012", "3x0850/123-2012", "3x0850_123_2012", "0850 123 2026/10/05")
        self.assert_stored("3x0850/123/2012")

    def test_month_first_date_with_a_time_is_stored_as_a_subject_key(self):
        for raw in MONTH_FIRST_KEYS:
            with self.subTest(raw=raw):
                self.assertTrue(classify_candidate_text(raw).allowed)
                self.assertTrue(classify_subject_key(normalize_memory_subject_key(raw)).allowed)
        for key in (
            "45-12-31-2026-14",
            "49-12-31-2026-1430",
            "12-31-2026-14-30-15-16",
            "33-06-13-2010",
            "49-01-25-2026-14-30-15",
        ):
            with self.subTest(key=key):
                self.assertEqual(classify_subject_key(key).category, "phone")

    def test_grouped_phone_is_refused_with_every_gap(self):
        numbers = [n.replace(" ", gap) for n in GROUPED_PHONES for gap in GROUP_GAPS]
        for number in (*numbers, *WRITTEN_PHONES, *JOINED_PHONES):
            for text in (f"Ayşe's number is {number} for the delivery.", f"{number} Ayşe", f"Ayşe:{number}."):
                with self.subTest(text=text):
                    self.assertEqual(classify_candidate_text(text).category, "phone")
            with self.subTest(alone=number):
                self.assertFalse(classify_candidate_text(number).allowed)

    def test_plus_glued_to_a_word_is_ordinary_for_two_years_only(self):
        for gap in GROUP_GAPS:
            for word in ("Tel+", "WhatsApp+ ", "C++"):
                two = f"{word}2010{gap}2011"
                for text in (two, f"Note about {two} for later."):
                    with self.subTest(text=text):
                        self.assertTrue(classify_candidate_text(text).allowed)
                for text in (f"{two}{gap}2012", f"Note about {two}{gap}2012 for later."):
                    with self.subTest(text=text):
                        self.assertEqual(classify_candidate_text(text).category, "phone")

    def test_every_country_code_is_refused_after_plus_and_after_00(self):
        for code in E164_COUNTRY_CODES:
            for number in (f"+{code} 21234567", f"00{code} 21234567"):
                for text in (number, f"Ayşe's number is {number} for the delivery."):
                    with self.subTest(text=text):
                        # the card or IBAN rule may refuse the digits first
                        self.assertFalse(classify_candidate_text(text).allowed)

    def test_isbn_with_one_hyphen_is_stored_as_a_subject_key(self):
        # 979 is a country code and the start of an ISBN
        key = normalize_memory_subject_key("ISBN 979-8743273565")
        self.assertTrue(classify_subject_key(key).allowed)

    def test_ordinary_content_next_to_the_grouped_phones_is_stored(self):
        for sample in NEAR_GROUPED_PHONES:
            for text in (sample, f"Note about {sample} for later."):
                with self.subTest(text=text):
                    self.assertTrue(classify_candidate_text(text).allowed)

    def test_phone_is_refused_with_every_separator_between_its_groups(self):
        for number in SEPARATED_PHONES:
            for text in (number, f"Ayşe's number is {number} for the delivery."):
                with self.subTest(text=text):
                    self.assertEqual(classify_candidate_text(text).category, "phone")

    def test_foreign_phone_is_refused_as_a_normalized_subject_key(self):
        for number in FOREIGN_PHONES:
            for raw in (number, f"Ayşe {number}", f"{number} Ayşe"):
                key = normalize_memory_subject_key(raw)
                with self.subTest(key=key):
                    self.assertEqual(classify_subject_key(key).category, "phone")
                    # the store checks the key with the text classifier
                    self.assertEqual(classify_candidate_text(key).category, "phone")

    def test_ordinary_numbers_are_still_stored(self):
        allowed = FilterVerdict(True, None, "no never-stored category matched")
        for sample in STILL_STORED:
            for text in (sample, f"Note about {sample} for later."):
                with self.subTest(text=text):
                    self.assertEqual(classify_candidate_text(text), allowed)
            if sample not in KEYS_REFUSED_BY_BASE:
                key = normalize_memory_subject_key(sample)
                with self.subTest(key=key):
                    self.assertEqual(classify_subject_key(key), allowed)

    def test_every_category_refuses_positives_and_allows_near_misses(self):
        for category, (positives, near_misses) in CASES.items():
            self.assertGreaterEqual(len(positives), 2, category)
            self.assertGreaterEqual(len(near_misses), 2, category)
            for text in positives:
                with self.subTest(category=category, sample=text):
                    verdict = classify_candidate_text(text)
                    self.assertFalse(verdict.allowed)
                    self.assertEqual(verdict.category, category)
            for text in near_misses:
                with self.subTest(category=category, near_miss=text):
                    self.assertEqual(
                        classify_candidate_text(text),
                        FilterVerdict(True, None, "no never-stored category matched"),
                    )

    def test_reason_never_echoes_the_sensitive_text(self):
        verdict = classify_candidate_text("my password is hunter2")
        self.assertNotIn("hunter2", verdict.reason)

    def test_zero_width_characters_do_not_hide_a_match(self):
        self.assertEqual(classify_candidate_text("4111\u200b 1111 1111 1111").category, "payment_card")


def _sign(char):
    """The sign the filter reads for one character: any dash is "-", a fullwidth sign its plain one."""
    plain = unicodedata.normalize("NFKC", char)
    if plain in OTHER_DASHES + DASH_LOOKALIKES:
        return "-"
    return plain if len(plain) == 1 else char


def _is_number_sign(char):
    return char.isnumeric() and not char.isalpha()


def _is_uncased(char):
    return unicodedata.category(char) in ("Lo", "Lm")


def without_lone_dates(text):
    """text with "x" for each full date and h:mm(:ss) that has no other digit joined to it.

    Written apart from the filter's own pattern: it walks from the date to both sides, and a
    digit met before a letter, a comma, a semicolon or a line end keeps the date in. A letter
    without a capital form does not count, as it may be drawn as a dash."""
    plain = "".join(map(_sign, text))
    out, done = "", 0
    for match in re.finditer(r"(\d{1,2})([./-])(\d{1,2})\2(?:19|20)\d\d(?: {1,3}| ?- ?)\d:[0-5]\d(?::[0-5]\d)?", plain):
        stops = [
            next((char for char in side if char in ",;\n\r" or char.isalnum() and not _is_uncased(char)), "")
            for side in (reversed(plain[: match.start()]), plain[match.end() :])
        ]
        if 1 <= int(match[1]) <= 31 and 1 <= int(match[3]) <= 12 and not any(map(_is_number_sign, stops)):
            out += text[done : match.start()] + "x"
            done = match.end()
    return out + text[done:]


class BaseComparisonTests(unittest.TestCase):
    """What the filter refuses without the PK3MEMF1 rules stays refused, but for a lone date with a one-digit hour.

    The other side is this module with its two new rules taken out, not the old file: it refuses
    what the old file did and more, so a text stored now that the old file refused is seen here."""

    SEPARATORS = (
        " ", "-", ".", "/", "(", ")", "+", "_", ":", "|", ",", ";", "\n", "  ", " - ", " / ", " (", ") ", " +", " x ",
        "\t", "\x0b", "\x0c", "\x85", "\u2028", "*", "{", "}", "\u2022", "\U0001f4de",
        *OTHER_DASHES, *DASH_LOOKALIKES, *(f" {dash} " for dash in DASH_LOOKALIKES),
        *(dash + dropped for dash in "\u30fc\u02c9" for dropped in "\u2800\ufe0f\u0301"), "\u3161", " \u4e00 ",
    )  # fmt: skip

    def setUp(self):
        # "Without the new rules" is this module without the date rule and with the minus sign as the only
        # look-alike. The other PK3MEMF1 changes only refuse more, so nothing is missed by them.
        normalise, minus = memory_filter._normalise, frozenset("\u2212")
        self.without_new_rules = mock.patch.multiple(
            memory_filter,
            _DATE_ONE_DIGIT_HOUR=re.compile(r"()(?!)"),
            _normalise=lambda text, dashes=minus: normalise(text, minus),
        )

    def generated(self):
        for date, clock, digits in itertools.product(
            ("22.12.2026", "3-2-2026", "05/10/2026"), ("0:53", "9:05:32"), ("05", "212 34 567", "123 45 67", "0850 123 2026")
        ):
            for order in (*itertools.permutations((date, clock, digits)), (digits, date, clock, digits)):
                for sep in self.SEPARATORS:
                    yield sep.join(order)
                    if order.index(clock) == order.index(date) + 1:
                        yield sep.join(order).replace(date + sep + clock, f"{date} {clock}")

    def fixtures(self):
        samples = [sample for refused, stored in CASES.values() for sample in (*refused, *stored)]
        samples += [row[0] for row in REFUSED_SINCE_E5PROOF1]
        for table in (
            SEPARATED_PHONES, FOREIGN_PHONES, STILL_STORED, GROUPED_PHONES, JOINED_PHONES, WRITTEN_PHONES,
            NEAR_GROUPED_PHONES, MONTH_FIRST_KEYS, ONE_DIGIT_HOUR_PHONES, DASH_LOOKALIKE_PHONES,
            LETTER_DASH_PHONES, PHONES_AFTER_CLOCK,
        ):  # fmt: skip
            samples += table
        for sample in samples:
            yield from (sample, f"05.10.2026 9:30 {sample}", f"{sample} - 05.10.2026 9:30:15", f"05.10.2026 9:30, {sample}")
            for dash in DASH_LOOKALIKES if "-" in sample else "":
                yield sample.replace("-", dash)

    def leaks(self, samples):
        """(compared, lone dates stored, everything else stored that is refused without the new rules)"""
        calls = [(check, text) for text in dict.fromkeys(samples) for check in (classify_candidate_text, classify_subject_key)]
        stored = [(check, text) for check, text in calls if check(text).allowed]
        with self.without_new_rules:
            new = [(check, text) for check, text in stored if not check(text).allowed]
            other = [
                f"{check.__name__} {ascii(text)[:80]}"
                for check, text in new
                if without_lone_dates(text) == text or not check(without_lone_dates(text)).allowed
            ]
        return len(calls), len(new) - len(other), other

    def test_every_order_and_separator_refused_without_the_new_rules_stays_refused(self):
        compared, lone, other = self.leaks(self.generated())
        self.assertEqual(other[:5], [])
        self.assertGreater(compared, 10_000)
        self.assertGreater(lone, 50)

    def test_every_fixture_refused_without_the_new_rules_stays_refused(self):
        compared, lone, other = self.leaks(self.fixtures())
        self.assertEqual(other[:5], [])
        self.assertGreater(compared, 5_000)
        self.assertGreater(lone, 50)

    def test_the_comparison_sees_a_leak(self):
        # the date rule as PK3MEMF1 and PK3MEMF1FIX had it: cut anywhere, and cut after any letter
        anywhere = re.compile(r"()\b\d\d?[./-]\d\d?[./-]20\d\d \d:\d\d")
        for name, rule, planted in (
            ("_DATE_ONE_DIGIT_HOUR", anywhere, "05 3.2.2026 1:23"),
            (
                "_cut_lone_dates",
                lambda text: memory_filter._DATE_ONE_DIGIT_HOUR.sub(r"\1x", text),
                "532 123\u30fc\u280005.10.2026 9:30",
            ),
        ):
            with self.subTest(rule=name):
                self.assertEqual(self.leaks([planted])[2], [])
                with mock.patch.object(memory_filter, name, rule):
                    _, lone, other = self.leaks([planted, "05.10.2026 9:30"])
                self.assertTrue(any(ascii(planted) in line for line in other), other)
                self.assertGreater(lone, 0)
                self.assertFalse(any(ascii("05.10.2026 9:30") in line for line in other), other)


class FailClosedTests(unittest.TestCase):
    def test_too_long_is_refused(self):
        verdict = classify_candidate_text("a" * (MAX_CANDIDATE_CHARS + 1))
        self.assertEqual((verdict.allowed, verdict.category), (False, "too_long"))
        self.assertTrue(classify_candidate_text("a" * MAX_CANDIDATE_CHARS).allowed)

    def test_nfkc_expansion_cannot_bypass_the_length_cap(self):
        verdict = classify_candidate_text("ﷺ" * MAX_CANDIDATE_CHARS)  # 1 char -> 18 under NFKC
        self.assertEqual((verdict.allowed, verdict.category), (False, "too_long"))

    def test_exception_inside_filter_is_refused(self):
        with mock.patch.object(memory_filter, "_scan", side_effect=RuntimeError("boom")):
            verdict = classify_candidate_text("harmless note")
        self.assertEqual((verdict.allowed, verdict.category), (False, "filter_error"))

    def test_non_string_input_is_refused(self):
        for value in (None, b"bytes", 42):
            with self.subTest(value=value):
                verdict = classify_candidate_text(value)
                self.assertEqual((verdict.allowed, verdict.category), (False, "filter_error"))


class BoundedRuntimeTests(unittest.TestCase):
    ADVERSARIAL = (
        "a-" * 50_000,
        "0" * 100_000,
        "1 " * 50_000,
        "+1 " * 33_334,
        "mah " * 25_000,
        "data\\" * 20_000,
        "a://" * 25_000,
        "a://b:" * 16_667,
        "x=" * 50_000,
        "A1" * 50_000,
        "TR00 " * 20_000,
        "1 Abc " * 16_667,
        ".env " * 20_000,
        "şifre" * 20_000,
        "0532." * 20_000,
        "532 . " * 16_667,
        "+49/151/" * 12_500,
        "49-151-" * 14_286,
        "0049 151 " * 11_112,
        "0049-1-1-" * 11_112,
        "0850 123 " * 11_112,
        "05 32 123 " * 10_000,
        "90 212 345 67 " * 7_143,
        "0532 12 34 " * 9_091,
        "0 " * 50_000,
        "0 -- 5 -- " * 10_000,
        "Tel2:05 " * 12_500,
        "+45 -- " * 14_286,
        "00.00.00 " * 11_112,
        "05.10 250 " * 10_000,
        "05.10.2026 9:30 " * 6_250,
    )

    def test_scan_is_linear_on_100k_adversarial_strings(self):
        for text in self.ADVERSARIAL:
            with self.subTest(shape=text[:8]):
                self.assertGreaterEqual(len(text), 100_000)
                start = time.perf_counter()
                memory_filter._scan(text)
                self.assertLess(time.perf_counter() - start, 1.0)

    def test_joined_phone_pass_is_bounded_at_the_real_length_limit(self):
        # the 100k strings above are refused for their length before any pattern reads them
        for unit in ("0 ", "0 -- 25 -- ", "00.00.00 ", "+45 -- ", "Tel2:05 "):
            text = (unit * MAX_CANDIDATE_CHARS)[:MAX_CANDIDATE_CHARS]
            shape = mock.Mock(wraps=memory_filter._JOINED_SHAPE)
            with self.subTest(shape=unit), mock.patch.object(memory_filter, "_JOINED_SHAPE", shape):
                self.assertIsNone(memory_filter._scan(text).category)
                self.assertLessEqual(shape.fullmatch.call_count, 16 * len(text))
                self.assertGreater(shape.fullmatch.call_count, 0)

    def test_public_entry_refuses_100k_input_fast(self):
        start = time.perf_counter()
        verdict = classify_candidate_text("a-" * 50_000)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(verdict.category, "too_long")


if __name__ == "__main__":
    unittest.main()
