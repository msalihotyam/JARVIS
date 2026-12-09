"""REMAININGADD1: deferred proposals in the view, remaining_add and remaining_remove (K75, K71).

Every host runs on service_host.build over a temp root (HostCase: in-process listener, injected clocks).
"""
import glob
import hashlib
import json
import os
import tempfile
import threading
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_tools, talk_remaining
from jarvis.face import port, proposals, wire
from jarvis.face.port import Command
from tests.adversarial import HOSTILE_TEXT, deep_json
from tests.test_face_host_feed import REMAINING, HostCase, make_root
from tests.test_face_local_service import until
from tests.test_face_net_server import req

ROOT = Path(__file__).resolve().parent.parent
BIDI = {"؜"} | set("‪‫‬‭‮⁦⁧⁨⁩‎‏")


def stem(i):
    return f"rec-20261201T0000{i:02d}-{i:08x}"


def record(kind, text):
    body = ({"kind": "question", "question": text} if kind == "question" else
            {"kind": kind, "class": "ordinary", "cited_turns": ["t1"], "summary": text})
    return json.dumps(body).encode("utf-8")


INBOX = [*((stem(i) + ".json", record("deferred", f"iş {i}")) for i in range(1, 8)),
         (stem(8) + ".json", record("decision", "karar 8")), (stem(9) + ".json", record("decision", "karar 9")),
         (stem(10) + ".json", record("question", "soru 10")), (stem(11) + ".json.part", record("deferred", "yarım")),
         (stem(12) + ".json", b"junk")]
SHOWN = tuple({"id": stem(i), "summary": f"iş {i}"} for i in (7, 6, 5, 4, 3))


def seed(folder, items):
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in items:
        (folder / name).write_bytes(data)
    return folder


class Case(HostCase):
    def boot(self, remaining=REMAINING, inbox=INBOX):
        root = make_root(self, remaining=remaining)
        seed(root / "talk" / "inbox", inbox)
        run = self.start(root)
        self.assertTrue(until(lambda: self.settled(run)))
        run.path = root / "talk" / "state" / "remaining.json"
        return run

    def local(self, run, name, **fields):
        return run.host._service.send({"name": name, **fields}, device="")

    def remote(self, run, name, **fields):
        return run.ask(req("POST", "/command", wire.encode_command(Command(name=name, **fields)), key=run.key))

    def rows(self, run):
        return json.loads(run.path.read_bytes())["rows"]

    def refused(self, run, reason, name, **fields):
        before = run.path.read_bytes()
        self.assertEqual(reason, getattr(self.local(run, name, **fields), "reason", None))
        status, body = self.remote(run, name, **fields)
        self.assertEqual(200, status)
        self.assertIn(reason.encode("ascii"), body)
        self.assertEqual(before, run.path.read_bytes())


class ViewTests(Case):
    def test_a1_newest_five_deferred_in_local_and_remote_views(self):
        run = self.boot()
        self.assertEqual(SHOWN, run.svc.view(port.LOCAL_DEVICE).proposals)
        self.assertEqual(SHOWN, run.remote_view().proposals)

    def test_a1_no_deferred_means_no_field(self):
        run = self.boot(inbox=INBOX[7:])
        status, body = run.ask(req("GET", "/view?since=0", key=run.key))
        self.assertEqual(200, status)
        self.assertNotIn(b'"proposals"', body)
        self.assertEqual((), run.svc.view(port.LOCAL_DEVICE).proposals)


class EditTests(Case):
    def test_a2_a6_a7_add_writes_once_and_the_pane_shows_it(self):
        run = self.boot()
        version = lambda: wire.decode_view(run.ask(req("GET", "/view?since=0", key=run.key))[1])[1]  # noqa: E731
        v0 = version()
        self.assertIs(type(self.local(run, "remaining_add", proposal_id=stem(7))), Command)
        self.assertGreater(version(), v0)  # F7: the edit bumps the view version, so the pane refreshes
        row = proposals.row_for("iş 7")
        self.assertEqual({"part": "Sonraya", "work": "iş 7", "status": "", "tone": "later"}, row)
        self.assertEqual([*REMAINING["rows"], row], self.rows(run))
        for view in (run.svc.view(port.LOCAL_DEVICE), run.remote_view()):  # A7: no restart, no wait
            self.assertEqual([*REMAINING["rows"], row], view.remaining["rows"])
        before = run.path.read_bytes()
        self.assertEqual(200, self.remote(run, "remaining_add", proposal_id=stem(7))[0])  # a duplicate: no-op
        self.assertEqual(before, run.path.read_bytes())
        self.assertEqual(200, self.remote(run, "remaining_add", proposal_id=stem(6))[0])
        got = talk_remaining.read_rows(run.path.parent)  # A6: the strict reader takes every written file
        self.assertEqual(("Kalanlar", [*REMAINING["rows"], row, proposals.row_for("iş 6")]), got)

    def test_a2_only_a_listed_deferred_id_is_added(self):
        run = self.boot()
        for pid, reason in ((stem(2), "unknown_proposal"), (stem(8), "not_deferred"), (stem(10), "not_deferred"),
                            (stem(12), "unknown_proposal"), ("rec-none", "unknown_proposal"),
                            (stem(11), "unknown_proposal"), ("../x", "unknown_proposal")):
            with self.subTest(pid=pid):
                self.refused(run, reason, "remaining_add", proposal_id=pid)

    def test_a2_a21st_row_is_list_full(self):
        full = {**REMAINING, "rows": [{"part": "P", "work": f"w{i}", "status": "", "tone": "normal"} for i in range(20)]}
        self.refused(self.boot(remaining=full), "list_full", "remaining_add", proposal_id=stem(7))

    def test_a3_remove_drops_exactly_that_row(self):
        run = self.boot()
        for i in (7, 6, 5):
            self.local(run, "remaining_add", proposal_id=stem(i))
        rows = self.rows(run)
        canonical = json.dumps(rows[2], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        item = hashlib.sha256(canonical).hexdigest()[:16]
        self.assertEqual(item, proposals.item_id(rows[2]))
        self.assertEqual(200, self.remote(run, "remaining_remove", item_id=item)[0])
        self.assertEqual(rows[:2] + rows[3:], self.rows(run))
        self.assertEqual(rows[:2] + rows[3:], run.svc.view(port.LOCAL_DEVICE).remaining["rows"])
        for bad in (item, "0" * 16):
            self.refused(run, "unknown_item", "remaining_remove", item_id=bad)
        for bad in ("ZZ", item.upper(), item + "0"):
            self.assertEqual("unknown_item", getattr(self.local(run, "remaining_remove", item_id=bad), "reason", None))

    def test_a4_a_bad_list_is_refused_and_left_byte_for_byte(self):
        run = self.boot()
        item = proposals.item_id(REMAINING["rows"][0])
        for name, data in (("junk", b"\xff{"), ("dup", b'{"v":1,"v":1,"title":"Kalanlar","updated":1,"rows":[]}'),
("deep", deep_json().encode("ascii")),
                           ("key", json.dumps({**REMAINING, "x": 1}).encode()),
                           ("row_key", json.dumps({**REMAINING, "rows": [{**REMAINING["rows"][0], "x": 1}]}).encode()),
                           ("big", None)):
            with self.subTest(name=name):
                if data is None:
                    run.path.write_bytes(json.dumps(REMAINING).encode())
                    os.truncate(run.path, 64 * 1024 + 1)
                else:
                    run.path.write_bytes(data)
                self.refused(run, "list_corrupt", "remaining_add", proposal_id=stem(7))
                self.refused(run, "list_corrupt", "remaining_remove", item_id=item)


    def test_f5_remove_among_equal_rows_is_ambiguous(self):
        run = self.boot()
        a, b = REMAINING["rows"][0], {"part": "P", "work": "b", "status": "", "tone": "normal"}
        self.assertIsInstance(talk_remaining.write(str(run.path.parent), "Kalanlar", [a, b, a], 1), talk_remaining.Written)
        self.refused(run, "ambiguous_item", "remaining_remove", item_id=proposals.item_id(a))

    def test_f7_a_writer_refusal_reaches_both_paths(self):
        run = self.boot()
        with mock.patch.object(talk_remaining, "write", return_value=talk_remaining.Refused("io")):
            self.refused(run, "io", "remaining_add", proposal_id=stem(7))

    def test_f7_a_hostile_summary_in_a_valid_record_is_added_clean(self):
        text = "  çok     boşluk  " + "x" * 300 + "  "
        run = self.boot(inbox=[(stem(1) + ".json", record("deferred", text))])
        self.assertIs(type(self.local(run, "remaining_add", proposal_id=stem(1))), Command)
        work = self.rows(run)[-1]["work"]
        self.assertEqual(("çok boşluk " + "x" * 148 + "…", 160), (work, len(work)))


class RaceTests(Case):
    def test_a5_local_and_remote_edits_race_fifty_rounds(self):
        """Single writer: proposals._WRITE_LOCK; every round both edits land exactly once."""
        run = self.boot()
        a, b = proposals.row_for("iş 7"), proposals.row_for("iş 6")

        def both(local, remote):
            barrier, codes = threading.Barrier(2), []

            def far():
                barrier.wait(5)
                codes.append(self.remote(run, **remote)[0])
            thread = threading.Thread(target=far)
            thread.start()
            barrier.wait(5)
            self.assertIs(type(self.local(run, **local)), Command)
            thread.join(10)
            self.assertEqual([200], codes)

        for _ in range(50):
            both({"name": "remaining_add", "proposal_id": stem(7)}, {"name": "remaining_add", "proposal_id": stem(6)})
            rows = self.rows(run)
            self.assertEqual((3, 1, 1), (len(rows), rows.count(a), rows.count(b)))
            both({"name": "remaining_remove", "item_id": proposals.item_id(a)},
                 {"name": "remaining_remove", "item_id": proposals.item_id(b)})
            self.assertEqual(REMAINING["rows"], self.rows(run))
        self.assertEqual(("Kalanlar", REMAINING["rows"]), talk_remaining.read_rows(run.path.parent))


class NegativeTests(Case):
    def test_n1_no_brain_or_phone_path_reaches_the_commands(self):
        self.assertFalse({"remaining_add", "remaining_remove"} & set(brain_tools.TOOL_NAMES))
        paths = glob.glob(str(ROOT / "jarvis" / "talk_tg_*.py")) + glob.glob(str(ROOT / "jarvis" / "brain_*.py"))
        self.assertTrue(paths)
        for path in paths:
            text = Path(path).read_text(encoding="utf-8")
            self.assertNotIn("remaining_add", text, path)
            self.assertNotIn("remaining_remove", text, path)

    def test_n2_an_unpaired_device_gets_401(self):
        run = self.boot()  # F7: real ids, a listed proposal and an existing row
        real_item = proposals.item_id(REMAINING["rows"][0])
        for cmd in (Command(name="remaining_add", proposal_id=stem(7)), Command(name="remaining_remove", item_id=real_item)):
            body = wire.encode_command(cmd)
            self.assertEqual(401, run.ask(req("POST", "/command", body))[0])
            self.assertEqual(401, run.ask(req("POST", "/command", body, key="A" * 43))[0])
        self.assertEqual(REMAINING["rows"], self.rows(run))


class InboxTests(unittest.TestCase):
    def folder(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_n3_hostile_inbox_files_never_raise(self):
        outside, inbox = self.folder(), self.folder()
        seed(outside, [("far.json", record("deferred", "dışarıda"))])
        seed(inbox, [(stem(1) + ".json", record("deferred", "iyi")), (stem(2) + ".json", b"{}"),
                     (stem(3) + ".json", deep_json().encode("ascii")), (stem(4) + ".json", b"\xff\xfe{")])
        os.truncate(inbox / (stem(2) + ".json"), 1024 * 1024)
        (inbox / (stem(5) + ".json")).mkdir()
        for make in (lambda: os.symlink(outside / "far.json", inbox / (stem(6) + ".json")),
                     lambda: __import__("_winapi").CreateJunction(str(outside), str(inbox / (stem(7) + ".json")))):
            try:
                make()
            except (OSError, ImportError, AttributeError):
                pass  # no symlink privilege or not Windows: that entry is simply absent
        self.assertEqual([{"id": stem(1), "summary": "iyi"}], proposals.newest(inbox))
        for i in range(2, 8):
            self.assertIsInstance(proposals.summary_of(inbox, stem(i)), proposals.Refused)
        self.assertEqual([], proposals.newest(inbox / "missing"))

    def test_n3_the_scan_is_bounded(self):
        inbox = seed(self.folder(), INBOX)
        self.assertEqual(list(SHOWN), proposals.newest(inbox))
        with mock.patch.object(proposals, "MAX_OPENS", 6):  # five newest names hold only two deferred records
            self.assertEqual([stem(7), stem(6)], [p["id"] for p in proposals.newest(inbox)])
        with mock.patch.object(proposals, "MAX_NAMES", 1):
            self.assertLessEqual(len(proposals.newest(inbox)), 1)

    def test_n4_a_hostile_summary_gives_a_clean_short_row(self):
        for text in (*(t for t in HOSTILE_TEXT if type(t) is str), "a\x00\x1b[31mb‮c⁦d\n", "ş" * 10240, "a؜b"):
            work = proposals.row_for(text)["work"]
            self.assertLessEqual(len(work), 160)
            self.assertFalse([c for c in work if c in BIDI or unicodedata.category(c) == "Cc"], repr(text[:40]))
        self.assertEqual("x" * 159 + "…", proposals.row_for("x" * 200)["work"])

    def test_f3_newer_other_records_do_not_hide_deferred_ones(self):
        newer = [(f"rec-20261202T{i:06d}-{i:08x}.json", record("decision", f"karar {i}")) for i in range(100)]
        inbox = seed(self.folder(), [*newer, *INBOX[:3]])
        self.assertEqual([stem(3), stem(2), stem(1)], [p["id"] for p in proposals.newest(inbox)])


if __name__ == "__main__":
    unittest.main()
