"""AUTOUP1BC: a quality brain failure (empty, unreadable, timeout) shows one fixed retry line under its word.

Nothing is re-run and no effort changes: the hint is text only, derived at render from the kept FAILCODE1
code. The host is tests.test_fail_show.ShowHost (service_host.build, in-process net server, LOCAL_DEVICE,
the real talk_tg_out.step over a fake client); no real brain, model, network, data/ or real talk/ folder.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import brain_port, talk_tg_out
from jarvis.face import local_service, port
from jarvis.talk_boundary import FAILED_TEXT
from tests import adversarial
from tests import test_fail_show as fs

HINT = local_service.RETRY_HINT
RAW = ("timeout", "empty", "unreadable")  # raw code words never shown
QUALITY = {"q-timeout": "zaman aşımı\n" + HINT, "q-empty": "boş yanıt\n" + HINT,
           "q-unreadable": "okunamadı\n" + HINT}
EXTRA = {  # N1/N2: non-quality answers this file adds to the fake brain
    "q-badpacket": brain_port.Failure("bad_packet", "x", fs.COUNTERS),
    "q-quota": brain_port.Failure("quota", "x", fs.COUNTERS),  # not a FAILURES key: folds to internal
    "q-outcome": brain_port.Failure("unknown_outcome", "x", fs.COUNTERS),
}
PLAIN = {"q-busy": "meşgul", "q-exit": "beyin hatası", "q-runner": "beyin hatası", "q-internal": "beyin hatası",
         "q-unknown": "beyin hatası", "q-oversized": "bilinmeyen hata",
         "q-badpacket": "bilinmeyen hata", "q-raise": "beyin hatası", "q-quota": "beyin hatası",
         "q-outcome": "beyin hatası"}


class HintHost(fs.ShowHost):
    def setUp(self):
        self.enterContext(mock.patch.dict(fs.ANSWERS, EXTRA))
        self.ask = self.enterContext(mock.patch.object(fs.ShowBrain, "ask", autospec=True,
                                                       side_effect=fs.ShowBrain.ask))
        super().setUp()

    def run_turns(self, questions):
        for i, q in enumerate(questions):  # TURNQUEUE1R: one turn at a time
            self.send("local", q)
            self.wait(list(questions)[:i + 1])

    def shown(self):
        """Reply row texts only: the question rows carry the q-* asks themselves."""
        return [r.text for r in self.host._service.view(port.LOCAL_DEVICE).rows if r.entry_id.startswith("reply:")]


class HintHostTest(HintHost):
    def test_n3_n6_n7_quality_turns_show_the_hint_once_asked_once(self):
        self.run_turns([*QUALITY, "hello"])
        local, (remote, _body) = self.local(), self.remote()
        adversarial.each(self, sorted(QUALITY), lambda q: self.assertEqual(local[q], (QUALITY[q], True)))
        adversarial.each(self, sorted(QUALITY), lambda q: self.assertEqual(remote[q], (QUALITY[q], True)))
        self.assertEqual(sorted(t for t, _raw in self.sent), sorted([*QUALITY.values(), "pong"]))  # N6 phone
        self.assertEqual((local["hello"], remote["hello"]), (("pong", False), ("pong", False)))  # N10
        asked = [c.args[1] for c in self.ask.call_args_list]
        self.assertEqual(sorted(asked), sorted([*QUALITY, "hello"]))  # N3: each turn asked exactly once
        for c in self.ask.call_args_list:
            self.assertLessEqual(set(c.kwargs), {"entry"})  # N3: no effort or escalation argument
        for word in RAW:  # N7: no raw code word in a row or a phone send
            self.assertFalse(any(word in t for t in self.shown()), word)
            self.assertFalse(any(word in t for t, _raw in self.sent), word)
        for probe in fs.PROBES:
            self.assertFalse(any(probe in raw for _t, raw in self.sent), probe)
            self.assertFalse(any(probe in t for t in self.shown()), probe)
        with self.svc._vlock:  # N8: the talk record keeps FAILED_TEXT; the hint is view-only
            failed = [t["reply"] for t in self.svc._model["turns"] if t["state"] == "failed"]
        self.assertEqual(failed, [FAILED_TEXT] * 3)
        self.assertEqual(port.Row.__slots__, fs.ROW_SLOTS)

    def test_n1_n2_non_quality_failures_show_no_hint(self):
        self.run_turns(list(PLAIN))
        self.check_words(PLAIN)  # exact equality on window, remote and phone: no hint anywhere
        self.assertFalse(any(HINT in t for t in self.shown()))
        self.assertFalse(any(HINT in raw for _t, raw in self.sent))
        self.assertEqual(len(self.ask.call_args_list), len(PLAIN))  # N3: no rerun on any failure

    def test_n5_absent_code_shows_no_hint(self):
        self.run_turns(["q-empty"])
        with self.svc._vlock:
            self.svc._fail_codes.clear()  # as after a restart: the code is memory-only
        self.send("local", "hello")
        self.wait(["q-empty", "hello"])
        self.assertEqual(self.local()["q-empty"], ("bilinmeyen hata", True))
        self.assertEqual(self.remote()[0]["q-empty"], ("bilinmeyen hata", True))
        reply_id = next(r.entry_id for r in self.host._service.view(port.LOCAL_DEVICE).rows if r.failed)
        self.assertEqual(self.svc.fail_word_for(reply_id), "bilinmeyen hata")


class FailTextTest(unittest.TestCase):
    def test_n1_only_quality_codes_get_the_hint(self):
        for code in brain_port.FAILURES:
            want = local_service.fail_word(code) + ("\n" + HINT if code in RAW else "")
            self.assertEqual(local_service.fail_text(code), want, code)
        self.assertEqual(local_service.QUALITY_CODES, frozenset(RAW))
        self.assertEqual(HINT, "Yüksek çabayla denenebilir.")  # D1

    def test_n4_malformed_codes_get_no_hint_and_never_raise(self):
        class Sub(str):
            pass

        values = [None, 7, 10**400, b"timeout", Sub("timeout"), Sub("empty"), "", "TIMEOUT", " timeout",
                  "timeout ", ["timeout"], {"empty"}, object(), *adversarial.HOSTILE_TEXT,
                  *adversarial.HOSTILE_PATH_PARTS]
        adversarial.each(self, values,
                         lambda v: self.assertEqual(local_service.fail_text(v), "bilinmeyen hata"))

    def test_n6_phone_text_is_the_window_text_and_fits_the_cap(self):
        self.assertLessEqual(local_service.QUALITY_CODES,
                             set(local_service.FAIL_WORDS) & set(brain_port.FAILURES))
        lookup = local_service.LocalService.fail_word_for
        for code in sorted(local_service.QUALITY_CODES):
            text = local_service.fail_text(code)
            self.assertEqual(lookup(NS(_fail_codes={"in:pc:x": code}), "reply:x"), text)
            self.assertTrue(0 < len(text) <= talk_tg_out._WORD_CAP, (text, len(text)))
            self.assertEqual(local_service.fail_word(code) + "\n" + HINT, text)  # fail_word stays bare


class UntouchedModulesTest(unittest.TestCase):
    def test_n9_hint_lives_only_in_local_service(self):
        """N9: the brain runtime, auto-upgrade and phone copy modules never learn the hint; it is a face render detail."""
        jarvis_dir = Path(local_service.__file__).resolve().parents[1]
        needles = ("RETRY_HINT", "QUALITY_CODES", "fail_text", HINT, "çabayla")  # stem: a reworded copy
        own_path = jarvis_dir / "face" / "local_service.py"
        own = own_path.read_text(encoding="utf-8")
        self.assertEqual([n for n in needles if n not in own], [])  # the scan finds what it looks for
        others = [p for p in jarvis_dir.rglob("*.py") if p.resolve() != own_path.resolve()]
        names = {p.name for p in others}
        self.assertLessEqual({"brain_runtime.py", "brain_autoup.py", "talk_tg_out.py"}, names)
        for path in others:  # every other runtime module, not only the three the map names
            text = path.read_text(encoding="utf-8")
            self.assertEqual([n for n in needles if n in text], [], str(path))
        self.assertNotIn("talk_tg_out", own)  # N6: local_service never imports the phone copy module


if __name__ == "__main__":
    unittest.main()
