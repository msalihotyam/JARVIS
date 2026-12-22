"""AC3CARD1: one bounded, redacted job_detail row from ledger rows, and its snapshot file. Temp paths only."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from unittest import mock

from jarvis import talk_redact, work_card
from jarvis.job_status import ELLIPSIS, INPUT_LIMIT, SECRET_LINE, Refused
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
        with mock.patch.object(work_card.os, "replace", side_effect=PermissionError):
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
        self.assertEqual(self.read(run_id="r" * 64, job_id="j" * 64)["total"], 999)

    def test_text_planted_in_the_file_is_made_safe_again(self):
        self.put({**build(), "blocked": SECRET, "preview": r"C:\Users\x\a.txt", "next": "a\ud800b"})
        row = self.read()
        self.assertEqual((row["blocked"], row["preview"], row["next"]), (SECRET_LINE, "[PATH]", "ab"))
        self.assertEqual(self.read(redact=None)["step"], SECRET_LINE)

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
            "C:\u200b\\Users\\someone": SECRET_LINE,  # joined again once the zero-width is gone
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


if __name__ == "__main__":
    unittest.main()
