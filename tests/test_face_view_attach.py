"""FACEVIEWATT1R: FaceView attachments - draftChips, phoneReady, shotBusy and the three slots."""

import os
import unittest
import warnings

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtGui import QGuiApplication  # noqa: E402

from jarvis.face import port  # noqa: E402
from jarvis.face.view import FaceView, chip_dict  # noqa: E402
from tests.adversarial import HOSTILE_TEXT, each  # noqa: E402

APP = QGuiApplication.instance() or QGuiApplication([])

A, B, C = "att_" + "0" * 16, "att_" + "1" * 16, "att_" + "2" * 16
DRAFT = (port.Chip("a.png", "12 KB", "image", attachment_id=A, origin="pc"),
         port.Chip("b.txt", "1 KB", "file", attachment_id=B, origin="pc"))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def row(entry_id, *chips):
    return port.Row(entry_id, "message", "Salih", "", "bak", "10:00", chips=chips)


def vm(rows=(), **kw):
    kw.setdefault("link", "ok")
    return port.ViewModel(tuple(rows), "idle", "", "yazili", "normal", **kw)


class FakeService:
    def __init__(self, view, origin="local"):
        self.vm, self.origin, self.sent = view, origin, []

    def view(self):
        return self.vm

    def send(self, d):
        self.sent.append(d)
        return port.validate(d, self.vm, self.origin)


class Shooter:
    def __init__(self, result=None, busy=False):
        self.result, self.busy, self.calls, self.seen_busy, self.face = result, busy, 0, [], None

    def take(self):
        self.calls += 1
        self.seen_busy.append(self.face.shotBusy)
        return self.result


def make(view=None, shooter=None, origin="local"):
    service = FakeService(view if view is not None else vm(), origin)
    face = FaceView(service, Clock(), shooter=shooter)
    if shooter is not None:
        shooter.face = face
    face.setConnection(origin, "" if origin == "local" else "192.168.1.20")
    return face, service


def phone_rows(phone="", origin="pc", att=C):
    return [row("e1", port.Chip("c.png", "3 KB", "image", attachment_id=att, origin=origin, phone=phone))]


class DraftChipsTest(unittest.TestCase):
    def test_follows_the_latest_view_and_signals_only_on_change(self):
        face, service = make(vm(draft_chips=DRAFT, phone_ready=True))
        self.assertEqual([d["attachmentId"] for d in face.draftChips], [A, B])
        self.assertEqual(face.draftChips[0], {"name": "a.png", "size": "12 KB", "kind": "image", "attachmentId": A,
                                              "origin": "pc", "phone": ""})
        self.assertTrue(face.phoneReady)
        counts = {"d": 0, "p": 0}
        face.draftChipsChanged.connect(lambda: counts.__setitem__("d", counts["d"] + 1))
        face.phoneReadyChanged.connect(lambda: counts.__setitem__("p", counts["p"] + 1))
        face.refresh()
        self.assertEqual(counts, {"d": 0, "p": 0})
        service.vm = vm(draft_chips=DRAFT[:1], phone_ready=False)
        face.refresh()
        self.assertEqual(counts, {"d": 1, "p": 1})
        self.assertEqual([d["attachmentId"] for d in face.draftChips], [A])
        self.assertFalse(face.phoneReady)

    def test_old_view_gives_empty_lists_false_and_no_warnings(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            face, _ = make(port.ViewModel((), "idle", "", "yazili", "normal", link="ok"))
            face.refresh()
        self.assertEqual(face.draftChips, [])
        self.assertFalse(face.phoneReady)
        self.assertFalse(face.shotBusy)
        self.assertEqual(caught, [])

    def test_phone_ready_is_identity_true(self):
        def check(value):
            face, _ = make(vm(phone_ready=value))
            self.assertFalse(face.phoneReady)
        each(self, (1, "true", None, 1.0), check)

    def test_draft_chip_without_attachment_id_is_not_shown(self):
        bad = (port.Chip("x", "1 KB", "file"), port.Chip("y", "1 KB", "file", attachment_id="att_XYZ"), "chip")
        face, _ = make(vm(draft_chips=bad + DRAFT[:1]))
        self.assertEqual([d["attachmentId"] for d in face.draftChips], [A])


class RowChipsTest(unittest.TestCase):
    def test_row_chip_maps_carry_the_three_keys(self):
        face, _ = make(vm(phone_rows(phone="sending")))
        chip = face.rows.rows[0]["chips"][0]
        self.assertEqual((chip["attachmentId"], chip["origin"], chip["phone"]), (C, "pc", "sending"))

    def test_unknown_origin_and_phone_read_empty(self):
        def check(value):
            face, _ = make(vm([row("e1", port.Chip("c", "1 KB", "file", attachment_id=value, origin=value,
                                                   phone=value))]))
            chip = face.rows.rows[0]["chips"][0]
            self.assertEqual((chip["attachmentId"], chip["origin"], chip["phone"]), ("", "", ""))
        each(self, HOSTILE_TEXT[:5] + ("PC", "Sent", None, 1), check)

    def test_phone_state_change_updates_the_chips_role(self):
        face, service = make(vm(phone_rows(phone="sending")))
        changed = []
        face.rows.dataChanged.connect(lambda a, b: changed.append(a.row()))
        service.vm = vm(phone_rows(phone="sent"))
        face.refresh()
        self.assertEqual(changed, [0])
        self.assertEqual(face.rows.rows[0]["chips"][0]["phone"], "sent")


class ScreenshotTest(unittest.TestCase):
    def test_one_queued_take_busy_while_it_runs(self):
        shooter = Shooter()
        face, service = make(shooter=shooter)
        face.attachScreenshot()
        self.assertTrue(face.shotBusy)
        self.assertEqual(shooter.calls, 0)  # queued, not run inside the slot
        face.attachScreenshot()  # while busy: nothing
        APP.processEvents()
        self.assertEqual((shooter.calls, shooter.seen_busy, face.shotBusy), (1, [True], False))
        self.assertEqual(service.sent, [])

    def test_refused_reason_goes_to_the_notice_line(self):
        refused = type("Refused", (), {"reason": "too_big"})()
        face, _ = make(shooter=Shooter(result=refused))
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual(face.lastRefusal, "too_big")
        self.assertFalse(face.shotBusy)

    def test_done_and_raise(self):
        face, _ = make(shooter=Shooter(result=object()))
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual(face.lastRefusal, "")
        shooter = Shooter()
        shooter.take = lambda: 1 / 0
        face, _ = make(shooter=shooter)
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual((face.lastRefusal, face.shotBusy), ("internal", False))

    def test_shooter_busy_does_nothing(self):
        shooter = Shooter(busy=True)
        face, _ = make(shooter=shooter)
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual((shooter.calls, face.shotBusy, face.lastRefusal), (0, False, ""))

    def test_no_shooter_not_available_and_no_command(self):
        face, service = make()
        face.attachScreenshot()
        APP.processEvents()
        self.assertEqual((face.lastRefusal, face.shotBusy, service.sent), ("not_available", False, []))


class ShotBusySignalTest(unittest.TestCase):
    """QML binds face.shotBusy: shotBusyChanged fires once when the take starts and once when it ends."""

    def counted(self, shooter):
        face, _ = make(shooter=shooter)
        seen = []
        face.shotBusyChanged.connect(lambda: seen.append(face.shotBusy))
        face.attachScreenshot()
        started = list(seen)
        APP.processEvents()
        return started, seen, face

    def test_once_on_start_and_once_on_end(self):
        def boom():
            raise RuntimeError("x")
        raising = Shooter()
        raising.take = boom

        def check(shooter):
            started, seen, face = self.counted(shooter)
            self.assertEqual((started, seen, face.shotBusy), ([True], [True, False], False))
        each(self, (Shooter(), Shooter(result=type("Refused", (), {"reason": "too_big"})()), raising), check)

    def test_no_signal_when_nothing_is_taken(self):
        def check(shooter):
            face, _ = make(shooter=shooter)
            seen = []
            face.shotBusyChanged.connect(lambda: seen.append(1))
            face.attachScreenshot()
            APP.processEvents()
            self.assertEqual(seen, [])
        each(self, (None, Shooter(busy=True)), check)


class ChipDictTest(unittest.TestCase):
    def test_non_chip_input_gives_none_and_never_raises(self):
        class SubChip(port.Chip):
            __slots__ = ()
        duck = type("Duck", (), {"name": "a", "size": "1", "kind": "file", "attachment_id": A, "origin": "pc",
                                 "phone": ""})()
        inputs = (None, 7, 1.5, True, "x", b"x", {}, [], (), {"name": "a"}, object(), duck,
                  SubChip.__new__(SubChip), row("e1"), port.Chip) + HOSTILE_TEXT[:5]
        each(self, inputs, lambda value: self.assertIsNone(chip_dict(value)))

    def test_unset_slots_read_empty(self):
        self.assertEqual(chip_dict(port.Chip.__new__(port.Chip)), {"name": "", "size": "", "kind": "",
                                                                   "attachmentId": "", "origin": "", "phone": ""})


class DetachTest(unittest.TestCase):
    def test_detach_sends_for_a_draft_chip(self):
        face, service = make(vm(draft_chips=DRAFT))
        face.detach(B)
        self.assertEqual(service.sent, [{"name": "detach", "attachment_id": B}])

    def test_detach_unknown_id_sends_nothing(self):
        face, service = make(vm(draft_chips=DRAFT))
        each(self, (C, "", None, 7, A.upper()) + HOSTILE_TEXT[:5], face.detach)
        self.assertEqual(service.sent, [])


class PhoneTest(unittest.TestCase):
    def test_sends_for_pc_chip_with_no_or_failed_phone(self):
        def check(phone):
            face, service = make(vm(phone_rows(phone=phone), phone_ready=True))
            face.sendToPhone(C)
            self.assertEqual(service.sent, [{"name": "attachment_to_phone", "attachment_id": C}])
        each(self, ("", "failed"), check)

    def test_sends_nothing_otherwise(self):
        cases = [(phone_rows(origin="phone"), True, C), (phone_rows(phone="sending"), True, C),
                 (phone_rows(phone="sent"), True, C), (phone_rows(), True, A), (phone_rows(), False, C),
                 (phone_rows(), True, None), (phone_rows(), True, "")]

        def check(case):
            rows, ready, att = case
            face, service = make(vm(rows, phone_ready=ready))
            face.sendToPhone(att)
            self.assertEqual(service.sent, [])
        each(self, cases, check)


class NoSecretKeysTest(unittest.TestCase):
    def test_no_map_holds_a_path_blob_or_digest(self):
        face, _ = make(vm(phone_rows() + [row("e2", *DRAFT)], draft_chips=DRAFT, phone_ready=True))

        def keys(value):
            if isinstance(value, dict):
                for k, v in value.items():
                    yield k
                    yield from keys(v)
            elif isinstance(value, (list, tuple)):
                for v in value:
                    yield from keys(v)
        maps = [face.rows.rows, face.draftChips, face.notices, face.composer, face.cards]
        bad = [k for k in keys(maps) if any(w in str(k).lower() for w in ("path", "blob", "sha"))]
        self.assertEqual(bad, [])


class LocalRemoteTest(unittest.TestCase):
    def test_both_windows_behave_the_same(self):
        out = {}
        for origin in ("local", "remote"):
            shooter = Shooter()
            face, service = make(vm(phone_rows() + phone_rows(phone="sent", att=A)[:0], draft_chips=DRAFT,
                                    phone_ready=True), shooter=shooter, origin=origin)
            face.detach(A)
            face.detach(C)
            face.sendToPhone(C)
            face.sendToPhone(B)
            face.attachScreenshot()
            APP.processEvents()
            out[origin] = (service.sent, face.draftChips, face.rows.rows, shooter.calls, face.lastRefusal)
        self.assertEqual(out["local"], out["remote"])
        self.assertEqual(out["local"][0], [{"name": "detach", "attachment_id": A},
                                           {"name": "attachment_to_phone", "attachment_id": C}])


if __name__ == "__main__":
    unittest.main()
