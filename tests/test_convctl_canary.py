"""CONVCTLCANARY1: dry canary for the window control path, end to end in temp folders.

service Writer (jarvis/conv_request.py) -> request file -> conveyor applier (scripts/conveyor_ctl.py
tick, called the way Conveyor.ctl_tick calls it) -> board control_receipts (scripts/conveyor_board.py)
-> board file bytes -> CONVRECEIPT1 reader (jarvis/face/conv_receipts.py). The clock is injected
everywhere; no real build/, talk/ or home folder is opened.
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import conveyor_board  # noqa: E402
import conveyor_ctl as ctl  # noqa: E402
from jarvis import conv_request  # noqa: E402
from jarvis.face import conv_receipts  # noqa: E402
from tests import adversarial  # noqa: E402

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
EXPECT = "2027-01-15T08:00:00Z"
BOT_PAUSE = b"usage 96: conveyor stopped itself"


def gates_like_conveyor(*, breaker=False, usage=10, usage_hold=False, pace_closed=False):
    """The dict Conveyor.ctl_tick hands to conveyor_ctl.tick, built from conveyor-like state."""
    calls = []

    def gates():
        calls.append(1)
        return {"breaker": bool(breaker), "usage": usage, "usage_hold": bool(usage_hold),
                "pace_closed": bool(pace_closed)}
    gates.calls = calls
    return gates


class WindowControlCanaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="convctl-canary-"))  # conveyor root: build/ + talk/
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.out = Path(tempfile.mkdtemp(prefix="convctl-canary-board-"))  # board writer's own folder
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)
        home = self.out / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {"USERPROFILE": str(home), "HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.talk_state = self.root / "talk" / "state"  # service side
        self.requests = self.talk_state / conv_request.FOLDER
        self.base = self.root / "build" / "conveyor"  # conveyor side
        self.base.mkdir(parents=True)
        self.pause = self.base / "PAUSE"
        self.k = 0
        self.writer = conv_request.Writer(self.talk_state, token=self._token)

    def _token(self):
        self.k += 1
        return f"{self.k:032x}"

    def submit(self, action, *, n=None, now=NOW):
        req = self.writer.submit(action, n=n, expect=EXPECT, now=now)
        self.assertIsInstance(req, conv_request.Request, req)
        self.assertTrue((self.requests / f"{req.id}.json").is_file())
        return req

    def digest(self):
        """sha256 over every relative path and its bytes under the service request folder."""
        h = hashlib.sha256()
        for path in sorted(p for p in self.requests.rglob("*")):
            h.update(path.relative_to(self.requests).as_posix().encode("utf-8") + b"\0")
            h.update(path.read_bytes() if path.is_file() else b"<dir>")
            h.update(b"\0")
        return h.hexdigest()

    def round(self, gates, now=NOW):
        """One applier tick (service folder must be untouched), then board -> file -> reader."""
        before = self.digest()
        out = ctl.tick(self.root, int(now), gates, queued=lambda sid: True)
        self.assertEqual(self.digest(), before, "applier wrote or deleted in the service folder")
        board = conveyor_board.build(str(self.root), conveyor_board.parse_time(now), write_samples=False)
        board_file = self.out / "board.json"
        board_file.write_bytes(conveyor_board.dumps(board).encode("utf-8"))
        raw = board_file.read_bytes()
        return out, json.loads(raw)["control_receipts"], conv_receipts.read(raw)

    # acceptance 1
    def test_pause_writes_window_pause_and_receipt_applied(self):
        req = self.submit("pause")
        gates = gates_like_conveyor()
        out, items, got = self.round(gates)
        self.assertEqual([(r["id"], r["action"], r["result"]) for r in out], [(req.id, "pause", "applied")])
        text = self.pause.read_text(encoding="ascii")
        self.assertTrue(text.startswith(ctl.WINDOW), text)
        self.assertEqual(text, f"pencere: {req.id}")
        self.assertEqual([i["id"] for i in items], [req.id])
        self.assertEqual(got.lookup(req.id, NOW, req.created), conv_receipts.Applied())
        self.assertEqual(gates.calls, [], "pause only lowers the pace: no gate")

    # acceptance 2 (negative)
    def test_resume_refused_while_bot_pause_exists(self):
        self.pause.write_bytes(BOT_PAUSE)
        req = self.submit("resume")
        out, _items, got = self.round(gates_like_conveyor())
        self.assertEqual([(r["result"], r["reason"]) for r in out], [("refused", "paused_by_other")])
        self.assertEqual(self.pause.read_bytes(), BOT_PAUSE)
        self.assertEqual(got.lookup(req.id, NOW, req.created), conv_receipts.Refused("paused_by_other"))

    # acceptance 3 (negative)
    def test_breaker_open_refuses_more_lanes_applies_fewer(self):
        pace = self.base / "pace.json"
        pace.write_text(json.dumps({"max_lanes": 3, "min_free_gb": 4}, indent=2) + "\n", encoding="utf-8")
        gates = gates_like_conveyor(breaker=True)
        up = self.submit("set_lanes", n=5)
        out, _items, got = self.round(gates)
        self.assertEqual([(r["action"], r["result"], r["reason"]) for r in out],
                         [("set_lanes", "refused", "breaker_open")])
        self.assertEqual(json.loads(pace.read_text(encoding="utf-8"))["max_lanes"], 3)
        self.assertEqual(got.lookup(up.id, NOW, up.created), conv_receipts.Refused("breaker_open"))
        down = self.submit("set_lanes", n=2, now=NOW + 1)
        out, _items, got = self.round(gates, now=NOW + 1)
        self.assertEqual([(r["id"], r["result"]) for r in out], [(down.id, "applied")])
        self.assertEqual(json.loads(pace.read_text(encoding="utf-8")), {"max_lanes": 2, "min_free_gb": 4})
        self.assertEqual(got.lookup(down.id, NOW + 1, down.created), conv_receipts.Applied())
        self.assertEqual(got.lookup(up.id, NOW + 1, up.created), conv_receipts.Refused("breaker_open"))

    # acceptance 4 (negative)
    def test_expired_request_refused_expired(self):
        req = self.submit("pause", now=NOW - conv_request.TTL - 100)
        out, _items, got = self.round(gates_like_conveyor())
        self.assertEqual([(r["id"], r["action"], r["result"], r["reason"]) for r in out],
                         [(req.id, "pause", "refused", "expired")])
        self.assertFalse(self.pause.exists())
        self.assertEqual(got.lookup(req.id, NOW, req.created), conv_receipts.Refused("expired"))

    # acceptance 5 (negative)
    def test_second_tick_same_request_one_receipt(self):
        req = self.submit("pause")
        gates = gates_like_conveyor()
        first, _items, _got = self.round(gates)
        self.assertEqual(len(first), 1)
        self.pause.unlink()  # a second apply would recreate it
        second, items, got = self.round(gates, now=NOW + 5)
        self.assertEqual(second, [])
        self.assertFalse(self.pause.exists())
        self.assertEqual([i["id"] for i in items], [req.id])
        self.assertEqual(got.lookup(req.id, NOW + 5, req.created), conv_receipts.Applied())

    # acceptance 6 (negative)
    def test_applier_never_writes_or_deletes_in_service_folder(self):
        (self.base / "pace.json").write_text('{"max_lanes": 3}\n', encoding="utf-8")
        reqs = [self.submit("pause"), self.submit("resume"), self.submit("set_lanes", n=6),
                self.submit("set_lanes", n=1), self.submit("pause", now=NOW - conv_request.TTL - 1)]
        out, _items, got = self.round(gates_like_conveyor())  # round() asserts the digest
        self.assertEqual(len(out), len(reqs))
        for req in reqs:
            self.assertTrue((self.requests / f"{req.id}.json").is_file())
            self.assertNotIsInstance(got.lookup(req.id, NOW, req.created), conv_receipts.NoReceipt)

        def hostile(text):  # a broken service file: refused or skipped, never touched
            self.k += 1
            (self.requests / f"{self.k:032x}.json").write_bytes(text.encode("utf-8"))
            self.round(gates_like_conveyor())
        adversarial.each(self, adversarial.HOSTILE_JSON + (adversarial.deep_json(),), hostile)


if __name__ == "__main__":
    unittest.main()
