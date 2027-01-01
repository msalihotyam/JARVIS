"""VOICECMD2: the pure voice-command dispatcher (negatives first)."""

import ast
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from jarvis.face import voice_cmd as vc
from jarvis.router_tr import Route, route

SRC = Path(__file__).resolve().parents[1] / "jarvis" / "face" / "voice_cmd.py"


def _view(*jobs, topic=None, skipped=0):
    return MappingProxyType({"jobs": tuple(jobs), "skipped": skipped, "topic": topic})


def _l0(intent):
    return Route("L0", intent, 0.95, "l0:" + intent)


class NegativeTests(unittest.TestCase):
    def test_non_l0_returns_none(self):
        view = _view(("j1", "Rapor", "running", True))
        for text in ("merhaba nasılsın", "bugün hava nasıl", "kapat"):
            self.assertIsNone(vc.decide(route(text), view), text)  # kapat: close_window stays chat today
        self.assertIsNone(vc.decide(Route("L2", "cancel", 0.95, "x"), view))
        self.assertIsNone(vc.decide(_l0("unknown_intent"), view))
        self.assertIsNone(vc.decide(None, view))

    def test_devam_edelim_is_not_resume(self):
        r = route("devam edelim")
        self.assertNotEqual(r.lane, "L0")  # VOICECMD1 pin: a proposal, never an L0 resume
        self.assertIsNone(vc.decide(r, _view()))

    def test_start_and_correct_only_ask_for_their_text(self):
        for view in (_view(("j1", "Rapor", "running", True), topic="Bütçe"), _view(), {}):
            for text, intent, ask in (("yeni iş başlat", "start", vc.ASK_START),
                                      ("işi düzelt", "correct", vc.ASK_CORRECT)):
                r = route(text)
                self.assertEqual((r.lane, r.intent), ("L0", intent), text)
                self.assertEqual(vc.decide(r, view), ask, text)  # VOICEWIRE1: a question, never an action
                self.assertIs(type(ask), vc.Ask)

    def test_the_four_questions_differ(self):
        self.assertEqual(len({vc.ASK_TOPIC, vc.ASK_CHANGE, vc.ASK_START, vc.ASK_CORRECT, vc.ASK_CANCEL}), 5)

    def test_cancel_zero_jobs_asks(self):
        self.assertEqual(vc.decide(route("iptal"), _view()), vc.ASK_CANCEL)
        self.assertEqual(vc.decide(route("iptal"), _view(("j1", "Rapor", "done", True))), vc.ASK_CANCEL)
        self.assertEqual(vc.decide(route("iptal"), MappingProxyType({})), vc.ASK_CANCEL)
        self.assertEqual(vc.decide(route("iptal"), _view(("c1", "Konveyör", "running", False))), vc.ASK_CANCEL)

    def test_cancel_two_jobs_asks(self):
        action = vc.decide(route("durdur"), _view(("j1", "Gizli rapor", "running", True), ("j2", "Özel iş", "running", True)))
        self.assertEqual(action, vc.ASK_CANCEL)
        self.assertNotIn("Gizli", action.text)
        self.assertNotIn("j1", action.text)

    def test_cancel_skips_unknown_outcome_and_stop_failed(self):
        only_bad = _view(("j1", "A", "unknown_outcome", True), ("j2", "B", "stop_failed", True))
        self.assertEqual(vc.decide(route("iptal"), only_bad), vc.ASK_CANCEL)
        mixed = _view(("j1", "A", "unknown_outcome", True), ("j2", "B", "stop_failed", True), ("j3", "C", "running", True))
        self.assertEqual(vc.decide(route("iptal"), mixed), vc.Confirm(vc.StopJob("j3")))

    def test_neg_duplicate_job_id_asks(self):
        dup = _view(("j1", "A", "running", True), ("j1", "B", "done", True))
        self.assertEqual(vc.decide(route("iptal"), dup), vc.ASK_CANCEL)
        self.assertEqual(vc.decide(route("iptal"), _view(("j1", "A", "running", True), ("j1", "A", "running", True))),
                         vc.ASK_CANCEL)

    def test_neg_a_list_not_surely_full_says_at_least_and_cancel_asks(self):
        one = ("j1", "A", "running", True)
        views = [_view(one, skipped=n) for n in (1, 200, -1, None, True, False, 0.0, 1.0, "0", [])]
        views.append(MappingProxyType({"jobs": (one,)}))  # no such field at all
        for view in views:
            self.assertEqual(vc.decide(route("durum"), view), vc.StatusText("en az 1 iş sürüyor."), view)
            self.assertEqual(vc.decide(route("iptal"), view), vc.ASK_CANCEL, view)
        self.assertEqual(vc.decide(route("durum"), _view(one)), vc.StatusText("1 iş sürüyor."))
        self.assertEqual(vc.decide(route("iptal"), _view(one)), vc.Confirm(vc.StopJob("j1")))

    def test_neg_no_row_left_of_a_cut_list_never_says_there_is_no_job(self):
        for view in (_view(skipped=1), _view(None), MappingProxyType({})):
            self.assertEqual(vc.decide(route("durum"), view), vc.StatusText("Süren iş görünmüyor, ama liste eksik."), view)

    def test_neg_jobs_not_a_sequence_is_no_jobs(self):
        for jobs in ({("j1", "A", "running", True): 1}, True, 5, "j1", None):
            view = MappingProxyType({"jobs": jobs, "skipped": 0})
            self.assertEqual(vc.decide(route("iptal"), view), vc.ASK_CANCEL, repr(jobs))
            self.assertEqual(vc.decide(route("durum"), view), vc.StatusText("Süren iş yok."), repr(jobs))

    def test_neg_intent_not_a_string_returns_none(self):
        for intent in ([], {}, None, 5):  # an unhashable intent must not raise
            self.assertIsNone(vc.decide(SimpleNamespace(lane="L0", intent=intent), _view()), repr(intent))

    def test_neg_view_not_a_mapping_returns_none(self):
        class GetOnly:
            def get(self, key, default=None):
                return (("j1", "A", "running", True),) if key == "jobs" else default
        for view in (None, [("j1", "A", "running", True)], GetOnly(), "jobs", 5):
            for text in ("iptal", "durum", "yeni konu", "duraklat"):
                self.assertIsNone(vc.decide(route(text), view), (repr(view), text))
        self.assertEqual(vc.decide(route("iptal"), {"jobs": [("j1", "A", "running", True)], "skipped": 0}),
                         vc.Confirm(vc.StopJob("j1")))  # a plain dict and a list container are fine

    def test_neg_str_subclass_row_makes_cancel_ask(self):
        class S(str):
            pass
        good = ("j2", "B", "running", True)
        for bad in (("bad",), ["j4", "D", "running", True], ("j5", "E", "running", 1), (S("j6"), "F", "running", True),
                    ("j7", S("G"), "running", True), ("j8", "H", S("running"), True)):
            self.assertEqual(vc.decide(route("iptal"), _view(good, bad)), vc.ASK_CANCEL, repr(bad))
            self.assertEqual(vc.decide(route("durum"), _view(good, bad)), vc.StatusText("en az 1 iş sürüyor."), repr(bad))

    def test_resume_needs_confirm(self):
        for text in ("devam et", "devam"):
            action = vc.decide(route(text), _view(("j1", "A", "unknown_outcome", True)))
            self.assertEqual(action, vc.Confirm(vc.ConveyorControl("resume")), text)
            self.assertIsNot(type(action), vc.ConveyorControl)


class ActionTests(unittest.TestCase):
    def test_status_touches_nothing(self):
        rows = (("j1", "Gizli rapor", "running", True), ("j2", "B", "done", True), ("j3", "C", "done", True))
        view = _view(*rows)
        action = vc.decide(route("durum"), view)
        self.assertEqual(action, vc.StatusText("1 iş sürüyor."))
        self.assertNotIn("Gizli", action.text)
        self.assertEqual(view["jobs"], rows)
        self.assertEqual(vc.decide(route("durum"), _view()), vc.StatusText("Süren iş yok."))

    def test_a_waiting_job_is_named_as_waiting(self):
        run, wait = ("j1", "A", "running", True), ("j2", "B", "queued", False)
        self.assertEqual(vc.decide(route("durum"), _view(run, wait)), vc.StatusText("1 iş sürüyor, 1 sırada."))
        self.assertEqual(vc.decide(route("durum"), _view(wait)), vc.StatusText("1 iş sırada."))

    def test_status_counts_only_the_open_states(self):
        ended = [(f"d{n}", "A", state, True) for n, state in
                 enumerate(["done"] * 25 + ["failed", "stopped", "stop_failed", "unknown_outcome", "unknown"])]
        run, run2 = ("j1", "A", "running", True), ("j2", "B", "running", False)
        later, ending = ("j3", "C", "scheduled", False), ("j4", "D", "stopping", False)
        for rows, whole in (((run, run2, later), "2 iş sürüyor, 1 zamanlanmış."), ((run,), "1 iş sürüyor."),
                            ((ending, later, run), "1 iş sürüyor, 1 zamanlanmış, 1 durduruluyor."),
                            ((later,), "1 iş zamanlanmış."), ((ending,), "1 iş durduruluyor.")):
            for more in ((), ended):  # ended work changes nothing: neither a total nor a word of it
                self.assertEqual(vc.decide(route("durum"), _view(*more, *rows)), vc.StatusText(whole), rows)
                self.assertEqual(vc.decide(route("durum"), _view(*rows, *more, skipped=1)),
                                 vc.StatusText("en az " + whole), rows)
        self.assertEqual(vc.decide(route("durum"), _view(*ended)), vc.StatusText("Süren iş yok."))
        self.assertEqual(vc.decide(route("durum"), _view(*ended, skipped=1)),
                         vc.StatusText("Süren iş görünmüyor, ama liste eksik."))

    def test_cancel_single_stoppable_returns_confirm(self):
        view = _view(("j1", "A", "done", True), ("j2", "B", "running", True), ("c1", "Konveyör", "running", False))
        action = vc.decide(route("iptal et"), view)
        self.assertEqual(action, vc.Confirm(vc.StopJob("j2")))  # D2: never a bare StopJob
        self.assertIsNot(type(action), vc.StopJob)

    def test_pause_maps_conveyor_pause(self):
        for text in ("duraklat", "beklet"):
            self.assertEqual(vc.decide(route(text), _view()), vc.ConveyorControl("pause"), text)
        self.assertIs(vc.CONTROL, vc.ConveyorControl)

    def test_new_topic_maps_topic_open(self):
        self.assertEqual(vc.decide(route("yeni konu"), _view(topic="  Bütçe  ")), vc.TopicOpen("Bütçe"))
        for topic in (None, "", "   ", 7):
            self.assertEqual(vc.decide(route("konu degistir"), _view(topic=topic)), vc.ASK_CHANGE, repr(topic))
            self.assertEqual(vc.decide(route("yeni konu"), _view(topic=topic)), vc.ASK_TOPIC, repr(topic))

    def test_change_topic_still_opens_topic_flow(self):
        r = route("konu değiştir")
        self.assertEqual((r.lane, r.intent), ("L0", "change_topic"))
        self.assertEqual(vc.decide(r, _view(topic="  Bütçe  ")), vc.TopicOpen("Bütçe"))
        self.assertEqual(vc.decide(r, _view()), vc.ASK_CHANGE)
        self.assertEqual(vc.decide(route("yeni konu"), _view()), vc.ASK_TOPIC)  # VOICEWIRE1: its own question

    def test_day_summary_maps_summary(self):
        self.assertEqual(vc.decide(_l0("day_summary"), _view(("j1", "A", "done", True))), vc.DaySummary())

    def test_warm_on_off_hold_commands(self):
        for text, want in (("sıcak tut", vc.Warm("on")), ("sıcak tutma", vc.Warm("off")),
                           ("15 dakika sıcak tut", vc.Warm("hold", 15)), ("120 dk sıcak tut", vc.Warm("hold", 120))):
            self.assertEqual(vc.decide(route(text), _view()), want, text)

    def test_neg_forged_hold_minutes_are_no_command(self):
        for tail in ("", "0", "05", "1000", "-5", "1.5", "x", " 5", "5 ", "\u0661"):
            self.assertIsNone(vc.decide(_l0("warm_hold:" + tail), _view()), repr(tail))
        self.assertIsNone(vc.decide(Route("L2", "warm_hold:5", 0.95, "x"), _view()))

    def test_module_imports_no_io(self):
        mods = set()
        for node in ast.walk(ast.parse(SRC.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add(node.module or "")
        self.assertEqual(mods, {"dataclasses"})
        self.assertFalse(any(n in SRC.read_text(encoding="utf-8") for n in ("open(", "__import__", "importlib")))


if __name__ == "__main__":
    unittest.main()
