"""TGOFFSETSAVE1: TgInbox's persisted offset through the real telegram_offset text, and its one writer.

Fake client, in-memory store (save/load keep the exact text), injected clock. No network, no files,
no real talk/ folder.
"""

import ast
import hashlib
import io
import pathlib
import subprocess
import unittest
from unittest import mock

from jarvis import talk_tg_in as tti
from jarvis import telegram_offset as off
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, each

CHAT = 4242
NOW = 1700000100
ROOT = pathlib.Path(__file__).resolve().parent.parent


class Ok:
    def __init__(self, value):
        self.value = value


class Refused:
    pass


class Failed:
    pass


def text_update(uid, body="hi"):
    """A private text update as tests/test_talk_tg_in*.py fakes build them."""
    msg = {"message_id": uid, "date": NOW - 10, "chat": {"id": CHAT, "type": "private"},
           "from": {"id": CHAT, "is_bot": False}, "text": body}
    return {"update_id": uid, "message": msg}


class Feed:
    """getUpdates over a fixed list: the ids at or above the asked offset."""

    def __init__(self, updates):
        self.updates, self.calls = list(updates), []

    def call(self, method, body):
        self.calls.append((method, dict(body)))
        got = [u for u in self.updates if u["update_id"] >= body["offset"]]
        return Ok(got[:body["limit"]])


class Store:
    """In-memory offset store; save keeps the exact text. mode: ok | false | raise."""

    def __init__(self, text=None):
        self.text, self.mode, self.saves = text, "ok", []

    def load(self):
        return self.text

    def save(self, text):
        self.saves.append(text)
        if self.mode == "raise":
            raise OSError("disk")
        if self.mode == "false":
            return False
        self.text = text
        return True


class Clock:
    def now(self):
        return NOW


def inbox(feed, store):
    return tti.TgInbox(feed, store, CHAT, Clock(), enabled=True, results=(Ok, Refused, Failed))


def stored(store):
    return off.load_state(store.text)


class RoundTripTests(unittest.TestCase):
    """Acceptance 1: take + ack through dump_state/load_state; the contiguous rule."""

    def test_acked_run_stores_offset_past_last_text(self):
        for n in (1, 2, 7, 100):
            with self.subTest(n=n):
                store = Store()
                tg = inbox(Feed([text_update(u) for u in range(1, n + 1)]), store)
                items = tg.take(100)
                self.assertEqual([i["id"] for i in items], ["tg.%d" % u for u in range(1, n + 1)])
                self.assertIsNone(store.text)  # nothing stored before an ack
                self.assertEqual([tg.ack(i["handle"]) for i in items], [True] * n)
                self.assertEqual(store.text, off.dump_state(n + 1))
                self.assertEqual(stored(store), n + 1)

    def test_unacked_text_holds_offset_at_it(self):
        store = Store()
        tg = inbox(Feed([text_update(u) for u in range(1, 6)]), store)
        items = tg.take(100)
        for item in items:
            if item["handle"] != 3:
                tg.ack(item["handle"])
        self.assertEqual(stored(store), 3)  # 4 and 5 acked, but 3 is still pending
        self.assertTrue(tg.ack("tg.3"))
        self.assertEqual(stored(store), 6)

    def test_out_of_order_acks_move_only_contiguous_prefix(self):
        store = Store()
        tg = inbox(Feed([text_update(u) for u in (10, 11, 12)]), store)
        tg.take(100)
        self.assertFalse(tg.ack(12))  # 10 pending below it: nothing stored
        self.assertIsNone(store.text)
        self.assertTrue(tg.ack(10))
        self.assertEqual(stored(store), 11)
        self.assertTrue(tg.ack(11))
        self.assertEqual(stored(store), 13)

    def test_restart_between_take_and_ack_brings_same_ids(self):
        """GERÇEK KURULUMLAR: service restart between take and ack (new inbox over the same store)."""
        store, feed = Store(), Feed([text_update(u) for u in (1, 2, 3)])
        first = inbox(feed, store)
        first.take(100)
        first.ack(1)
        self.assertEqual(stored(store), 2)
        again = inbox(feed, store).take(100)  # restarted: loads the stored text
        self.assertEqual([i["id"] for i in again], ["tg.2", "tg.3"])
        self.assertEqual(feed.calls[-1][1]["offset"], 2)


class FailedSaveTests(unittest.TestCase):
    """Acceptance 2: a save that returns False or raises keeps the stored text; the item comes again."""

    def test_failed_save_redelivers_same_id_once_in_keyed_sink(self):
        for mode in ("false", "raise"):
            with self.subTest(mode=mode):
                store, feed = Store(off.dump_state(1)), Feed([text_update(1, "a"), text_update(2, "b")])
                tg, sink, deliveries = inbox(feed, store), {}, []

                def deliver(items):
                    for item in items:
                        deliveries.append(item["id"])
                        sink.setdefault(item["id"], item["text"])  # a sink keyed by item id

                deliver(tg.take(100))
                store.mode = mode
                self.assertFalse(tg.ack(1))
                self.assertEqual(store.saves, [off.dump_state(2)])  # the save was tried
                self.assertEqual(store.text, off.dump_state(1))  # previous text unchanged
                self.assertEqual(tg.counts.get("store_failed"), 1)
                store.mode = "ok"
                again = tg.take(100)
                self.assertEqual(feed.calls[-1][1]["offset"], 1)
                self.assertEqual([i["id"] for i in again], ["tg.1", "tg.2"])
                deliver(again)
                self.assertEqual([tg.ack(i["handle"]) for i in again], [True, True])
                self.assertEqual(deliveries.count("tg.1"), 2)  # delivered twice ...
                self.assertEqual(sink, {"tg.1": "a", "tg.2": "b"})  # ... kept once per id
                self.assertEqual(store.text, off.dump_state(3))


CORRUPT = (
    "",
    off.dump_state(5)[:-1],  # torn write
    '{"offset":5,"v":2}',
    '{"offset":-1,"v":1}',
    '{"offset":5,"v":1,"x":0}',
    '{"offset":5,"offset":6,"v":1}',
    '{"offset":true,"v":1}',
    '{"offset":5.0,"v":1}',
    '{"offset":%d,"v":1}' % (off.MAX_OFFSET + 1),
    "5",
    "null",
    " " * (off.MAX_STATE_CHARS + 1),
)


class CorruptStoredTextTests(unittest.TestCase):
    """Acceptance 3: a load_state Refusal is counted offset_bad and take returns [] without fetching.

    It never falls back to 0 (no silent re-read), and every later take refuses the same way.
    """

    def assert_fails_closed(self, value, count):
        store, feed = Store(value), Feed([text_update(1)])
        tg = inbox(feed, store)
        self.assertEqual(tg.take(100), [])
        self.assertEqual(tg.take(100), [])  # still refused: no fallback offset was kept
        self.assertEqual(tg.counts.get(count), 2)
        self.assertEqual(feed.calls, [])  # nothing fetched, so nothing re-read from 0
        self.assertFalse(tg.ack(1))
        self.assertEqual(store.saves, [])
        self.assertIs(store.text, value)

    def test_corrupt_text_is_counted_and_fetches_nothing(self):
        each(self, CORRUPT + HOSTILE_JSON + HOSTILE_TEXT,
             lambda value: self.assert_fails_closed(value, "offset_bad"))

    def test_non_text_value_is_counted_and_fetches_nothing(self):
        each(self, tuple(v for v in HOSTILE_NUMBERS if v is not None) + (b"{}", [], {}),
             lambda value: self.assert_fails_closed(value, "offset_bad"))

    def test_raising_load_is_counted_and_fetches_nothing(self):
        store, feed = Store(), Feed([text_update(1)])
        store.load = mock.Mock(side_effect=OSError("disk"))
        tg = inbox(feed, store)
        self.assertEqual(tg.take(100), [])
        self.assertEqual(tg.counts, {"store_load_failed": 1})
        self.assertEqual(feed.calls, [])

    def test_missing_text_starts_at_zero(self):
        feed = Feed([text_update(1)])
        self.assertEqual([i["id"] for i in inbox(feed, Store(None)).take(100)], ["tg.1"])
        self.assertEqual(feed.calls[0][1]["offset"], 0)


def _calls(tree, name):
    """(enclosing function, receiver source) for every call of .<name>(...) or <name>(...)."""
    out = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    f = node.func
                    if isinstance(f, ast.Attribute) and f.attr == name:
                        out.append((fn.name, ast.unparse(f.value)))
                    elif isinstance(f, ast.Name) and f.id == name:
                        out.append((fn.name, ""))
    return out


def _tree(rel):
    return ast.parse((ROOT / rel).read_text(encoding="utf-8"))


class SingleWriterTests(unittest.TestCase):
    """Acceptance 4: the offset store is saved only from TgInbox._advance, reached from take and ack."""

    def test_store_save_only_in_advance(self):
        tree = _tree("jarvis/talk_tg_in.py")
        self.assertEqual(_calls(tree, "save"), [("_advance", "self._store")])
        self.assertEqual(sorted({fn for fn, _ in _calls(tree, "_advance")}), ["_take", "ack"])

    def test_no_other_offset_writer_in_jarvis(self):
        saves, names = [], []
        for path in sorted((ROOT / "jarvis").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            saves += [(rel, fn) for fn, recv in _calls(ast.parse(text), "save") if recv.endswith("_store")]
            names += [(rel, line.strip()) for line in text.splitlines() if "OFFSET_NAME" in line]
        self.assertEqual(saves, [("jarvis/talk_tg_in.py", "_advance")])
        self.assertEqual(names, [("jarvis/talk_tg_wire.py", 'OFFSET_NAME = "telegram_offset.txt"'),
                                 ("jarvis/talk_tg_wire.py", "store = OffsetFile(state / OFFSET_NAME)")])
        # The wiring hands that one store to the inbox; it never saves it itself.
        self.assertEqual(_calls(_tree("jarvis/talk_tg_wire.py"), "save"), [])


class IsolationTests(unittest.TestCase):
    """Negatives 2 and 3: fake client only, no file opened, nothing written."""

    def test_round_trip_opens_no_file_and_calls_only_get_updates(self):
        store, feed = Store(), Feed([text_update(u) for u in (1, 2)])
        with mock.patch("builtins.open", side_effect=AssertionError("file opened")), \
                mock.patch("os.replace", side_effect=AssertionError("file replaced")):
            tg = inbox(feed, store)
            for item in tg.take(100):
                self.assertTrue(tg.ack(item["handle"]))
        self.assertEqual({m for m, _ in feed.calls}, {"getUpdates"})
        self.assertEqual(stored(store), 3)

    def test_module_imports_no_client_or_network(self):
        names = set()
        for node in ast.walk(_tree("tests/test_talk_tg_in_offset.py")):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {"%s.%s" % (node.module, a.name) for a in node.names}
        banned = {"socket", "urllib", "http", "requests", "telegram_client", "talk_tg_wire"}
        self.assertEqual(sorted(n for n in names if banned & set(n.split("."))), [])


def _git_status():
    out = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                         capture_output=True, check=True, timeout=60).stdout
    entries = [e for e in out.decode("utf-8", "replace").split("\0") if e]

    def digest(entry):  # a rewrite of an already dirty or untracked file keeps its status line; its bytes change
        path = ROOT / entry[3:]
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
    return sorted((e, digest(e)) for e in entries)


class GitStatusTests(unittest.TestCase):
    """Negative 1: running every flow of this module leaves `git status --short` exactly as it was."""

    def test_module_flows_leave_git_status_unchanged(self):
        before = _git_status()
        classes = [c for c in globals().values() if isinstance(c, type) and issubclass(c, unittest.TestCase)
                   and c is not GitStatusTests]
        self.assertGreaterEqual(len(classes), 5)  # a later class joins by itself; this only guards the scan
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in classes)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(result.wasSuccessful(), (result.failures + result.errors)[:1])
        self.assertGreater(result.testsRun, 0)
        self.assertEqual(result.skipped, [])  # a skipped flow would prove nothing
        after = _git_status()
        self.assertEqual([e for e in after if e not in before], [])  # nothing new: tracked or untracked
        self.assertEqual([e for e in before if e not in after], [])  # nothing deleted or reverted


if __name__ == "__main__":
    unittest.main()
