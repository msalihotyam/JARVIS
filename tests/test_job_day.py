"""AC9JOURNAL1: the day journal of jobs. Temp folder and an injected clock only."""

import dataclasses
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import day_summary, dora_screen, job_day, job_sources
from jarvis import job_registry as jr

NOON = 1_797_930_000  # 2026-12-22 12:00 at UTC+3
DAY = 86_400
TODAY, YESTERDAY, OLD = (f"job_day-2026-12-{d}.jsonl" for d in (22, 21, 20))
GOOD = {"id": "a", "kind": "speech", "title": "iş", "state": "done", "started": NOON * 1000, "ended": NOON * 1000}


def job(id="a", state="running", title="kahve listesi", start=NOON, kind="speech"):
    ms = start * 1000
    ended = ms + 5 if state in jr.ENDED_STATES else None
    return jr.Job(id, kind, title, state, None, False, ms, ended)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name, "journal")
        self.dir.mkdir()
        self.deny = Path(tmp.name, "deny.json")
        self.deny.write_text(json.dumps({"version": 1, "shapes": [], "words": ["zebra"]}), encoding="utf-8")
        patcher = mock.patch.object(dora_screen, "DENY_PATH", self.deny)
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, *jobs, wall=NOON):
        for item in jobs:
            self.assertIsNone(job_day.append(self.dir, item, wall))

    def refused(self, got, reason):
        self.assertEqual(got, jr.Refused(reason))

    def raw(self, data, name=TODAY):
        (self.dir / name).write_bytes(data)


class ContractTests(Base):
    def test_neg_corrupt_file_reports_unreadable_not_empty(self):
        for name in (TODAY, YESTERDAY):
            with self.subTest(name):
                self.raw(b"\x00\xff garbage\n", name)
                self.refused(job_day.load(self.dir, NOON), "unreadable")
                (self.dir / name).unlink()
        self.assertEqual(day_summary.summarize_at(jr.Refused("unreadable"), NOON), day_summary.REFUSED)

    def test_neg_one_bad_line_closes_the_file(self):
        self.put(job("a", "done"), job("b", "done"))
        with open(self.dir / TODAY, "ab") as f:
            f.write(b"{}\n")
        self.put(job("c", "done"))
        self.refused(job_day.load(self.dir, NOON), "unreadable")

    def test_neg_unknown_never_becomes_done(self):
        self.put(job(state="running"), job(state="unknown_outcome"), job(state="running"), job(state="done"))
        self.assertEqual([r[1] for r in job_day.load(self.dir, NOON)], ["unknown_outcome"])
        self.put(job("b", "running"))  # no end was ever seen: still running, never an end claim
        self.assertEqual(job_day.load(self.dir, NOON)[1][1::2], ("running", None))

    def test_neg_same_job_after_restart_counted_once(self):
        wall = [NOON]
        before = job_sources.make(self.dir / "state1", clock=lambda: wall[0])
        job_id = before.begin("brain_turn", "kahve listesi", stoppable=True)
        self.put(*before.jobs())
        wall[0] = NOON + 60
        after = job_sources.make(self.dir / "state2", clock=lambda: wall[0])
        self.assertEqual(after.recovered({"in:pc:turn-1": job_id}), 1)
        self.put(*after.jobs(), wall=wall[0])
        rows = job_day.load(self.dir, wall[0])
        self.assertEqual([r[1] for r in rows], ["unknown_outcome"])
        self.assertTrue(day_summary.summarize_at(rows, wall[0]).startswith("Bugün 1 iş:"))

    def test_neg_restart_after_midnight_counted_once(self):
        self.put(job(state="running", start=NOON - DAY), wall=NOON - DAY)
        self.put(job(state="done", start=NOON - DAY))
        self.assertEqual(len(list(self.dir.iterdir())), 2)
        self.assertEqual([r[1] for r in job_day.load(self.dir, NOON)], ["done"])

    def test_neg_recovery_after_midnight_stays_on_the_day_the_job_began(self):
        begun, wall = NOON - 43_800, [NOON - 43_800]  # 2026-12-21 23:50
        before = job_sources.make(self.dir / "state1", clock=lambda: wall[0])
        job_id = before.begin("brain_turn", "kahve listesi", stoppable=True)
        self.put(*before.jobs(), wall=begun)
        wall[0] = NOON
        after = job_sources.make(self.dir / "state2", clock=lambda: wall[0])
        self.assertEqual(after.recovered({"in:pc:turn-1": job_id}), 1)
        self.assertEqual([(j.title, j.started) for j in after.jobs()], [("Tur turn-1", NOON * 1000)])
        self.put(*after.jobs(), wall=NOON)
        rows = job_day.load(self.dir, NOON)
        self.assertEqual(rows, [("kahve listesi", "unknown_outcome", begun * 1000, NOON * 1000)])
        self.assertEqual(day_summary.summarize_at(rows, NOON), day_summary.EMPTY)
        self.assertEqual(day_summary.summarize_at(rows, begun),
                         "Bugün 1 iş: 1 sonucu bilinmiyor\n• kahve listesi — sonucu bilinmiyor")

    def test_neg_a_job_is_all_its_rows(self):
        self.put(job(title="Zebra planı", start=NOON - 9))  # screened: stored as ""
        self.put(job(title="ilk", start=NOON - 5), job(state="unknown_outcome", title="son", start=NOON))
        self.put(job(state="done", title="geç", start=NOON + 5))
        self.assertEqual(job_day.load(self.dir, NOON),
                         [("ilk", "unknown_outcome", (NOON - 9) * 1000, NOON * 1000 + 5)])

    def test_older_row_read_last_does_not_win(self):
        """The clock is set back over midnight: the newer row lies in the file that is read first."""
        midnight = NOON - 43_200
        for state in ("done", "failed", "stopped", "unknown_outcome"):
            with self.subTest(state=state):
                self.put(job(state, start=midnight + 5), wall=midnight + 5)
                self.put(job(state, state, start=midnight + 5), wall=midnight - 60)
        rows = job_day.load(self.dir, NOON)
        ms = (midnight + 5) * 1000
        self.assertEqual(rows, [("kahve listesi", s, ms, ms + 5) for s in ("done", "failed", "stopped", "unknown_outcome")])

    def test_merged_day_keeps_the_first_start(self):
        """The clock is set back over midnight: the job's first row lies in the file that is read last."""
        midnight = NOON - 43_200
        for state in ("running", "done"):
            with self.subTest(state=state):
                self.put(job(state, state, start=midnight + 50), wall=midnight - 60)
                self.put(job(state, start=midnight + 5), wall=midnight + 5)
        first, ms = (midnight + 5) * 1000, (midnight + 50) * 1000
        self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)],
                         [("running", first, None), ("done", first, ms + 5)])

    def test_neg_older_row_with_a_later_start_does_not_move_the_first(self):
        midnight = NOON - 43_200
        done = dataclasses.replace(job(state="done", start=midnight + 5), ended=(midnight + 50) * 1000)
        self.put(done, wall=midnight - 60)
        self.put(job(start=midnight + 20), wall=midnight + 20)
        self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)],
                         [("done", (midnight + 5) * 1000, (midnight + 50) * 1000)])

    def test_unknown_that_began_earlier_gives_the_first_start(self):
        for ended, name in ((NOON - 5, "before the other start"), (NOON + 5, "after both")):
            with self.subTest(name):
                (self.dir / TODAY).unlink(missing_ok=True)
                (self.dir / YESTERDAY).unlink(missing_ok=True)
                self.put(job(state="done", start=NOON), wall=NOON - DAY)
                lost = job(state="unknown_outcome", start=NOON - 9)
                self.put(dataclasses.replace(lost, ended=ended * 1000))
                self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)],
                                 [("unknown_outcome", (NOON - 9) * 1000, ended * 1000)])

    def test_clock_set_back_in_one_file_keeps_the_first_start_for_a_rerun(self):
        back = job(state="done", start=NOON - 60)
        self.put(job(start=NOON), back)
        self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)], [("done", back.started, back.ended)])
        self.put(job(start=NOON + 9))
        self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)], [("running", NOON * 1000, None)])
        self.put(job(state="done", start=NOON + 9))
        self.assertEqual([r[1:] for r in job_day.load(self.dir, NOON)], [("done", NOON * 1000, (NOON + 9) * 1000 + 5)])

    def test_newer_row_with_an_earlier_start_does_not_move_the_first(self):
        self.put(job(start=NOON), wall=NOON - DAY)
        self.put(job(state="done", start=NOON - 1), job(start=NOON - 9))
        done = dataclasses.replace(job("b", "done", start=NOON - 9), ended=NOON * 1000 + 7)
        self.put(job("b", start=NOON), wall=NOON - DAY)
        self.put(done)
        self.assertEqual(job_day.load(self.dir, NOON)[1][1:], ("done", NOON * 1000, NOON * 1000 + 7))

    def test_unknown_in_the_later_file_stays_final(self):
        self.put(job(state="done", start=NOON), wall=NOON - DAY)
        self.put(job(state="unknown_outcome", start=NOON - 9))
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("unknown_outcome", (NOON - 9) * 1000 + 5)])

    def test_end_at_the_moment_of_the_start_is_newer(self):
        done = job(state="done")
        self.put(dataclasses.replace(done, ended=done.started), wall=NOON - DAY)
        self.put(job())
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("done", NOON * 1000)])

    def test_job_started_again_the_next_day_is_running(self):
        self.put(job(state="done", start=NOON - DAY), wall=NOON - DAY)
        self.put(job())
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("running", None)])

    def test_job_run_again_after_its_finish_line_is_not_done(self):
        """A conv job id is used again: today's file repeats yesterday's finish, then holds the new run."""
        old = NOON - DAY
        for ended in ("done", "failed", "stopped"):
            for state in ("running", "stopping", "stop_failed"):
                self.put(job(ended + state, ended, start=old), wall=old)
                self.put(job(ended + state, ended, start=old), job(ended + state, state, start=old + 60))
        rows = job_day.load(self.dir, NOON)
        self.assertEqual([r[1:] for r in rows],
                         [(s, old * 1000, None) for s in ("running", "stopping", "stop_failed")] * 3)

    def test_job_run_again_in_the_second_of_its_finish_is_not_done(self):
        """Conv times are whole seconds: over midnight the repeated finish line tells the new run, not the time."""
        for start in (NOON, NOON - 9):  # the same second; a clock set back between the two lines
            for ended in ("done", "failed", "stopped"):
                for state in ("running", "stopping", "stop_failed"):
                    job_id = f"{ended}{state}{start}"
                    finish = dataclasses.replace(job(job_id, ended), ended=NOON * 1000)
                    self.put(finish, wall=NOON - DAY)
                    self.put(finish, job(job_id, state, start=start))
        rows = job_day.load(self.dir, NOON)
        self.assertEqual([r[1::2] for r in rows], [(s, None) for s in ("running", "stopping", "stop_failed")] * 6)

    def test_only_a_repeated_finish_before_the_run_tells_a_new_run(self):
        done = dataclasses.replace(job(state="done", start=NOON - 60), ended=NOON * 1000)
        for name, today in (("another end", [dataclasses.replace(done, ended=NOON * 1000 - 1), job()]),
                            ("another state", [dataclasses.replace(done, state="failed"), job()]),
                            ("finish after the run", [job(start=NOON - 9), done]),
                            ("no run", [done, dataclasses.replace(done, state="failed", ended=NOON * 1000 - 1)])):
            with self.subTest(name):
                self.put(done, wall=NOON - DAY)
                self.put(*today)
                self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("done", NOON * 1000)])
                for path in self.dir.iterdir():
                    path.unlink()

    def test_second_run_that_ended_wins_over_the_first(self):
        self.put(job(state="failed", start=NOON - DAY), wall=NOON - DAY)
        self.put(job(state="failed", start=NOON - DAY), job(start=NOON), job(state="done", start=NOON))
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("done", NOON * 1000 + 5)])

    def test_new_run_in_the_file_read_first_wins_over_the_old_finish(self):
        """The clock is set back over midnight: today's lines lie in yesterday's file and repeat the finish later."""
        self.put(job(state="done", start=NOON - 60), job(start=NOON), wall=NOON - DAY)
        self.put(job(state="done", start=NOON - 60))
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("running", None)])

    def test_rows_of_one_file_keep_their_order(self):
        self.put(job(state="done", start=NOON), job(state="running", start=NOON - 60))  # clock set back inside the day
        self.assertEqual([r[1::2] for r in job_day.load(self.dir, NOON)], [("running", None)])

    def test_later_file_wins_when_the_times_do_not_tell(self):
        self.put(job(state="stopping", start=NOON - DAY), wall=NOON - DAY)
        self.put(job(state="stop_failed", start=NOON - DAY))
        self.assertEqual([r[1] for r in job_day.load(self.dir, NOON)], ["stop_failed"])

    def test_neg_screened_title_not_written(self):
        self.put(job(title="Zebra planı", state="done"))
        self.assertNotIn(b"ebra", (self.dir / TODAY).read_bytes())
        rows = job_day.load(self.dir, NOON)
        self.assertEqual((rows[0][0], rows[0][1]), ("", "done"))
        self.assertIn(day_summary.UNTITLED, day_summary.summarize_at(rows, NOON))

    def test_neg_unreadable_deny_list_drops_the_title(self):
        self.deny.unlink()
        self.put(job())
        self.assertNotIn(b"kahve", (self.dir / TODAY).read_bytes())

    def test_more_than_20_jobs_all_kept(self):
        wall = [NOON]
        source = job_sources.make(self.dir / "state", clock=lambda: wall[0])
        for i in range(jr.DONE_LIMIT + 5):
            wall[0] += 1
            job_id = source.begin("speech", f"iş {i}", stoppable=False)
            self.put(source.jobs()[-1], wall=wall[0])
            source.end(job_id, True)
            self.put(source.jobs()[-1], wall=wall[0])
        self.assertEqual(len(source.jobs()), jr.DONE_LIMIT)
        rows = job_day.load(self.dir, wall[0])
        self.assertEqual([r[0] for r in rows], [f"iş {i}" for i in range(jr.DONE_LIMIT + 5)])
        self.assertEqual({r[1] for r in rows}, {"done"})
        self.assertTrue(day_summary.summarize_at(rows, wall[0]).startswith("Bugün 25 iş: 25 "))

    def test_old_days_dropped(self):
        keep = ("notes.txt", "job_day-2026-12-20.jsonl.bak", "xjob_day-2026-12-20.jsonl", "job_day-2026-12-23.jsonl")
        for name in keep:
            self.raw(b"x", name)
        self.put(job("old", "done"), wall=NOON - 2 * DAY)
        self.put(job("mid", "done", "dün"), wall=NOON - DAY)
        self.assertTrue((self.dir / OLD).exists())
        self.put(job("new", "done", "bugün"))
        self.assertEqual({p.name for p in self.dir.iterdir()}, {TODAY, YESTERDAY, *keep})
        self.assertEqual([r[0] for r in job_day.load(self.dir, NOON)], ["dün", "bugün"])


class GuardTests(Base):
    def test_neg_bad_clock(self):
        for wall in (None, "x", True, float("nan"), float("inf"), 10**30, -62_135_596_800):  # last: year 1, no yesterday
            with self.subTest(wall):
                self.refused(job_day.append(self.dir, job(), wall), "bad time")
                self.refused(job_day.load(self.dir, wall), "bad time")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_neg_bad_job(self):
        self.refused(job_day.append(self.dir, {"id": "a"}, NOON), "not a job")
        self.refused(job_day.append(self.dir, job(id="../x"), NOON), "bad id")
        self.refused(job_day.append(self.dir, job(title="a\nb"), NOON), "bad title")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_neg_bad_folder(self):
        for folder in (None, 3, self.dir / "absent"):
            with self.subTest(folder):
                self.refused(job_day.append(folder, job(), NOON), "io")
        self.refused(job_day.load(None, NOON), "io")
        self.assertEqual(job_day.load(self.dir / "absent", NOON), [])

    def test_neg_bad_lines(self):
        good = json.dumps(GOOD).encode()
        self.raw(good + b"\n")
        self.assertEqual(job_day.load(self.dir, NOON), [("iş", "done", NOON * 1000, NOON * 1000)])
        changes = ({"title": None}, {"title": 0}, {"title": []}, {"title": "a\nb"}, {"state": "finished"},
                   {"state": []}, {"kind": "x"}, {"kind": {}}, {"id": ""}, {"started": True}, {"started": 1.5},
                   {"started": float("nan")}, {"ended": None}, {"ended": 1}, {"extra": 1})
        bad = [json.dumps({**GOOD, **c}).encode() for c in changes]
        bad += [good[:-1] + b',"id":"b"}', b"[]", json.dumps(list(GOOD)).encode(), b"", b"[" * 100_000, '"ş"'.encode(), good.replace(b'"id": "a", ', b"")]
        for line in bad:
            with self.subTest(line[:120]):
                self.raw(line + b"\n")
                self.refused(job_day.load(self.dir, NOON), "unreadable")

    def test_neg_torn_tail(self):
        self.put(job(), job("b", "done", "SECRET iş"))
        data = (self.dir / TODAY).read_bytes()
        first, second = data.splitlines(keepends=True)
        for cut in (*range(1, len(second)), "zeros"):
            tail = b"\0" * 300 if cut == "zeros" else second[:cut]
            with self.subTest(cut):
                self.raw(first + tail)
                self.assertEqual([r[:2] for r in job_day.load(self.dir, NOON)], [("kahve listesi", "running")])
                self.assertEqual((self.dir / TODAY).read_bytes(), first + tail)  # a reader writes nothing
                with self.assertLogs(job_day._log, "WARNING") as told:
                    self.put(job("b", "done", "SECRET iş"), job("b", "done", "SECRET iş"))
                self.assertEqual((self.dir / TODAY).read_bytes(), first + second * 2)
                self.assertEqual(len(told.output), 1)  # said once, without the content
                self.assertIn("yarım kalan kayıt atıldı", told.output[0])
                self.assertNotIn("SECRET", told.output[0])

    def test_the_day_is_told_after_a_cut(self):
        self.put(job("y", "done", "dün"), wall=NOON - DAY)
        self.put(job("t", "done", "bugün"))
        for name in (YESTERDAY, TODAY):
            with open(self.dir / name, "ab") as f:
                f.write(b'{"id":"half","ki')
        self.assertEqual({r[0] for r in job_day.load(self.dir, NOON)}, {"dün", "bugün"})
        self.assertNotEqual(day_summary.summarize_at(job_day.load(self.dir, NOON), NOON), day_summary.REFUSED)
        self.put(job("n", "done", "yeni"))
        self.assertEqual({r[0] for r in job_day.load(self.dir, NOON)}, {"dün", "bugün", "yeni"})

    def test_neg_a_damaged_whole_line_is_still_refused(self):
        self.put(job())
        good = (self.dir / TODAY).read_bytes()
        for bad in (good[:20] + b"\n", good[20:], b"\0" * 9 + b"\n", b"\n"):
            for data in (bad, good + bad, good + bad + b"half", bad + good):
                with self.subTest(data[-40:]):
                    self.raw(data)
                    self.refused(job_day.load(self.dir, NOON), "unreadable")

    def test_neg_two_writers_after_a_cut_lose_no_line(self):
        for _ in range(5):
            self.put(job("old"))
            with open(self.dir / TODAY, "ab") as f:
                f.write(b'{"id":"half","ki')
            gate, results = threading.Barrier(2), []

            def run(name, gate=gate, results=results):
                gate.wait(timeout=30)
                results.append(job_day.append(self.dir, job(name, "done", name), NOON))

            threads = [threading.Thread(target=run, args=(name,)) for name in ("one", "two")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            self.assertEqual(results, [None, None])
            ids = [json.loads(line)["id"] for line in (self.dir / TODAY).read_bytes().splitlines()]
            self.assertEqual((ids[0], sorted(ids[1:])), ("old", ["one", "two"]))
            (self.dir / TODAY).unlink()

    def test_neg_the_tail_goes_only_under_the_file_lock(self):
        self.put(job())
        with open(self.dir / TODAY, "ab") as f:
            f.write(b"half")
        before = (self.dir / TODAY).read_bytes()
        with mock.patch.object(jr, "_lock", side_effect=PermissionError("held")):
            self.refused(job_day.append(self.dir, job("b"), NOON), "io")
        self.assertEqual((self.dir / TODAY).read_bytes(), before)

    def test_neg_a_failed_write_after_a_cut_leaves_whole_lines(self):
        self.put(job())
        good = (self.dir / TODAY).read_bytes()
        for name in ("write", "fsync", "ftruncate"):
            with self.subTest(name):
                self.raw(good + b"half")
                with mock.patch.object(job_day.os, name, side_effect=OSError("disk")):
                    self.refused(job_day.append(self.dir, job("b"), NOON), "io")
                self.assertEqual(len(job_day.load(self.dir, NOON)), 1)
                self.put(job("b"))
                self.assertEqual(len(job_day.load(self.dir, NOON)), 2)

    def test_neg_empty_file_gives_no_rows_and_the_next_append_finishes_it(self):
        self.put(job("y", "done", "dün"), wall=NOON - DAY)
        self.raw(b"")
        self.assertEqual([r[0] for r in job_day.load(self.dir, NOON)], ["dün"])
        self.put(job())
        self.assertEqual(len(job_day.load(self.dir, NOON)), 2)
        self.raw(b"", YESTERDAY)
        self.assertEqual(len(job_day.load(self.dir, NOON)), 1)

    def test_neg_failed_first_write_keeps_yesterday_readable(self):
        self.put(job("y", "done", "dün"), wall=NOON - DAY)
        for name in ("write", "fsync"):
            with self.subTest(name), mock.patch.object(job_day.os, name, side_effect=OSError("disk")):
                self.refused(job_day.append(self.dir, job(), NOON), "io")
            self.assertEqual((self.dir / TODAY).read_bytes(), b"")
            self.assertEqual([r[0] for r in job_day.load(self.dir, NOON)], ["dün"])

    def test_neg_folder_that_is_not_absolute(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)  # what a relative folder would reach
        drive = os.path.splitdrive(self.dir)[0]
        for folder in ("", ".", "sub", Path("sub"), drive, drive + "sub", "\\sub"):
            with self.subTest(folder), mock.patch.object(jr, "_open_plain", side_effect=AssertionError) as opened:
                self.refused(job_day.append(folder, job(), NOON), "io")
                self.refused(job_day.load(folder, NOON), "io")
                opened.assert_not_called()
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_neg_over_cap(self):
        self.raw(b"")
        os.truncate(self.dir / TODAY, jr.FILE_CAP + 1)
        self.refused(job_day.load(self.dir, NOON), "too large")
        self.refused(job_day.append(self.dir, job(), NOON), "too large")
        self.assertEqual((self.dir / TODAY).stat().st_size, jr.FILE_CAP + 1)

    def test_neg_line_that_would_pass_the_cap(self):
        self.put(job("b"))
        line = len((self.dir / TODAY).read_bytes())
        good = json.dumps(GOOD).encode() + b"\n"
        for over in (1, 0):  # one byte too many, then a line that ends exactly at the cap
            with self.subTest(over):
                data = good.rjust(jr.FILE_CAP - line + over)  # json allows leading spaces
                self.raw(data)
                if over:
                    self.refused(job_day.append(self.dir, job("b"), NOON), "too large")
                    self.assertEqual((self.dir / TODAY).stat().st_size, len(data))
                else:
                    self.put(job("b"))
                    self.assertEqual((self.dir / TODAY).stat().st_size, jr.FILE_CAP)
                    self.assertEqual(len(job_day.load(self.dir, NOON)), 2)

    def test_short_read_loses_no_job(self):
        """The system may hand over a part of what was asked for: no job is left out, no whole line is cut off."""
        self.put(*(job(f"j{n}", "done", f"iş {n}") for n in range(30)))
        data, real = (self.dir / TODAY).read_bytes(), os.read
        whole = job_day.load(self.dir, NOON)
        end = data.index(b"\n") + 1
        for part in (7, end, len(data) - 1):  # inside a line, at a line end, one byte short
            with self.subTest(part), mock.patch.object(job_day.os, "read", lambda fd, n, part=part: real(fd, min(n, part))):
                self.assertEqual(job_day.load(self.dir, NOON), whole)
                self.put(job("j0", "done", "iş 0"))
            self.assertEqual((self.dir / TODAY).read_bytes(), data + data[:end])
            self.raw(data)
        self.assertEqual(len(whole), 30)

    def test_neg_a_read_that_ends_before_the_file_is_refused(self):
        self.put(job(), job("b"))
        data, real = (self.dir / TODAY).read_bytes(), os.read
        for cut in (0, data.index(b"\n") + 1):
            left = [cut]

            def dry(fd, n, left=left):
                got = real(fd, min(n, left[0]))
                left[0] -= len(got)
                return got

            for call in (lambda: job_day.load(self.dir, NOON), lambda: job_day.append(self.dir, job("c"), NOON)):
                left[0] = cut
                with self.subTest(cut), mock.patch.object(job_day.os, "read", dry):
                    self.refused(call(), "io")
                self.assertEqual((self.dir / TODAY).read_bytes(), data)

    def test_cut_tail_does_not_count_for_the_cap(self):
        self.put(job("b"))
        line = (self.dir / TODAY).read_bytes()
        good = (json.dumps(GOOD).encode() + b"\n").rjust(jr.FILE_CAP - len(line))  # json allows leading spaces
        for tail in (b"x", line[:-1], b"\0" * len(line)):  # the last one ends exactly at the cap
            with self.subTest(len(tail)):
                self.raw(good + tail)
                self.put(job("b"))
                self.assertEqual((self.dir / TODAY).stat().st_size, jr.FILE_CAP)
                self.assertEqual(len(job_day.load(self.dir, NOON)), 2)

    def test_neg_a_tail_is_not_cut_when_the_line_is_refused(self):
        self.put(job("b"))
        line = (self.dir / TODAY).read_bytes()
        data = (json.dumps(GOOD).encode() + b"\n").rjust(jr.FILE_CAP - len(line) + 1) + b"half"
        self.raw(data)
        self.refused(job_day.append(self.dir, job("b"), NOON), "too large")
        self.assertEqual((self.dir / TODAY).read_bytes() == data, True)

    def test_merge_never_ends_before_start(self):
        """The clock is set back between two lines of a job: the run told last keeps its own start."""
        early = ((NOON - 60) * 1000, (NOON - 60) * 1000 + 5)
        for wall, state in ((NOON, "done"), (NOON, "unknown_outcome"), (NOON - DAY, "unknown_outcome")):
            with self.subTest(wall=wall, state=state):  # in one file, then over two
                self.put(job(start=NOON), wall=wall)
                self.put(job(state=state, start=NOON - 60))
                self.assertEqual(job_day.load(self.dir, NOON), [("kahve listesi", state, *early)])
            for name in (TODAY, YESTERDAY):
                (self.dir / name).unlink(missing_ok=True)

    def test_neg_not_a_plain_file(self):
        self.put(job())
        os.link(self.dir / TODAY, self.dir / "second")
        self.refused(job_day.append(self.dir, job("b"), NOON), "not a plain file")
        self.refused(job_day.load(self.dir, NOON), "not a plain file")

    def test_neg_short_or_failed_write_leaves_no_half_line(self):
        self.put(job())
        data, real = (self.dir / TODAY).read_bytes(), os.write

        def short(fd, line):
            return real(fd, line[:9])

        for name, effect in (("write", short), ("fsync", OSError("disk"))):
            with self.subTest(name), mock.patch.object(job_day.os, name, side_effect=effect):
                self.refused(job_day.append(self.dir, job("b"), NOON), "io")
            self.assertEqual((self.dir / TODAY).read_bytes(), data)
        self.put(job("b"))
        self.assertEqual(len(job_day.load(self.dir, NOON)), 2)

    def test_neg_failed_drop_never_refuses_a_stored_line(self):
        self.put(job("old"), wall=NOON - 2 * DAY)
        with mock.patch.object(job_day.os, "unlink", side_effect=PermissionError("held")):
            self.put(job("a"))
        self.assertTrue((self.dir / OLD).exists())
        self.put(job("b"))
        self.assertFalse((self.dir / OLD).exists())

    def test_neg_one_stuck_old_entry_does_not_keep_the_others(self):
        (self.dir / "job_day-2026-12-19.jsonl").mkdir()  # unlink of a folder fails; listed before OLD
        self.raw(b"x\n", OLD)
        self.put(job())
        self.assertFalse((self.dir / OLD).exists())

    def test_neg_unlistable_folder_never_refuses_a_stored_line(self):
        with mock.patch.object(job_day.os, "listdir", side_effect=PermissionError("held")):
            self.put(job())
        self.assertEqual(len(job_day.load(self.dir, NOON)), 1)

    def test_neg_nothing_dropped_when_the_line_was_not_stored(self):
        self.put(job("old"), wall=NOON - 2 * DAY)
        with mock.patch.object(job_day.os, "write", side_effect=OSError("disk")):
            self.refused(job_day.append(self.dir, job(), NOON), "io")
        self.assertTrue((self.dir / OLD).exists())

    def test_neg_both_sides_take_the_file_lock(self):
        for call in (lambda: job_day.append(self.dir, job(), NOON), lambda: job_day.load(self.dir, NOON)):
            self.put(job())
            thread_lock_held = []

            def held(fd):
                thread_lock_held.append(job_day._LOCK.locked())
                raise PermissionError("held")

            with mock.patch.object(jr, "_lock", side_effect=held):
                self.refused(call(), "io")
            self.assertEqual(thread_lock_held, [True])  # one file lock, taken inside the thread lock


if __name__ == "__main__":
    unittest.main()
