"""BRAINFSTABLE1: one explicit table of secret file kinds the brain may never read,
whatever folder they sit in. Every row is its own subTest so one gap cannot hide
behind another; the refusal code is asserted so an io/link refusal cannot pass
for a name refusal."""

import os
import tempfile
import unittest

from jarvis import brain_fs
from jarvis.brain_fs import BrainFiles, FileText, Refusal, Resolved

REFUSED = (
    ".env", ".env.local", ".env.production",
    "x.key", "x.pem", "x.pfx", "x.p12", "x.crt", "x.cer", "x.der", "x.jks",
    "x.keystore", "x.kdbx",
    "x.db", "x.sqlite", "x.sqlite3", "x.db-wal", "x.db-shm", "x.db-journal",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", ".pypirc",
)
ALLOWED = (
    "README.md", "notes.key.md", "database.md", "monkey.py",
    "tests/test_db.py", "docs/pem_format.txt", "id_rsa.pub.md",
)
LOCATIONS = ("", "jarvis/sub/")
TOKEN = "NEEDLE"
PLAIN = b"NEEDLE plain text, no header\n"  # the name decides, not the content
REPO = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(brain_fs.__file__))))


def full_width(name: str) -> str:
    """Letters of the extension (the whole name when it has no dot) as full-width."""
    head, dot, ext = name.rpartition(".")
    if not dot:
        head, ext = "", name
    wide = "".join(
        chr(ord(c) - ord("a") + 0xFF41) if "a" <= c <= "z"
        else chr(ord(c) - ord("A") + 0xFF21) if "A" <= c <= "Z" else c
        for c in ext
    )
    return head + dot + wide


def build(case, names, data=PLAIN):
    """A temp root with each name at the top level and under jarvis/sub/."""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    root = os.path.join(tmp.name, "repo")
    real = os.path.realpath(tmp.name)
    case.assertEqual(os.path.commonpath([real, os.path.realpath(tempfile.gettempdir())]),
                     os.path.realpath(tempfile.gettempdir()))
    case.assertNotEqual(os.path.commonpath([real, REPO]), REPO)
    for loc in LOCATIONS:
        for name in names:
            path = os.path.join(root, *(loc + name).split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
    return root, BrainFiles(root, clock=lambda: 0.0)


def refusal_calls(root, fs):
    return (
        ("BrainFiles.resolve", fs.resolve),
        ("brain_fs.resolve", lambda p: brain_fs.resolve(root, p)),
        ("read_file", fs.read_file),
    )


class RefusedRowTests(unittest.TestCase):
    def setUp(self):
        self.root, self.fs = build(self, REFUSED + ALLOWED)

    def assert_rows(self, variant, code):
        for name in REFUSED:
            requested = variant(name)
            if variant is not str:
                self.assertNotEqual(requested, name)
            for loc in LOCATIONS:
                for label, call in refusal_calls(self.root, self.fs):
                    with self.subTest(name=name, location=loc or "top", call=label):
                        result = call(loc + requested)
                        self.assertIsInstance(result, Refusal)
                        self.assertEqual(result.code, code)
                        self.assertTrue(result.reason.isascii())

    def test_every_row_on_disk_with_plain_text_is_refused_by_name(self):
        for name in REFUSED:
            for loc in LOCATIONS:
                with open(os.path.join(self.root, *(loc + name).split("/")), "rb") as f:
                    self.assertEqual(f.read(), PLAIN)
        self.assert_rows(str, "refused_name")

    def test_upper_case_rows_are_refused(self):
        self.assert_rows(str.upper, "refused_name")

    def test_full_width_extension_rows_are_refused(self):
        self.assert_rows(full_width, "refused_name")

    def test_trailing_dot_rows_are_refused(self):
        self.assert_rows(lambda n: n + ".", "form")

    def test_trailing_space_rows_are_refused(self):
        self.assert_rows(lambda n: n + " ", "form")


class AllowedRowTests(unittest.TestCase):
    def test_control_rows_resolve_and_read(self):
        root, fs = build(self, REFUSED + ALLOWED)
        for name in ALLOWED:
            for loc in LOCATIONS:
                with self.subTest(name=name, location=loc or "top"):
                    for resolved in (fs.resolve(loc + name), brain_fs.resolve(root, loc + name)):
                        self.assertIsInstance(resolved, Resolved)
                        self.assertEqual(resolved.rel, loc + name)
                    text = fs.read_file(loc + name)
                    self.assertIsInstance(text, FileText)
                    self.assertIn(TOKEN, text.text)


class ListAndSearchTests(unittest.TestCase):
    def setUp(self):
        self.root, self.fs = build(self, REFUSED + ALLOWED)
        self.top = {n.split("/")[0] for n in ALLOWED}

    def test_list_dir_shows_only_allowed(self):
        for folder, expected in (("", self.top | {"jarvis"}), ("jarvis/sub", self.top)):
            with self.subTest(folder=folder or "top"):
                listing = self.fs.list_dir(folder)
                self.assertFalse(listing.truncated)
                names = {e.name for e in listing.entries}
                self.assertEqual(names, expected)
                self.assertFalse(names & set(REFUSED))

    def test_search_matches_only_allowed_files(self):
        for folder, locs in (("", LOCATIONS), ("jarvis/sub", ("jarvis/sub/",))):
            with self.subTest(folder=folder or "top"):
                result = self.fs.search(TOKEN, folder)
                self.assertEqual(result.stopped, "")
                paths = {m.path for m in result.matches}
                self.assertEqual(paths, {loc + n for loc in locs for n in ALLOWED})


class ContentRuleTests(unittest.TestCase):
    """Allowed names whose first bytes are a secret header: refused on read (the
    content rule on main); resolve is name-only, so it still resolves them."""

    def test_sqlite_and_pem_headers_refused_on_read(self):
        for header in (b"SQLite format 3\x00rest", b"-----BEGIN PRIVATE KEY-----\nabc\n"):
            root, fs = build(self, ALLOWED, data=header)
            for name in ALLOWED:
                for loc in LOCATIONS:
                    with self.subTest(header=header[:10], name=name, location=loc or "top"):
                        self.assertIsInstance(fs.resolve(loc + name), Resolved)
                        result = fs.read_file(loc + name)
                        self.assertIsInstance(result, Refusal)
                        self.assertEqual(result.code, "secret_header")


if __name__ == "__main__":
    unittest.main()
