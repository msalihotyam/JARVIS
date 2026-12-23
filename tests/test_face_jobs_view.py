"""Contract tests for the common PC job panes."""

import ast
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import MappingProxyType

from jarvis.face import jobs_view
from jarvis.job_registry import Job, View, build_view
from tests import adversarial


def _job(job_id="root", state="running", **fields):
    values = dict(title="İş", kind="speech", parent=None, stoppable=True, started=0, ended=None)
    return Job(id=job_id, state=state, **(values | fields))


def port_cap():
    """port.JOB_RUNNING_CAP, read from the source so this file's import stays as it was."""
    text = (Path(__file__).resolve().parents[1] / "jarvis" / "face" / "port.py").read_text(encoding="utf-8")
    return next(node.value.value for node in ast.parse(text).body if isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "JOB_RUNNING_CAP")


class JobsViewTests(unittest.TestCase):
    def test_predator_local_registry_view(self):
        root = _job()
        child = _job("child", parent=root.id, stoppable=False, started=1)
        self.assertEqual(jobs_view.build(build_view([child, root])), {
            "running": [
                {"id": "root", "kind": "speech", "title": "İş", "state": "sürüyor",
                 "stoppable": True, "parent": None},
                {"id": "child", "kind": "speech", "title": "İş", "state": "sürüyor",
                 "stoppable": False, "parent": "root"},
            ],
            "done": [],
            "skipped": 0,
        })

    def test_nitro_remote_common_view_honors_scheduling_flag(self):
        scheduled = _job("next", "scheduled", stoppable=False)
        view = View((), (), (scheduled,), False)
        self.assertEqual(jobs_view.build(view), {
            "running": [], "done": [], "skipped": 0,
            "scheduled": [{"id": "next", "kind": "speech", "title": "İş", "state": "zamanlanmış",
                           "stoppable": False, "parent": None}],
        })
        self.assertEqual(jobs_view.build(replace(view, scheduled_hidden=True)),
                         {"running": [], "done": [], "skipped": 0})
        self.assertEqual(jobs_view.build(replace(view, scheduled=()))["scheduled"], [])

    def test_queued_row_reaches_the_view(self):  # AC2VIEW1
        out = jobs_view.build(build_view([_job("q", "queued"), _job("r")]))
        self.assertEqual(["r"], [i["id"] for i in out["running"]])
        self.assertEqual([{"id": "q", "kind": "speech", "title": "İş", "state": "sırada", "stoppable": True,
                           "parent": None}], out["queued"])
        self.assertEqual((0, []), (out["skipped"], out["done"]))
        self.assertEqual({"skipped", "running", "done"}, set(jobs_view.build(build_view([_job()]))))

    def test_a_waiting_job_shows_only_as_waiting(self):  # AC2VIEW1
        queued = _job("q", "queued")
        done = _job("d", "queued", ended=5)
        out = jobs_view.build(View((queued,), (done,), (), True, (_job("r"),)))
        self.assertEqual({"skipped": 3, "running": [], "done": [], "queued": []}, out)

    def test_waiting_rows_are_capped_and_the_rest_counted(self):  # AC2VIEW1
        self.assertEqual(jobs_view.QUEUED_LIMIT, port_cap())
        rows = tuple(_job("q%03d" % n, "queued", started=n) for n in range(jobs_view.QUEUED_LIMIT + 3))
        out = jobs_view.build(build_view(rows))
        self.assertEqual([j.id for j in rows[:jobs_view.QUEUED_LIMIT]], [i["id"] for i in out["queued"]])
        self.assertEqual(3, out["skipped"])

    def test_done_is_newest_first_and_capped_after_skips(self):
        jobs = tuple(_job(str(i), "done", ended=i) for i in range(22))
        invalid = _job("bad", "unknown", ended=100)
        out = jobs_view.build(View((), jobs[:10] + (invalid,) + jobs[10:], (), True))
        self.assertEqual([item["id"] for item in out["done"]], [str(i) for i in range(21, 1, -1)])
        self.assertEqual(out["skipped"], 1)

    def test_turkish_state_text_and_separate_reason(self):
        view = View((_job("a", "stopping"), _job("b", "stop_failed"), _job("c", "stop_failed")),
                    (_job("d", "stopped", ended=3), _job("e", "done", ended=2),
                     _job("f", "failed", ended=1)), (), True)
        reasons = MappingProxyType({"a": "ignored", "b": "\x00" + "ş" * 80 + "x", "d": "ignored"})
        out = jobs_view.build(view, reasons)
        self.assertEqual([item["state"] for item in out["running"]],
                         ["durduruluyor", "durdurulamadı", "durdurulamadı"])
        self.assertEqual([item["state"] for item in out["done"]], ["durduruldu", "bitti", "başarısız"])
        self.assertEqual(out["running"][1]["reason"], "ş" * 80)
        for item in [out["running"][0], out["running"][2], *out["done"]]:
            self.assertNotIn("reason", item)

    def test_invalid_reason_sources_are_empty(self):
        view = View((_job(state="stop_failed"),), (), (), True)
        values = adversarial.HOSTILE_NUMBERS + ([("root", "message")],)

        def check(value):
            self.assertNotIn("reason", jobs_view.build(view, value)["running"][0])
            if not isinstance(value, str):
                self.assertNotIn("reason", jobs_view.build(view, {"root": value})["running"][0])

        adversarial.each(self, values, check)
        self.assertEqual(jobs_view.build(view, {"root": ""})["running"][0]["reason"], "")

    def test_controls_are_dropped_from_title(self):
        controls = adversarial.HOSTILE_TEXT[:13] + adversarial.HOSTILE_TEXT[21:31]

        def check(value):
            clean = {"\ufeffa": "a", "\x1b[31mred": "[31mred", "a\r\nX-Injected: 1": "aX-Injected: 1"}
            view = View((_job(title=value),), (), (), True)
            self.assertEqual(jobs_view.build(view)["running"][0]["title"], clean.get(value, "ab"))

        adversarial.each(self, controls, check)

    def test_non_jobs_and_unknown_states_are_skipped(self):
        adversarial_values = adversarial.HOSTILE_NUMBERS + ({"id": "fake"},)
        view = View((*adversarial_values, _job(state="unknown"), _job(state=[]), _job()),
                    (None, _job("done", "done", ended=1)), ("scheduled",), False)
        out = jobs_view.build(view)
        self.assertEqual(out["skipped"], len(adversarial_values) + 4)
        self.assertEqual([item["id"] for item in out["running"]], ["root"])
        self.assertEqual([item["id"] for item in out["done"]], ["done"])
        self.assertEqual(out["scheduled"], [])

    def test_malformed_record_fields_are_skipped(self):
        bad = adversarial.HOSTILE_NUMBERS[-1]
        for field in ("id", "kind", "title", "stoppable", "parent", "ended"):
            with self.subTest(field=field):
                value = [] if field == "parent" else bad
                job = replace(_job(state="done", ended=1), **{field: value})
                self.assertEqual(jobs_view.build(View((), (job,), (), True)),
                                 {"running": [], "done": [], "skipped": 1})

    def test_invalid_views_are_refused(self):
        view = View((), (), (), False)
        for value in (*adversarial.HOSTILE_NUMBERS, replace(view, running=None), replace(view, done=None),
                      replace(view, scheduled=None), replace(view, scheduled_hidden=1),
                    replace(view, queued=None), replace(view, queued=[])):
            with self.subTest(value=value):
                self.assertIsInstance(jobs_view.build(value), jobs_view.Refused)

    def test_pc_consumers_can_build_concurrently_with_distinct_reasons(self):
        view = View((_job(state="stop_failed"),), (), (), True)
        ready = Barrier(2)

        def project(reason):
            ready.wait(timeout=5)
            return jobs_view.build(view, {"root": reason})

        with ThreadPoolExecutor(max_workers=2) as pool:
            local = pool.submit(project, "yerel")
            remote = pool.submit(project, "uzak")
        local_item = local.result()["running"][0]
        remote_item = remote.result()["running"][0]
        self.assertEqual((local_item["reason"], remote_item["reason"]), ("yerel", "uzak"))
        local_item.clear()
        self.assertEqual(remote_item["id"], "root")
        self.assertNotIn("reason", jobs_view.build(view)["running"][0])

    def test_imports_are_limited_to_registry_and_pure_helpers(self):
        tree = ast.parse(Path(jobs_view.__file__).read_text(encoding="utf-8"))
        allowed = {"collections.abc", "dataclasses", "unicodedata", "jarvis.job_registry"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertLessEqual({alias.name for alias in node.names}, allowed)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, allowed)
