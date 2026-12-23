"""E1LOCAL1: jarvis.brain_local, the fixed answers without a model turn. Every clock value here is a constant."""
import ast
import builtins
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jarvis import brain_local as bl
from jarvis import router_tr

CORPUS = Path(__file__).resolve().parent / "fixtures" / "router_tr_corpus.jsonl"
TZ = 180


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


NOW = utc(2026, 12, 23, 11, 5, 59)  # 14:05 in Istanbul, a Wednesday
HELLO = "Merhaba! Nasıl yardımcı olabilirim?"


def ask(text, attachments=(), now=NOW, tz=TZ):
    return bl.answer(text, attachments, now, tz)


class Hostile:
    """Raises on every comparison and on str()."""

    def __eq__(self, other):
        raise RuntimeError("eq")

    __lt__ = __le__ = __gt__ = __ge__ = __bool__ = __len__ = __str__ = __eq__
    __hash__ = None


class NegativeTests(unittest.TestCase):
    def none(self, *texts):
        for text in texts:
            with self.subTest(text=text):
                self.assertIsNone(ask(text))

    def test_neg_greeting_plus_question_is_none(self):
        self.none("merhaba, nasılsın?", "merhaba saat kaç", "Selam! Bugün günlerden ne?", "günaydın hava nasıl",
                  "hey jarvis dosyayı aç", "teşekkürler, saat kaç?", "merhaba\nsaat kaç", "merhaba 你好")

    def test_neg_time_in_another_city_is_none(self):
        self.none("tokyoda saat kaç", "Tokyo'da saat kaç?", "New York'ta şu an saat kaç", "saat kaç londrada",
                  "berlinde bugün günlerden ne", "orada saat kaç")

    def test_neg_attachment_is_none(self):
        for text in ("saat kaç", "bugün günlerden ne", "merhaba", "teşekkürler"):
            with self.subTest(text=text):
                self.assertIsNotNone(ask(text))
                self.assertIsNone(ask(text, attachments=("a1",)))

    def test_neg_attachment_wrong_type_is_none(self):
        for value in (None, False, 0, "", [], {}, frozenset(), Hostile()):
            with self.subTest(kind=type(value).__name__):
                self.assertIsNone(ask("merhaba", attachments=value))

    def test_neg_l0_action_is_none(self):
        actions = [*router_tr._L0_ACTION, "jarvis kapat", "iptal lütfen", "Durdur!"]
        for text in actions:
            with self.subTest(text=text):
                self.assertEqual(router_tr.route(text).lane, "L0")
                self.assertIsNone(ask(text))

    def test_neg_router_error_is_none(self):
        for name in ("route", "normalize"):
            for error in (RuntimeError("private text"), RecursionError(), ValueError()):
                with self.subTest(name=name, error=type(error).__name__), \
                        mock.patch.object(router_tr, name, side_effect=error):
                    self.assertIsNone(ask("saat kaç"))
                    self.assertIsNone(ask("merhaba"))
        for odd in (None, "L0", ("L0", "time.now")):
            with self.subTest(odd=odd), mock.patch.object(router_tr, "route", return_value=odd):
                self.assertIsNone(ask("saat kaç"))

    def test_neg_router_disagrees_is_none(self):
        for lane, intent in (("L1", "time.now"), ("L2", "time.now"), ("L0", "date.today"), ("L0", "cancel")):
            with self.subTest(lane=lane, intent=intent), mock.patch.object(
                    router_tr, "route", return_value=router_tr.Route(lane, intent, 0.95, "x")):
                self.assertIsNone(ask("saat kaç"))

    def test_neg_points_back_or_consents_is_none(self):
        # router_tr calls these L0 too, but the right answer hangs on the talk before them
        for text in ("hangi gün", "ne gün", "tarih ne", "tarih", "saat", "saat ne", "saati söyler misin",
                     "tarihi söyler misin", "peki saat kaç", "saat oldu mu", "tamam teşekkürler", "evet sağol"):
            with self.subTest(text=text):
                self.assertEqual(router_tr.route(text).lane, "L0")
                self.assertIsNone(ask(text))

    def test_neg_eyvallah_is_none(self):
        # it also means "all right, so be it": a yes to a question of JARVIS
        self.none("Eyvallah.", "eyvallah", "Eyvallah, jarvis", "EYVALLAH", "jarvis eyvallah", "eyvallah!",
                  "eyvallah \U0001f64f", "eyvallah teşekkürler", "sağol eyvallah", "tamam eyvallah")
        self.assertEqual(router_tr.route("eyvallah")[:2], ("L0", "thanks"))  # only the closed list keeps it out

    def test_neg_other_text_is_none(self):
        self.none("", "   ", "?!", "jarvis", "lütfen", "yarın günlerden ne", "dün ayın kaçıydı", "saat kaçta",
                  "saat kaç değil", "saati ayarla", "saat 5", "toplantı saat kaçta", "teşekkür etme", "hello")

    def test_neg_unlisted_text_stops_before_the_router(self):
        with mock.patch.object(router_tr, "route") as route:
            self.none("yarın günlerden ne", "tokyoda saat kaç", "")
        route.assert_not_called()

    def test_neg_symbol_beside_a_question_is_none(self):
        # router_tr.normalize drops all of these, so only the raw text shows that something else is asked
        self.none("\U0001f1ef\U0001f1f5 saat kaç?", "saat kaç \U0001f1ef\U0001f1f5", "saat kaç \U0001f1fa\U0001f1f8",
                  "Saat kaç \u20ba?", "saat kaç $", "saat kaç \u20ac", "saat kaç \U0001f5fc", "saat kaç \u2708\U0001f5fd",
                  "saat kaç \u2708\ufe0f", "saat kaç +", "saat kaç @", "saat kaç %", "saat kaç / ", "saat kaç (?)",
                  "saat_kaç", "saat kaç \u2192", "saat kaç\u200d", "saat kaç\u20e3", "saat kaç\x00", "saat\u2028kaç",
                  "saat\nkaç", "\uff53aat kaç", "saat kaç\u0336", "bugün günlerden ne \U0001f1ef\U0001f1f5",
                  "saat kaç \U0001f642", "bugün günlerden ne \U0001f64f")  # a friendly emoji ends no question either

    def test_neg_symbol_beside_thanks_or_greeting_is_none(self):
        self.none("teşekkürler \U0001f44e", "teşekkürler \U0001f44d", "merhaba \U0001f1ef\U0001f1f5", "merhaba $",
                  "sağol \U0001f621", "\U0001f642 merhaba", "merhaba \U0001f642 jarvis", "merhaba \U0001f642?",
                  "teşekkürler \U0001f642\U0001f44e", "teşekkürler \U0001f44e\U0001f642", "\U0001f642", "merhaba \ufe0f",
                  "teşekkürler \u2764\ufe0f\u200d\U0001f525", "merhaba \U0001f44b saat kaç")

    def test_neg_filler_beside_thanks_or_greeting_is_none(self):
        self.none("Teşekkürler. Şimdi?", "teşekkürler, acaba?", "merhaba, bana?", "şimdi teşekkürler",
                  "acaba merhaba", "sağol, lütfen", "Lütfen! Merhaba", "günaydın hey", "hey jarvis, şimdi?",
                  "iyi akşamlar jarvis, acaba", "Tesekkurler. Simdi?", "TEŞEKKÜRLER ŞİMDİ")

    def test_neg_other_turkish_word_is_none(self):
        # router_tr.normalize makes a listed phrase of each of these
        self.none("Saat kaç öldü?", "saat kaç ölmüş", "Saat kaç? Öldü!", "SAAT KAÇ ÖLDÜ", "saat kaç o\u0308ldu\u0308",
                  "Çök! Teşekkürler.", "çök sağol", "saat kâç", "şu ân saat kaç", "saat kaçtir", "bugün ayin kaçı",
                  "bugün hangi gun", "güle gule", "iyı geceler", "mêrhaba", "selâm")

    def test_neg_apostrophe_inside_a_word_is_none(self):
        self.none("Gül'e, Gül'e!", "Güle, gül'e", "gul'e gul'e", "Gül\u2019e Gül\u2019e", "saat ka'ç", "sa'at kaç",
                  "mer'haba", "sağ'ol", "teşekkür'ler", "jarvis'e merhaba", "saat kaç jar'vis")

    def test_neg_punctuation_inside_a_word_is_none(self):
        self.none("saat,kaç", "saat-kaç", "sağ-ol", "mer.haba", "saat kaç?lütfen", "merhaba!jarvis")

    def test_neg_mixed_spelling_is_none(self):
        self.none("saat kac lütfen", "saat kaç lutfen", "su an saat kaç", "çok tesekkurler", "cok teşekkürler",
                  "bugun günlerden ne", "gunaydın", "IYI AKŞAMLAR", "simdi saat kaç", "şimdi saat kac")

    def test_neg_stray_combining_mark_is_none(self):
        self.none("\u0307merhaba", "\u0327saat kaç", "saat \u0327kaç", "mer\u0307haba", "merhaba\u0308",
                  "saat kaç\u0327", "saat kac\u0327\u0327", "merhaba \u0307", "teşekkürler!\u0306")

    def test_neg_compatible_character_is_none(self):
        # NFC alone would turn these into "K" and ";"
        self.none("saat \u212aaç", "saat kaç\u037e")

    def test_neg_army_short_name_with_question_mark_is_none(self):
        self.none("TSK?", "tsk ?", "Tsk?!", "?tsk", "tsk, jarvis?", "Jarvis? TSK")
        for text in ("tsk", "TSK!", "tşk", "tsk jarvis"):
            with self.subTest(text=text):
                self.assertEqual(ask(text), "Rica ederim!")

    def test_neg_name_twice_beside_a_greeting_is_none(self):
        self.none("jarvis hey jarvis", "hey jarvis jarvis", "jarvis merhaba jarvis")

    def test_neg_text_wrong_type_is_none(self):
        class Text(str):
            pass

        for value in (None, 5, True, b"merhaba", ["merhaba"], Text("merhaba"), Hostile()):
            with self.subTest(kind=type(value).__name__):
                self.assertIsNone(ask(value))

    def test_neg_long_text_is_none(self):
        self.assertEqual(ask("merhaba".ljust(bl.MAX_TEXT)), HELLO)
        with mock.patch.object(router_tr, "normalize", side_effect=AssertionError("read")) as read:
            self.assertIsNone(ask("merhaba".ljust(bl.MAX_TEXT + 1)))
        read.assert_not_called()

    def test_neg_bad_clock_is_none(self):
        class Number(float):
            pass

        bad = (None, True, "1", 0, -1, 5000.5, bl._MIN_TS - 1, bl._MAX_TS + 1, 10 ** 400, float("nan"),
               float("inf"), float("-inf"), NOW * 1000, Number(NOW), datetime(2026, 12, 23), Hostile())
        for value in bad:
            for text in ("saat kaç", "bugün günlerden ne"):
                with self.subTest(kind=type(value).__name__, text=text):
                    self.assertIsNone(ask(text, now=value))

    def test_neg_bad_zone_is_none(self):
        for value in (None, True, 180.0, "180", -721, 841, 10800, Hostile()):
            with self.subTest(kind=type(value).__name__):
                self.assertIsNone(ask("saat kaç", tz=value))


class AnswerTests(unittest.TestCase):
    def test_time_and_date_use_given_clock(self):
        self.assertEqual(ask("saat kaç"), "Saat 14:05.")
        self.assertEqual(ask("saat kaç", tz=0), "Saat 11:05.")
        self.assertEqual(ask("saat kaç", now=int(utc(2027, 1, 2, 6, 7)), tz=-90), "Saat 04:37.")
        self.assertEqual(ask("bugün günlerden ne"), "Bugün 23 Aralık 2026, Çarşamba.")
        late = utc(2026, 12, 31, 22, 30)  # past midnight, and in the next year, only in the given zone
        self.assertEqual(ask("bugünün tarihi ne", now=late), "Bugün 1 Ocak 2027, Cuma.")
        self.assertEqual(ask("bugünün tarihi ne", now=late, tz=0), "Bugün 31 Aralık 2026, Perşembe.")

    def test_zone_and_clock_edges_are_answered(self):
        self.assertEqual(ask("saat kaç", now=bl._MIN_TS, tz=-720), "Saat 12:00.")
        self.assertEqual(ask("saat kaç", now=bl._MAX_TS, tz=840), "Saat 14:00.")

    def test_every_day_and_month_name(self):
        days = [ask("bugün günlerden ne", now=utc(2026, 6, d, 9)).split(", ")[1] for d in range(1, 8)]
        self.assertEqual(days, ["Pazartesi.", "Salı.", "Çarşamba.", "Perşembe.", "Cuma.", "Cumartesi.", "Pazar."])
        months = [ask("bugün ayın kaçı", now=utc(2026, m, 15, 9)).split()[2] for m in range(1, 13)]
        self.assertEqual(months, ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos",
                                  "Eylül", "Ekim", "Kasım", "Aralık"])

    def test_greeting_and_thanks(self):
        for text, reply in (("merhaba", HELLO), ("Selam Jarvis!", HELLO), ("hey jarvis", HELLO),
                            ("GÜNAYDIN JARVIS", "Günaydın! Nasıl yardımcı olabilirim?"),
                            ("selamün aleyküm", "Aleyküm selam! Nasıl yardımcı olabilirim?"),
                            ("iyi akşamlar", "İyi akşamlar!"), ("iyi geceler", "İyi geceler!"),
                            ("görüşürüz", "Görüşürüz!"), ("hoşça kal", "Görüşürüz!"),
                            ("teşekkürler", "Rica ederim!"), ("Teşekkür ederim.", "Rica ederim!"),
                            ("sağ ol jarvis", "Rica ederim!")):
            with self.subTest(text=text):
                self.assertEqual(ask(text), reply)
                self.assertEqual(ask(text, now=None, tz=None), reply)  # these need no clock

    def test_friendly_emoji_may_end_a_greeting_or_thanks(self):
        for text, reply in (("merhaba \U0001f44b", HELLO), ("Selam Jarvis! \U0001f642\U0001f60a ", HELLO),
                            ("teşekkürler\U0001f64f", "Rica ederim!"), ("sağ ol \u2764\ufe0f", "Rica ederim!"),
                            ("teşekkür ederim \u263a", "Rica ederim!"), ("Jarvis, teşekkürler!", "Rica ederim!")):
            with self.subTest(text=text):
                self.assertEqual(ask(text), reply)

    def test_filler_beside_the_time_question_is_answered(self):
        for text in ("şimdi saat kaç", "saat kaç acaba?", "bana saat kaç", "Hey Jarvis, saat kaç; lütfen!",
                     "'saat kaç'", "\u2019saat kaç\u2019 -"):
            with self.subTest(text=text):
                self.assertEqual(ask(text), "Saat 14:05.")

    def test_case_punctuation_and_accents(self):
        for text in ("Saat kaç?", "SAAT KAÇ", "saat kac", "  saat   kaç ", "Jarvis, saat kaç oldu?",
                     "saat kaç lütfen", "saat... kaç...", "şu an saat kaç", "saat kac\u0327", "SAAT KAC OLDU",
                     "simdi saat kac lutfen", "JARVIS, SAAT KAÇ", "Saat kaç? Bana?"):
            with self.subTest(text=text):
                self.assertEqual(ask(text), "Saat 14:05.")
        for text in ("İYİ AKŞAMLAR", "I\u0307yi aks\u0327amlar", "IYI AKSAMLAR", "Iyi aksamlar", "JARVIS, İYİ AKŞAMLAR"):
            with self.subTest(text=text):
                self.assertEqual(ask(text), "İyi akşamlar!")

    def test_every_listed_phrase_is_answered(self):
        for phrase, (intent, _reply) in bl._PHRASES.items():
            plain = router_tr.normalize(phrase)
            with self.subTest(phrase=phrase):
                self.assertEqual(plain, bl._ascii(phrase))
                self.assertEqual(bl._FORMS[True][0][plain], bl._PHRASES[phrase])
                self.assertEqual(router_tr.route(phrase)[:2], ("L0", intent))
                self.assertIsNotNone(ask(phrase))
                self.assertEqual(ask(plain), ask(phrase))

    def test_router_corpus(self):
        """The router's own examples: an answer only ever comes for a row of the same read-only intent."""
        starts = {"time.now": ("Saat ",), "date.today": ("Bugün ",), "thanks": ("Rica ederim!",),
                  "greet": ("Merhaba!", "Günaydın!", "Tünaydın!", "İyi ", "Aleyküm selam!", "Görüşürüz!")}
        seen = set()
        for line in CORPUS.read_text(encoding="utf-8").splitlines():
            row = json.loads(line) if line.strip() else {}
            got = ask(row.get("text"))
            if got is not None:
                with self.subTest(text=row["text"]):
                    self.assertEqual(row["lane"], "L0")
                    self.assertTrue(got.startswith(starts[row["intent"]]), got)
                    seen.add(row["intent"])
        self.assertEqual(seen, set(starts))

    def test_module_is_pure(self):
        tree = ast.parse(Path(bl.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(names, {"__future__", "math", "unicodedata", "datetime", "jarvis"})
        attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(attributes & {"now", "today", "utcnow", "fromtimestamp"})
        self.assertEqual(self.other_builtins(tree), set())

    @staticmethod
    def other_builtins(tree):
        """The builtins named in tree beyond a closed list of harmless ones: print and open, but eval too."""
        harmless = {"str", "int", "float", "tuple", "dict", "frozenset", "len", "map", "type", "Exception"}
        return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and hasattr(builtins, n.id)} - harmless

    def test_neg_impure_builtin_is_seen(self):
        source = Path(bl.__file__).read_text(encoding="utf-8")
        for name in ("print", "open", "input", "eval", "exec", "__import__", "getattr"):
            for line in (f"{name}('x')", f"f = {name}"):
                with self.subTest(line=line):
                    self.assertEqual(self.other_builtins(ast.parse(f"{source}\n{line}\n")), {name})


if __name__ == "__main__":
    unittest.main()
