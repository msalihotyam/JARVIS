"""AC7ACCEPT4: the accept card and the page of a delivery, in the real window of this PC (offscreen).

The service is service_host's own build in a temp home. The window is FaceWindow.qml over a RemoteService on the loopback
address with the key that the service paired for this PC, as it runs on the Predator. Fake are only the child programs, the
key store and the program that opens a file.
"""
import os
import time
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from jarvis.face import port, shell  # noqa: E402
from tests import test_own_window, test_start_chain  # noqa: E402
from tests import test_face_service_host as tsh  # noqa: E402

EXAMPLE = "ekran okunaklı"


def walk(item):
    yield item
    for child in item.childItems():
        yield from walk(child)


class AcceptWindowTests(test_own_window.WindowCase):
    LONG = test_start_chain.ResultTest.LONG
    brief, begun, card, texts, said_row, tap, answered = (getattr(test_start_chain.ResultTest, name) for name in (
        "brief", "begun", "card", "texts", "said_row", "tap", "answered"))

    def setUp(self):
        self.qt = QApplication.instance() or QApplication([])
        super().setUp()
        self.kids, self.work, self.facts = test_start_chain.ResultIntake(), test_start_chain.ResultLaunch(self), None
        self.out = self.temp / "outputs"
        self.out.mkdir()
        self.opened, self.window, self.drawn = [], None, None

    def up(self, **more):
        """One saved piece of work, the loopback server and the key store of this PC."""
        self.boot(**{"intake": self.kids, "work": self.work, "output_folder": self.out, "store": lambda: self.store, **more})

    def open_window(self):
        """FaceWindow.qml as shell.main opens it on this PC; self.drawn is the window and self.window its FaceView."""
        engine = QQmlApplicationEngine()
        given = self.temp / "indirilenler"
        outputs = shell.Outputs(str(self.out), str(given), lambda path: self.opened.append(Path(path)) or True)
        self.drawn, self.window = shell.build(engine, self.remote(self.keep["key"]), time.monotonic, shell.MemoryStore(),
                                              [(0, 0, 1920, 1040)], 1.0, start="full", wall=lambda: float(tsh.START_NOW),
                                              outputs=outputs)
        self.windows.append(self.window)

        def close():
            self.quiet()  # the engine owns the FaceView: its timers and pulls end first
            self.windows.remove(self.window)
            self.drawn.setProperty("quitting", True)
            self.drawn.close()
            engine.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.addCleanup(close)
        self.drawn.setProperty("reducedMotion", True)
        self.window.setConnection("remote", "127.0.0.1")
        self.drawn.show()
        self.assertTrue(QTest.qWaitForWindowExposed(self.drawn))
        self.need(self.window, lambda: self.window._link == "ok" and self.window._vm is not None, "the window is connected")

    def items(self, name, inside=None):
        return [i for i in walk(inside or self.drawn.contentItem()) if i.objectName() == name and i.isVisible()]

    def click(self, find, done, what):
        """A mouse click on the item that find() gives; again when the list moved under it, never after done()."""
        def step():
            if done():
                return True
            found = find()
            if found:
                spot = found[0].mapToScene(QPointF(found[0].width() / 2, found[0].height() / 2)).toPoint()
                QTest.mouseClick(self.drawn, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, spot)
            return done()
        self.need(self.window, step, what)

    def accept_card(self):
        """The drawn card of the example, or nothing."""
        return [c for c in self.items("approvalCard")
                if any(EXAMPLE in str(i.property("text")) for i in walk(c) if i.isVisible())]

    def to_the_card(self):
        run = self.begun(EXAMPLE)
        self.card()
        self.open_window()
        self.need(self.window, self.accept_card, "the accept card is drawn")
        return run

    def accepted_with_the_mouse(self):
        run = self.to_the_card()
        self.assertEqual(self.answered(), [False])  # drawn, not tapped: nothing is accepted
        self.click(lambda: [b for c in self.accept_card() for b in self.items("cardApprove", c)],
                   lambda: self.answered() == [False, True], "the tap reaches the run")
        self.need(self.window, lambda: self.reads(self.window, "teslim edildi"), "the window says that it is delivered")
        return run

    def test_the_accept_card_is_drawn_and_tapped_in_the_window(self):
        run = self.accepted_with_the_mouse()
        self.assertTrue(test_start_chain.job_sources.answers_path(self.state, run).exists())
        self.need(self.window, lambda: not self.window._vm.open_cards, "no card is open")

    def test_the_done_row_opens_the_page_in_the_window(self):
        run = self.accepted_with_the_mouse()
        self.need(self.window, lambda: self.items("outputOpen"), "Aç is drawn")
        self.click(lambda: self.items("outputOpen"), lambda: self.window._vm.holo is not None, "Aç opens the page as the card")
        self.assertEqual(self.window._vm.holo,
                         {"kind": "text", "title": f"teslim-{run}.md", "text": "Teslim özeti: her şey yerinde."})
        self.assertEqual(self.opened, [])  # the card shows it: Windows opens nothing

    def test_the_own_window_over_loopback_accepts_and_opens_the_page(self):
        """No hands on the drawing: what the window of this PC (RemoteService on 127.0.0.1, its own key) may do."""
        run = self.begun(EXAMPLE)
        card = self.card()
        window = self.connect(self.remote(self.keep["key"]))
        self.assertEqual(type(window._service).__name__, "RemoteService")
        self.need(window, lambda: card in window._vm.open_cards, "the card is in the window")
        self.assertEqual(self.answered(), [False])
        window.cardTap(card, "approve")
        self.need(window, lambda: self.reads(window, "teslim edildi"), "delivered")
        self.assertIsNone(window.last_refusal)
        row = next(r for r in window._vm.rows if "teslim edildi" in r.text)
        self.assertEqual([c.name for c in row.chips], [f"teslim-{run}.md"])
        got = window._service.send({"name": "output_get", "entry_id": row.entry_id, "index": 0, "job": test_start_chain.host.OUTPUT_JOB})
        self.assertNotIsInstance(got, port.Refusal)
        self.assertEqual((self.out / f"teslim-{run}.md").read_text(encoding="utf-8"), "Teslim özeti: her şey yerinde.")

    def test_neg_another_paired_window_sees_no_accept_card_and_accepts_nothing(self):
        self.begun(EXAMPLE)
        card = self.card()
        own, (nitro, paired) = self.connect(self.remote(self.keep["key"])), self.nitro()
        self.need(own, lambda: card in own._vm.open_cards, "the own window has the card")
        self.settle(nitro)
        for vm in (nitro._vm, self.host._service.view(paired.device.id), self.host._service.view(None)):
            self.assertNotIn(card, vm.open_cards)
            self.assertFalse([r.entry_id for r in vm.rows if r.card_id == card or card in str(r.entry_id)])
            self.assertFalse([r.entry_id for r in vm.rows if EXAMPLE in r.text])
        self.assertIsInstance(nitro._service.send({"name": "card_tap", "card_id": card, "choice": "approve"}), port.Refusal)
        self.settle(own)
        self.assertEqual(self.answered(), [False])
        self.assertIn(card, own._vm.open_cards)
        own.cardTap(card, "approve")  # the race of two setups: his window still accepts
        self.need(own, lambda: self.reads(own, "teslim edildi"), "delivered")
        self.settle(nitro)
        self.assertNotIn(card, [r.card_id for r in nitro._vm.rows])  # the answered card stays hidden there too

    def test_neg_the_page_row_never_goes_to_the_phone(self):
        self.begun(EXAMPLE)
        self.tap(self.card())
        row = self.said_row("teslim edildi")
        self.assertTrue(row.chips)
        speaker = self.host._service._inner._speaker = mock.Mock()
        self.assertEqual(self.press("speak_request", entry_id=row.entry_id), port.Refusal("unknown_entry"))
        speaker.start.assert_not_called()
        self.assertIsInstance(self.press("send_to_phone", entry_id=row.entry_id), port.Refusal)
        window = self.connect(self.remote(self.keep["key"]))
        seen = next(r for r in window._vm.rows if r.entry_id == row.entry_id)
        self.assertEqual([c.origin for c in seen.chips], [""])  # AttachChip.canPhone asks for "pc"

    def test_neg_a_page_row_that_left_the_window_opens_nothing(self):
        self.up()
        inner = self.host._service._inner

        def said(n):
            (self.out / f"teslim-{n}.md").write_text("Teslim özeti", encoding="utf-8")
            inner._say_row(f"{n}. iş teslim edildi", page=f"teslim-{n}.md")
            return inner._voice_rows[-1]["id"]

        def opens(row):
            return self.press("output_get", entry_id=row, index=0, job=test_start_chain.host.OUTPUT_JOB)
        first = said(0)
        self.assertNotIsInstance(opens(first), port.Refusal)
        rows = [said(n) for n in range(1, test_start_chain.host.local_service._VOICE_ROWS + 1)]
        self.assertNotIn(first, [row["id"] for row in inner._voice_rows])
        self.assertIsInstance(opens(first), port.Refusal)
        self.assertEqual(sorted(inner._work_pages), sorted(rows))  # the pages do not pile up over a long day
        self.assertNotIsInstance(opens(rows[-1]), port.Refusal)


if __name__ == "__main__":
    import unittest
    unittest.main()
