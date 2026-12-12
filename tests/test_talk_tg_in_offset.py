"""TGOFFSETSAVE1: TgInbox's persisted offset through the real telegram_offset text, and its one writer.

Fake client, in-memory store (save/load keep the exact text), injected clock. No network, no files,
no real talk/ folder.
"""

import ast
import contextlib
import hashlib
import io
import os
import pathlib
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from jarvis import talk_tg_in as tti
from jarvis import telegram_offset as off
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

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


WRITER_NAMES = ("save", "dump_state", "OffsetFile")


def _sites(text):
    """(owner, kind, receiver) for every reference to a WRITER_NAMES name, whatever the receiver.

    Attribute (x.save, OffsetFile(p).save, f = s.save), bare name, string constant (getattr(s, "save")) and
    import alias; owner is the innermost def/class/lambda, "<module>" at module level.
    shortcut: a computed name (getattr(s, "sa" + "ve")) is not seen; upgrade to a runtime spy if one appears.
    """
    tree = ast.parse(text)
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def owner(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return node.name
            if isinstance(node, ast.Lambda):
                return "<lambda>"
        return "<module>"
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in WRITER_NAMES:
            out.append((owner(node), "." + node.attr, ast.unparse(node.value)))
        elif isinstance(node, ast.Name) and node.id in WRITER_NAMES:
            out.append((owner(node), node.id, ""))
        elif isinstance(node, ast.Constant) and node.value in WRITER_NAMES:
            out.append((owner(node), repr(node.value), ""))
        elif isinstance(node, ast.alias) and node.name.rsplit(".", 1)[-1] in WRITER_NAMES:
            out.append((owner(node), "import " + node.name, ""))
    return sorted(out)


def _jarvis_sites():
    return sorted((p.relative_to(ROOT).as_posix(),) + s for p in (ROOT / "jarvis").rglob("*.py")
                  for s in _sites(p.read_text(encoding="utf-8")))


PINNED_SITES = [  # (file, owner, kind, receiver); only talk_tg_in._advance touches the offset store
    ("jarvis/brain_runtime.py", "_run", ".save", "brain_usage"),
    ("jarvis/conversation.py", "flush", ".save", "self"),
    ("jarvis/face/capture.py", "qt_grab_screen", ".save", "QGuiApplication.primaryScreen().grabWindow(0)"),
    ("jarvis/face/connect.py", "pair", ".save", "store"),
    ("jarvis/face/local_pair.py", "ensure", ".save", "store"),
    ("jarvis/face/shell.py", "main", ".save", "QQuickWindow.grabWindow(win)"),
    ("jarvis/face/shell.py", "ring_moved", ".save", "store"),
    ("jarvis/face/shot_attach.py", "_encode", ".save", "image"),
    ("jarvis/model_catalog.py", "_refresh_one", "save", ""),
    ("jarvis/n6_outage.py", "step", "save", ""),
    ("jarvis/skill_draft.py", "<module>", "'save'", ""),
    ("jarvis/skill_match.py", "<module>", "'save'", ""),
    ("jarvis/studio_docx.py", "_build", ".save", "document"),
    ("jarvis/studio_pptx.py", "_build", ".save", "prs"),
    ("jarvis/studio_xlsx.py", "_build", ".save", "wb"),
    ("jarvis/talk_card_store.py", "_apply", ".save", "self._file"),  # CARDSTORE1: the card file append
    ("jarvis/talk_tg_in.py", "_advance", ".dump_state", "off"),
    ("jarvis/talk_tg_in.py", "_advance", ".save", "self._store"),
    ("jarvis/talk_tg_media_work.py", "ack", ".save", "self._cursor"),
    ("jarvis/talk_tg_wire.py", "IntakeFile", "OffsetFile", ""),  # TGINTAKE1: the intake file, its own path
    ("jarvis/talk_tg_wire.py", "_build", "OffsetFile", ""),
    ("jarvis/talk_tg_wire.py", "_build", "OffsetFile", ""),
    ("jarvis/ui/bridge.py", "_attach_clipboard_image", "'save'", ""),
    ("jarvis/ui/bridge.py", "_attach_clipboard_image", ".save", "image"),
    ("jarvis/ui/bridge.py", "_layout_changed", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "_set_claude_lane", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setAmbientEffects", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setChatProvider", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setCodexModel", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setFreezeKeySkin", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setLanguage", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setPage", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setProfile", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setStatusIndicator", ".save", "self.prefs"),
    ("jarvis/ui/bridge.py", "setTheme", ".save", "self.prefs"),
    ("jarvis/work_fuse.py", "_save", ".save", "store"),
]


class SingleWriterTests(unittest.TestCase):
    """Acceptance 4: the offset store is saved only from TgInbox._advance, reached from take and ack."""

    def test_store_save_only_in_advance(self):
        tree = _tree("jarvis/talk_tg_in.py")
        self.assertEqual(_calls(tree, "save"), [("_advance", "self._store")])
        self.assertEqual(sorted({fn for fn, _ in _calls(tree, "_advance")}), ["_take", "ack"])

    def test_no_other_offset_writer_in_jarvis(self):
        # Every save/dump_state/OffsetFile site in jarvis/, any receiver. A new site fails here: confirm it never
        # reaches the offset store, then pin it.
        self.assertEqual(_jarvis_sites(), PINNED_SITES)
        names = []
        for path in sorted((ROOT / "jarvis").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            names += [(rel, line.strip()) for line in path.read_text(encoding="utf-8").splitlines()
                      if "OFFSET_NAME" in line or "telegram_offset.txt" in line]  # a writer by the literal name too
        self.assertEqual(names, [("jarvis/talk_tg_wire.py", 'OFFSET_NAME = "telegram_offset.txt"'),
                                 ("jarvis/talk_tg_wire.py", "store = OffsetFile(state / OFFSET_NAME)")])
        # The wiring hands that one store to the inbox; it never saves it itself.
        self.assertEqual(_calls(_tree("jarvis/talk_tg_wire.py"), "save"), [])
        # TGINTAKE1: the one IntakeFile write is keep(), called only by the intake round (never the offset store)
        self.assertEqual(_calls(_tree("jarvis/talk_tg_wire.py"), "keep"), [("_round", "self._intake")])
        self.assertEqual(_calls(_tree("jarvis/talk_tg_wire.py"), "_replace"),
                         [("save", "self"), ("keep", "self")])

    def test_scan_sees_every_writer_shape(self):
        """F1 class: each shape of a second writer adds a site the pinned list does not hold."""
        base = "def shut(tg):\n    pass\n"
        variants = {
            "other receiver": "def shut(tg):\n    tg.save('x')\n",
            "store receiver": "def shut(store):\n    store.save('x')\n",
            "chained": "def shut(p):\n    OffsetFile(p).save('x')\n",
            "module level": "store.save('x')\n",
            "class body": "class C:\n    store.save('x')\n",
            "lambda": "w = lambda s: s.save('x')\n",
            "nested def": "def a():\n    def b(s):\n        s.save('x')\n",
            "alias": "def shut(s):\n    f = s.save\n    f('x')\n",
            "partial": "import functools\nw = functools.partial(store.save, 'x')\n",
            "getattr": "def shut(s):\n    getattr(s, 'save')('x')\n",
            "import alias": "from jarvis.talk_tg_wire import OffsetFile as F\n",
            "bypass save": "def shut(p):\n    p.write_text(off.dump_state(1))\n",
            "bare dump_state": "def shut(p):\n    p.write_text(dump_state(1))\n",
        }
        self.assertEqual(_sites(base), [])
        for name, src in variants.items():
            with self.subTest(name):
                self.assertTrue(_sites(src))


@contextlib.contextmanager
def no_files():
    """Fail any file open, move, delete or mkdir; pathlib goes through io.open, os.mkdir and os.unlink."""
    with contextlib.ExitStack() as stack:
        for target in ("builtins.open", "io.open", "os.open", "os.replace", "os.rename", "os.mkdir", "os.remove",
                       "os.unlink"):
            stack.enter_context(mock.patch(target, side_effect=AssertionError("file touched: " + target)))
        yield


class IsolationTests(unittest.TestCase):
    """Negatives 2 and 3: fake client only, no file opened, nothing written."""

    def test_round_trip_opens_no_file_and_calls_only_get_updates(self):
        store, feed = Store(), Feed([text_update(u) for u in (1, 2)])
        with no_files():
            tg = inbox(feed, store)
            for item in tg.take(100):
                self.assertTrue(tg.ack(item["handle"]))
        self.assertEqual({m for m, _ in feed.calls}, {"getUpdates"})
        self.assertEqual(stored(store), 3)

    def test_guard_stops_every_write_shape(self):
        """F2 class: pathlib (io.open), builtins.open, os.open, os.replace and os.rename all trip the guard."""
        with tempfile.TemporaryDirectory() as tmp:  # a guard that leaks writes here, never in the repo
            p = pathlib.Path(tmp) / "o.txt"
            shapes = {
                "Path.write_text": lambda: p.write_text("x", encoding="utf-8"),
                "Path.open": lambda: p.open("w"),
                "builtins.open": lambda: open(p, "w"),
                "io.open": lambda: io.open(p, "w"),
                "os.open": lambda: os.open(p, os.O_CREAT | os.O_WRONLY),
                "os.replace": lambda: os.replace(p, p.with_suffix(".b")),
                "os.rename": lambda: os.rename(p, p.with_suffix(".b")),
                "os.makedirs": lambda: os.makedirs(pathlib.Path(tmp, "d", "e")),
                "Path.mkdir": lambda: pathlib.Path(tmp, "d").mkdir(),
                "Path.unlink": lambda: p.unlink(missing_ok=True),
                "os.remove": lambda: os.remove(p),
            }
            for name, write in shapes.items():
                with self.subTest(name), no_files():
                    self.assertRaises(AssertionError, write)
            self.assertEqual(list(pathlib.Path(tmp).iterdir()), [])

    def test_module_imports_no_client_or_network(self):
        names = set()
        for node in ast.walk(_tree("tests/test_talk_tg_in_offset.py")):
            if isinstance(node, ast.Import):
                names |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names |= {"%s.%s" % (node.module, a.name) for a in node.names}
        banned = {"socket", "urllib", "http", "requests", "telegram_client", "talk_tg_wire"}
        self.assertEqual(sorted(n for n in names if banned & set(n.split("."))), [])


# Another module's tempfile.TemporaryDirectory(dir=tests/fixtures) while parallel runs overlap: untracked, a direct
# child folder named like a tempfile default (tmp + 8 of [a-z0-9_]) or a path inside it; a bare tmp* FILE stays
# reported (no trailing slash). Matched on the raw bytes, never on decoded text.
_TRANSIENT = re.compile(rb"\?\? tests/fixtures/tmp[a-z0-9_]{8}/[^\0]*")


def _entries(raw):
    """`git status --porcelain=v1 -z` bytes -> entries, without another module's transient tmp folder."""
    return [e.decode("utf-8", "replace") for e in raw.split(b"\0") if e and not _TRANSIENT.fullmatch(e)]


def _git_status():
    out = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                         capture_output=True, check=True, timeout=60).stdout
    entries = _entries(out)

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

    def test_filter_drops_only_another_modules_tmp_folder(self):  # parser rows: fed text, no git call
        def whole(raw):  # the unfiltered parse: nothing dropped
            return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]
        ignored = [b"?? tests/fixtures/tmpabcdefgh/a.wav", b"?? tests/fixtures/tmpab_d0fgh/sub/x.json",
                   b"?? tests/fixtures/tmp0123_789/repo/", b"?? tests/fixtures/tmpabcdefgh/", b"?? tests/fixtures/tmpz_______/\xff.bin"]
        self.assertEqual(_entries(b"\0".join(ignored) + b"\0"), [])
        kept = [b"?? tests/fixtures/tmpX/a", b"?? tests/fixtures/tmpabcdefg/a", b"?? tests/fixtures/tmpabcdefghi/a",
                b"?? tests/fixtures/tmpABCDEFGH/a", "?? tests/fixtures/tmpabcdefgé/a".encode(), b"?? tests/fixtures/tmp-bcdefgh/a",
                b"?? tests/fixtures/tmpabcdefgh", b"?? tests/fixtures/data.json", b"?? tests/fixtures/",
                b" M tests/fixtures/tmpabcdefgh", b" M tests/fixtures/tmpabcdefgh/a", b"M  tests/fixtures/tmpabcdefgh/a",
                b" D tests/fixtures/tmpabcdefgh/a", b"A  tests/fixtures/tmpabcdefgh/a", b"!! tests/fixtures/tmpabcdefgh/a",
                b"?? tests/tmpabcdefgh/a", b"?? tmpabcdefgh/a", b"?? tests/fixtures/sub/tmpabcdefgh/a",
                b"?? tests/fixturesX/tmpabcdefgh/a", b"?? x/tests/fixtures/tmpabcdefgh/a", b"??  tests/fixtures/tmpabcdefgh/a",
                b"?? tests\\fixtures\\tmpabcdefgh\\a", b"?? tests/fixtures/tmpabcdefgh\\a", b"?? Tests/Fixtures/tmpabcdefgh/a"]
        each(self, kept, lambda e: self.assertEqual(_entries(e + b"\0"), whole(e)))
        mixed = b"\0".join(x for pair in zip(ignored, kept) for x in pair) + b"\0" + b"\0".join(kept[len(ignored):]) + b"\0"
        self.assertEqual(_entries(mixed), [e.decode("utf-8", "replace") for e in kept])  # order kept, only tmp dropped
        hostile = [str(v).encode("utf-8", "surrogatepass") for v in HOSTILE_TEXT + HOSTILE_PATH_PARTS]
        each(self, hostile, lambda p: self.assertEqual(_entries(b"?? tests/fixtures/" + p + b"\0"),
                                                       whole(b"?? tests/fixtures/" + p)))
        each(self, [b"", b"\0", b"\0\0"], lambda raw: self.assertEqual(_entries(raw), []))


if __name__ == "__main__":
    unittest.main()
