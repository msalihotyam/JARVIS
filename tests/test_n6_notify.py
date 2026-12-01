import itertools
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from jarvis import n6_notify
from jarvis.n6_notify import AskRefused, Event, Route, StateError, evening_summary, flush, submit
from jarvis.notify import NotificationCore
from tests.adversarial import HOSTILE_NUMBERS, each

DAY1 = datetime(2026, 11, 8, 10, 0, tzinfo=timezone.utc)
DAY1_LATE = datetime(2026, 11, 8, 20, 59, tzinfo=timezone.utc)  # 23:59 Istanbul
DAY2 = datetime(2026, 11, 8, 21, 0, tzinfo=timezone.utc)  # 00:00 Istanbul, next day
NIGHT_0300 = datetime(2026, 11, 9, 0, 0, tzinfo=timezone.utc)  # 03:00 Istanbul (conveyor NIGHT_HOURS)
MORNING_0800 = datetime(2026, 11, 9, 5, 0, tzinfo=timezone.utc)  # 08:00 Istanbul, night over


class Ledger:
    """Fake work-event ledger: writes persist, so NotificationCore dedupe is real."""

    def __init__(self):
        self.events = []

    def read(self, run_id):
        return [e for e in self.events if e.run_id == run_id]

    def write(self, event, *, idempotency_key, severity):
        self.events.append(event)
        return True


def ask(key, rec="evet, devam et"):
    return Event("ask", key, f"soru {key}", rec)


class N6NotifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "notify.json"
        patcher = mock.patch.object(sqlite3, "connect", side_effect=AssertionError("db opened"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ledger = Ledger()
        self.core = NotificationCore(self.ledger.write, self.ledger.read)
        self.seq = itertools.count(1)
        self.sent = []

    def flush(self, at=DAY1, send=None):
        return flush(self.path, core=self.core, run_id="run-1", next_seq=lambda: next(self.seq),
                     at=at, send=send or self.sent.append)

    def test_neg_orchestrator_item_never_reaches_phone(self):
        for kind in ("attention", "lane_blocked", "rule_miss", "something_new", ""):
            self.assertIs(submit(self.path, Event(kind, "k", "lane N6-9 blocked")), Route.ORCHESTRATOR)
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.events, [])

    def test_neg_fifth_ask_in_a_day_is_held_for_next_batch(self):
        for i in range(5):
            submit(self.path, ask(f"q{i}"))
        first = self.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([f"soru q{i}" in first for i in range(5)], [True] * 4 + [False])
        submit(self.path, ask("q5"))
        self.assertIsNone(self.flush(at=DAY1_LATE))
        self.assertEqual(len(self.sent), 1)
        second = self.flush(at=DAY2)
        self.assertIn("soru q4", second)
        self.assertIn("soru q5", second)
        self.assertEqual(len(self.sent), 2)

    def test_neg_ask_without_recommendation_refused(self):
        for rec in ("", "   ", "\n\t", "https://example.com/do-it"):
            with self.assertRaises(AskRefused):
                submit(self.path, Event("ask", "q", "soru", rec))
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, [])

    def test_neg_duplicate_event_pages_once(self):
        urgent = Event("urgent", "budget", "kota bitti")
        submit(self.path, urgent)
        submit(self.path, urgent)
        self.assertEqual(self.flush(), "kota bitti")
        submit(self.path, urgent)
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, ["kota bitti"])
        self.assertEqual(len(self.ledger.events), 1)

    def test_job_finished_goes_as_one_message(self):
        for i in range(6):
            submit(self.path, Event("slice_started", f"s{i}", f"dilim {i} basladi"))
        submit(self.path, Event("job_finished", "job-1", "is bitti: 6 dilim"))
        submit(self.path, Event("urgent", "u1", "acil: disk dolu"))
        text = self.flush()
        self.assertEqual(self.sent, [text])
        self.assertIn("is bitti: 6 dilim", text)
        self.assertIn("acil: disk dolu", text)
        self.assertNotIn("dilim 0", text)
        summaries = []
        parts = evening_summary(self.path, summaries.append)
        self.assertEqual(summaries, parts)
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].count("basladi"), 6)
        self.assertEqual(evening_summary(self.path, summaries.append), [])
        self.assertEqual(len(self.sent), 1)

    def test_neg_tests_never_open_the_database(self):
        src = Path(n6_notify.__file__).read_text(encoding="utf-8")
        self.assertNotIn("sqlite3", src)
        self.assertNotIn("jarvis.db", src)
        submit(self.path, Event("urgent", "u", "x"))
        self.flush()  # sqlite3.connect is patched to raise in setUp

    def test_neg_malformed_state_fails_closed(self):
        good = {"version": 1, "pending": [], "daily": [], "ask_day": "", "asks": 0, "outbox": "",
                "outbox_asks": 0}
        sent_day = {**good, "ask_day": "2026-11-08", "asks": 1, "outbox": "x"}
        bad_states = [
            json.dumps({**good, "ask_day": "garbage"}), json.dumps({**good, "asks": 3}),
            json.dumps({**good, "outbox": "bak https://evil.example/x"}),
            json.dumps({**good, "outbox": "a\n\nb"}), json.dumps({**good, "daily": ["a\x1bb"]}),
            json.dumps({**good, "outbox_asks": 1}), json.dumps({**sent_day, "outbox_asks": 2}),
            "", "{", "[]", json.dumps({**good, "asks": True}), json.dumps({**good, "asks": -1}),
            json.dumps({**good, "asks": "0"}), json.dumps({**good, "version": 2}),
            json.dumps({**good, "extra": 1}), json.dumps({**good, "daily": [1]}),
            json.dumps({**good, "pending": [{"kind": "attention", "key": "k", "text": "t",
                                             "recommendation": ""}]}),
            json.dumps({**good, "pending": [{"kind": "ask", "key": "k", "text": "t",
                                             "recommendation": " "}]}),
        ]
        for raw in bad_states:
            self.path.write_text(raw, encoding="utf-8")
            with self.subTest(raw=raw):
                with self.assertRaises(StateError):
                    self.flush()
                with self.assertRaises(StateError):
                    submit(self.path, Event("urgent", "u", "x"))
                self.assertEqual(self.path.read_text(encoding="utf-8"), raw)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.events, [])

    def test_neg_links_and_control_characters_never_reach_the_page(self):
        submit(self.path, Event("urgent", "u", "bak https://evil.example/x\x1b[31m ve www.a.io‮"
                                                " ile evil.com/y hxxp\x00://z.net пример.рф/x"
                                                " x_evil.com/p 192.168.1.1/admin evil。com"
                                                " ｅｖｉｌ．ｃｏｍ"))
        text = self.flush()
        for bad in ("http", "://", "www", "evil", ".io", ".net", "\x1b", "‮", "\x00", "рф",
                    "192", "admin", "com"):
            self.assertNotIn(bad, text)
        self.assertIn("bak", text)

    def test_neg_overflow_waits_for_next_page_without_loss(self):
        for i in range(10):
            submit(self.path, Event("urgent", f"u{i}", f"{i}" + "x" * 300))
        while self.flush():
            pass
        self.assertTrue(all(len(t) <= n6_notify.MAX_CHARS for t in self.sent))
        lines = [line for t in self.sent for line in t.split("\n")]
        self.assertEqual(sorted(line[0] for line in lines), [str(i) for i in range(10)])
        self.assertEqual(len(self.ledger.events), 10)

    def test_neg_unsent_asks_count_after_day_rollover(self):
        def boom(_text):
            raise OSError("telegram down")

        for i in range(4):
            submit(self.path, ask(f"q{i}"))
        with self.assertRaises(OSError):
            self.flush(at=DAY1_LATE, send=boom)
        submit(self.path, ask("q4"))
        text = self.flush(at=DAY2)
        self.assertIn("soru q3", text)
        self.assertNotIn("soru q4", text)

    def test_neg_clock_going_back_does_not_reset_the_cap(self):
        for i in range(5):
            submit(self.path, ask(f"q{i}"))
        self.assertNotIn("soru q4", self.flush(at=DAY2))
        self.assertIsNone(self.flush(at=DAY1))
        self.assertEqual(len(self.sent), 1)

    def test_neg_daily_replay_and_non_str_fields(self):
        submit(self.path, Event("status", "s", "durum iyi"))
        submit(self.path, Event("status", "s", "durum iyi"))
        self.assertEqual(evening_summary(self.path, lambda _t: None), ["durum iyi"])
        for bad in (Event("urgent", "k", 5), Event("ask", "k", "t", None), Event(1, "k", "t")):
            with self.assertRaises(ValueError):
                submit(self.path, bad)
        self.assertIsNone(self.flush())

    def daily_items(self, n):
        items = [f"N6-{i:03d} dilimi kabul edildi, testler yeşil" for i in range(n)]
        for i, text in enumerate(items):
            submit(self.path, Event("slice_accepted" if i % 2 else "slice_started", f"s{i}", text))
        return items

    def state_daily(self):
        return json.loads(self.path.read_text(encoding="utf-8"))["daily"]

    def body_lines(self, parts, total=None):
        """Item lines of delivered parts; checks each numbered header (total = parts in the run)."""
        total = total or len(parts)
        lines = []
        for k, text in enumerate(parts, 1):
            got = text.split("\n")
            if total > 1:
                self.assertEqual(got.pop(0), f"Akşam özeti {k}/{total}")
            lines += got
        return lines

    def test_neg_daily_over_max_chars_is_never_dropped(self):
        for n in (60, 600):
            with self.subTest(n=n):
                self.path.unlink(missing_ok=True)
                items = self.daily_items(n)
                delivered = []
                parts = evening_summary(self.path, delivered.append)
                self.assertEqual(delivered, parts)
                self.assertGreater(len(parts), 1)
                self.assertTrue(all(len(t) <= n6_notify.MAX_CHARS for t in parts))
                self.assertEqual(self.body_lines(parts), items)  # each once, in order
                self.assertEqual(self.state_daily(), [])
                self.assertEqual(evening_summary(self.path, delivered.append), [])

    def test_neg_failed_delivery_keeps_every_undelivered_item(self):
        for n in (60, 600):
            with self.subTest(n=n):
                self.path.unlink(missing_ok=True)
                items = self.daily_items(n)
                delivered = []

                def deliver(text, delivered=delivered):
                    if len(delivered) == 1:
                        raise OSError("mail down")
                    delivered.append(text)

                with self.assertRaises(OSError):
                    evening_summary(self.path, deliver)
                total = int(delivered[0].split("\n")[0].rsplit("/", 1)[1])
                self.assertGreater(total, 1)
                first = self.body_lines(delivered, total)
                self.assertTrue(first)
                self.assertEqual(first + self.state_daily(), items)  # delivered or kept, never both
                rest = evening_summary(self.path, delivered.append)
                self.assertEqual(first + self.body_lines(rest), items)
                self.assertEqual(self.state_daily(), [])

    def test_neg_daily_item_longer_than_a_message_is_clipped_not_dropped(self):
        submit(self.path, Event("status", "a", "kısa önce"))
        submit(self.path, Event("status", "b", "uzun " + "x" * 5000))
        submit(self.path, Event("status", "c", "kısa sonra"))
        parts = evening_summary(self.path, lambda _t: None)
        self.assertTrue(all(len(t) <= n6_notify.MAX_CHARS for t in parts))
        lines = self.body_lines(parts)
        self.assertEqual(len(lines), 3)
        self.assertEqual((lines[0], lines[2]), ("kısa önce", "kısa sonra"))
        self.assertTrue(lines[1].startswith("uzun xxx") and lines[1].endswith("..."))
        self.assertEqual(self.state_daily(), [])

    def test_neg_send_error_is_resent_once_without_duplicate(self):
        def boom(_text):
            raise OSError("telegram down")

        submit(self.path, Event("job_finished", "j", "is bitti"))
        with self.assertRaises(OSError):
            self.flush(send=boom)
        self.assertEqual(self.flush(), "is bitti")
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, ["is bitti"])
        self.assertEqual(len(self.ledger.events), 1)

    def test_neg_ledger_error_keeps_the_item_pending(self):
        submit(self.path, Event("urgent", "u", "acil"))
        with mock.patch.object(self.core, "notify", side_effect=RuntimeError("ledger")):
            with self.assertRaises(RuntimeError):
                self.flush()
        self.assertEqual(self.flush(), "acil")

    def test_neg_naive_time_refused(self):
        with self.assertRaises(ValueError):
            self.flush(at=datetime(2026, 11, 8, 10, 0))
        self.assertEqual(self.sent, [])

    def test_g18_breaker_and_api_down_page_at_night_routine_waits(self):
        for kind in ("breaker_open", "api_down"):
            self.assertIs(submit(self.path, Event(kind, kind, f"{kind} alarm")), Route.SALIH)
        self.assertIs(submit(self.path, Event("slice_started", "s", "rutin dilim")), Route.DAILY)
        submit(self.path, ask("gece"))
        submit(self.path, Event("job_finished", "j1", "iş bitti"))
        page = self.flush(at=NIGHT_0300)
        self.assertEqual(page, "breaker_open alarm\napi_down alarm")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.ledger.events), 2)
        self.assertEqual(self.flush(at=MORNING_0800), "soru gece | Öneri: evet, devam et\niş bitti")
        self.assertEqual(len(self.ledger.events), 4)

    def test_neg_g18fix_ask_and_job_finished_at_0300_wait_for_morning(self):
        submit(self.path, ask("q1"))
        submit(self.path, Event("job_finished", "j1", "iş bitti"))
        self.assertIsNone(self.flush(at=NIGHT_0300))
        self.assertEqual((self.sent, self.ledger.events), ([], []))
        self.assertEqual([e.key for e in n6_notify._load(self.path).pending], ["q1", "j1"])
        self.assertEqual(self.flush(at=MORNING_0800), "soru q1 | Öneri: evet, devam et\niş bitti")

    def test_neg_g18fix_every_non_exempt_salih_kind_waits_at_night(self):
        kinds = [k for k in n6_notify._SALIH_POINTS if k not in n6_notify.NIGHT_KINDS]
        self.assertEqual(set(kinds), {"ask", "job_finished", "urgent", "needs_input",
                                      "slice_failed_after_cap"})
        for kind in kinds:
            submit(self.path, ask("a") if kind == "ask" else Event(kind, "k", f"{kind} metni"))
        self.assertIsNone(self.flush(at=NIGHT_0300))
        self.assertEqual(self.ledger.events, [])
        self.assertEqual(self.flush(at=MORNING_0800).count("\n"), len(kinds) - 1)

    def test_neg_g18fix_night_boundaries(self):
        cases = [(datetime(2026, 11, 8, 22, 59, tzinfo=timezone.utc), True),  # 01:59 Istanbul
                 (datetime(2026, 11, 8, 23, 0, tzinfo=timezone.utc), False),  # 02:00
                 (datetime(2026, 11, 9, 4, 59, tzinfo=timezone.utc), False),  # 07:59
                 (MORNING_0800, True),
                 (datetime(2026, 11, 9, 3, 0, tzinfo=timezone(timedelta(hours=3))), False),
                 (datetime(2026, 11, 9, 3, 0, tzinfo=timezone.utc), False)]  # 06:00 Istanbul
        for i, (at, pages) in enumerate(cases):
            with self.subTest(at=at.isoformat()):
                submit(self.path, Event("job_finished", f"j{i}", f"iş {i}"))
                self.assertEqual(self.flush(at=at) is not None, pages)
                if not pages:  # clear the held item so the next case starts empty
                    self.assertEqual(self.flush(at=MORNING_0800), f"iş {i}")

    def test_neg_g18fix_ask_held_at_night_spends_no_cap(self):
        for i in range(n6_notify.ASKS_PER_DAY):
            submit(self.path, ask(f"q{i}"))
        self.assertIsNone(self.flush(at=NIGHT_0300))
        self.assertEqual(n6_notify._load(self.path).asks, 0)
        page = self.flush(at=MORNING_0800)
        self.assertEqual(page.count("soru q"), n6_notify.ASKS_PER_DAY)

    def test_neg_g18_breaker_replay_pages_once(self):
        for _ in range(2):
            submit(self.path, Event("breaker_open", "b1", "breaker açık"))
            self.flush(at=NIGHT_0300)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.ledger.events), 1)

    def test_neg_g18_breaker_with_bad_key_refused_and_not_paged(self):
        def check(value):
            with self.assertRaises(ValueError):
                submit(self.path, Event("breaker_open", value, "breaker açık"))
        each(self, [v for v in HOSTILE_NUMBERS if not isinstance(v, str)], check)
        self.assertIsNone(self.flush(at=NIGHT_0300))
        self.assertEqual(self.sent, [])


class N6ScreenTests(N6NotifyTests.__base__):
    """DORAGATE1 / GAP 5: flush screens every line; synthetic deny list, no real words."""

    WORD = "zqxvkmark"  # synthetic, not a real deny word

    def setUp(self):
        N6NotifyTests.setUp(self)
        self.deny = self.path.parent / "deny.json"
        self.deny.write_text(json.dumps({"version": 1, "shapes": [], "words": [self.WORD]}),
                             encoding="utf-8")
        patcher = mock.patch.object(n6_notify.dora_screen, "DENY_PATH", self.deny)
        patcher.start()
        self.addCleanup(patcher.stop)

    flush = N6NotifyTests.flush

    OLD_KEYS = {"version", "pending", "daily", "ask_day", "asks", "outbox", "outbox_asks"}

    def state(self):
        return json.loads(self.path.read_text("utf-8"))

    @property
    def sidecar(self):
        return self.path.with_name(self.path.name + ".refused")

    def counts(self):
        return json.loads(self.sidecar.read_text("utf-8"))

    def set_words(self, *words):
        self.deny.write_text(json.dumps({"version": 1, "shapes": [], "words": list(words)}),
                             encoding="utf-8")

    def test_neg_deny_hit_never_sent_and_counted(self):
        submit(self.path, Event("urgent", "a", f"kota {self.WORD.upper()} bitti"))
        submit(self.path, Event("urgent", "b", "kota bitti"))
        self.assertEqual(self.flush(), "kota bitti")
        self.assertEqual(self.sent, ["kota bitti"])
        self.assertEqual(len(self.ledger.events), 1)  # the refused item made no ledger point
        state = self.state()
        self.assertEqual(self.counts(), {"deny": 1})
        self.assertEqual(set(state), self.OLD_KEYS)  # 00f3a20 reader needs exactly these keys
        self.assertEqual(state["pending"], [])  # dropped, not retried
        self.assertNotIn(self.WORD, self.path.read_text("utf-8").lower())

    def test_neg_secret_never_sent(self):
        token = "gh" + "p_" + "Z9y8" * 9
        submit(self.path, Event("urgent", "a", f"token {token}"))
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.events, [])
        self.assertEqual(self.counts(), {"secret": 1})

    def test_neg_unsent_outbox_hit_is_dropped(self):
        submit(self.path, Event("status", "a", "not"))  # a valid state with an empty outbox
        state = self.state()
        state["outbox"] = f"kota {self.WORD}"
        self.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertIsNone(self.flush())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.counts(), {"deny": 1})

    def test_neg_join_of_clean_lines_refused(self):  # CDX-DORAGATE1 F1: screen the sent text
        self.set_words(self.WORD, "plimb")
        submit(self.path, Event("urgent", "a", "Pli"))
        submit(self.path, Event("urgent", "b", "mb"))
        self.assertEqual(self.flush(), "Pli")  # the joined text would spell the deny word
        self.assertEqual(self.flush(at=DAY2), "mb")  # deferred, sent on its own, never joined
        submit(self.path, Event("urgent", "c", "API_" + "KEY="))
        submit(self.path, Event("urgent", "d", "x" * 40))
        self.assertEqual(self.flush(at=DAY2), "API_" + "KEY=")
        self.assertEqual(self.flush(at=DAY2), "x" * 40)  # the deferred item is delivered
        self.assertEqual(self.sent, ["Pli", "mb", "API_" + "KEY=", "x" * 40])
        for text in self.sent:
            self.assertTrue(n6_notify.dora_screen.screen(text)[0], text)

    def test_neg_join_with_unsent_outbox_refused(self):
        self.set_words(self.WORD, "plimb")
        submit(self.path, Event("status", "a", "not"))
        state = self.state()
        state["outbox"] = "Pli"
        self.path.write_text(json.dumps(state), encoding="utf-8")
        submit(self.path, Event("urgent", "b", "mb"))
        self.assertEqual(self.flush(), "Pli")
        self.assertNotIn("mb", self.sent[0])
        self.assertEqual(self.flush(), "mb")  # delivered later, on its own
        self.assertEqual(self.state()["pending"], [])

    def test_neg_empty_list_sends_nothing(self):  # CDX-DORAGATE1 F2
        submit(self.path, Event("urgent", "a", "kota bitti"))
        before = self.path.read_text("utf-8")
        self.set_words()
        with self.assertRaises(ValueError):
            self.flush()
        self.assertEqual((self.sent, self.ledger.events), ([], []))
        self.assertEqual(self.path.read_text("utf-8"), before)

    def test_refused_outbox_frees_its_asks(self):  # CDX-DORAGATE1 F3
        submit(self.path, Event("status", "a", "not"))
        state = self.state()
        state.update(ask_day="2026-11-08", asks=4, outbox_asks=4, outbox=f"kota {self.WORD}")
        self.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertIsNone(self.flush())
        state = self.state()
        self.assertEqual((state["asks"], state["outbox_asks"], state["outbox"]), (0, 0, ""))

    def test_neg_split_send_then_full_drop_keeps_ask_cap(self):  # DORAGATE1FIX3 review H1
        self.set_words(self.WORD, "zqxvkmark")
        submit(self.path, Event("status", "a", "not"))
        state = self.state()
        state.update(ask_day="2026-11-08", asks=4, outbox_asks=1,
                     outbox="soru a | Öneri: evet zqxv\nkmark tail")
        self.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.flush(), "soru a | Öneri: evet zqxv")  # split: the join is refused
        self.set_words(self.WORD, "zqxvkmark", "kmarktail")
        submit(self.path, Event("ask", "q9", "soru 9", "evet"))
        self.assertIsNone(self.flush())  # the rest is dropped; q9 would be the 5th ask today
        state = self.state()
        self.assertEqual((state["outbox"], state["outbox_asks"], state["asks"]), ("", 0, 4))
        self.assertEqual([e["key"] for e in state["pending"]], ["q9"])
        self.assertEqual(self.sent, ["soru a | Öneri: evet zqxv"])

    def test_counts_only_in_sidecar_and_grow(self):  # CLREV F3, DORAGATE1FIX3
        submit(self.path, Event("urgent", "a", f"kota {self.WORD}"))
        self.assertIsNone(self.flush())
        self.assertEqual(self.counts(), {"deny": 1})
        self.assertEqual(set(self.state()), self.OLD_KEYS)
        submit(self.path, Event("urgent", "b", f"yine {self.WORD}"))
        self.flush()
        self.assertEqual(self.counts(), {"deny": 2})  # counts grow across flushes
        self.assertEqual(set(self.state()), self.OLD_KEYS)
        self.assertNotIn(self.WORD, self.sidecar.read_text("utf-8"))  # labels only

    def test_neg_unreadable_list_sends_nothing_and_keeps_pending(self):
        submit(self.path, Event("urgent", "a", "kota bitti"))
        before = self.path.read_text("utf-8")
        self.deny.unlink()
        with self.assertRaises(OSError):
            self.flush()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ledger.events, [])
        self.assertEqual(self.path.read_text("utf-8"), before)

    def test_state_without_refused_still_loads_and_bad_refused_raises(self):
        submit(self.path, Event("urgent", "a", "kota bitti"))
        self.assertNotIn("refused", self.state())  # never written to the state
        self.assertEqual(self.flush(), "kota bitti")
        self.assertFalse(self.sidecar.exists())  # written only after a refusal
        good = self.state()
        for bad in ([], {"deny": 0}, {"deny": "1"}, {"deny": True}, {"deny": 1}):
            self.path.write_text(json.dumps({**good, "refused": bad}), encoding="utf-8")
            for call in (self.flush, lambda: submit(self.path, Event("urgent", "z", "x")),
                         lambda: evening_summary(self.path, lambda _t: None)):
                with self.assertRaises(StateError):  # the state never carries counts
                    call()
        self.path.write_text(json.dumps(good), encoding="utf-8")
        for bad in ([], {"deny": 0}, {"deny": "1"}, {"deny": True}):
            self.sidecar.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(StateError):
                self.flush()
            self.sidecar.unlink()
        self.sidecar.write_text("not json", encoding="utf-8")
        with self.assertRaises(StateError):
            self.flush()

    def test_neg_evening_summary_screens_every_item(self):  # CDX-DORAGATE1FIX F1
        submit(self.path, Event("status", "a", f"kota {self.WORD}"))
        submit(self.path, Event("status", "b", "API_" + "KEY=" + "x" * 40))
        submit(self.path, Event("status", "c", "kota bitti"))
        got = []
        self.assertEqual(evening_summary(self.path, got.append), ["kota bitti"])
        self.assertEqual(got, ["kota bitti"])
        self.assertEqual(self.state()["daily"], [])
        self.assertEqual(self.counts(), {"deny": 1, "secret": 1})
        submit(self.path, Event("status", "d", "yarin"))
        before = self.path.read_text("utf-8")
        self.set_words()
        with self.assertRaises(ValueError):  # empty list: nothing delivered or consumed
            evening_summary(self.path, got.append)
        self.assertEqual((got[1:], self.path.read_text("utf-8")), ([], before))

    def test_neg_outbox_screened_per_line(self):  # CDX-DORAGATE1FIX F2
        self.deny.write_text(json.dumps({"version": 1, "shapes": ["^QQ-1234$"], "words": []}),
                             encoding="utf-8")
        submit(self.path, Event("status", "a", "not"))
        state = self.state()
        state["outbox"] = "safe\nQQ-1234"
        self.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.flush(), "safe")  # only the refused entry is dropped
        self.assertEqual(self.sent, ["safe"])
        self.assertEqual(self.counts(), {"deny": 1})
        self.assertEqual(self.state()["outbox"], "")

    def test_neg_refused_outbox_entry_dropped_alone_rest_delivered(self):  # DORAGATE1FIX3
        self.set_words(self.WORD, "plimb")
        submit(self.path, Event("urgent", "p", "later"))
        state = self.state()
        state.update(ask_day="2026-11-08", asks=2, outbox_asks=2,
                     outbox=f"Pli\nkota {self.WORD}\nmb")
        self.path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.flush(), "Pli")  # "Pli\nmb" would spell the deny word
        state = self.state()
        self.assertEqual(set(state), self.OLD_KEYS)
        self.assertEqual((state["outbox"], state["outbox_asks"], state["asks"]), ("mb", 1, 2))
        self.assertEqual([e["key"] for e in state["pending"]], ["p"])  # waits behind "mb"
        self.assertEqual(self.flush(), "mb\nlater")  # the deferred entry is delivered
        state = self.state()
        self.assertEqual(set(state), self.OLD_KEYS)
        self.assertEqual((state["outbox"], state["outbox_asks"], state["pending"]), ("", 0, []))
        self.assertEqual(self.sent, ["Pli", "mb\nlater"])
        self.assertEqual(self.counts(), {"deny": 1})
        for text in self.sent:
            self.assertTrue(n6_notify.dora_screen.screen(text)[0], text)

    def test_neg_sidecar_write_error_never_drops_the_event(self):  # CDX-DORAGATE1FIX F3
        submit(self.path, Event("urgent", "a", f"kota {self.WORD}"))
        submit(self.path, Event("urgent", "b", "kota bitti"))
        real = n6_notify._write

        def write(path, data):
            if path.name.endswith(".refused"):
                raise OSError("disk full")
            real(path, data)

        with mock.patch.object(n6_notify, "_write", write), self.assertRaises(OSError):
            self.flush()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.flush(), "kota bitti")  # the retry still sends it
        self.assertEqual(self.sent, ["kota bitti"])

    def test_neg_bad_sidecar_never_blocks_submit(self):  # F2 probe H1
        submit(self.path, Event("urgent", "a", "kota bitti"))
        self.sidecar.write_text("{bad", encoding="utf-8")
        submit(self.path, Event("urgent", "b", "kota yine bitti"))
        self.assertEqual([e["key"] for e in self.state()["pending"]], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
