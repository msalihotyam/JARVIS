"""Astra conversation, card and tab checks using the existing offscreen hosts."""
import math
import unittest
from unittest import mock

from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QPoint, Property, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QSignalSpy, QTest

from jarvis.face import card_view, net_server, port, wire
from tests import test_face_approval_card_qml as card
from tests import test_face_board_tab_qml as board
from tests import test_face_net_server as server
from tests import test_face_pane_qml as pane
from tests import test_face_port as records
from tests import test_face_reading_qml as reading
from tests.loose_wrappers import class_name


def wait_for(condition):
    # PySide6 6.11 has no QTest.qWaitFor; poll events until true or a 5 s upper bound.
    deadline = QDeadlineTimer(5000)
    while not condition():
        if deadline.hasExpired():
            return False
        QCoreApplication.processEvents()
        QTest.qWait(10)
    return True


class ApprovalTests(unittest.TestCase):
    setUp, tearDown, _close, load, show, items, one, at, click, assertNoDecision = (
        getattr(card.ApprovalCardTests, method) for method in
        ("setUp", "tearDown", "_close", "load", "show", "items", "one", "at", "click", "assertNoDecision"))

    def test_empty_space_and_details_do_not_decide(self):
        self.load(card.PLAN)
        self.assertEqual(self.face.bases, [])
        self.assertTrue(self.one("cardBasis").isVisible())
        self.assertEqual(self.one("cardBody").property("text"), card.PLAN["body"])
        self.assertTrue(any(i.isVisible() for i in self.items("cardShield")))
        def shown():                                             # every visible item in the view + visible windows
            return ([(class_name(i), i.objectName(), i.x(), i.y(), i.width(), i.height(), i.opacity(),
                      str(i.property("text"))) for i in card.walk(self.view.contentItem()) if i.isVisible()],
                    sum(w.isVisible() for w in QGuiApplication.topLevelWindows()))
        before, height = shown(), self.one("cardColumn").height()
        self.assertEqual({item[1] for item in before[0] if item[1]}, {       # no details area before activation
            "approvalCard", "cardApprove", "cardApproveArea", "cardBasis", "cardBasisArea", "cardBody", "cardButtons",
            "cardClass", "cardColumn", "cardLeft", "cardReject", "cardRejectArea", "cardShield", "cardTitle", "cardTop",
            "cardWaiting"})
        QTest.mouseClick(self.view, Qt.LeftButton, Qt.NoModifier, QPoint(8, 32))
        self.assertEqual((self.face.taps, self.face.bases, shown()), ([], [], before))
        self.click(self.one("cardBasis"))
        self.assertEqual((self.face.taps, self.face.bases), ([], ["c1"]))
        # Compare after a rendered frame so deferred changes have reached the view.
        frame = QSignalSpy(self.view.frameSwapped)
        self.view.update()
        self.assertTrue(wait_for(lambda: frame.count() > 0 and (shown(), self.one("cardColumn").height()) == (before, height)))
        self.assertEqual((shown(), self.one("cardColumn").height()), (before, height))
        self.show(dict(card.PLAN, basisAvailable=False))
        self.assertFalse(self.one("cardBasis").isVisible())

    def test_local_choices_round_trip_and_remote_is_refused(self):
        vm = records.view([records.CARD])
        card_id = records.CARD["card_id"]
        self.load()
        for button, choice, result in (("cardApprove", "approve", "Onaylandı"),
                                       ("cardReject", "reject", "Reddedildi")):
            with self.subTest(choice=choice):
                service = server.DeviceFake([vm])
                h = server.Harness(self, local=True, service=service)
                status, response = h.ask(server.req("GET", "/view?since=0", key=h.local[1]), net_server.LOOPBACK)
                self.assertEqual(status, 200)
                current = wire.decode_view(response)[2]
                data = card_view.to_face(current.rows[0], local=True)
                self.show(data)
                self.assertFalse(self.one("cardBasis").isVisible())
                self.assertGreaterEqual(self.one(button).height(), 44)
                self.assertGreaterEqual(self.one(button).width(), card.TK["size_control_min"])
                self.click(self.one(button))
                self.assertEqual(self.face.taps, [(card_id, choice)])
                tap_id, picked = self.face.taps.pop()
                command = port.validate({"name": "card_tap", "card_id": tap_id, "choice": picked}, current)
                self.assertIsInstance(command, port.Command)
                payload = wire.encode_command(command)
                _, key = h.pair()
                status, response = h.ask(server.req("POST", "/command", payload, key))
                self.assertEqual((status, wire.decode_command_response(response)), (200, (port.Refusal("local_only"), None)))
                self.assertEqual(service.commands, [])
                status, response = h.ask(server.req("POST", "/command", payload, h.local[1]), net_server.LOOPBACK)
                self.assertEqual((status, wire.decode_command_response(response)), (200, (None, None)))
                self.assertEqual(service.commands, [command])
                self.show(dict(data, waiting=False, canDecide=False, resultLabel=result))
                self.assertNoDecision()
                self.assertEqual(self.one("cardResult").property("text"), result)
                self.assertEqual((self.face.taps, self.face.bases), ([], []))


class AstraFace(reading.CardFace):
    tokens = Property("QVariantMap", lambda self: card.TK, constant=True)


class ConversationTests(unittest.TestCase):
    setUp, tearDown, _close, load, items, one, at, made = (
        getattr(reading.ReadingViewTests, method) for method in
        ("setUp", "tearDown", "_close", "load", "items", "one", "at", "made"))

    def test_bubble_and_empty_chart(self):
        self.load([reading.salih("s", "Soru"), reading.jarvis("j", [reading.para("Yanıt"),
                   {"t": "chart", "labels": [], "series": []}])], face=AstraFace)
        panel = self.one("salihTurn")
        self.assertEqual(panel.property("color").name(), card.TK["color_bubble"].lower())
        self.assertEqual(panel.property("radius"), card.TK["radius_18"])
        self.assertEqual(panel.property("bottomRightRadius"), card.TK["radius_4"])
        column = self.root.property("column")
        self.assertEqual(panel.width() + panel.x(), column)
        self.assertEqual(panel.width(), int(column * .88))
        self.assertEqual(self.made("chartBlock"), [])
        self.assertEqual(self.made("chartPlot"), [])
        self.assertGreaterEqual(self.one("copyButton").height(), 44)
        self.face.set_maps({}, {"j": dict(reading.NOTICE, actionLabel="")})
        notice = self.one("noticeBar")
        self.assertEqual(notice.property("color").name(), card.TK["color_danger_bg"].lower())
        self.assertEqual(notice.property("radius"), card.TK["radius_16"])
        self.assertEqual(self.made("noticeAction"), [])


class ConvFace(board.Face):
    conveyorChanged = Signal()

    def set_status(self, status):
        self.status = status
        self.conveyorChanged.emit()

    conveyor = Property("QVariantMap", lambda self: {"controls": True, "controlStatus": "",
                                                     "rowStatus": getattr(self, "status", {})}, notify=conveyorChanged)


class BoardTests(unittest.TestCase):
    setUp, tearDown, load, fresh, items, one, rect, ev = (
        getattr(board.BoardTabTests, method) for method in ("setUp", "tearDown", "load", "fresh", "items", "one", "rect", "ev"))

    def wait_for_queue(self, width, statuses):
        frame = QSignalSpy(self.view.frameSwapped)
        self.view.update()

        def settled():
            if not frame.count() or self.root.width() != width:
                return False
            rows = self.items("queueRow")
            if len(rows) != len(statuses):
                return False
            bottom = 0
            for row, status in zip(rows, statuses):
                controls = row.childItems()[2]
                label = controls.childItems()[-1]
                if (row.width() != width - 2 * self.root.property("inset") or row.y() < bottom
                        or controls.height() <= 0 or controls.y() + controls.height() > row.height()
                        or label.property("text") != status or label.isVisible() != bool(status)):
                    return False
                bottom = row.y() + row.height()
            return True

        self.assertTrue(wait_for(settled), f"Queue layout at {width}")

    def assert_inside(self, parent, child):
        self.assertGreaterEqual(child.x(), 0)
        self.assertGreaterEqual(child.y(), 0)
        self.assertGreaterEqual(child.width(), 0)
        self.assertGreater(child.height(), 0)
        self.assertLessEqual(child.x() + child.width(), parent.width())
        self.assertLessEqual(child.y() + child.height(), parent.height())

    def assert_queue_layout(self, statuses):
        tk = board.TOKENS
        gap = tk["space_12"]
        rows = self.items("queueRow")
        self.assertEqual(len(rows), len(statuses))
        for upper, lower in zip(rows, rows[1:]):
            self.assertLessEqual(upper.y() + upper.height(), lower.y())
        layouts = []
        for row, status in zip(rows, statuses):
            rule, state, controls, wait, title = row.childItems()
            self.assertEqual(controls.objectName(), "queueControls")
            self.assertTrue(controls.isVisible())
            for child in row.childItems():
                self.assert_inside(row, child)
            label = controls.childItems()[-1]
            self.assertEqual(label.objectName(), "queueControlStatus")
            self.assertEqual(label.property("text"), status)
            self.assertLessEqual(label.width(), self.root.property("idWidth"))
            self.assertEqual(self.ev(label, "elide"), 1)
            shown = [c for c in controls.childItems() if c.isVisible()]
            self.assertEqual(len(shown), 4 + bool(status))
            for c in shown:
                self.assert_inside(controls, c)
            for left, right in zip(shown, shown[1:]):
                self.assertTrue(right.x() >= left.x() + left.width() or right.y() >= left.y() + left.height())

            natural = math.ceil(sum(c.width() for c in shown) + (len(shown) - 1) * tk["space_8"])
            required = self.root.property("idWidth") + gap + 2 * tk["size_control_min"] + wait.width() + gap + natural
            stacked = self.root.width() < tk["size_pane"] or required > row.width()
            layouts.append(stacked)
            self.assertLessEqual(state.x() + state.width(), wait.x())
            if stacked:
                self.assertEqual(state.y(), wait.y())
                self.assertGreaterEqual(title.y(), max(state.y() + state.height(), wait.y() + wait.height()))
                self.assertGreaterEqual(controls.y(), title.y() + title.height())
                self.assertEqual(title.width(), row.width())
                self.assertEqual(row.height(), controls.y() + controls.height() + tk["space_8"])
            else:
                self.assertEqual(row.height(), max(tk["size_control_min"], *(c.height() for c in row.childItems() if c.isVisible())))
                self.assertEqual(controls.x() + controls.width(), row.width())
                self.assertEqual({c.y() for c in shown}, {0})
                self.assertGreaterEqual(title.x(), state.x() + state.width() + gap)
                self.assertGreaterEqual(title.width(), 2 * tk["size_control_min"])
                self.assertLessEqual(title.x() + title.width(), wait.x())
                self.assertLessEqual(title.x() + title.width(), controls.x() - gap)
                self.assertLessEqual(wait.x() + wait.width(), controls.x())
        return layouts

    def test_queue_first_layout_at_compact_and_boundary_widths(self):
        statuses = ["", "kısa", "x" * 300]
        queue = [dict(board.FULL["queue"][1], id=str(i)) for i in range(len(statuses))]
        for width in (300, 284, 200, 600, 601):
            with self.subTest(width=width), mock.patch.object(board, "WIDTH", width), mock.patch.object(board, "Face", ConvFace):
                self.fresh({"state": "ok", "queue": queue})
                self.face.set_status({row["id"]: s for row, s in zip(queue, statuses)})
                self.wait_for_queue(width, statuses)
                self.assert_queue_layout(statuses)

    def test_wide_queue_stacks_until_controls_fit(self):
        statuses = ["x" * 300] * 2
        queue = [dict(row, id=str(i)) for i, row in enumerate(board.FULL["queue"])]
        with mock.patch.object(board, "Face", ConvFace):
            self.load({"state": "ok", "queue": queue})
        self.face.set_status({row["id"]: s for row, s in zip(queue, statuses)})
        layouts = set()
        for width in range(600, 901, 20):
            with self.subTest(width=width):
                self.view.resize(width, board.HEIGHT)
                self.wait_for_queue(width, statuses)
                layouts.update(self.assert_queue_layout(statuses))
        self.assertEqual(layouts, {False, True})

    def test_wide_queue_controls_stay_one_row(self):
        with mock.patch.object(board, "Face", ConvFace):
            self.load({**board.FULL, "queue": [{**board.FULL["queue"][0], "id": "S1"}]})
        side = board.TOKENS["size_control_min"]
        for label, status in (("plain", {}), ("status", {"S1": "beklet reddedildi"}), ("long", {"S1": "uzun " * 60})):
            with self.subTest(label):
                self.face.set_status(status)
                self.wait_for_queue(board.WIDTH, [status.get("S1", "")])
                self.assertFalse(self.root.property("compact"))
                row, controls = self.one("queueRow"), self.one("queueControls")
                shown = [c for c in controls.childItems() if c.isVisible()]
                self.assertEqual(len(shown), 4 + bool(status))
                self.assertLessEqual(controls.height(), side)
                self.assertEqual({c.y() for c in shown}, {0})
                for left, right in zip(shown, shown[1:]):
                    self.assertGreaterEqual(right.x(), left.x() + left.width())
                rx, ry, rw, rh = self.rect(row)
                cx, cy, cw, ch = self.rect(controls)
                self.assertTrue(rx <= cx and cx + cw <= rx + rw + 0.5 and ry <= cy and cy + ch <= ry + rh + 0.5,
                                (self.rect(row), self.rect(controls)))
                self.assertLessEqual(max(c.height() for c in shown), side)

    def test_stage_slot_needs_data(self):
        self.load({"state": "ok"})
        self.assertFalse(self.one("stageSlot").isVisible())
        self.assertEqual(self.items("planChip"), [])
        self.face.set_board(board.FULL)
        self.assertTrue(self.one("stageSlot").isVisible())
        self.assertEqual([i.isVisible() for i in self.items("stageCurrent")], [False, True, False])
        self.face.set_board({"state": "ok", "plan": []})
        self.assertFalse(self.one("stageSlot").isVisible())
        self.assertEqual(self.items("stageCurrent"), [])


class TabTests(pane.Rig):
    start = {"tokens": dict(card.TK, motion_medium=0)}

    def test_compact_tab_tracks_selection(self):
        self.pane.setWidth(284)
        for key, on, off in (("kalanlar", "Kalanlar", "Konveyor"), ("konveyor", "Konveyor", "Kalanlar")):
            self.set(pane={"tab": key})
            line = self.item("paneTab" + on + "Underline")
            self.assertTrue(line.isVisible())
            self.assertEqual(line.height(), card.TK["space_2"])
            self.assertFalse(self.item("paneTab" + off + "Underline").isVisible())
            self.assertEqual(self.color("paneTab" + on + "Label"), card.TK["color_accent"])
            self.assertEqual(self.color("paneTab" + off + "Label"), card.TK["color_muted"])
