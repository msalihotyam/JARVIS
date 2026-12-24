"""FACESHOTCAP1: the window's own screenshot -> in-memory encode -> file blob -> attach_blob."""
from __future__ import annotations

import dataclasses
import os
import random
import re
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock
from urllib.parse import unquote

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # an inherited platform must not win

from PySide6.QtGui import QColor, QGuiApplication, QImage  # noqa: E402

from jarvis.dora_shot import Ask  # noqa: E402
from jarvis.face import net_client, port, wire  # noqa: E402
from jarvis.face import shot_attach as sa  # noqa: E402
from tests import adversarial  # noqa: E402

_APP = QGuiApplication.instance() or QGuiApplication([])
SOURCE = Path(sa.__file__).read_text(encoding="utf-8")
BLOB = "0123456789abcdef" * 2
WHEN = datetime(2026, 12, 5, 14, 7, 59)  # frozen local time; no wall clock in tests
INTAKE_REFUSALS = ("too_many", "too_big", "kind", "not_yours", "unknown_blob")  # ATTINTAKE1


def flat(w, h):
    image = QImage(w, h, QImage.Format.Format_Grayscale8)
    image.fill(128)
    return image


def noise(w=128, h=128):
    """A photo-like gradient with seeded grain: JPEG beats PNG on it."""
    rnd, image = random.Random(7), QImage(w, h, QImage.Format.Format_RGB32)
    for y in range(h):
        for x in range(w):
            image.setPixel(x, y, QColor(x * 2, y * 2, x + y + rnd.randrange(40)).rgb())
    return image


class FakeClient:
    """Stands in for the face service; origin "local" = Predator gate, "remote" = Nitro over Tailscale."""

    def __init__(self, origin="local", blob=BLOB, attach=None, upload_raises=None, send_raises=None):
        self.origin, self.blob, self.attach = origin, blob, attach
        self.upload_raises, self.send_raises = upload_raises, send_raises
        self.uploads, self.headers, self.commands = [], [], []

    def upload(self, kind, name, data):
        if self.upload_raises:
            raise self.upload_raises
        self.uploads.append((kind, name, data))
        self.headers.append(wire.encode_blob_headers(kind, name))
        return self.blob

    def send(self, command):
        if self.send_raises:
            raise self.send_raises
        checked = port.validate(command, None, self.origin)
        if isinstance(checked, port.Refusal):
            return checked
        self.commands.append(checked)
        return self.attach if self.attach is not None else checked


def rig(image=None, client=None, wait=None, **raises):
    events = []
    client = client or FakeClient()

    def step(name, result=None):
        def call():
            events.append(name)
            if raises.get(name):
                raise raises[name]
            return result
        return call

    shot = sa.ShotAttach(step("grab", flat(800, 600) if image is None else image), step("hide"), step("show"),
                         wait or step("wait"), client, step("clock", WHEN))
    return shot, events, client


class AcceptanceTests(unittest.TestCase):
    def test_take_hides_waits_grabs_then_shows_and_attaches(self):
        shot, events, client = rig()
        self.assertEqual(shot.take(), sa.Done())
        self.assertEqual(events, ["hide", "wait", "grab", "show", "clock"])
        self.assertEqual([c.name for c in client.commands], ["attach_blob"])
        self.assertEqual(client.commands[0].blob_id, BLOB)
        self.assertFalse(shot.busy)

    def test_default_wait_is_one_single_shot_settle(self):
        with mock.patch.object(sa, "_settle_once") as settle:
            shot = sa.ShotAttach(lambda: flat(10, 10), lambda: None, lambda: None, None, FakeClient(), lambda: WHEN)
            self.assertEqual(shot.take(), sa.Done())
        settle.assert_called_once_with()
        self.assertEqual(sa.SETTLE_MS, 150)
        sa._settle_once(1)  # returns on its own: one shot, no repeat

    def test_long_side_is_scaled_keeping_aspect(self):
        self.assertEqual(sa._shrink(flat(8000, 6000)).size().toTuple(), (2560, 1920))
        self.assertEqual(sa._shrink(flat(3000, 6000)).size().toTuple(), (1280, 2560))
        self.assertEqual(sa._shrink(flat(2560, 100)).size().toTuple(), (2560, 100))

    def test_png_name_in_local_time_without_colons(self):
        shot, _, client = rig()
        shot.take()
        kind, name, data = client.uploads[0]
        self.assertEqual((kind, name), ("file", "Ekran görüntüsü 2026-12-05 14.07.png"))
        self.assertNotIn(":", name)
        self.assertIs(type(data), bytes)
        self.assertTrue(data.startswith(b"\x89PNG"))

    def test_png_over_limit_falls_back_to_jpeg_then_too_big(self):
        image = noise()
        png, jpg = sa._encode(image, "PNG"), sa._encode(image, "JPG", sa.JPEG_QUALITY)
        self.assertLess(len(jpg), len(png))
        with mock.patch.object(sa, "MAX_BYTES", (len(png) + len(jpg)) // 2):
            shot, _, client = rig(image)
            self.assertEqual(shot.take(), sa.Done())
            self.assertTrue(client.uploads[0][1].endswith(" 14.07.jpg"))
            self.assertTrue(client.uploads[0][2].startswith(b"\xff\xd8"))
        with mock.patch.object(sa, "MAX_BYTES", len(jpg) - 1):
            shot, _, client = rig(image)
            self.assertEqual(shot.take(), sa.Refused("too_big"))
            self.assertEqual((client.uploads, client.commands), ([], []))

    def test_upload_headers_match_facewire_file_kind(self):
        shot, _, client = rig()
        shot.take()
        headers = client.headers[0]
        self.assertEqual(headers["X-Face-Kind"], "file")
        self.assertTrue(headers["X-Face-Name"].isascii())
        self.assertEqual(unquote(headers["X-Face-Name"], errors="strict"), client.uploads[0][1])
        self.assertLessEqual(len(client.uploads[0][1]), 120)

    def test_one_take_at_a_time_and_busy_is_readable(self):
        seen = []

        def grab():
            seen.append((shot.busy, shot.take()))
            return flat(10, 10)

        shot = sa.ShotAttach(grab, lambda: None, lambda: None, lambda: None, FakeClient(), lambda: WHEN)
        self.assertFalse(shot.busy)
        self.assertEqual(shot.take(), sa.Done())
        self.assertEqual(seen, [(True, sa.Refused("busy"))])
        self.assertFalse(shot.busy)

    def test_results_are_frozen_records(self):
        with self.assertRaises(Exception):
            sa.Refused("x").reason = "y"
        self.assertEqual(sa.Done(), sa.Done())


class NegativeTests(unittest.TestCase):
    def test_null_grab_is_grab_failed_and_window_comes_back(self):
        for image in (QImage(), None, "not an image", 7):
            with self.subTest(image=repr(image)):
                shot, events, client = rig(client=FakeClient())
                shot._grab = lambda image=image: image
                self.assertEqual(shot.take(), sa.Refused("grab_failed"))
                self.assertIn("show", events)
                self.assertEqual((client.uploads, client.commands), ([], []))

    def test_raising_hide_wait_grab_or_show_never_escapes_and_window_comes_back(self):
        for step in ("hide", "wait", "grab", "show"):
            for error in (RuntimeError("boom"), OSError("gone"), MemoryError()):
                with self.subTest(step=step, error=type(error).__name__):
                    shot, events, _ = rig(**{step: error})
                    result = shot.take()
                    self.assertIn("show", events)
                    self.assertEqual(result, sa.Done() if step == "show" else sa.Refused("grab_failed"))
                    self.assertFalse(shot.busy)

    def test_upload_refused_or_network_error_sends_no_command(self):
        cases = [FakeClient(blob=port.Refusal("malformed")), FakeClient(upload_raises=net_client.ServiceUnavailable()),
                 FakeClient(upload_raises=OSError("reset")), FakeClient(blob="")]
        for client in cases:
            with self.subTest(blob=repr(client.blob), raises=repr(client.upload_raises)):
                shot, _, _ = rig(client=client)
                self.assertIsInstance(shot.take(), sa.Refused)
                self.assertEqual(client.commands, [])

    def test_non_text_blob_id_is_upload_failed(self):
        def check(value):
            client = FakeClient(blob=value)
            shot, _, _ = rig(client=client)
            self.assertEqual(shot.take(), sa.Refused("upload_failed"))
            self.assertEqual(client.commands, [])
        values = tuple(v for v in adversarial.HOSTILE_NUMBERS if not isinstance(v, str))
        adversarial.each(self, values + (b"x", ["x"]), check)

    def test_attach_refusal_reason_passes_through_unchanged(self):
        for reason in INTAKE_REFUSALS:
            with self.subTest(reason=reason):
                shot, _, _ = rig(client=FakeClient(attach=port.Refusal(reason)))
                self.assertEqual(shot.take(), sa.Refused(reason))

    def test_raising_client_or_clock_never_escapes(self):
        for client in (FakeClient(send_raises=net_client.ServiceUnavailable()), FakeClient(send_raises=ValueError()),
                       FakeClient(upload_raises=UnicodeError()), FakeClient(send_raises=MemoryError())):
            with self.subTest(send=repr(client.send_raises), upload=repr(client.upload_raises)):
                shot, _, _ = rig(client=client)
                self.assertIsInstance(shot.take(), sa.Refused)
                self.assertFalse(shot.busy)
        shot, _, _ = rig(clock=ValueError("no clock"))
        self.assertEqual(shot.take(), sa.Refused("failed"))
        self.assertFalse(shot.busy)

    def test_hostile_client_objects_are_refused(self):
        def check(client):
            shot = sa.ShotAttach(lambda: flat(10, 10), lambda: None, lambda: None, lambda: None, client, lambda: WHEN)
            self.assertEqual(shot.take(), sa.Refused("not_available"))
        adversarial.each(self, (None, object(), "client", *adversarial.HOSTILE_NUMBERS), check)

    def test_service_without_upload_is_not_available_and_window_stays(self):
        events = []
        shot = sa.ShotAttach(lambda: events.append("grab"), lambda: events.append("hide"),
                             lambda: events.append("show"), None, port.FakeService(), lambda: WHEN)
        self.assertEqual(shot.take(), sa.Refused("not_available"))
        self.assertEqual(events, [])

    def test_static_no_loop_no_auto_capture_no_clipboard_no_disk(self):
        code = re.sub(r'""".*?"""', "", SOURCE, flags=re.S)
        for banned in ("QTimer(", "setInterval", "while ", "timeout.connect", "clipboard", "Clipboard", "QFile",
                       "Path", "tempfile", "write(", "def heartbeat", "project_folders", "environ", "subprocess",
                       "socket", "import os", "threading", "for "):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, code)
        self.assertIsNone(re.search(r"(?<![.\w])open\(", code))
        self.assertEqual(code.count("QTimer."), 1)
        self.assertIn("QTimer.singleShot(", code)
        saves = re.findall(r"\.save\(([^)]*)\)", code)
        self.assertTrue(saves)
        self.assertTrue(all(s.startswith("buffer, ") for s in saves), saves)
        for banned in ("jarvis.face.port", "import port", "talk_card", "face.capture"):
            self.assertNotIn(banned, SOURCE)


class FakeScreen:
    def __init__(self, image):
        self.image, self.calls = image, []

    def grabWindow(self, wid):  # noqa: N802 - Qt name
        self.calls.append(wid)
        return self

    def toImage(self):  # noqa: N802 - Qt name
        return self.image


class FakeWindow:
    def __init__(self, screen):
        self._screen = screen

    def screen(self):
        return self._screen


class PublicSurfaceTests(unittest.TestCase):
    """FACESHOTCAP1FIX: no public name raises; helpers private; FILEATT1 adds send_blob (shell.py imports it)."""

    HOSTILE = (None, "x", b"x", 7, -1, 0, 10**400, float("nan"), True, object(), ["x"], {"x": 1})

    def test_public_surface_is_exact(self):
        public = {n for n, v in vars(sa).items() if not n.startswith("_") and callable(v) and getattr(
            v, "__module__", "") == sa.__name__}
        self.assertEqual(public, {"Done", "Refused", "ShotAttach", "Waiting", "screen_of", "send_blob"})
        for gone in ("settle_once", "shrink", "encode", "file_name"):
            self.assertFalse(hasattr(sa, gone), gone)

    def test_hostile_steps_never_raise_and_window_comes_back(self):
        def check(value):
            for slot in ("grab", "hide", "wait"):
                events = []
                steps = {"grab": lambda: flat(10, 10), "hide": lambda: None, "wait": lambda: None}
                steps[slot] = value
                shot = sa.ShotAttach(steps["grab"], steps["hide"], lambda: events.append("show"), steps["wait"]
                                     if steps["wait"] is not None else (lambda: None), FakeClient(), lambda: WHEN)
                result = shot.take()
                self.assertIsInstance(result, (sa.Done, sa.Refused))
                self.assertEqual(events, ["show"])
                self.assertFalse(shot.busy)
            shot = sa.ShotAttach(lambda: flat(10, 10), lambda: None, value, lambda: None, FakeClient(), lambda: WHEN)
            self.assertEqual(shot.take(), sa.Done())  # a broken show never blocks the attach
        adversarial.each(self, self.HOSTILE, check)

    def test_hostile_clock_value_or_clock_is_failed_and_sends_nothing(self):
        def check(value):
            for clock in (value, lambda: value):
                client = FakeClient()
                shot = sa.ShotAttach(lambda: flat(10, 10), lambda: None, lambda: None, lambda: None, client, clock)
                self.assertEqual(shot.take(), sa.Refused("failed"))
                self.assertEqual((client.uploads, client.commands), ([], []))
        adversarial.each(self, self.HOSTILE + ("2026-12-05",), check)

    def test_hostile_grab_result_is_grab_failed(self):
        def check(value):
            client = FakeClient()
            shot = sa.ShotAttach(lambda: value, lambda: None, lambda: None, lambda: None, client, lambda: WHEN)
            self.assertEqual(shot.take(), sa.Refused("grab_failed"))
            self.assertEqual(client.uploads, [])
        adversarial.each(self, self.HOSTILE + (QImage(), FakeScreen(None), FakeScreen("x")), check)

    def test_screen_of_grabs_the_windows_own_screen_whole(self):
        image = flat(40, 30)
        screen = FakeScreen(image)
        grab = sa.screen_of(FakeWindow(screen))
        self.assertEqual(screen.calls, [])  # building the grab touches nothing
        self.assertIs(grab(), image)
        self.assertEqual(screen.calls, [0])
        with mock.patch.object(QGuiApplication, "primaryScreen", side_effect=AssertionError("primary")):
            client = FakeClient()
            shot = sa.ShotAttach(sa.screen_of(FakeWindow(FakeScreen(image))), lambda: None, lambda: None,
                                 lambda: None, client, lambda: WHEN)
            self.assertEqual(shot.take(), sa.Done())
        self.assertEqual(len(client.uploads), 1)

    def test_screen_of_hostile_window_never_raises_and_take_is_grab_failed(self):
        def check(window):
            grab = sa.screen_of(window)
            self.assertTrue(callable(grab))
            shot = sa.ShotAttach(grab, lambda: None, lambda: None, lambda: None, FakeClient(), lambda: WHEN)
            self.assertEqual(shot.take(), sa.Refused("grab_failed"))
        adversarial.each(self, self.HOSTILE + (FakeWindow(None), FakeWindow("x")), check)


class RealSetupTests(unittest.TestCase):
    def run_setup(self, origin):
        client = FakeClient(origin=origin)
        shot, events, _ = rig(client=client)
        self.assertEqual(shot.take(), sa.Done())
        self.assertEqual(events[:4], ["hide", "wait", "grab", "show"])
        self.assertEqual([(c.name, c.blob_id) for c in client.commands], [("attach_blob", BLOB)])
        return client

    def test_predator_local_window_attaches_through_the_local_gate(self):
        self.run_setup("local")

    def test_nitro_remote_window_attaches_through_the_tailscale_gate(self):
        self.run_setup("remote")

    def test_both_setups_send_the_same_upload_headers_and_command(self):
        local, remote = self.run_setup("local"), self.run_setup("remote")
        self.assertEqual(local.headers, remote.headers)
        self.assertEqual(local.uploads, remote.uploads)
        self.assertEqual(local.headers[0]["X-Face-Kind"], "file")

    def test_bad_blob_id_from_server_is_refused_by_the_gate(self):
        for origin in ("local", "remote"):
            with self.subTest(origin=origin):
                client = FakeClient(origin=origin, blob="NOT-HEX")
                shot, _, _ = rig(client=client)
                self.assertIsInstance(shot.take(), sa.Refused)
                self.assertEqual(client.commands, [])

    def test_intake_refusals_pass_through_in_both_setups(self):
        for origin in ("local", "remote"):
            for reason in INTAKE_REFUSALS:
                with self.subTest(origin=origin, reason=reason):
                    shot, _, _ = rig(client=FakeClient(origin=origin, attach=port.Refusal(reason)))
                    self.assertEqual(shot.take(), sa.Refused(reason))
                    upload_refused = FakeClient(origin=origin, blob=port.Refusal(reason))
                    shot, _, _ = rig(client=upload_refused)
                    self.assertEqual(shot.take(), sa.Refused(reason))
                    self.assertEqual(upload_refused.commands, [])



DORA_TITLE = "Dora - gizli müşteri"


class Seconds:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class AskCase(unittest.TestCase):
    """DORASHOT2: a shooter with an ask callable and an injected clock."""

    def make(self, answer=None, client=None, image=None, **raises):
        shot, self.events, self.client = rig(image, client, **raises)
        self.answer, self.now = answer, Seconds()

        def ask():
            self.events.append("ask")
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        shot._ask, shot._now = ask, self.now
        built = sa.ShotAttach(shot._grab, shot._hide, shot._show, shot._wait, self.client, shot._clock,
                              ask=ask, now=self.now)
        return built

    def asked(self, **kw):
        shot = self.make(Ask("dora", DORA_TITLE), **kw)
        self.assertEqual(shot.take(), sa.Waiting("dora", DORA_TITLE))
        self.assertIs(shot.waiting, True)
        return shot


class WaitingTests(AskCase):
    def test_no_dora_window_sends_at_once(self):
        shot = self.make(None)
        self.assertEqual(shot.take(), sa.Done())
        self.assertEqual(self.events, ["hide", "wait", "grab", "ask", "show", "clock"])  # asked while hidden
        self.assertEqual((len(self.client.uploads), len(self.client.commands), shot.waiting), (1, 1, False))
        self.assertEqual(shot.send_waiting(), sa.Refused("not_waiting"))
        self.assertEqual(len(self.client.uploads), 1)

    def test_dora_window_uploads_nothing_before_the_answer(self):
        shot = self.asked()
        self.assertEqual(self.events, ["hide", "wait", "grab", "ask", "show", "clock"])
        self.now.t += sa.ANSWER_SECONDS - 1
        self.assertIs(shot.waiting, True)
        self.assertEqual((self.client.uploads, self.client.commands, shot.busy), ([], [], False))

    def test_send_uploads_the_kept_picture_once(self):
        shot = self.asked()
        self.assertEqual(shot.send_waiting(), sa.Done())
        self.assertEqual(self.events.count("grab"), 1)  # the same picture, not a new one
        plain, _, reference = rig()
        plain.take()
        self.assertEqual(self.client.uploads, reference.uploads)
        self.assertEqual([c.blob_id for c in self.client.commands], [BLOB])
        self.assertIs(shot.waiting, False)
        self.assertEqual(shot.send_waiting(), sa.Refused("not_waiting"))
        self.assertEqual(len(self.client.uploads), 1)

    def test_second_send_or_take_during_the_upload_sends_nothing_more(self):
        shot, inner = self.asked(), []
        upload = self.client.upload

        def slow(kind, name, data):
            inner.extend((shot.send_waiting(), shot.take(), shot.waiting))
            return upload(kind, name, data)
        self.client.upload = slow
        self.assertEqual(shot.send_waiting(), sa.Done())
        self.assertEqual(inner, [sa.Refused("busy"), sa.Refused("busy"), False])
        self.assertEqual((len(self.client.uploads), shot.busy), (1, False))

    def test_a_clock_that_raises_uploads_nothing(self):
        shot = self.asked()
        shot._now = lambda: 1 / 0
        self.assertEqual(shot.send_waiting(), sa.Refused("failed"))
        self.assertEqual((self.client.uploads, shot.waiting, shot.busy), ([], False, False))

    def test_neg_a_clock_that_gives_no_number_keeps_and_uploads_nothing(self):
        for odd in (True, False, None, "1001", float("nan"), float("inf"), float("-inf")):
            for at_the_take in (False, True):
                with self.subTest(odd=str(odd)[:20], at_the_take=at_the_take):
                    shot = self.asked()
                    if at_the_take:  # the picture's own time is the odd one, then the clock sticks
                        shot._kept[0] = (*shot._kept[0][:2], odd)
                    shot._now = lambda odd=odd: odd
                    if isinstance(shot.send_waiting(), sa.Done):
                        self.fail("sent")
                    self.assertEqual((self.client.uploads, shot._kept), ([], []))
                    shot = self.asked()
                    if at_the_take:
                        shot._kept[0] = (*shot._kept[0][:2], odd)
                    shot._now = lambda odd=odd: odd
                    self.assertEqual((shot.waiting, shot._kept), (False, []))

    def test_client_that_raises_after_the_upload_is_not_tried_again(self):
        shot = self.asked(client=FakeClient(send_raises=OSError("gone")))
        self.assertIsInstance(shot.send_waiting(), sa.Refused)
        self.assertEqual((len(self.client.uploads), shot.waiting, shot.busy), (1, False, False))
        self.assertEqual(shot.send_waiting(), sa.Refused("not_waiting"))
        self.assertEqual(len(self.client.uploads), 1)

    def test_cancel_uploads_nothing_and_forgets(self):
        shot = self.asked()
        shot.drop_waiting()
        self.assertEqual((shot.waiting, shot._kept), (False, []))
        self.assertEqual(shot.send_waiting(), sa.Refused("not_waiting"))
        self.assertEqual((self.client.uploads, self.client.commands), ([], []))
        shot.drop_waiting()  # nothing kept: still quiet

    def test_no_answer_forgets_after_60_seconds(self):
        self.assertEqual(sa.ANSWER_SECONDS, 60)
        for name, step in (("exactly 60", 60), ("later", 3600), ("clock went back", -1), ("nan", float("nan"))):
            with self.subTest(name):
                shot = self.asked()
                self.now.t += step
                self.assertEqual(shot.send_waiting(), sa.Refused("not_waiting"))  # nobody looked at waiting first
                shot = self.asked()
                self.now.t += step
                self.assertIs(shot.waiting, False)
                self.assertEqual(shot._kept, [])  # the picture itself is gone, not only the answer
                self.assertEqual(self.client.uploads, [])

    def test_new_shot_replaces_the_waiting_one(self):
        shot = self.asked()
        first = shot._kept[0][1]
        shot._grab = lambda: flat(40, 30)
        self.assertEqual(shot.take(), sa.Waiting("dora", DORA_TITLE))
        self.assertEqual(len(shot._kept), 1)
        second = shot._kept[0][1]
        self.assertNotEqual(first, second)
        self.assertEqual(shot.send_waiting(), sa.Done())
        self.assertEqual([data for _, _, data in self.client.uploads], [second])

    def test_new_shot_that_fails_or_needs_no_question_forgets_the_waiting_one(self):
        shot = self.asked()
        shot._grab = lambda: None
        self.assertEqual(shot.take(), sa.Refused("grab_failed"))
        self.assertEqual((shot._kept, shot.waiting), ([], False))
        shot = self.asked()
        self.answer = None
        self.assertEqual(shot.take(), sa.Done())
        self.assertEqual((shot._kept, len(self.client.uploads)), ([], 1))

    def test_doubtful_answer_still_asks_and_never_carries_a_foreign_value(self):
        class NoTitle:
            reason = "dora"
        odd = {"raises": (OSError("x"), sa.Waiting("unknown", "")), "false": (False, sa.Waiting("unknown", "")),
               "unknown": (Ask("unknown", ""), sa.Waiting("unknown", "")),
               "no title": (NoTitle(), sa.Waiting("unknown", "")),
               "odd reason": (NS(reason=["dora"], title="t"), sa.Waiting("unknown", "t")),
               "odd title": (NS(reason="dora", title=7), sa.Waiting("dora", ""))}
        for name, (answer, want) in odd.items():
            with self.subTest(name):
                shot = self.make(answer)
                self.assertEqual(shot.take(), want)
                self.assertEqual(self.client.uploads, [])
                self.assertEqual(shot.send_waiting(), sa.Done())  # he decides, nothing refuses

    def test_window_is_back_and_nothing_waits_when_a_step_fails(self):
        shot = self.make(Ask("dora", DORA_TITLE), grab=RuntimeError("no screen"))
        self.assertEqual(shot.take(), sa.Refused("grab_failed"))
        self.assertEqual((self.events[-1], shot.waiting), ("show", False))

    def test_ask_without_a_clock_sends_nothing(self):
        client = FakeClient()
        shot = sa.ShotAttach(lambda: flat(9, 9), lambda: None, lambda: None, lambda: None, client, lambda: WHEN,
                             ask=lambda: Ask("dora", DORA_TITLE))
        self.assertEqual(shot.take(), sa.Refused("failed"))
        self.assertEqual((client.uploads, shot.waiting, shot.busy), ([], False, False))

    def test_waiting_record_is_frozen_and_does_not_print_the_title(self):
        waiting = sa.Waiting("dora", DORA_TITLE)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            waiting.title = "x"
        self.assertNotIn("gizli", f"{waiting} {waiting!r} {[waiting]}")


if __name__ == "__main__":
    unittest.main()
