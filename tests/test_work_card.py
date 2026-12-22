"""AC3CARD1: one bounded, redacted job_detail row from ledger rows, and its snapshot file. Temp paths only."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from unittest import mock

from jarvis import talk_redact, work_card
from jarvis.job_status import ELLIPSIS, INPUT_LIMIT, NOT_CLICKABLE, SECRET_LINE, Refused
from jarvis.memory import SQLiteMemoryStore
from jarvis.work_ledger import MAX_REVISIONS, WAIT_RUN_STATES, RunState, StepState, WorkRun, WorkStep, step_key
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

T = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
SECRET = "sk-ant-api03-" + "A1b2C3d4" * 8
S = StepState


def step(ordinal, state, slug=None, run_id="r1", **more):
    slug = slug or f"slice-{ordinal}"
    return WorkStep(run_id, step_key(run_id, ordinal, slug), ordinal, slug, state, T, **more)


def run_of(state=RunState.BUILDING):
    return WorkRun("r1", state, T, T, resume_state=RunState.BUILDING if state in WAIT_RUN_STATES else None)


STEPS = (step(1, S.ACCEPTED), step(2, S.RUNNING), step(3, S.PENDING))


def build(run=None, steps=STEPS, **more):
    args = {"job_id": "job-1", "at": T, "redact": talk_redact.redact, **more}
    return work_card.build_row(run or run_of(), steps, **args)


class BadTime(tzinfo):
    def utcoffset(self, dt):
        raise RuntimeError("no offset")


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "card.json"

    def read(self, path=None, **more):
        args = {"run_id": "r1", "job_id": "job-1", "now": T, "max_age_s": 60, "redact": talk_redact.redact, **more}
        return work_card.read_snapshot(path or self.path, **args)

    def refused(self, result, reason):
        self.assertEqual(result, Refused(reason))

    def put(self, row, run="r1", **more):
        self.path.write_text(json.dumps({"run": run, "row": row, **more}), encoding="utf-8")


class SnapshotTest(Case):
    def test_snapshot_of_another_run_is_refused(self):
        self.assertIs(work_card.write_snapshot(self.path, "r1", build()), True)
        self.refused(self.read(run_id="r2"), "other_run")
        self.refused(self.read(job_id="job-2"), "other_run")  # the same run, resumed as a new job
        self.assertEqual(self.read(), build())

    def test_a_missing_folder_is_made(self):
        path = self.folder / "new" / "card.json"
        self.assertIs(work_card.write_snapshot(path, "r1", build()), True)
        self.assertEqual(self.read(path), build())

    def test_stale_snapshot_is_never_shown_as_current(self):
        work_card.write_snapshot(self.path, "r1", build())
        for seconds in (61, 86400, -1):
            with self.subTest(seconds=seconds):
                self.refused(self.read(now=T + timedelta(seconds=seconds)), "snapshot_stale")
        self.assertEqual(self.read(now=T + timedelta(seconds=60)), build())

    def test_broken_or_oversize_snapshot_gives_no_row(self):
        self.refused(self.read(), "no_snapshot")
        self.refused(self.read(self.folder), "snapshot_unreadable")
        good = json.dumps({"run": "r1", "row": build()}).encode()
        for raw in (b"", good[:-9], b"\xff" + good, b"[" * 9000, b"null", b"[]", b"{}", b'["run", "row"]', good + good):
            with self.subTest(raw=raw[:20]):
                self.path.write_bytes(raw)
                self.refused(self.read(), "snapshot_broken")
        # Valid JSON up to the last byte read: only the cap itself can refuse it.
        self.path.write_bytes(good + b" " * work_card.SNAPSHOT_CAP)
        self.refused(self.read(), "snapshot_too_large")
        self.path.write_bytes(good.ljust(work_card.SNAPSHOT_CAP))
        self.assertEqual(self.read(), build())

    def test_no_more_than_the_cap_is_read_into_memory(self):
        self.put(build())
        with mock.patch.object(work_card, "open", mock.mock_open(read_data=b"x"), create=True) as opened:
            self.read()
        opened().read.assert_called_once_with(work_card.SNAPSHOT_CAP + 1)

    def test_extra_or_missing_top_level_key_is_refused(self):
        self.put(build(), extra=1)
        self.refused(self.read(), "snapshot_broken")
        self.path.write_text(json.dumps({"row": build()}), encoding="utf-8")
        self.refused(self.read(), "snapshot_broken")

    def test_row_with_a_bad_field_is_neither_read_nor_written(self):
        bad = [
            {"extra": 1}, {"id": 5}, {"id": "../x"}, {"id": ""}, {"step": None}, {"step": []}, {"step": "x" * 121},
            {"next": "x" * 121}, {"blocked": "x" * 121}, {"preview": "x" * 601}, {"openable": 1},
            {"done": True}, {"done": 1.0}, {"done": -1}, {"done": 4}, {"total": 3.0}, {"total": 1000},
            {"at": None}, {"at": "nope"}, {"at": "2026-12-22T09:00:00"}, {"at": "2026-12-22T10:00:00+01:00"},
            {"at": "2026-12-22T09:00:00.5+00:00"},
        ]
        rows = [{**build(), **change} for change in bad]
        rows.append({k: v for k, v in build().items() if k != "at"})
        rows += [None, [], "row"]
        for row in rows:
            with self.subTest(row=str(row)[:200]):
                self.path.unlink(missing_ok=True)
                self.refused(work_card.write_snapshot(self.path, "r1", row), "bad_argument")
                self.assertFalse(self.path.exists())
                self.put(row)
                self.refused(self.read(), "snapshot_broken")

    def test_a_row_at_the_step_cap_is_read(self):
        self.put({**build(), "done": 999, "total": 999})
        self.assertEqual(self.read()["total"], 999)

    def test_bad_read_arguments_are_refused(self):
        work_card.write_snapshot(self.path, "r1", build())
        for more in (
            {"run_id": "../r1"}, {"run_id": None}, {"job_id": "a b"}, {"job_id": ["job-1"]},
            {"now": T.replace(tzinfo=None)}, {"now": "now"}, {"now": None},
            {"max_age_s": True}, {"max_age_s": 60.0}, {"max_age_s": 0}, {"max_age_s": -5}, {"max_age_s": None},
        ):
            with self.subTest(more=more):
                self.refused(self.read(**more), "bad_argument")
        self.refused(self.read(now=T.replace(tzinfo=BadTime())), "snapshot_broken")
        self.refused(self.read(Path("a\0b")), "snapshot_broken")
        self.refused(self.read(3), "snapshot_broken")  # never an open file descriptor

    def test_bad_write_arguments_are_refused(self):
        for run_id in ("../r1", "", None, 5):
            with self.subTest(run_id=run_id):
                self.refused(work_card.write_snapshot(self.path, run_id, build()), "bad_argument")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_failed_write_is_refused_and_keeps_the_old_snapshot(self):
        self.assertIs(work_card.write_snapshot(self.path, "r1", build()), True)
        with mock.patch.object(work_card.os, "replace", side_effect=PermissionError), \
                mock.patch("time.sleep"):
            self.refused(work_card.write_snapshot(self.path, "r1", build(blocked="new")), "snapshot_not_written")
        self.assertEqual(self.read(), build())
        self.refused(work_card.write_snapshot(self.path / "x.json", "r1", build()), "snapshot_not_written")
        for path in (None, 3, "", "a\0b"):
            with self.subTest(path=path):
                self.refused(work_card.write_snapshot(path, "r1", build()), "snapshot_not_written")

    def test_round_trip_keeps_every_text_shape(self):
        cut = "x" * 114 + "tokenA1b2C3d4 and more"  # its cut plus our own mark reads as a secret
        for text in (cut, "", "short", "word " * 200, "ş" * 700, SECRET, r"see C:\Users\x\a.txt", "README.md", "a…"):
            with self.subTest(text=text[:30]):
                row = build(blocked=text, preview=text)
                self.assertIs(work_card.write_snapshot(self.path, "r1", row), True)
                self.assertEqual(self.read(), row)

    def test_a_row_at_every_cap_fits_the_file(self):
        wide = {name: "\U0001f600" * cap for name, (cap, _) in work_card.TEXTS.items()}
        row = {**build(), **wide, "id": "j" * 64, "done": 999, "total": 999}
        self.assertIs(work_card.write_snapshot(self.path, "r" * 64, row), True)
        self.assertLessEqual(self.path.stat().st_size, work_card.SNAPSHOT_CAP)
        self.put({**row, "preview": "\U0001f600" * 280}, run="r" * 64)  # the longest preview build_row shows
        self.assertEqual(self.read(run_id="r" * 64, job_id="j" * 64)["total"], 999)

    def test_text_planted_in_the_file_is_refused(self):
        for change in ({"blocked": SECRET}, {"preview": r"C:\Users\x\a.txt"}, {"next": "a\ud800b"}, {"step": "a\nb"}):
            with self.subTest(change=str(change)[:30]):
                self.put({**build(), **change})
                self.refused(self.read(), "snapshot_broken")
        self.put(build())
        self.refused(self.read(redact=None), "snapshot_broken")

    def test_hostile_files_never_raise(self):
        def check(value):
            raw = value if isinstance(value, bytes) else str(value).encode("utf-8", "surrogatepass")
            self.path.write_bytes(raw)
            self.assertIsInstance(self.read(), Refused)

        each(self, HOSTILE_JSON, check)


class RowTest(Case):
    def test_secret_and_local_path_are_redacted(self):
        shown = {
            f"key {SECRET}": SECRET_LINE,
            r"open C:\Users\someone\notes.txt": "open [PATH]",
            r"\\host\share\a": "[PATH]",
            "C:\u200b\\Users\\someone": "[PATH]",  # joined again once the zero-width is gone
            "C:\uff3cUsers\uff3csomeone": "[PATH]",  # fullwidth backslashes
            "C:\\x" + "a" * INPUT_LIMIT: SECRET_LINE,  # oversize: held whole, not shown as a path
        }
        for text, want in shown.items():
            with self.subTest(text=text[:40]):
                row = build(blocked=text, preview=text)
                self.assertEqual((row["blocked"], row["preview"]), (want, want))
        url = build(preview="file:///C:/Users/someone/a.txt")["preview"]
        self.assertNotIn("someone", url)
        late = build(blocked="x" * 100 + " " + SECRET)["blocked"]  # the secret crosses the cap
        self.assertEqual(late, SECRET_LINE)
        for redact in (None, 5, lambda text: 1 / 0, lambda text: None):
            self.assertEqual(build(blocked="plain", redact=redact)["blocked"], SECRET_LINE)

    def test_long_text_is_cut_to_the_cap(self):
        row = build(blocked="x" * 121, preview="word " * 400)
        self.assertEqual(row["blocked"], "x" * 119 + ELLIPSIS)
        self.assertLessEqual(len(row["preview"]), 600)
        self.assertTrue(row["preview"].endswith(ELLIPSIS))
        self.assertEqual(build(blocked="x" * 120)["blocked"], "x" * 120)
        # The cut lands after "a.abc", which reads as a link that the full text does not hold.
        self.assertEqual(build(blocked="x" * 113 + " a.abc1 tail")["blocked"], SECRET_LINE)

    def test_step_counts_match_the_ledger_rows(self):
        store = SQLiteMemoryStore(self.folder / "jarvis.db")
        store.append_work_run(run_of())
        states = (S.ACCEPTED, S.FAILED_AFTER_CAP, S.CANCELLED, S.RUNNING, S.PENDING, S.PENDING)
        for n, state in enumerate(states, 1):
            store.append_work_step(step(n, state, attempt=MAX_REVISIONS + 1 if state is S.FAILED_AFTER_CAP else 1))
        store.append_work_step(step(4, S.RUNNING, attempt=2))  # a retry is the same step
        row = build(store.latest_work_run("r1"), store.work_steps("r1"))
        self.assertEqual(row, {
            "id": "job-1", "step": "slice-4", "next": "slice-5", "blocked": "", "preview": "",
            "done": 1, "total": 6, "at": "2026-12-22T09:00:00+00:00", "openable": False,
        })
        self.assertEqual((build(steps=[])["done"], build(steps=[])["total"]), (0, 0))

    def test_rows_out_of_order_give_the_same_row(self):
        steps = [*STEPS, step(4, S.PENDING), step(5, S.RUNNING)]
        row = build(steps=steps[::-1])
        self.assertEqual(row, build(steps=steps))
        self.assertEqual((row["step"], row["next"]), ("slice-2", "slice-3"))

    def test_finished_run_shows_no_step(self):
        row = build(run_of(RunState.CANCELLED))
        self.assertEqual((row["step"], row["next"], row["done"], row["total"]), ("", "", 1, 3))

    def test_waiting_run_names_its_state_unless_the_caller_does(self):
        self.assertEqual(build(run_of(RunState.BLOCKED_BUDGET))["blocked"], "blocked budget")
        self.assertEqual(build(run_of(RunState.NEEDS_INPUT))["blocked"], "needs_input")
        self.assertEqual(build(run_of(RunState.PAUSED), blocked="two answers")["blocked"], "two answers")

    def test_bad_ledger_rows_are_refused(self):
        other = step(4, S.PENDING, run_id="r2")
        for steps in (None, "ab", iter(STEPS), [*STEPS, other], [*STEPS, None], [*STEPS, STEPS[0]]):
            with self.subTest(steps=str(steps)[:40]):
                self.refused(build(steps=steps), "bad_ledger_rows")
        for run in ("r1", {"run_id": "r1"}, 5):
            with self.subTest(run=run):
                self.refused(build(run), "bad_ledger_rows")

    def test_more_steps_than_the_cap_are_refused(self):
        many = [step(n, S.ACCEPTED) for n in range(1, 1000)]
        self.assertEqual(build(steps=many)["done"], 999)
        self.refused(build(steps=[*many, step(999, S.PENDING, "again")]), "bad_row")

    def test_bad_build_arguments_are_refused(self):
        for more in ({"blocked": None}, {"preview": b"x"}, {"preview": ["x"]}):
            with self.subTest(more=more):
                self.refused(build(**more), "bad_text")
        for more in ({"job_id": "../x"}, {"job_id": 5}, {"openable": 1}, {"at": None}, {"at": T.replace(tzinfo=None)}):
            with self.subTest(more=more):
                self.refused(build(**more), "bad_row")
        self.refused(build(at=T.replace(tzinfo=BadTime())), "build_failed")

    def test_hostile_values_never_raise_and_keep_the_shape(self):
        def text(value):
            row = build(blocked=value, preview=value)
            self.assertIs(work_card.write_snapshot(self.path, "r1", row), True)
            self.assertEqual(set(self.read()), work_card.ROW_KEYS)

        each(self, HOSTILE_TEXT + HOSTILE_PATH_PARTS, text)
        each(self, HOSTILE_NUMBERS, lambda value: self.assertIsInstance(build(at=value), Refused))


# Fake tokens, one of each kind; the telegram one has exactly the 35 characters after ":" that its pattern needs.
TOKENS = {
    "aws": "AKIA" + "Q7ZP2XK9" * 2,
    "github": "ghp_" + "a1B2c3D4e5F6" * 3,
    "telegram": "123456789:" + "AAb-12m" + "C4d_" * 7,
    "anthropic": SECRET,
    "jwt": "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + "." + "d0zjgNryP4J3jVmN" * 2,
}
RED, RESET = "\x1b[31m", "\x1b[0m"


class PathTest(Case):
    def shows(self, cases):
        """Each text gives the wanted line at build; planted as it is in the file it is refused at read."""
        for text, want in cases.items():
            with self.subTest(text=ascii(text)[:60]):
                row = build(blocked=text, preview=text)
                self.assertEqual((row["blocked"], row["preview"]), (want, want))
                for name in ("blocked", "preview"):
                    self.put({**build(), name: text})
                    self.refused(self.read(), "snapshot_broken")
                self.put(row)
                self.assertEqual(self.read(), row)

    def test_a_path_glued_to_a_colour_code_is_redacted(self):
        path = "C:\\Users\\dora\\proj\\a.py"
        self.shows({
            f"\x1b[36m{path}\x1b[0m:12 failed": "[PATH]",
            "\x1b[1m/c/Users/dora/x": "[PATH]",
            "C:\x1b[0m\\Users\\dora": "[PATH]",
            "\x1b[31mfailed\x1b[0m": "failed",
            "\x1b[mfailed\x1b[0;38;2;255;10;10m": "failed",  # no characters and 16 between "[" and "m"
        })

    def test_a_path_glued_to_a_word_is_redacted(self):
        self.shows(dict.fromkeys((
            "cwd:/c/Users/dora/proj", "path:/home/someone/private.txt", "file:///home/someone/a",
            r"dirC:\Users\someone\private.txt", r"v2C:\Users\someone\private.txt", "(C:/Users/someone/a)",
            "https://h/aC:/Users/someone", "https://h/a?p=/home/someone", "http://h/home/someone",
        ), "[PATH]"))

    def test_rooted_and_drive_relative_paths_are_redacted(self):
        self.shows(dict.fromkeys((
            r"\Users\someone\private.txt", r"C:private\notes.txt", "C:private.txt", '"C:private.txt"', "a/b.txt",
        ), "[PATH]"))

    def test_an_apostrophe_leaves_no_tail(self):
        self.shows({
            r"C:\Users\O'Brien\private.txt": "[PATH]",
            "/home/O'Brien/private.txt": "[PATH]",
            "/home/O'Brien": "[PATH]",
        })

    def test_a_path_in_look_alike_characters_is_redacted(self):
        wide = "C:\\Users\\someone\\a.txt".replace("\\", "\uff3c")
        self.shows(dict.fromkeys((
            wide, wide.replace("C:", "\uff23\uff1a"), "C:\u200b\\Users\\someone", "C\u200b:a.txt",
            *(f"x{c}home{c}someone" for c in "\u2044\u2215\u2216\u29f5\u29f8\u29f9\u2571\u2572\u27cb\u27cd"),
            *(f"https://h/a?p={c}home{c}someone" for c in "\u2215\u2216\u29f5"),
        ), "[PATH]"))

    def test_links_counts_and_plain_words_stay(self):
        for text in ("https://example.com/a/b?c=1#d", "https://example.com:8443/a"):
            row = build(preview="see " + text)
            self.assertTrue(row["preview"].endswith("see " + text), row["preview"])
            self.put(row)
            self.assertEqual(self.read(), row)
        for text in ("3/5 done", "error:foo", "at 12:30", "a\nb", "a\tb"):
            shown = build(blocked=text)["blocked"]  # job_status may put its "not clickable" mark in front
            self.assertTrue(shown.endswith(" ".join(text.split())), shown)

    def test_a_token_next_to_any_code_is_held(self):
        for kind, token in TOKENS.items():
            half = len(token) // 2
            for code in ("\x1b[", "\x1b]", "\x1b", "\x9b", RED):
                for text in (code + token, token[:half] + code + token[half:], token + code):
                    with self.subTest(kind=kind, text=ascii(text)[:60]):
                        row = build(blocked=text, preview=text)
                        shown = row["blocked"] + row["preview"]
                        self.assertFalse([n for n in range(len(token) - 7) if token[n:n + 8] in shown])
                        self.assertEqual((row["blocked"], row["preview"]), (SECRET_LINE, SECRET_LINE))

    def test_each_form_of_a_text_is_searched(self):
        aws, bot = TOKENS["aws"], TOKENS["telegram"]
        wide = "".join(chr(ord(c) + 0xFEE0) for c in aws)
        own = bot.index("12m")
        self.shows(dict.fromkeys((
            f"{RED}{bot[:20]}{RESET}{bot[20:]}",
            f"word{RESET}{SECRET}",
            f"word{RESET}{aws}",  # only with a space for the code
            f"word\u200b{aws[:8]}{RESET}{aws[8:]}",  # only without the code
            f"{bot[:own]}\x1b[{bot[own:]}",  # only without the opener: "12m" is the token's own
            f"{bot[:own]}\x1b[{bot[own:30]}\x1b[0;31m{bot[30:]}",  # the same next to a real code
            f"\u2122{aws}",  # only as given: NFKC makes it "TM" and the token
            f"word{RESET}{wide}",
            f"word\x1b\uff3b0m{aws}",  # only folded: the "[" is full-width
        ), SECRET_LINE))

    def test_a_path_in_front_does_not_hide_a_token(self):
        aws, bot, jwt = TOKENS["aws"], TOKENS["telegram"], TOKENS["jwt"]
        own = bot.index("12m")
        opened = f"{bot[:own]}\x1b[{bot[own:]}"
        dot = jwt.index(".") + 1
        self.shows(dict.fromkeys((
            f"cat /a/b {TOKENS['github'][:10]}\t{TOKENS['github'][10:]}",
            f"cat /a/b {SECRET[:20]}\r\n{SECRET[20:]}",
            f"cat /a/b {jwt[:dot]}\n{jwt[dot:]}",
            f"cat /a/b {aws[:8]}\n{aws[8:]}",
            f"\u2122/b/c \u2122{aws}",
            f"x\u200b/a/b {opened}",
            f"\x1b[m:\\ {opened}",
        ), SECRET_LINE))

    def test_any_other_control_character_holds_the_whole_text(self):
        controls = [chr(n) for n in (*range(0x20), *range(0x7F, 0xA0)) if chr(n) not in "\t\n\r"]
        codes = (
            "\x9b0m", "\x1b]0;title\x07", "\x1b]8;;https://a.b/c\x1b\\", "\x1b(B", "\x1b[2K", "\x1b[31", "\x1b[0\x00m",
            "\x1b[0\u200bm", "\x1b[0\nm", "\x1b[0:1m", "\x1b\x1b[0m[0m", "\x1b[" + "0" * 17 + "m",
        )
        with mock.patch.object(work_card, "build_card", side_effect=AssertionError):  # nothing in it is searched
            for text in (*(f"all {c}done" for c in controls), *(f"all {c}done" for c in codes)):
                with self.subTest(text=ascii(text)):
                    self.assertEqual(work_card._clean("preview", text, talk_redact.redact), SECRET_LINE)
        self.shows({"\x1b]0;title\x07done": SECRET_LINE, "all \x0bdone": SECRET_LINE})
        self.assertTrue(build(blocked="a\r\nb\tc")["blocked"].endswith("a b c"))

    def test_text_that_folds_past_the_input_limit_is_held(self):
        with mock.patch.object(work_card, "build_card", side_effect=AssertionError):
            for text in ("\ufdfa" * (INPUT_LIMIT // 4), "x" * (INPUT_LIMIT + 1)):
                self.assertEqual(work_card._clean("preview", text, talk_redact.redact), SECRET_LINE)

    def test_a_cut_after_a_space_reads_back(self):
        row = build(blocked="x" * 118 + " yz", preview="x" * 278 + " yz")
        self.assertEqual((row["blocked"], row["preview"]), ("x" * 118 + " " + ELLIPSIS, "x" * 278 + " " + ELLIPSIS))
        self.put(row)
        self.assertEqual(self.read(), row)

    def test_a_link_or_count_cut_in_two_is_dropped(self):
        for word, room in (("https://example.com/page", 98), ("3/5", 103)):  # cut to "https:/" and to "3/"
            row = build(blocked="x" * room + " " + word + " and more words after it")
            self.assertEqual(row["blocked"], NOT_CLICKABLE + "x" * room + "...")
            self.put(row)
            self.assertEqual(self.read(), row)

    def test_an_ellipsis_counts_only_at_the_cap(self):
        for name, limit in (("blocked", 120), ("preview", 280)):
            for size, ok in ((limit - 1, True), (limit - 2, False), (5, False)):
                with self.subTest(name=name, size=size):
                    row = {**build(), name: "x" * size + ELLIPSIS}
                    self.put(row)
                    self.assertEqual(self.read(), row if ok else Refused("snapshot_broken"))
        self.put({**build(), "preview": "x" * 281})  # longer than build_row ever shows
        self.refused(self.read(), "snapshot_broken")


class FileTest(Case):
    def names(self):
        return [p.name for p in self.folder.iterdir()]

    def test_a_planted_temp_name_is_not_written_through(self):
        victim = self.folder / "victim"
        victim.write_bytes(b"keep")
        work_card.os.link(victim, self.folder / "card.json.tmp")
        self.assertIs(work_card.write_snapshot(self.path, "r1", build()), True)
        self.assertEqual(victim.read_bytes(), b"keep")

    def test_two_writers_do_not_share_a_temp_file(self):
        real, inner = work_card.os.replace, []

        def replace(temp, target):
            if not inner:
                inner.append(None)
                inner[0] = work_card.write_snapshot(self.path, "r1", build(blocked="second"))
            return real(temp, target)

        with mock.patch.object(work_card.os, "replace", replace):
            outer = work_card.write_snapshot(self.path, "r1", build(blocked="first"))
        self.assertEqual((inner, outer), ([True], True))
        self.assertEqual((self.read()["blocked"], self.names()), ("first", ["card.json"]))

    def test_a_busy_target_is_tried_again(self):
        real, calls, waits = work_card.os.replace, [], []

        def replace(temp, target):
            calls.append(temp)
            if len(calls) <= busy:
                raise PermissionError
            return real(temp, target)

        most = len(work_card.REPLACE_WAITS)
        with mock.patch.object(work_card.os, "replace", replace), mock.patch.object(work_card.time, "sleep", waits.append):
            for busy in (1, most):
                calls.clear()
                self.assertIs(work_card.write_snapshot(self.path, "r1", build()), True)
                self.assertEqual(len(calls), busy + 1)
            calls.clear(), waits.clear()
            busy = 99
            self.refused(work_card.write_snapshot(self.path, "r1", build(blocked="new")), "snapshot_not_written")
        self.assertEqual((len(calls), tuple(waits)), (most + 1, work_card.REPLACE_WAITS))
        self.assertLess(sum(waits), 1)
        self.assertEqual((self.read(), self.names()), (build(), ["card.json"]))

    def test_a_path_without_a_file_name_makes_no_temp_file(self):
        with mock.patch.object(work_card.tempfile, "mkstemp", side_effect=AssertionError) as made:
            self.refused(work_card.write_snapshot("", "r1", build()), "snapshot_not_written")
        made.assert_not_called()

    def test_a_link_is_never_opened(self):
        self.put(build())
        reparse = work_card.stat.FILE_ATTRIBUTE_REPARSE_POINT
        for mode, attributes in ((0o120777, 0), (0o100666, reparse), (0o020666, 0)):
            found = mock.Mock(st_mode=mode, st_file_attributes=attributes)
            with self.subTest(mode=oct(mode)), mock.patch.object(work_card.os, "lstat", return_value=found), \
                    mock.patch.object(work_card, "open", create=True) as opened:
                self.refused(self.read(), "snapshot_unreadable")
                opened.assert_not_called()

    def test_a_duplicate_key_is_refused(self):
        good = json.dumps({"run": "r1", "row": build()})
        for old, new in (('{"run": "r1"', '{"run": "r2", "run": "r1"'), ('"done": 1', '"done": 0, "done": 1')):
            with self.subTest(new=new):
                self.assertIn(old, good)
                self.path.write_text(good.replace(old, new), encoding="utf-8")
                self.refused(self.read(), "snapshot_broken")

    def test_steps_changed_during_the_check_do_not_count(self):
        steps = list(STEPS)

        def late(rows, **more):
            steps.append(step(4, S.PENDING, run_id="r2"))
            return sorted(rows, **more)

        with mock.patch.object(work_card, "sorted", late, create=True):
            self.assertEqual(build(steps=steps)["total"], 3)

    def test_a_row_changed_after_the_check_is_not_written(self):
        row, real = build(), work_card._row_ok

        def check(seen):
            result = real(seen)
            row["preview"] = SECRET
            return result

        with mock.patch.object(work_card, "_row_ok", check):
            self.assertIs(work_card.write_snapshot(self.path, "r1", row), True)
        self.assertNotIn(SECRET, self.path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
