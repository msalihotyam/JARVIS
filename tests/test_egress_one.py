"""EGRESSONE1: egress_render (scan exactly the bytes that are sent) and the static sender guard.

Fakes and temp dirs only; no network, no client, never the live DB or the real talk folder.
"""
import dataclasses
import re
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from jarvis import egress_one, talk_redact
from tests.adversarial import HOSTILE_TEXT, each

ROOT = Path(__file__).resolve().parents[1]
NAME = "send" + "Message"  # built so this file never trips its own scanner
GRANDFATHERED = frozenset({
    "jarvis/talk_tg_wire.py",
    "jarvis/telegram_client.py",
    "jarvis/telegram_out.py",
})
_IMPORT = re.compile(
    r"^[ \t]*(?:import\s+jarvis\.egress_one\b"
    r"|from\s+jarvis\.egress_one\s+import\b"
    r"|from\s+jarvis\s+import\s+[^#\n]*\begress_one\b"
    r"|from\s+\.\s*egress_one\s+import\b"
    r"|from\s+\.\s+import\s+[^#\n]*\begress_one\b)", re.M)


def scan_senders(root, grandfathered=GRANDFATHERED):
    """Problems under root/jarvis: a file naming the send method without the import,
    or a grandfathered file that no longer names it. Returns sorted 'path: why' lines."""
    root = Path(root)
    problems = []
    seen = set()
    for path in sorted((root / "jarvis").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        names = NAME in text
        if names:
            seen.add(rel)
        if names and rel not in grandfathered and not _IMPORT.search(text):
            problems.append(rel + ": names " + NAME + " without importing jarvis.egress_one")
    for rel in sorted(set(grandfathered) - seen):
        problems.append(rel + ": grandfathered but no longer names " + NAME)
    return problems


def f3_texts():
    # CDX-WIRECARD2AFIX F3 shape: clean as a whole, flagged once cut after "token" + ellipsis.
    head = "a" * 4090
    return head + "token xyz" + "z" * 50, head + "token…"


class RenderTests(unittest.TestCase):
    def test_clean_text_is_exact_utf8(self):
        for text in ("merhaba", "şğüöçı İ 🙂 ok\nline2"):
            r = egress_one.egress_render(text)
            self.assertIsInstance(r, egress_one.Rendered)
            self.assertEqual((r.verdict, r.kinds, r.data), ("clean", (), text.encode("utf-8")))

    def test_secret_marker_is_held_with_empty_data(self):
        r = egress_one.egress_render("password: hunter2")
        self.assertIsInstance(r, egress_one.Rendered)
        self.assertEqual((r.verdict, r.data), ("held", b""))
        self.assertTrue(r.kinds)
        self.assertNotIn(b"hunter2", repr(r).encode())

    def test_f3_truncated_final_text_is_held(self):
        full, final = f3_texts()
        self.assertFalse(talk_redact.redact(full).flagged)  # the pre-cut scan is clean
        self.assertTrue(talk_redact.redact(final).flagged)  # the sent text is not
        r = egress_one.egress_render(final)
        self.assertEqual((r.verdict, r.data), ("held", b""))

    def test_scans_the_object_it_encodes(self):
        seen = []
        real = talk_redact.redact

        def spy(text):
            seen.append(text)
            return real(text)

        text = "x" * 10
        with mock.patch.object(talk_redact, "redact", spy):
            r = egress_one.egress_render(text)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], text)
        self.assertEqual(r.data, seen[0].encode("utf-8"))

    def test_refused_inputs(self):
        cap = egress_one.TEXT_CAP
        cases = (
            (None, "not_text"), (b"abc", "not_text"), (5, "not_text"), (["a"], "not_text"),
            ("", "empty_text"), (" \n\t", "empty_text"),
            ("a" * (cap + 1), "text_too_long"), ("\U0001F642" * (cap // 2 + 1), "text_too_long"),
            ("ab\ud800cd", "bad_encoding"), ("\udfff", "bad_encoding"),
        )
        for value, reason in cases:
            with self.subTest(value=repr(value)[:40]):
                self.assertEqual(egress_one.egress_render(value), egress_one.Refused(reason))
        self.assertIsInstance(egress_one.egress_render("a" * cap), egress_one.Rendered)

    def test_hostile_text_never_raises(self):
        def check(value):
            r = egress_one.egress_render(value)
            self.assertIsInstance(r, (egress_one.Rendered, egress_one.Refused))
            if isinstance(r, egress_one.Rendered) and r.verdict == "held":
                self.assertEqual(r.data, b"")

        each(self, HOSTILE_TEXT, check)

    def test_detector_failures_are_refused(self):
        for bad in (
            mock.Mock(side_effect=RuntimeError("boom")),
            mock.Mock(side_effect=RecursionError()),
            mock.Mock(return_value=talk_redact.Refusal("redaction_failed")),
            mock.Mock(return_value=None),
            mock.Mock(return_value=types.SimpleNamespace(text="ok", flagged=False, kinds=())),
            mock.Mock(return_value=talk_redact.RedactResult("changed", False, ())),
            mock.Mock(return_value=talk_redact.RedactResult("ok", True, ())),
        ):
            with self.subTest(bad=bad):
                with mock.patch.object(talk_redact, "redact", bad):
                    self.assertEqual(egress_one.egress_render("ok"), egress_one.Refused("redaction_failed"))

    def test_rendered_only_from_the_helper(self):
        for args in ((b"x", "clean", ()), (b"", "held", ("credential",))):
            with self.subTest(args=args):
                with self.assertRaises(TypeError):
                    egress_one.Rendered(*args)
        r = egress_one.egress_render("hello")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.data = b"other"


class SenderGuardTests(unittest.TestCase):
    def test_repo_grandfathered_set_is_exact(self):
        self.assertEqual(scan_senders(ROOT), [])

    def test_negative_fixture_without_import_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "old.py").write_text('M = "' + NAME + '"\n', encoding="utf-8")
            (pkg / "bad.py").write_text('M = "' + NAME + '"\n', encoding="utf-8")
            (pkg / "good.py").write_text(
                "from jarvis import egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            (pkg / "good2.py").write_text(
                "import jarvis.egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            (pkg / "plain.py").write_text("X = 1\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset({"jarvis/old.py"}))
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("jarvis/bad.py"))

    def test_comment_or_string_import_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "sneaky.py").write_text(
                "# import jarvis.egress_one\nM = '" + NAME + "'\n", encoding="utf-8")
            self.assertEqual(len(scan_senders(tmp, frozenset())), 1)

    def test_stale_grandfathered_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "jarvis"
            pkg.mkdir()
            (pkg / "a.py").write_text("X = 1\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset({"jarvis/a.py", "jarvis/gone.py"}))
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("no longer names" in p for p in problems))

    def test_nested_package_is_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "jarvis" / "face"
            sub.mkdir(parents=True)
            (sub / "x.py").write_text("M = '" + NAME + "'\n", encoding="utf-8")
            problems = scan_senders(tmp, frozenset())
        self.assertEqual(len(problems), 1)
        self.assertIn("jarvis/face/x.py", problems[0])


if __name__ == "__main__":
    unittest.main()
