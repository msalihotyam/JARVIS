"""PROPOSEDEDUPE1: the same record proposed again in the same turn (a requeued turn after a restart)
stores nothing new and answers the first record's name. Temp talk homes and fakes only; no network."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_serve, brain_tools, brain_view, talk_box_store as tbs, talk_home
from tests.adversarial import HOSTILE_JSON, HOSTILE_TEXT, each
from tests.test_brain_serve import INIT, Case, frame

TURN = "in:pc:7"


class Names:
    def __init__(self, *stems):
        self.left = list(stems)

    def __call__(self):
        return self.left.pop(0)


def boom():
    raise RuntimeError("turn unreadable")


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = talk_home.ensure(str(self.tmp / "svc"))
        self.assertIs(type(self.home), talk_home.Layout)
        self.inbox = Path(self.home.inbox)
        self.state = self.inbox / tbs.STATE

    def store(self, *stems, turn=lambda: TURN):
        return tbs.store_for(self.home, name=Names(*stems), turn=turn)

    def files(self):
        return sorted(p.name for p in self.inbox.iterdir())

    def rows(self):
        return json.loads(self.state.read_bytes())["entries"]


class DedupeTests(StoreCase):
    def test_same_bytes_same_turn_store_once(self):  # acceptance 1
        store = self.store("rec-a", "rec-b")
        self.assertEqual([store(b"x"), store(b"x"), store(b"x")], ["rec-a"] * 3)
        self.assertEqual(self.files(), [tbs.STATE, "rec-a.json"])
        self.assertEqual((self.inbox / "rec-a.json").read_bytes(), b"x")
        self.assertEqual(store.failed, {})

    def test_restart_and_requeue_answer_the_first_name(self):  # acceptance 1, CK10
        first = self.store("rec-a")
        self.assertEqual(first(b"x"), "rec-a")
        del first  # the service dies after the propose and before the reply; recovery re-asks the same turn
        again = self.store("rec-new")
        self.assertEqual(again(b"x"), "rec-a")
        self.assertEqual(self.files(), [tbs.STATE, "rec-a.json"])
        self.assertEqual(again(b"y"), "rec-new")  # the name was not used up; the requeued turn may still propose anew

    def test_other_bytes_or_other_turn_store_normally(self):  # acceptance 2
        turn = [TURN]
        store = self.store("rec-a", "rec-b", "rec-c", turn=lambda: turn[0])
        self.assertEqual([store(b"x"), store(b"y")], ["rec-a", "rec-b"])
        turn[0] = "in:pc:8"
        self.assertEqual(store(b"x"), "rec-c")
        self.assertEqual(self.files(), [tbs.STATE, "rec-a.json", "rec-b.json", "rec-c.json"])
        self.assertEqual(len(self.rows()), 3)

    def test_no_turn_id_no_dedupe_and_no_state(self):  # acceptance 3
        bad = [None, lambda: brain_view.Refused("no_attachment"), boom, lambda: 5, lambda: "",
               lambda: "t" * (tbs.MAX_TURN_CHARS + 1), lambda: b"in:pc:7"]
        for i, turn in enumerate(bad):
            with self.subTest(i=i):
                store = self.store("rec-%da" % i, "rec-%db" % i, turn=turn)
                self.assertEqual([store(b"x"), store(b"x")], ["rec-%da" % i, "rec-%db" % i])
                self.assertFalse(self.state.exists())

    def test_hostile_turn_ids_round_trip_through_the_state(self):
        def check(text):
            i = HOSTILE_TEXT.index(text)
            store = self.store("rec-h%da" % i, "rec-h%db" % i, turn=lambda: text)
            first, second = store(b"h"), store(b"h")
            keyed = type(text) is str and 0 < len(text) <= tbs.MAX_TURN_CHARS
            self.assertEqual(second, first if keyed else "rec-h%db" % i)
            self.assertEqual(store.failed, {})
        each(self, list(dict.fromkeys(HOSTILE_TEXT)), check)

    def test_state_holds_only_turn_digest_and_name(self):  # negative: no record content
        data = b'{"kind":"question","question":"SENTINEL-SECRET"}'
        self.store("rec-a")(data)
        raw = self.state.read_bytes()
        self.assertNotIn(b"SENTINEL", raw)
        self.assertEqual(self.rows(), [{"turn": TURN, "sha256": hashlib.sha256(data).hexdigest(), "name": "rec-a"}])

    def test_oldest_rows_drop_at_the_cap(self):
        n = tbs.MAX_ENTRIES + 3
        store = self.store(*["rec-%d" % i for i in range(n)])
        for i in range(n):
            store(b"%d" % i)
        rows = self.rows()
        self.assertEqual((len(rows), rows[0]["name"], rows[-1]["name"]), (tbs.MAX_ENTRIES, "rec-3", "rec-%d" % (n - 1)))


class BadStateTests(StoreCase):  # acceptance 4: fail closed to normal storing, counted, never deletes
    def setUp(self):
        super().setUp()
        (self.inbox / "rec-old.json").write_bytes(b"old")

    def stores_normally(self, reason="state_unreadable"):
        store = self.store("rec-new")
        self.assertEqual(store(b"x"), "rec-new")
        self.assertEqual((self.inbox / "rec-old.json").read_bytes(), b"old")
        self.assertEqual((self.inbox / "rec-new.json").read_bytes(), b"x")
        self.assertEqual(store.failed[reason], 1)
        return store

    def good(self, rows):
        return json.dumps({"version": 1, "entries": rows}).encode()

    def test_corrupt_or_malformed_state(self):
        row = {"turn": TURN, "sha256": hashlib.sha256(b"x").hexdigest(), "name": "rec-old"}
        cases = [b"", b"\xff\xfe", b"[]", b'{"version": 1}', b'{"version": 2, "entries": []}',
                 self.good([dict(row, extra="1")]), self.good([dict(row, name=".hidden")]),
                 self.good([dict(row, sha256="X" * 64)]), self.good([dict(row, turn="")]),
                 self.good([row] * (tbs.MAX_ENTRIES + 1)), b"[" * 100000]
        cases += [text.encode("utf-8") for text in HOSTILE_JSON]

        def check(data):
            self.state.write_bytes(data)
            for name in self.files():
                if name.startswith("rec-new"):
                    (self.inbox / name).unlink()
            self.stores_normally()
            self.assertEqual(len(self.rows()), 1)  # a fresh, valid state replaces the bad one
        each(self, cases, check)

    def test_oversized_state_is_never_parsed(self):
        self.state.write_bytes(self.good([]))
        os.truncate(self.state, tbs.MAX_STATE_BYTES + 1)  # C11: sparse, no large write
        with mock.patch.object(tbs.json, "loads", side_effect=AssertionError("parsed")):
            self.store("rec-new")(b"y")
        self.assertEqual(self.files(), [tbs.STATE, "rec-new.json", "rec-old.json"])

    def test_folder_at_state_counts_both_and_keeps_the_folder(self):
        self.state.mkdir()
        (self.state / "keep").write_bytes(b"k")
        store = self.stores_normally()
        self.assertEqual(store.failed["state_write_failed"], 1)
        self.assertEqual((self.state / "keep").read_bytes(), b"k")
        self.assertFalse([n for n in self.files() if n.endswith(".part")])

    def test_link_at_state_is_replaced_never_written_through(self):
        outside = self.tmp / "outside.json"
        outside.write_bytes(self.good([]))
        try:
            os.symlink(outside, self.state)
            linked = "symlink"
        except OSError:  # no symlink privilege on this Windows box: a hard link is the same trap
            os.link(outside, self.state)
            linked = "hardlink"
        store = self.store("rec-new")
        self.assertEqual(store(b"x"), "rec-new")
        self.assertEqual(outside.read_bytes(), self.good([]))
        self.assertFalse(self.state.is_symlink())
        self.assertEqual(store.failed["state_unreadable"], 1 if linked == "symlink" else 0)

    def test_failed_state_write_is_counted_and_leaves_no_part(self):  # acceptance 4, PROPOSEDEDUPE1BFIX F1 item
        with mock.patch.object(tbs.os, "replace", side_effect=PermissionError(13, "ro")):
            self.stores_normally("state_write_failed")
        self.assertEqual(self.files(), ["rec-new.json", "rec-old.json"])

    def test_unreadable_state_is_counted(self):
        self.state.write_bytes(self.good([]))
        with mock.patch.object(tbs.os, "lstat", side_effect=PermissionError(13, "denied")):
            self.stores_normally()


class ServeDedupeTests(Case):  # through the real tool server: brain_serve main, fake stdin, temp folders
    def setUp(self):
        super().setUp()
        self.att = self.tmp / "att"
        self.att.mkdir()
        self.manifest = self.tmp / "turn.json"
        self.manifest.write_bytes(json.dumps({"version": 1, "turn": TURN, "attachments": []}).encode())
        self.n = 0

    def session(self, *calls, pair=True):
        self.n += 1
        record = str(self.tmp / ("rec%d.jsonl" % self.n))  # a new session needs a new record file
        extra = ["--turn", str(self.manifest), "--att-root", str(self.att)] if pair else []
        msgs = [INIT] + [{"jsonrpc": "2.0", "id": i + 2, "method": "tools/call",
                          "params": {"name": n, "arguments": a}} for i, (n, a) in enumerate(calls)]
        code, out, err = self.run_main(self.args(record=record) + extra, frame(*msgs))
        self.assertEqual((code, err), (0, ""))
        return [json.dumps(json.loads(line).get("result")) for line in out.splitlines()][1:]

    def inbox(self):
        return sorted(p.name for p in (self.home / "inbox").iterdir())

    def test_repeat_propose_answers_the_first_name_and_the_cap_still_counts(self):  # acceptance 1, 3
        rec = ("propose", {"record": '{"kind":"question","question":"q?"}'})
        replies = self.session(*[rec] * (brain_tools.MAX_PROPOSALS + 1))
        stem = [n for n in self.inbox() if n.endswith(".json")][0][:-5]
        self.assertTrue(all("stored: " + stem in r for r in replies[:-1]), replies[:2])
        self.assertIn("propose_cap", replies[-1])
        self.assertEqual(self.inbox(), [tbs.STATE, stem + ".json"])

    def test_restart_before_the_reply_then_recovery_reasks(self):  # CK10
        rec = ("propose", {"record": '{"kind":"question","question":"n?"}'})
        first = self.session(rec)
        files = self.inbox()
        self.assertEqual((len(files), files[0]), (2, tbs.STATE))
        self.assertIn("stored: " + files[1][:-5], first[0])
        second = self.session(rec)  # the requeued turn, new tool server process, same turn id
        self.assertEqual((second, self.inbox()), (first, files))
        self.manifest.write_bytes(json.dumps({"version": 1, "turn": "in:pc:8", "attachments": []}).encode())
        self.session(rec)
        self.assertEqual(len(self.inbox()), 3)

    def test_without_the_pair_every_propose_stores(self):  # acceptance 3
        rec = ("propose", {"record": '{"kind":"question","question":"n?"}'})
        self.session(rec, rec, pair=False)
        self.assertEqual(len(self.inbox()), 2)
        self.assertNotIn(tbs.STATE, self.inbox())

    def test_text_only_turn_view_refuses_no_attachment(self):  # K121 option A
        replies = self.session(("view_attachment", {"attachment_id": "img1"}))
        self.assertIn("no_attachment", replies[0])

    def test_turn_with_images_still_reaches_the_viewer(self):
        doc = {"version": 1, "turn": TURN, "attachments": [
            {"id": "img1", "sha256": "a" * 64, "bytes": 10, "kind": "png", "rel_path": "2026/img1.png"}]}
        self.manifest.write_bytes(json.dumps(doc).encode())
        viewer = brain_serve._TextOnly(brain_view.Viewer(str(self.manifest), str(self.att)))
        self.assertEqual(viewer.turn(), TURN)
        self.assertNotEqual(viewer.view("other", TURN), brain_view.Refused("no_attachment"))
        self.manifest.write_bytes(json.dumps({"version": 1, "turn": TURN, "attachments": []}).encode())
        self.assertEqual(viewer.view("img1", TURN), brain_view.Refused("no_attachment"))


if __name__ == "__main__":
    unittest.main()
