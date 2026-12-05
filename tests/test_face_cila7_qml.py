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
        self.model.setItemRoleNames({ROLE: b"who", ROLE + 1: b"kind", ROLE + 2: b"readMinutes", ROLE + 3: b"system"})

    def add(self, who, kind="answer", minutes=0, system=False):
        row = QStandardItem()
        for role, value in ((ROLE, who), (ROLE + 1, kind), (ROLE + 2, minutes), (ROLE + 3, system)):
            row.setData(value, role)
        self.model.appendRow(row)
        pump()

    def _rows(self):
        return self.model

    rows = Property(QObject, _rows, constant=True)


class DockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.face = RowsFace()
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

    def test_a1_ring_state_is_the_dock_and_talk_calls_the_shell_slot(self):
        self.show()
        ring, area = self.find("dockRing"), self.find("ringArea")
        self.assertTrue(ring.isVisible())
        self.assertTrue(ring.findChild(QQuickItem, "disc").isVisible())      # F31: the dock disc is StatusRing's
        rx, ry, rw, rh = self.box(ring)
        ax, ay, aw, ah = self.box(area)
        self.assertAlmostEqual(rx + rw / 2, ax + aw / 2, delta=1)
        self.assertAlmostEqual(ry + rh / 2, ay + ah / 2, delta=1)
        self.click(self.loaded("ringMicLoader"))
        self.assertEqual([("talkToggle", "ring")], self.face.calls)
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
        talk = t["space_12"] + t["size_control_min"]
        self.show()
        self.assertEqual(0, view.property("growLeft"))
        self.assertEqual(talk, view.property("growUp"))
        self.face.add("jarvis", "answer", 2)
        strip = self.strip()
        self.assertEqual(t["space_16"] + math.ceil(strip.width()), view.property("growLeft"))
        sx, _, sw, _ = self.box(strip)
        self.assertAlmostEqual(self.box(self.find("dockRing"))[0] - t["space_16"], sx + sw, delta=1)
        self.face.set(composer=composer("typing", "Yarın"))
        pump()
        self.assertIsNone(self.strip())                                         # the open box keeps the place
        box = self.loaded("dockComposerLoader")
        self.assertEqual(t["space_16"] + t["size_mini_box"], view.property("growLeft"))
        self.assertEqual(max(talk, math.ceil(box.height()) - t["size_ring"]), view.property("growUp"))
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
        for name, clickable in (("AnswerStrip.qml", ("answerOpen",)), ("RingDock.qml", ("ringMic",)),
                                ("RingWindow.qml", ("ringArea", "quitItem")), ("FaceWindow.qml", ())):
            with self.subTest(name=name):
                text = read(name)
                self.assertEqual([], qml_contract.check(text, clickable))
                self.assertIsNone(re.search(r"\bTimer\b|onPressAndHold|console\.|[Cc]lipboard", text))


if __name__ == "__main__":
    unittest.main()
