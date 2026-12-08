"""JOBREGPOL1: supplementary variation selectors (U+E0100-U+E01EF) render blank like U+FE00-U+FE0F."""
import contextlib
import json
import os
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from unittest import mock

from jarvis import job_registry as jr
from tests.adversarial import each


def made(title):
    return jr.make_job("a", "speech", title, "running", None, True, 1, None)


BAD = jr.Refused("bad title")


class SupplementaryVariationSelectorTests(unittest.TestCase):
    def test_baseline_fe00_is_refused(self):
        self.assertEqual(made("\ufe00"), BAD)
        self.assertEqual(made("\ufe00 "), BAD)

    def test_selector_only_titles_are_refused(self):  # acceptance: E0100 alone, E01EF alone, E0100 + space
        each(self, ("\U000e0100", "\U000e01ef", "\U000e0100 ", " \U000e0100", "\U000e0100\U000e01ef"),
             lambda v: self.assertEqual(made(v), made("\ufe00")))

    def test_whole_range_is_refused_and_bounds_are_exact(self):
        for c in range(0xE0100, 0xE01F0):
            self.assertEqual(made(chr(c)), BAD, hex(c))
        # Neighbours outside the range are category C (Cn): refused by the existing rule, not by the new set.
        for c in (0xE00FF, 0xE01F0):
            self.assertNotIn(chr(c), jr._INVISIBLE)
            self.assertEqual(made(chr(c)), BAD, hex(c))

    def test_visible_text_parity_with_fe00(self):  # acceptance: same treatment as visible + U+FE00 today
        for fe, sup in (("a\ufe00", "a\U000e0100"), ("\ufe00a", "\U000e0100a"), ("a\ufe0fb", "a\U000e01efb")):
            self.assertEqual(made(sup) == BAD, made(fe) == BAD)
            self.assertEqual(made(sup), made(fe))

    def test_build_view_refuses_selector_title(self):
        record = jr.Job("a", "speech", "\U000e0100", "running", None, True, 1, None)
        self.assertEqual(jr.build_view([record]), BAD)

    def test_plain_titles_still_accepted(self):
        self.assertIsInstance(made("Hesap özeti"), jr.Job)


SELECTOR_TITLES = ("\U000e0100", "\U000e01ef", "\U000e0100 ", " \U000e0100", "\U000e0100\U000e01ef")


# Audit events catch every alias (from os import open, io.FileIO, sqlite3.dbapi2, shutil, makedirs); hooks cannot be removed.
WATCHED = ("open", "os.mkdir", "os.scandir", "os.listdir", "os.rename", "os.remove", "os.rmdir", "os.truncate",
           "os.chdir", "sqlite3.connect")
_seen = None  # a list while a test records


def _audit(event, args):
    if _seen is not None and (event in WATCHED or event.startswith("shutil.")):
        _seen.append((event, args[0] if args else None))


sys.addaudithook(_audit)


@contextlib.contextmanager
def recorded():
    global _seen
    _seen = events = []
    try:
        yield events
    finally:
        _seen = None


# Probes that raise no audit event: patched to fail.
UNAUDITED = ("os.lstat", "os.stat", "os.path.exists", "os.path.lexists", "os.path.isdir", "os.path.isfile")

IMPORT_PROBE = """
import json, sys
seen = []
sys.addaudithook(lambda e, a: seen.append([e, str(a[0]) if a else ""]) if e in %r or e.startswith("shutil.") else None)
import jarvis.job_registry
print(json.dumps(seen))
""" % (WATCHED,)


class IsolationTests(unittest.TestCase):
    """Spec negative_tests: temp dirs only; never opens data/jarvis.db or the real talk/ folder."""

    def test_selector_refusal_opens_no_file_db_or_talk_dir(self):
        with contextlib.ExitStack() as stack:
            guards = [stack.enter_context(mock.patch(n, side_effect=AssertionError(n))) for n in UNAUDITED]
            events = stack.enter_context(recorded())
            for title in SELECTOR_TITLES:
                record = jr.Job("a", "speech", title, "running", None, True, 1, None)
                self.assertEqual(made(title), BAD)
                self.assertEqual(jr.build_view([record]), BAD)
                # store points at a path that must never be touched: refusal happens before append
                store = jr.FileStopMarkStore(os.path.join("data", "talk"))
                self.assertEqual(jr.request_stop([record], "a", store), BAD)
        self.assertEqual(events, [])
        for name, guard in zip(UNAUDITED, guards):
            self.assertEqual(guard.call_count, 0, name)  # a caught AssertionError would hide as Refused

    def test_stop_marks_stay_in_the_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jr.FileStopMarkStore(tmp)
            bad = jr.Job("a", "speech", "\U000e0100", "running", None, True, 1, None)
            with recorded() as events:
                self.assertEqual(jr.request_stop([bad], "a", store), BAD)
            self.assertEqual((events, os.listdir(tmp)), ([], []))
            good = jr.Job("a", "speech", "Hesap özeti", "running", None, True, 1, None)
            with recorded() as events:
                self.assertEqual(jr.request_stop([good], "a", store), "a")
            self.assertIn("open", [e for e, _ in events])
            root = os.path.realpath(tmp)
            for event, path in events:
                self.assertNotEqual(event, "sqlite3.connect")
                if isinstance(path, int):
                    continue  # an already-open descriptor
                self.assertEqual(os.path.commonpath([root, os.path.realpath(path)]), root, (event, path))
            self.assertEqual(os.listdir(tmp), [jr.STOPS_FILE])

    def test_import_opens_no_db_data_or_talk_path(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run([sys.executable, "-c", IMPORT_PROBE], cwd=repo, capture_output=True, text=True,
                             timeout=60, check=True).stdout  # nosec B603
        events = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(any("job_registry" in os.path.basename(p) for _, p in events))  # the hook really recorded
        for event, path in events:
            parts = [p.lower() for p in os.path.normpath(path).split(os.sep)]
            self.assertNotEqual(event, "os.mkdir", path[:80])
            if event == "sqlite3.connect":
                self.assertEqual(path, ":memory:")  # an import-time in-memory probe is not a file DB
            self.assertFalse("data" in parts or "talk" in parts or "jarvis.db" in path.lower(), (event, path[:80]))


if __name__ == "__main__":
    unittest.main()
