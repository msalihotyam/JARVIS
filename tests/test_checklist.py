"""KONTROLLISTE1R: the change-triggered checklist (scripts/checklist.py). Temp dirs only."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests import adversarial

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import checklist  # noqa: E402

OK = {"id": "CK01", "globs": ["scripts/*.py"], "text": "check it", "source": "test"}


def item(**kw):
    return {**OK, **kw}


class TestChecklistLoad(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "triggers.json"

    def load_bytes(self, data):
        self.path.write_bytes(data)
        return checklist.load(self.path)

    def load(self, doc):
        return self.load_bytes(json.dumps(doc).encode())

    def refused(self, result):
        self.assertIsInstance(result, checklist.Refused, result)
        self.assertNotEqual(result.reason, checklist.MISSING)

    def test_valid_items_load(self):
        got = self.load([item(), item(id="CK02", globs=["a/b.py", "c\\d.py"])])
        self.assertEqual([i.id for i in got], ["CK01", "CK02"])
        self.assertEqual(got[1].globs, ("a/b.py", "c\\d.py"))

    def test_bad_ids_refused(self):  # N1
        adversarial.each(self, ["CK1", "ck01", "CK001", "CK01\n", "CK\u0661\u0662", "", 1, None],
                         lambda v: self.refused(self.load([item(id=v)])))
        self.refused(self.load([item(), item(text="other")]))  # duplicate id

    def test_bad_text_refused(self):  # N2
        bad = ["x" * 201, "a\nb", ""] + [t for t in adversarial.HOSTILE_TEXT
                                          if not checklist._clean(t) or len(t) > 200]
        self.assertIn("a\u202eb", bad)
        adversarial.each(self, bad, lambda v: self.refused(self.load([item(text=v)])))
        self.assertIsInstance(self.load([item(text="x" * 200)]), tuple)

    def test_more_than_40_items_refused(self):  # N3
        many = [item(id=f"CK{n:02d}") for n in range(41)]
        self.refused(self.load(many))
        self.assertEqual(len(self.load(many[:40])), 40)

    def test_absolute_or_parent_globs_refused(self):  # N7
        bad = ["..", "a/../b", "a\\..\\b", "C:x", "C:\\x", "/x", "\\\\?\\C:\\x", "\\\\.\\C:\\x",
               "\\\\host\\share", "\\\\localhost\\C$", "\\", "//", "x:stream", "a\nb"]
        self.assertTrue(set(bad) & set(adversarial.HOSTILE_PATH_PARTS))
        adversarial.each(self, bad, lambda g: self.refused(self.load([item(globs=[g])])))
        adversarial.each(self, [[], "scripts/*.py", [1]], lambda g: self.refused(self.load([item(globs=g)])))

    def test_unknown_or_missing_key_refused(self):
        self.refused(self.load([item(extra=1)]))
        self.refused(self.load([{k: v for k, v in OK.items() if k != "source"}]))
        adversarial.each(self, [{}, "x", 1, None], lambda d: self.refused(self.load(d)))

    def test_hostile_bytes_refused(self):
        bad = [b"\xef\xbb\xbf[]", b"\xff\xfe[\x00]\x00", b"\xff[]", b"[", b"",
               json.dumps([item()]).replace('"id"', '"id": "CK02", "id"', 1).encode(),
               adversarial.deep_json().encode()]
        bad += [t.encode() for t in adversarial.HOSTILE_JSON]
        adversarial.each(self, bad, lambda b: self.refused(self.load_bytes(b)))

    def test_size_cap(self):
        self.path.write_bytes(b"[]")
        os.truncate(self.path, checklist.MAX_BYTES + 1)
        self.assertEqual(checklist.load(self.path), checklist.Refused(f"larger than {checklist.MAX_BYTES} bytes"))

    def test_missing_directory_or_bad_path_never_raises(self):
        self.assertEqual(checklist.load(self.path), checklist.Refused(checklist.MISSING))
        self.refused(checklist.load(self.tmp.name))
        adversarial.each(self, [None, "a\x00b", b"a\x00b"], lambda p: self.assertIsInstance(checklist.load(p), checklist.Refused))

    def test_real_triggers_file_loads_twelve_items(self):  # N8
        got = checklist.load(REPO / checklist.PATH)
        self.assertIsInstance(got, tuple, got)
        self.assertEqual([i.id for i in got], [f"CK{n:02d}" for n in range(1, 13)])
        self.assertEqual({i.source for i in got}, {"ÖN 0105"})


class TestChecklistMatch(unittest.TestCase):
    A = checklist.Item("CK02", ("scripts/*.py",), "two", "s")
    B = checklist.Item("CK01", ("tests/test_*.py", "*.qml"), "one", "s")

    def test_match_ordered_by_id_and_backslash_paths(self):
        self.assertEqual(checklist.match((self.A, self.B), ["scripts\\x.py", "a/b.qml"]), (self.B, self.A))
        self.assertEqual(checklist.match([self.A, self.B], ["jarvis/x.py"]), ())

    def test_match_never_raises_on_hostile_input(self):
        adversarial.each(self, [None, "scripts/x.py", 1, [None, 1]],
                         lambda f: self.assertIsInstance(checklist.match((self.A,), f), tuple))
        self.assertEqual(checklist.match(None, ["scripts/x.py"]), ())

    def test_block_format(self):
        self.assertEqual(checklist.block(()), "")
        self.assertEqual(checklist.block((self.B, self.A)), "KONTROL (değişikliğe göre):\nCK01: one\nCK02: two")


class TestChecklistInject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []

    def write(self, data):
        p = self.root / checklist.PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def inject(self, text, files):
        return checklist.inject(self.root, text, files, self.calls.append)

    def test_hit_appends_block(self):
        self.write(json.dumps([OK]).encode())
        self.assertEqual(self.inject("TASK\n\n", ["scripts/a.py"]),
                         "TASK\n\nKONTROL (değişikliğe göre):\nCK01: check it\n")
        self.assertEqual(self.calls, [])

    def test_no_hit_is_byte_identical(self):  # N4
        self.write(json.dumps([OK]).encode())
        text = "TASK\r\nbody  \n\n"
        self.assertIs(self.inject(text, ["jarvis/x.py"]), text)
        self.assertEqual(self.calls, [])

    def test_missing_file_silent(self):  # N6
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, [])

    def test_corrupt_file_one_callback_text_unchanged(self):  # N5
        self.write(b"\xef\xbb\xbf[]")
        self.assertEqual(self.inject("TASK\n", ["scripts/a.py"]), "TASK\n")
        self.assertEqual(self.calls, ["byte order mark"])


if __name__ == "__main__":
    unittest.main()
