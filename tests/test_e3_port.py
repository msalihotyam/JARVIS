"""E3PORT1: one alert value (id, tier, text, step) on the face view, and the command alert_seen."""
import json
import unittest

from jarvis import attn_plan, attn_tiers
from jarvis.face import net_server, port, wire
from tests.test_face_net_server import TAIL, DeviceFake, Harness, req

ALERT = {"id": "job_blocked:a-1", "tier": "A", "text": "Acil: veri kaybı riski var.", "step": "telegram"}
OTHER = {**ALERT, "id": "job_blocked:a-2"}


def shown(alert=None):
    return port.present([], {"ring": "idle"}, None, "yazili", "small", "ok", alert=alert)


def forced(alert):
    """A view that holds `alert` unchecked, as a broken service could build it."""
    return port.ViewModel(**{**dict(zip(port.ViewModel.__slots__, shown()._key())), "alert": alert})


def press(alert_id, view):
    return port.validate({"name": "alert_seen", "alert_id": alert_id}, view)


class Odd(dict):
    """Equal to a good alert and with the same bytes, but not an exact dict."""


class Liar(str):
    """A text that says it equals everything."""

    def __eq__(self, _other):
        return True

    def __ne__(self, _other):
        return False

    __hash__ = str.__hash__


def without(key):
    return {k: v for k, v in ALERT.items() if k != key}


BAD_ID = ("", "a" * 129, "a b", "a\n", "ş", "a/b", None, 1, True, b"a", ["a"], Liar("a"))
BAD_TIER = ("", "D", "a", "AB", None, 1, ["A"], Liar("A"))
BAD_STEP = ("", "voice", "RING", None, 0, ["ring"], Liar("ring"))
BAD_TEXT = ("", "x" * 201, "   ", None, 1, b"x", ["x"], Liar("x"), "a\nb", "a\tb", "a\x00b", "a\u202eb", "a\ud800b")
BAD_SHAPE = ("x", 0, 1, False, True, [], (), {}, [ALERT], Odd(ALERT), {**ALERT, "sound": True},
             *(without(k) for k in ALERT), {**without("id"), 1: "a"}, {**without("id"), Liar("id"): "a:1"})


def bad_alerts():
    for key, values in (("id", BAD_ID), ("tier", BAD_TIER), ("step", BAD_STEP), ("text", BAD_TEXT)):
        for value in values:
            yield {**ALERT, key: value}
    yield from BAD_SHAPE


class AlertValueTests(unittest.TestCase):
    def test_neg_long_or_untyped_alert_is_refused(self):
        for value in bad_alerts():
            with self.subTest(alert=ascii(value)):
                self.assertIs(False, port.is_canonical_alert(value))
                self.assertEqual(port.Refusal("alert"), shown(value))

    def test_neg_each_id_rule_is_its_own_guard(self):
        for value in BAD_ID:
            with self.subTest(id=ascii(value)):
                self.assertFalse(port.is_canonical_alert({**ALERT, "id": value}))
        self.assertTrue(port.is_canonical_alert({**ALERT, "id": "a" * 128}))

    def test_neg_unknown_tier_is_refused(self):
        for value in BAD_TIER:
            with self.subTest(tier=ascii(value)):
                self.assertFalse(port.is_canonical_alert({**ALERT, "tier": value}))

    def test_neg_unknown_step_is_refused(self):
        for value in BAD_STEP:  # no voice step (Salih, 23 Dec)
            with self.subTest(step=ascii(value)):
                self.assertFalse(port.is_canonical_alert({**ALERT, "step": value}))

    def test_neg_text_that_is_not_one_clean_line_is_refused(self):
        for value in BAD_TEXT:
            with self.subTest(text=ascii(value)):
                self.assertFalse(port.is_canonical_alert({**ALERT, "text": value}))
        self.assertTrue(port.is_canonical_alert({**ALERT, "text": "x" * 200}))

    def test_neg_other_shapes_are_refused(self):
        for value in BAD_SHAPE:
            with self.subTest(alert=ascii(value)):
                self.assertFalse(port.is_canonical_alert(value))

    def test_present_keeps_its_own_copy(self):
        mine = dict(ALERT)
        view = shown(mine)
        mine["id"], mine["text"] = "changed", "x" * 999
        self.assertEqual(ALERT, view.alert)

    def test_no_alert_is_the_default(self):
        self.assertIsNone(shown().alert)
        self.assertIs(True, port.is_canonical_alert(None))

    def test_closed_lists_are_the_ones_of_the_ladder(self):
        self.assertEqual(tuple(attn_plan.TIERS), port.ALERT_TIERS)
        self.assertEqual(tuple(attn_plan.CHANNELS), port.ALERT_STEPS)

    def test_every_sentence_of_the_tiers_fits(self):
        for row in attn_tiers.TABLE.values():
            for text in (row.text, row.dora_text):
                for step in port.ALERT_STEPS:
                    with self.subTest(text=text, step=step):
                        self.assertTrue(port.is_canonical_alert({**ALERT, "tier": row.tier, "text": text, "step": step}))


class AlertSeenTests(unittest.TestCase):
    UNKNOWN = port.Refusal("unknown_alert")

    def test_neg_alert_seen_with_unknown_id_is_refused(self):
        for alert_id in (OTHER["id"], "a", ALERT["id"].upper(), ALERT["id"] + " "):
            with self.subTest(alert_id=alert_id):
                self.assertEqual(self.UNKNOWN, press(alert_id, shown(ALERT)))

    def test_neg_no_alert_or_no_view_is_refused(self):
        self.assertEqual(self.UNKNOWN, press(ALERT["id"], shown()))
        self.assertEqual(self.UNKNOWN, press(ALERT["id"], None))
        for view in ("x", {"alert": ALERT}):  # not a view at all: the older check answers first
            with self.subTest(view=type(view).__name__):
                self.assertEqual(port.Refusal("link"), press(ALERT["id"], view))

    def test_neg_a_bad_alert_in_the_view_cannot_be_seen(self):
        for alert in (Odd(ALERT), {**ALERT, "tier": "D"}, {**ALERT, "x": 1}, without("text")):
            with self.subTest(alert=repr(alert)):
                self.assertEqual(self.UNKNOWN, press(ALERT["id"], forced(alert)))

    def test_neg_an_odd_id_or_field_never_matches(self):
        view = shown(ALERT)
        for value in (Liar("zz"), Liar(ALERT["id"]), None, 1, True, b"x", [ALERT["id"]], ""):
            with self.subTest(value=ascii(value)):
                self.assertIs(port.Refusal, type(press(value, view)))
        for command in ({"name": "alert_seen"}, {"name": "alert_seen", "alert_id": ALERT["id"], "text": "x"}):
            with self.subTest(command=command):
                self.assertIs(port.Refusal, type(port.validate(command, view)))

    def test_the_shown_alert_can_be_marked(self):
        got = press(ALERT["id"], shown(ALERT))
        self.assertEqual(port.Command("alert_seen", alert_id=ALERT["id"]), got)


class AlertWireTests(unittest.TestCase):
    def refused(self, fn, *args):
        with self.assertRaises(wire.WireError) as caught:
            fn(*args)
        self.assertEqual("view", caught.exception.reason)

    def test_neg_old_client_without_alert_still_works(self):
        out = wire.encode_view("b", 1, shown())
        self.assertNotIn("alert", json.loads(out)["view"])  # the bytes an old window already reads
        self.assertIsNone(wire.decode_view(out)[2].alert)  # and a view an old service sends

    def test_neg_bad_alert_is_refused_when_read(self):
        data = json.loads(wire.encode_view("b", 1, shown(ALERT)))
        for value in (None, "x", 1, [], {}, {**ALERT, "tier": "D"}, {**ALERT, "step": "voice"}, {**ALERT, "id": "a b"},
                      {**ALERT, "text": "x" * 201}, {**ALERT, "text": 5}, {**ALERT, "sound": True}, without("step")):
            with self.subTest(alert=repr(value)):
                raw = json.dumps({**data, "view": {**data["view"], "alert": value}}).encode()
                self.refused(wire.decode_view, raw)

    def test_neg_bad_alert_is_refused_when_written(self):
        for value in (Odd(ALERT), "x", {}, {**ALERT, "step": "voice"}, {**ALERT, "text": "x" * 201}):
            with self.subTest(alert=repr(value)):
                self.refused(wire.encode_view, "b", 1, forced(value))

    def test_round_trip(self):
        for tier in port.ALERT_TIERS:
            for step in port.ALERT_STEPS:
                alert = {**ALERT, "tier": tier, "step": step}
                with self.subTest(tier=tier, step=step):
                    view = shown(alert)
                    out = wire.encode_view("b", 1, view)
                    self.assertEqual(alert, json.loads(out)["view"]["alert"])
                    self.assertEqual(("b", 1, view), wire.decode_view(out))
        command = press(ALERT["id"], shown(ALERT))
        self.assertEqual(command, wire.decode_command(wire.encode_command(command)))


class SetupTests(unittest.TestCase):
    """Predator window (local), Nitro window and phone (remote) against one service."""

    def seen(self, h, alert_id, key, peer):
        raw = wire.encode_command(press(alert_id, shown({**ALERT, "id": alert_id})))
        status, body = h.ask(req("POST", "/command", raw, key=key), peer)
        self.assertEqual(200, status)
        return wire.decode_command_response(body)[0]

    def test_neg_a_remote_window_is_refused_before_the_service(self):
        """Both windows see the alert; until E3SERVICE1 decides otherwise only the local one may send alert_seen."""
        self.assertNotIn("alert_seen", net_server.REMOTE_COMMANDS)
        h = Harness(self, local=True, service=DeviceFake((shown(ALERT),)))
        _device, key = h.pair()
        for peer in (TAIL, net_server.LOOPBACK):
            status, body = h.ask(req("GET", "/view?since=0", key=key), peer)
            self.assertEqual((200, ALERT), (status, wire.decode_view(body)[2].alert))
            self.assertEqual(port.Refusal("local_only"), self.seen(h, ALERT["id"], key, peer))
        self.assertEqual(([], []), (h.service.commands, h.service.refused))

    def test_neg_a_press_on_a_replaced_alert_is_refused(self):
        """Race: the alert changes between the local window's view and its press; the new one stays unseen."""
        h = Harness(self, local=True, service=DeviceFake((shown(ALERT),)))
        key = h.local[1]
        _status, body = h.ask(req("GET", "/view?since=0", key=key), net_server.LOOPBACK)
        old = wire.decode_view(body)[2].alert["id"]
        h.service.views = [shown(OTHER)]
        h.service.view()
        self.assertEqual(port.Refusal("unknown_alert"), self.seen(h, old, key, net_server.LOOPBACK))
        self.assertEqual([], h.service.commands)

    def test_the_local_window_reaches_the_service_with_the_id(self):
        h = Harness(self, local=True, service=DeviceFake((shown(ALERT),)))
        h.service.view()
        self.assertIsNone(self.seen(h, ALERT["id"], h.local[1], net_server.LOOPBACK))
        self.assertEqual([port.Command("alert_seen", alert_id=ALERT["id"])], h.service.commands)


if __name__ == "__main__":
    unittest.main()
