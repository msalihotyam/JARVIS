"""K69RACE1: the K69 host test sends only after both faces show the seeded talk log.

The losing order (about 1 in 3 alone): boot publishes 150 synthetic turns, the test appends 150 seeded pairs
to the talk log, and a "turns >= n" wait passes on the boot model before the worker publishes the seeded
one. The local face then sends with its anchor on the synthetic history; the worker's seeded model fills the
window without that anchor, so K77 spends the local turn unread and the K69 read wait times out. Here the
worker's seeded publish is held at a gate, so that order is forced every run.
"""
from __future__ import annotations

import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tests import test_face_show_older as so  # noqa: E402
from tests.test_face_host_feed import HostCase, until  # noqa: E402
from tests.test_face_speak_bind import window  # noqa: E402


class K69SeededRaceTests(HostCase):
    def test_seeded_waits_until_both_faces_show_the_worker_published_log(self):
        n = 150
        run = so.ShowOlderHostTests.boot(self, n)
        svc = run.svc
        real = svc.view
        svc.view = lambda *a, **k: so.fields(real(*a, **k), mode="sesli", speech_available=True)  # as K69
        local = window(svc)[0]
        local.setConnection("local", "")
        local.refresh()
        remote = so.TurnKeyedHostTests.remote_face(self, run)
        entered, gate = threading.Event(), threading.Event()
        publish = svc._publish

        def held(model):  # holds the worker before _publish takes the view lock, so faces still refresh
            if f"k69h-{n - 1}" in repr(model.get("turns")):
                entered.set()
                gate.wait()
            publish(model)

        svc._publish = held
        self.addCleanup(gate.set)  # runs before HostCase joins the worker
        raw = svc._core.p.log._raw
        for k in range(n):
            for key, kind in ((f"in:pc:k69h-{k}", "text"), (f"reply:k69h-{k}", "reply")):
                self.assertEqual("ok", raw.append(key, {"key": key, "kind": kind, "text": f"h{k}", "time": k}))
        svc._wake.set()
        self.assertTrue(until(entered.is_set))
        self.assertFalse(so.seeded((local, remote), n))  # the seeded model is built, not yet published
        gate.set()
        self.assertTrue(until(lambda: so.seeded((local, remote), n)))
        for face in (local, remote):
            self.assertIn(f"reply:k69h-{n - 1}", so.ids(face._vm))
            self.assertIsNone(face._await_turn)  # the wait itself sends and reads nothing


if __name__ == "__main__":
    import unittest

    unittest.main()
