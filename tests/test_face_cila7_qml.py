"""FACECILA7: the ring state is the frame-7 dock, the "Cevap hazır" strip, and the window grows only for what shows."""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QT_QUICK_CONTROLS_STYLE"] = "Basic"

import math  # noqa: E402
import re  # noqa: E402
import unittest  # noqa: E402

from PySide6.QtCore import Property, QObject, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QStandardItem, QStandardItemModel  # noqa: E402
from PySide6.QtQml import QQmlComponent, QQmlEngine  # noqa: E402
from PySide6.QtQuick import QQuickItem  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from jarvis.face import port, view  # noqa: E402
from jarvis.face.dict_bind import DictBind  # noqa: E402
from jarvis.face.talk_flow import TalkFlow  # noqa: E402
from tests import qml_contract  # noqa: E402
from tests.adversarial import HOSTILE_NUMBERS, each  # noqa: E402
from tests.test_face_ring_dock_qml import QML, TOKENS, FakeFace, _APP, _MESSAGES, composer  # noqa: E402,F401
from tests.test_face_talk_flow import FakeMic, FakeService  # noqa: E402

ROLE = int(Qt.ItemDataRole.UserRole) + 1
HOST = (b'import QtQuick\nWindow { id: host; width: 900; height: 300; visible: true; color: "transparent"\n'
        b'    property bool ringShown: false; property int openedCount: 0\n'
        b'    RingWindow { anchors.fill: parent; visible: host.ringShown\n'
        b'                 onOpened: { host.openedCount += 1; host.ringShown = false } } }\n')


def pump():
    QTest.qWait(30)


def read(name):
    with open(os.path.join(str(QML), name), encoding="utf-8") as f:
        return f.read()


class RowsFace(FakeFace):
    """FakeFace plus the rows model the view already has (who, kind, readMinutes)."""

    def __init__(self):
        super().__init__()
        self.model = QStandardItemModel()
        self.model.setItemRoleNames({ROLE: b"who", ROLE + 1: b"kind", ROLE + 2: b"readMinutes", ROLE + 3: b"system",
                                     ROLE + 4: b"entryId"})
        self.next_id = 0

    def add(self, who, kind="answer", minutes=0, system=False, entry_id=None):
        self.next_id += 1
        entry_id = f"e{self.next_id}" if entry_id is None else entry_id
        row = QStandardItem()
        for role, value in ((ROLE, who), (ROLE + 1, kind), (ROLE + 2, minutes), (ROLE + 3, system), (ROLE + 4, entry_id)):
            row.setData(value, role)
        self.model.appendRow(row)
        pump()

    def _rows(self):
        return self.model

    rows = Property(QObject, _rows, constant=True)


class Host(unittest.TestCase):
    """The ring window on a face whose rows model is FACE; no tests of its own."""
    FACE = None

    @classmethod
    def setUpClass(cls):
        cls.face = cls.FACE()
        cls.engine = QQmlEngine()
        cls.engine.rootContext().setContextProperty("face", cls.face)
        cls.comp = QQmlComponent(cls.engine)
        cls.comp.setData(HOST, QUrl.fromLocalFile(os.path.join(str(QML), "Cila7Host.qml")))
        cls.win = cls.comp.create()
        if cls.win is None:
            raise RuntimeError(str([e.toString() for e in cls.comp.errors()]))

    @classmethod
    def tearDownClass(cls):
        cls.win.close()

    def setUp(self):
        self.show(False)
        self.win.setProperty("openedCount", 0)
        self.face.set(composer=composer(), talkAvailable=True)
        self.face.model.removeRows(0, self.face.model.rowCount())
        self.face.calls.clear()
        pump()
        _MESSAGES.clear()

    def tearDown(self):
        self.assertEqual([], _MESSAGES)

    def find(self, name):
        return self.win.findChild(QQuickItem, name)

    def loaded(self, loader):
        return self.find(loader).property("item")

    def strip(self):
        return self.loaded("answerStripLoader")

    def show(self, on=True):
        self.win.setProperty("ringShown", on)
        pump()

    def box(self, item):
        p = item.mapToScene(QPointF(0, 0))
        return p.x(), p.y(), item.width(), item.height()

    def click(self, item):
        x, y, w, h = self.box(item)
        QTest.mouseClick(self.win, Qt.LeftButton, Qt.NoModifier, QPointF(x + w / 2, y + h / 2).toPoint())
        pump()


class DockTests(Host):
    FACE = RowsFace

    def test_a1_ring_state_is_the_dock_and_the_disc_is_the_one_click(self):
        self.show()
        ring, area = self.find("dockRing"), self.find("ringArea")
        self.assertTrue(ring.isVisible())
        self.assertTrue(ring.findChild(QQuickItem, "disc").isVisible())      # F31: the dock disc is StatusRing's
        rx, ry, rw, rh = self.box(ring)
        ax, ay, aw, ah = self.box(area)
        self.assertAlmostEqual(rx + rw / 2, ax + aw / 2, delta=1)
        self.assertAlmostEqual(ry + rh / 2, ay + ah / 2, delta=1)
        from PySide6.QtQml import QQmlEngine, QQmlExpression
        from tests import adversarial

        def name():
            a = self.find("ringView")                                          # the window root carries the name
            return QQmlExpression(QQmlEngine.contextForObject(a), a, "Accessible.name").evaluate()[0]
        idle = name()
        self.click(area)                                                        # ASTRAFIX6: idle disc opens
        self.assertEqual((1, []), (self.win.property("openedCount"), self.face.calls))
        self.show()                                                             # the host hides the ring on open
        for n, state in enumerate(("listening", "transcribing", "understood"), 1):   # talk on: the disc ends it
            self.face.set(composer=composer(state, "a" if state == "understood" else ""))
            pump()
            self.assertEqual("Bitir", name())
            self.click(self.find("ringArea"))
            self.assertEqual([("talkToggle", "ring")] * n, self.face.calls)
        odd = [v for v in adversarial.HOSTILE_TEXT[:8] if isinstance(v, str)] + ["Listening", ""]
        for state in odd:                                                       # anything else opens
            self.face.set(composer=composer(state))
            pump()
            self.assertEqual(idle, name())
            self.show()
            self.click(self.find("ringArea"))
        self.assertEqual((1 + len(odd), 3), (self.win.property("openedCount"), len(self.face.calls)))
        self.assertIn("RingDock {", read("RingWindow.qml"))

    def test_a2_reply_in_ring_shows_strip_and_open_reads_it(self):
        self.show()
        self.assertIsNone(self.strip())
        self.face.add("jarvis", "answer", 3)
        strip = self.strip()
        self.assertIsNotNone(strip)
        self.assertTrue(strip.findChild(QQuickItem, "answerMinutes").isVisible())
        self.click(strip.findChild(QQuickItem, "answerOpen"))
        self.assertEqual(1, self.win.property("openedCount"))
        self.assertIsNone(self.strip())
        self.show()
        self.assertIsNone(self.strip())

    def test_a3_window_grows_only_for_what_the_dock_shows(self):
        t, view = TOKENS, self.find("ringView")
        self.show()
        self.assertEqual(0, view.property("growLeft"))
        self.assertEqual(0, view.property("growUp"))                         # ASTRAFIX6: no button above the disc
        self.face.add("jarvis", "answer", 2)
        strip = self.strip()
        self.assertEqual(t["space_14"] + math.ceil(strip.width()), view.property("growLeft"))
        sx, _, sw, _ = self.box(strip)
        self.assertAlmostEqual(self.box(self.find("dockRing"))[0] - t["space_14"], sx + sw, delta=1)
        self.face.set(composer=composer("typing", "Yarın"))
        pump()
        self.assertIsNone(self.strip())                                         # the open box keeps the place
        box = self.loaded("dockComposerLoader")
        self.assertEqual(t["space_14"] + t["size_mini_box"], view.property("growLeft"))
        self.assertEqual(max(0, math.ceil(box.height()) - t["size_ring"]), view.property("growUp"))
        self.face.set(talkAvailable=False, composer=composer())
        pump()
        self.assertIsNotNone(self.strip())
        self.assertEqual(0, view.property("growUp"))

    def test_n1_no_reply_since_entering_the_ring_no_strip(self):
        self.face.add("jarvis", "answer", 3)
        self.show()
        self.assertIsNone(self.strip())
        self.show(False)
        self.show()
        self.assertIsNone(self.strip())

    def test_n2_salih_system_and_hostile_rows_give_no_strip(self):
        self.show()
        for who, kind in (("salih", "answer"), ("salih", "text"), ("jarvis", "transcript"),
                          ("jarvis", "unsupported"), ("jarvis", "earlier")):
            self.face.add(who, kind)
        self.assertIsNone(self.strip())
        values = [v for v in HOSTILE_NUMBERS
                  if not (isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2 ** 53)] + [-1, 1e20, [], {}, ""]

        def check(value):
            self.show(False)
            self.show()
            self.face.add(value, "answer", 3)
            self.assertIsNone(self.strip())
            self.face.add("jarvis", value, value)
            self.assertIsNotNone(self.strip())
            self.assertEqual([], _MESSAGES)

        each(self, values, check)

    def ported(self, who, text):
        """A port Row through view.row_dict, added with the roles the ring reads; True when the strip shows."""
        self.show()
        d = view.row_dict(port.Row("s1", "text", who, "", text, "09:30"))
        self.face.add(d["who"], d["kind"], d["readMinutes"], d["system"])
        return self.strip() is not None

    def test_a4_jarvis_port_row_shows_strip(self):
        self.assertTrue(self.ported("JARVIS", "Rapor hazır."))

    def test_n4_system_refused_row_gives_no_strip(self):
        self.assertFalse(self.ported("Sistem", "Bu istek reddedildi."))

    def test_n5_system_failed_row_gives_no_strip(self):
        self.assertFalse(self.ported("Sistem", "İşlem başarısız oldu."))

    def test_n6_system_unclear_row_gives_no_strip(self):
        self.assertFalse(self.ported("Sistem", "Ne istediğin anlaşılmadı."))

    def test_n7_long_system_row_gives_no_strip(self):
        self.assertFalse(self.ported("Sistem", "kelime " * 300))

    def test_n8_unknown_speaker_row_gives_no_strip(self):
        self.assertFalse(self.ported("Biri", "Merhaba."))

    def test_n9_earlier_fold_row_has_every_role_and_is_system(self):
        rows = [port.Row(f"r{i}", "text", "JARVIS", "", "x", "09:30") for i in range(3)]
        earlier = view.fold(rows, view.row_dict, cap=2)[0]
        self.assertEqual(set(view.ROLES), set(earlier))
        self.assertIs(True, earlier["system"])

    def test_n10_reply_without_an_entry_id_gives_no_strip(self):
        for entry_id in ("", 7, [], {}):
            with self.subTest(entry_id=entry_id):
                self.show(False)
                self.show()
                self.face.add("jarvis", "answer", 3, entry_id=entry_id)
                self.assertIsNone(self.strip())

    def edit(self, index, value, role):
        self.face.model.item(index).setData(value, role)
        pump()

    def test_n11_removing_the_newest_unseen_reply_keeps_the_older_one(self):
        self.show()
        self.face.add("jarvis", entry_id="A")
        self.face.add("jarvis", entry_id="B")
        self.face.model.removeRow(1)
        pump()
        self.assertIsNotNone(self.strip())
        self.face.model.removeRow(0)
        pump()
        self.assertIsNone(self.strip())

    def reset(self):
        self.show(False)
        self.face.model.removeRows(0, self.face.model.rowCount())
        pump()

    def test_n12_row_edited_into_a_reply_after_entry_shows_strip(self):
        for who, kind, role, value in (("jarvis", "transcript", ROLE + 1, "answer"), ("salih", "answer", ROLE, "jarvis")):
            with self.subTest(who=who, kind=kind):
                self.reset()
                self.show()
                self.face.add(who, kind)
                self.assertIsNone(self.strip())
                self.edit(0, value, role)
                self.assertIsNotNone(self.strip())

    def test_n13_shown_reply_edited_into_a_non_reply_drops_strip(self):
        for role, value in ((ROLE + 1, "unsupported"), (ROLE + 3, True), (ROLE, "salih")):
            with self.subTest(value=value):
                self.reset()
                self.show()
                self.face.add("jarvis")
                self.assertIsNotNone(self.strip())
                self.edit(0, value, role)
                self.assertIsNone(self.strip())

    def test_n14_seen_reply_given_a_new_entry_id_shows_strip(self):
        self.face.add("jarvis", entry_id="A")
        self.show()
        self.assertIsNone(self.strip())
        self.edit(0, "Z", ROLE + 4)
        self.assertIsNotNone(self.strip())

    def test_n15_reply_while_the_ring_is_hidden_gives_no_strip(self):
        self.face.add("jarvis")
        self.assertIsNone(self.strip())


class WindowFace(FakeFace):
    """FakeFace whose rows are the real view.Rows, filled with Rows.apply like the view does."""

    def __init__(self):
        super().__init__()
        self.model = view.Rows()

    def _rows(self):
        return self.model

    rows = Property(QObject, _rows, constant=True)


def row(entry_id, who, text="Tamam."):
    return view.row_dict(port.Row(entry_id, "text", who, "", text, "09:30"))


class WindowTests(Host):
    """F1 (CLREV-FACECILA7-PSFIXR): the strip marks replies by entryId, so a full, sliding 30-row window still shows it."""
    FACE = WindowFace
    FULL = port.WINDOW_ROWS["small"]

    def setUp(self):
        super().setUp()
        self.face.model.apply([])
        pump()
        self.full = [row(f"r{i}", ("JARVIS", "Salih")[i % 2]) for i in range(self.FULL)]
        self.face.model.apply(self.full)
        pump()
        self.show()

    def slide(self, new):
        self.face.model.apply(self.full[1:] + [new])
        pump()
        self.assertEqual(self.FULL, self.face.model.rowCount())
        self.assertEqual(new["entryId"], self.face.model.rows[-1]["entryId"])

    def test_w1_full_window_drop_front_and_append_reply_shows_strip(self):
        self.assertIsNone(self.strip())
        self.slide(row("new", "JARVIS", "Rapor hazır."))
        self.assertIsNotNone(self.strip())

    def test_w2_full_window_salih_row_gives_no_strip(self):
        self.slide(row("new", "Salih"))
        self.assertIsNone(self.strip())

    def test_w3_full_window_system_row_gives_no_strip(self):
        self.slide(row("new", "Sistem", "Bu istek reddedildi."))
        self.assertIsNone(self.strip())

    def test_w4_reply_present_on_entry_that_comes_back_fresh_gives_no_strip(self):
        self.face.model.apply(self.full[1:] + self.full[:1])   # r0 (JARVIS) moves down: removed, re-inserted as fresh
        pump()
        self.assertEqual("r0", self.face.model.rows[-1]["entryId"])
        self.assertIsNone(self.strip())

    def test_w5_reply_after_reentry_in_full_window_shows_strip(self):
        self.slide(row("new", "JARVIS"))
        self.show(False)
        self.show()
        self.assertIsNone(self.strip())
        self.full = self.face.model.rows[:]
        self.slide(row("newer", "JARVIS"))
        self.assertIsNotNone(self.strip())

    def test_w6_shown_reply_relabelled_system_by_apply_drops_strip(self):
        self.slide(row("new", "JARVIS"))
        self.assertIsNotNone(self.strip())
        system = dict(self.face.model.rows[-1], system=True)
        self.face.model.apply(self.face.model.rows[:-1] + [system])   # same entryId: Rows.apply sends dataChanged
        pump()
        self.assertIsNone(self.strip())


class TalkTests(unittest.TestCase):
    def test_n3_dock_and_hotkey_at_once_is_one_talk_session(self):
        for order in (("ring", "hotkey"), ("hotkey", "ring")):
            with self.subTest(order=order):
                mics = []

                def new_mic(*args, **kwargs):
                    mic = FakeMic()
                    mics.append(mic)
                    return mic

                bind = DictBind(lambda on_draft: TalkFlow(new_mic, FakeService(), lambda: 0.0, on_draft))
                for source in order:
                    bind.toggle(source)
                self.assertEqual(1, len(mics))


class StaticTests(unittest.TestCase):
    def test_contract_and_banned_text(self):
        for name, clickable in (("AnswerStrip.qml", ("answerRead", "answerOpen")), ("RingDock.qml", ()),
                                ("RingWindow.qml", ("ringArea", "quitItem")), ("FaceWindow.qml", ())):
            with self.subTest(name=name):
                text = read(name)
                self.assertEqual([], qml_contract.exempt(name, qml_contract.check(text, clickable)))  # FACEEXPORT1
                self.assertIsNone(re.search(r"\bTimer\b|onPressAndHold|console\.|[Cc]lipboard", text))


if __name__ == "__main__":
    unittest.main()
