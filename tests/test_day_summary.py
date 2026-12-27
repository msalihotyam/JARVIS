"""DAYSUM1: pure day summary formatter (AC9). Injected clock only; no I/O."""

import ast
import pathlib
import unittest
from datetime import datetime, timedelta, timezone

from jarvis import day_summary
from jarvis.day_summary import EMPTY, REFUSED, local_day, local_minute, summarize, summarize_at

TR = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=TR)


def ms(dt):
    return int(dt.timestamp() * 1000)


def local(h, m=0, day=17):
    return ms(datetime(2026, 12, day, h, m, tzinfo=TR))


class DaySummaryTests(unittest.TestCase):
    def test_empty_day_fixed_line(self):
        self.assertEqual(summarize([], NOW), "Bugün kayıtlı iş yok.")
        self.assertEqual(summarize([("dün", "done", local(10, day=16), local(11, day=16))], NOW), EMPTY)

    def test_unknown_outcome_never_done(self):
        text = summarize([("A", "unknown_outcome", local(9), local(10)), ("B", "done", local(8), local(9))], NOW)
        self.assertEqual(text, "Bugün 2 iş: 1 bitti, 1 sonucu bilinmiyor\n• B — bitti\n• A — sonucu bilinmiyor")
        self.assertEqual(summarize([("A", "unknown_outcome", local(9), None)], NOW).splitlines()[1], "• A — sonucu bilinmiyor")
        # ended None means still running: a done claim without an end time is not shown as done
        self.assertEqual(summarize([("C", "done", local(9), None)], NOW).splitlines()[1], "• C — sürüyor")

    def test_state_map(self):
        rows = [(s, s, local(1, i), local(2)) for i, s in enumerate(("done", "failed", "stopped", "running", "x"))]
        rows.append(("n", None, local(3), local(4)))
        lines = summarize(rows, NOW).splitlines()
        self.assertEqual(lines[0], "Bugün 6 iş: 1 bitti, 1 olmadı, 1 durduruldu, 1 sürüyor, 2 durumu belirsiz")
        self.assertEqual(lines[1:], ["• done — bitti", "• failed — olmadı", "• stopped — durduruldu",
                                     "• running — sürüyor", "• x — durumu belirsiz", "• n — durumu belirsiz"])

    def test_unhashable_state_does_not_raise(self):
        class NoHash(str):
            def __hash__(self):
                raise RuntimeError("no hash")

        good = ("iyi", "done", local(8), local(9))
        for state in ([], ["done"], {}, set(), ([],), NoHash("done"), None, 1, True, b"done"):
            for ended in (None, local(11)):
                with self.subTest(state=type(state).__name__, ended=ended):
                    self.assertEqual(summarize([("kötü", state, local(10), ended), good], NOW),
                                     "Bugün 2 iş: 1 bitti, 1 durumu belirsiz\n• iyi — bitti\n• kötü — durumu belirsiz")

    def test_local_day_window_edges(self):
        rows = [("dün", "done", local(23, 59, day=16), local(23, 59, day=16)),
                ("gece", "done", local(0, 0), local(0, 1)),
                ("yarın", "done", local(0, 0, day=18), None)]
        self.assertEqual(summarize(rows, NOW), "Bugün 1 iş: 1 bitti\n• gece — bitti")
        self.assertEqual(summarize(rows, datetime(2026, 12, 17, 0, 0, tzinfo=TR)), "Bugün 1 iş: 1 bitti\n• gece — bitti")
        self.assertEqual(summarize(rows, datetime(2026, 12, 17, 23, 59, 59, 999000, tzinfo=TR)).count("•"), 1)

    def test_utc_midnight_row_counted_by_local_day(self):
        # 17 Dec 01:30 local is 16 Dec 22:30 UTC: counted for the local 17th, also when now is given in UTC
        row = ("erken", "failed", local(1, 30), local(2))
        self.assertEqual(datetime.fromtimestamp(row[2] / 1000, timezone.utc).day, 16)
        self.assertEqual(summarize([row], NOW.astimezone(timezone.utc)), "Bugün 1 iş: 1 olmadı\n• erken — olmadı")
        self.assertEqual(summarize([row], datetime(2026, 12, 16, 22, 0, tzinfo=timezone.utc)).count("•"), 1)  # local 17th 01:00
        self.assertEqual(summarize([row], datetime(2026, 12, 16, 20, 59, tzinfo=timezone.utc)), EMPTY)  # local 16th 23:59
        self.assertEqual(summarize([row], NOW, offset_minutes=0), EMPTY)

    def test_more_than_20_jobs_clipped(self):
        rows = [(f"iş {i:02d}", "done", local(1, i), local(2)) for i in range(23)]
        lines = summarize(rows, NOW).splitlines()
        self.assertEqual(lines[0], "Bugün 23 iş: 23 bitti")
        self.assertEqual(len(lines), 1 + 20 + 1)
        self.assertEqual(lines[1], "• iş 00 — bitti")
        self.assertEqual(lines[20], "• iş 19 — bitti")
        self.assertEqual(lines[-1], "… ve 3 iş daha")
        self.assertEqual(len(summarize(rows[:20], NOW).splitlines()), 21)

    def test_title_clipped_and_control_chars_removed(self):
        rows = [("a\x00b\nc‮d\x1b" + "x" * 200, "done", local(5), local(6)), ("\x07\t", "done", local(6), local(7))]
        lines = summarize(rows, NOW).splitlines()
        self.assertEqual(len(lines), 3)
        title = lines[1][len("• "):-len(" — bitti")]
        self.assertEqual(len(title), 80)
        self.assertTrue(title.startswith("ab cd" + "x"))
        self.assertFalse(any(ord(c) < 32 or c == "‮" for c in lines[1]))
        self.assertEqual(lines[2], "• (başlıksız) — bitti")

    def test_bad_input_refused_never_raises(self):
        self.assertEqual(summarize([], datetime(2026, 12, 17, 12)), REFUSED)
        self.assertEqual(summarize([], "now"), REFUSED)
        self.assertEqual(summarize([], NOW, offset_minutes=True), REFUSED)
        self.assertEqual(summarize([], NOW, offset_minutes=15 * 60), REFUSED)
        self.assertEqual(summarize(None, NOW), REFUSED)

        def boom():
            yield ("ok", "done", local(5), local(6))
            raise RuntimeError("x")

        self.assertEqual(summarize(boom(), NOW), REFUSED)
        bad = [("a",), ("b", "done", "5", None), ("c", "done", local(5), "6"), ("d", "done", True, None), None,
               ["e", "done", local(5), local(6)]]
        self.assertEqual(summarize(bad, NOW), "Bugün 1 iş: 1 bitti\n• e — bitti")

    def test_no_forbidden_imports(self):
        tree = ast.parse(pathlib.Path(day_summary.__file__).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
                names.update(f"{node.module}.{a.name}" for a in node.names)
        for name in names:
            parts = name.split(".")
            self.assertFalse({"telegram_out", "talk_tg_out", "app"} & set(parts), name)
            self.assertFalse(name.startswith("jarvis.face") or "face" in parts, name)
        self.assertTrue(names <= {"unicodedata", "datetime", "datetime.datetime", "datetime.timedelta",
                                  "datetime.timezone"}, sorted(names))


class LocalHelperTests(unittest.TestCase):
    """DAYTICK1: wall-clock seconds -> local day / minute; the caller injects the wall clock."""

    def test_local_day_and_minute_istanbul(self):
        last = datetime(2026, 12, 17, 20, 59, 59, tzinfo=timezone.utc).timestamp()
        self.assertEqual((local_day(last), local_minute(last)), ("2026-12-17", 23 * 60 + 59))
        self.assertEqual((local_day(last + 1), local_minute(last + 1)), ("2026-12-18", 0))
        self.assertEqual((local_day(int(last) + 1), local_minute(last + 0.5)), ("2026-12-18", 23 * 60 + 59))
        self.assertEqual((local_day(last, 0), local_minute(last, 0)), ("2026-12-17", 20 * 60 + 59))
        self.assertEqual(local_minute(datetime(2026, 12, 17, 18, 30, tzinfo=timezone.utc).timestamp()), 21 * 60 + 30)
        self.assertEqual(local_day(-1.0), "1970-01-01")  # 1969-12-31 23:59:59 UTC is 02:59:59 local

    def test_local_helpers_refuse_bad_input(self):
        for bad in (None, "1", True, False, float("nan"), float("inf"), -float("inf"), 1e30, [1]):
            with self.subTest(bad=bad):
                self.assertIsNone(local_day(bad))
                self.assertIsNone(local_minute(bad))
                self.assertEqual(summarize_at([], bad), REFUSED)
        for off in (True, 15 * 60, "180", 1.5):
            self.assertIsNone(local_day(0, off))
            self.assertIsNone(local_minute(0, off))
            self.assertEqual(summarize_at([], 0, off), REFUSED)

    def test_summarize_at_matches_summarize(self):
        rows = [("A", "done", local(9), local(10)), ("dün", "done", local(9, day=16), local(10, day=16))]
        for now in (NOW, datetime(2026, 12, 17, 0, 0, tzinfo=TR), datetime(2026, 12, 17, 23, 59, 59, tzinfo=TR)):
            self.assertEqual(summarize_at(rows, now.timestamp()), summarize(rows, now))
            self.assertEqual(summarize_at(rows, now.timestamp(), 0), summarize(rows, now, offset_minutes=0))
        self.assertEqual(summarize_at([], NOW.timestamp()), EMPTY)


class UnseenTests(unittest.TestCase):
    """E3SERVICE1: the alerts nobody has seen, under the day text."""

    def test_neg_odd_input_changes_nothing(self):
        for alerts in ((), [], None, "abc", {"a": 1}, 5, [None, 3, "", b"x"], iter(["a"])):
            with self.subTest(repr(alerts)):
                self.assertEqual(day_summary.with_unseen(EMPTY, alerts), EMPTY)
        for text in (None, 5, REFUSED):
            with self.subTest(repr(text)):
                self.assertIs(day_summary.with_unseen(text, []), text)
        self.assertIsNone(day_summary.with_unseen(None, ["a"]))

    def test_neg_odd_rows_are_skipped_and_the_rest_is_listed(self):
        self.assertEqual(day_summary.with_unseen(EMPTY, [None, "bir\nsatır", 3, "iki"]),
                         f"{EMPTY}\n{day_summary.UNSEEN_HEAD}\n• bir satır\n• iki")

    def test_neg_a_long_list_and_a_long_line_are_cut(self):
        cap = day_summary.MAX_LINES
        for count, more in ((cap, []), (cap + 3, ["… ve 3 uyarı daha"])):
            with self.subTest(count):
                lines = day_summary.with_unseen(EMPTY, ["x" * 500] * count).split("\n")
                self.assertEqual(lines[2:], ["• " + "x" * day_summary.TITLE_MAX] * cap + more)


if __name__ == "__main__":
    unittest.main()
