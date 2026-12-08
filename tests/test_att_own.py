"""ATTOWN1: attachment_to_phone sends only a chip the requesting device bound itself (fail closed)."""

import threading
import unittest
from unittest import mock

from jarvis.face import port, wire
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests import test_talk_phone_send_svc as svc_tests  # module, not the class: its rows run only there
from tests.test_face_net_server import Harness
from tests.test_face_service_host import until

CMD = "attachment_to_phone"
_HOST = svc_tests.PhoneHostTests


class OwnerTests(unittest.TestCase):
    host, sent_chip, remote_send = _HOST.host, _HOST.sent_chip, _HOST.remote_send
    remote_view, chip = _HOST.remote_view, staticmethod(_HOST.chip)

    def world(self, k24=True, client=None):
        """The real host, two paired remotes (A, B) on one net_server Harness, one chip bound by each device."""
        host, _root = self.host(k24=k24, client=client)
        local = self.sent_chip(host, name="pc.txt", data=b"local")
        h = Harness(self, service=host._service)
        devs = {"local": (port.LOCAL_DEVICE, None)}
        for name in ("a", "b"):
            devs[name] = h.pair(name)
        entry = next(r.entry_id for r in host._service.view(port.LOCAL_DEVICE).rows
                     if str(r.entry_id).startswith("in:pc:"))
        chips = {"local": local}
        for name in ("a", "b"):
            got = host._attach.add(name.encode() * 4, name + ".txt", "remote", devs[name][0])
            got = got[0] if type(got) is tuple else got
            chips[name] = got if type(got) is str else got.attachment_id
            host._attach.bind(devs[name][0], entry)
        host._service._inner._phone_redraw()
        return host, h, devs, chips

    def send(self, host, h, devs, who, aid):
        """One tap: the local window in-process, a remote device over HTTP; a Refusal's reason or "ok"."""
        dev, key = devs[who]
        got = (host._service.send({"name": CMD, "attachment_id": aid}, device=dev) if key is None
               else self.remote_send(h, key, aid))
        return getattr(got, "reason", None) if type(got) is port.Refusal else "ok"

    def test_table_only_the_binder_sends(self):
        host, h, devs, chips = self.world()
        for name in ("a", "b"):  # every chip is in every device's view, so only the owner check refuses
            view = self.remote_view(h, devs[name][1])[0]
            self.assertTrue(all(self.chip(view, aid) is not None for aid in chips.values()))
        sent = 0
        for owner, aid in chips.items():
            for who in devs:
                if who != owner:
                    with self.subTest(chip=owner, window=who):
                        self.assertEqual(self.send(host, h, devs, who, aid), "not_owner")
                        self.assertEqual(len(self.client.calls), sent)
                        self.assertEqual(host._attach.get(aid).phone, "")
            with self.subTest(chip=owner, window=owner):
                self.assertEqual(self.send(host, h, devs, owner, aid), "ok")
                self.assertTrue(until(lambda: host._attach.get(aid).phone == "sent"))
                sent += 1
                self.assertEqual(len(self.client.calls), sent)
            for who in devs:  # after the send a non-owner is still refused as not_owner, not "already"
                if who != owner:
                    self.assertEqual(self.send(host, h, devs, who, aid), "not_owner")
        self.assertEqual(len(self.client.calls), 3)

    def test_k24_off_gate_first_for_owner_and_non_owner(self):
        host, h, devs, chips = self.world(k24=False)
        for owner, aid in chips.items():
            for who in devs:
                with self.subTest(chip=owner, window=who):
                    self.assertEqual(self.send(host, h, devs, who, aid), "kanal kapalı")
        self.assertEqual(self.client.calls, [])

    def test_no_index_record_fails_closed(self):
        host, h, devs, chips = self.world()
        for broken in (mock.patch.object(host._attach, "get", return_value=None),
                       mock.patch.object(host._attach, "get", side_effect=OSError("index unreadable"))):
            with broken:  # the chip is still drawn in every view; its record is gone or unreadable
                for owner, aid in chips.items():
                    with self.subTest(chip=owner):
                        self.assertEqual(self.send(host, h, devs, owner, aid), "not_owner")
        with mock.patch.object(host._service._inner, "_attach", None):
            self.assertEqual(self.send(host, h, devs, "local", chips["local"]), "not_owner")
        self.assertEqual(self.client.calls, [])
        self.assertEqual([host._attach.get(aid).phone for aid in chips.values()], ["", "", ""])

    def test_hostile_ids_never_reach_the_sender(self):
        host, h, devs, _chips = self.world()

        def check(value):
            for who in devs:
                try:
                    got = self.send(host, h, devs, who, value)
                except wire.WireError:  # a remote client cannot even encode it: it never reaches the service
                    got = "unencodable"
                self.assertNotEqual(got, "ok")
        each(self, (*HOSTILE_TEXT, *HOSTILE_PATH_PARTS, "att_" + "0" * 16), check)
        self.assertEqual(self.client.calls, [])

    def test_race_owner_and_non_owners_one_upload(self):
        host, h, devs, chips = self.world(client=svc_tests.Gate())
        self.addCleanup(self.client.go.set)
        aid = chips["a"]
        start, got, lock = threading.Barrier(4), [], threading.Lock()

        def tap(who):
            start.wait(5)
            reason = self.send(host, h, devs, who, aid)
            with lock:
                got.append((who, reason))
        threads = [threading.Thread(target=tap, args=(w,)) for w in ("a", "a", "b", "local")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.client.go.set()
        self.assertTrue(until(lambda: host._attach.get(aid).phone == "sent"))
        got = sorted(got)
        self.assertEqual([got[1], got[2], got[3]], [("a", "ok"), ("b", "not_owner"), ("local", "not_owner")], got)
        self.assertIn(got[0], (("a", "already"), ("a", "already_on_phone")))
        self.assertEqual(len(self.client.calls), 1)


if __name__ == "__main__":
    unittest.main()
