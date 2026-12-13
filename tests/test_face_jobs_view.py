"""Contract tests for the common PC job panes."""

import ast
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import MappingProxyType

from jarvis.face import jobs_view, port
from jarvis.job_registry import Job, View, build_view
from tests import adversarial


def _job(job_id="root", state="running", **fields):
    values = dict(title="İş", kind="speech", parent=None, stoppable=True, started=0, ended=None)
    return Job(id=job_id, state=state, **(values | fields))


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
                      replace(view, scheduled=None), replace(view, scheduled_hidden=1)):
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


class FailWordsTests(unittest.TestCase):
    """FAILVIS1: a failed brain_turn row carries the one table word; every other row is unchanged."""

    PLAIN = "başarısız"

    def view(self):
        return View((_job("run", kind="brain_turn"),), (
            _job("t1", "failed", kind="brain_turn", ended=6), _job("t2", "failed", kind="brain_turn", ended=5),
            _job("sp", "failed", kind="speech", ended=4), _job("st", "stopped", kind="brain_turn", ended=3),
            _job("uo", "unknown_outcome", kind="brain_turn", ended=2), _job("ok", "done", kind="brain_turn", ended=1)),
            (), True)

    def test_a3_none_is_byte_identical(self):
        base = jobs_view.build(self.view())
        self.assertEqual(json.dumps(jobs_view.build(self.view(), None, None)), json.dumps(base))
        self.assertEqual([i["state"] for i in base["done"]],
                         ["başarısız", "başarısız", "başarısız", "durduruldu", "Sonuç bilinmiyor", "bitti"])

    def test_a1_each_table_word_and_other_rows_unchanged(self):
        base = jobs_view.build(self.view())

        def check(word):
            out = jobs_view.build(self.view(), None, {"t1": word, "sp": word, "st": word, "uo": word, "ok": word})
            self.assertEqual([i["state"] for i in out["done"][:2]], ["başarısız · " + word, self.PLAIN])
            self.assertEqual(json.dumps(out["done"][2:]), json.dumps(base["done"][2:]))  # speech/stopped/unknown/done
            self.assertEqual(json.dumps(out["running"]), json.dumps(base["running"]))
            self.assertTrue(port.is_canonical_jobs(out))
        adversarial.each(self, sorted({*port.FAIL_WORDS.values(), port.UNKNOWN_FAIL_WORD}), check)

    def test_a2_malformed_word_keeps_plain_text_and_no_bad_word_is_canonical(self):
        class Sub(str):
            pass

        words = [None, b"me\xc5\x9fgul", ["meşgul"], "", " ", "meşgul\x00", "\x1b[31m", "ş" * 25, Sub("meşgul"),
                 *(v for v in adversarial.HOSTILE_NUMBERS if type(v) is not str)]

        def plain(word):
            out = jobs_view.build(self.view(), None, {"t1": word})
            self.assertEqual([i["state"] for i in out["done"][:2]], [self.PLAIN, self.PLAIN])
            self.assertTrue(port.is_canonical_jobs(out))
        adversarial.each(self, words, plain)
        maps = [MappingProxyType({"t1": "meşgul"}), [("t1", "meşgul")], "t1", 7, object()]
        adversarial.each(self, maps, lambda m: self.assertEqual(
            [i["state"] for i in jobs_view.build(self.view(), None, m)["done"][:2]], [self.PLAIN, self.PLAIN]))

        def refused(word):  # a raw code or any non-table text never passes the port's board check
            out = jobs_view.build(self.view(), None, {"t1": word})
            self.assertTrue(out["done"][0]["state"] == self.PLAIN or not port.is_canonical_jobs(out))
        adversarial.each(self, ["meşgul ", "MEŞGUL", *port.FAIL_WORDS, "no_such_code", *adversarial.HOSTILE_TEXT,
                                *(v for v in adversarial.HOSTILE_NUMBERS if type(v) is str)],
                         refused)

    def test_f2_decorated_state_only_on_brain_turn_rows(self):  # FAILVIS1RFIX F2
        def pane(kind, state):
            item = {"id": "t1", "kind": kind, "title": "İş", "state": state, "stoppable": False, "parent": None}
            return {"skipped": 0, "running": [], "done": [item]}
        decorated = sorted(port.FAIL_STATE_PREFIX + w for w in {*port.FAIL_WORDS.values(), port.UNKNOWN_FAIL_WORD})
        adversarial.each(self, decorated, lambda s: self.assertTrue(port.is_canonical_jobs(pane("brain_turn", s))))
        kinds = ["speech", "brain", "brain_turn ", "Brain_turn", "brain_turn\x00", "x" * 32]
        adversarial.each(self, [(k, s) for k in kinds for s in decorated],
                         lambda ks: self.assertFalse(port.is_canonical_jobs(pane(*ks))))
        adversarial.each(self, kinds, lambda k: self.assertTrue(port.is_canonical_jobs(pane(k, "başarısız"))))
