"""PAGESPLIT1: pages only the orchestrator can act on go to build/conveyor/orch_inbox.jsonl, not the phone."""

import ast
import json
import unittest
from pathlib import Path
from unittest import mock

import tests.test_conveyor as tc

conveyor = tc.conveyor
SRC = Path(conveyor.__file__).read_text(encoding="utf-8")

ORCH_SITES = (  # the nine call sites the slice names and CIQUEUE1's, by the start of their text
    "rebase: {src} is stale again",         # rebase stale-again (rebase_member)
    "rebase: {src} is stale but no",        # rebase refused
    "series parked:",                       # series parked
    "N6: {sid} is n6-marked but",           # N6 n6-marked but not T1
    "{name}: {IDLE_NO_REPORT_S // 60} dk",  # lane idle with no report
    "{name}: CI {CI_PAGE_S // 3600}",       # CI with no result for hours
    "Konveyor: {n} geçiş üst üste",         # N passes failing in a row
    "uv cache prune durmadı",               # uv cache prune did not stop
    "claude rm blocked by",                 # claude rm blocked by an unreadable session record
    "{name}: GitHub koşuyu başlatmıyor",    # CIQUEUE1: a CI run GitHub does not start, also after its restart
)


def page_calls():
    """(first text of the call, its `to` keyword or None) for every self.page(...) in conveyor.py."""
    out = []
    for n in ast.walk(ast.parse(SRC)):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "page"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"):
            to = next((k.value for k in n.keywords if k.arg == "to"), None)
            out.append((ast.get_source_segment(SRC, n.args[0]) if n.args else "",
                        to.value if isinstance(to, ast.Constant) else to))
    return out


class TestPageSplit(tc.Base):
    def inbox(self):
        f = self.base / "orch_inbox.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").split("\n") if x] if f.exists() else []

    def pending(self):
        f = self.c.pager_file
        return json.loads(f.read_text(encoding="utf-8")).get("pending", []) if f.exists() else []

    # ---- negatives ---------------------------------------------------------------
    def test_neg_unknown_to_goes_to_salih(self):
        for to in ("x", "ORCH", "orch ", None, 1, ""):
            self.c.page(f"t-{to!r}", to=to)
        self.assertEqual(self.pending(), ["t-'x'", "t-'ORCH'", "t-'orch '", "t-None", "t-1", "t-''"])
        self.assertEqual(self.inbox(), [])

    def test_neg_orch_page_never_pushed(self):
        self.c.page("series parked: SRC", to="orch")
        self.assertEqual(self.pending(), [])
        self.c.flush_pages()
        self.t += conveyor.PAGE_GAP_S + 1
        self.c.flush_pages()
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.inbox(), [{"ts": conveyor.iso(self.t - conveyor.PAGE_GAP_S - 1),
                                         "text": "series parked: SRC"}])

    def test_neg_salih_page_path_unchanged(self):
        self.c.page("Disk 5 GB")
        self.c.page("Kesinti", to="salih")
        p = json.loads(self.c.pager_file.read_text(encoding="utf-8"))
        self.assertEqual(p["pending"], ["Disk 5 GB", "Kesinti"])
        self.assertEqual(self.inbox(), [])
        self.c.flush_pages()
        self.assertEqual(len(self.pushes), 1)
        self.assertIn("Disk 5 GB", self.pushes[0])
        self.assertIn("Kesinti", self.pushes[0])
        self.assertEqual(self.pending(), [])
        self.assertFalse((self.base / "orch_inbox.jsonl").exists())

    # ---- acceptance --------------------------------------------------------------
    def test_orch_inbox_bounded_500_lines(self):
        for i in range(510):
            self.c.page(f"n{i}", to="orch")
        rows = self.inbox()
        self.assertEqual(len(rows), conveyor.ORCH_INBOX_LINES)
        self.assertEqual(conveyor.ORCH_INBOX_LINES, 500)
        self.assertEqual((rows[0]["text"], rows[-1]["text"]), ("n10", "n509"))
        self.assertTrue(all(set(r) == {"ts", "text"} for r in rows))
        self.c.page("ğ" * 5000, to="orch")  # long text: the line is cut, never the file shape
        lines = (self.base / "orch_inbox.jsonl").read_text(encoding="utf-8").split("\n")[:-1]
        self.assertEqual(len(lines), 500)
        self.assertTrue(all(len(x) <= 1000 for x in lines))
        self.assertTrue(json.loads(lines[-1])["text"].startswith("ğğğ"))
        self.assertEqual(self.pending(), [])

    def test_orch_inbox_bad_bytes_and_oversize_lines_are_dropped(self):
        f = self.base / "orch_inbox.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"\xff\xfe{\n[1]\n" + b'{"text": "' + b"p" * 2000 + b'"}\n{"ts": "a", "text": "ok"}\n')
        self.c.page("new", to="orch")
        self.assertEqual([r["text"] for r in self.inbox()], ["ok", "new"])

    # ---- PAGESPLIT1FIX: line framing and write robustness --------------------------
    def test_orch_inbox_keeps_unicode_line_separators(self):
        seps = (" ", " ", "\x85", "\x1c", "\x1d", "\x1e", "\v", "\f", "\r", "\n", "\r\n")
        for s in seps:
            self.c.page(f"a{s}b", to="orch")
        self.c.page("after", to="orch")  # each earlier line is re-read and rewritten by these appends
        self.assertEqual([r["text"] for r in self.inbox()], [f"a{s}b" for s in seps] + ["after"])

    def test_orch_inbox_lone_surrogate_never_raises(self):
        self.c.page("x\ud800y", to="orch")
        self.c.page("next", to="orch")
        self.assertEqual([r["text"] for r in self.inbox()], ["x?y", "next"])

    def test_orch_inbox_write_oserror_logs_and_never_raises(self):
        def boom(*a, **k):
            raise OSError(28, "No space left on device")
        self.c.write_atomic = boom
        self.c.page("lost", to="orch")
        self.assertEqual([e["text"] for e in self.events() if e["event"] == "orch_inbox_fail"], ["lost"])
        self.assertEqual(self.pending(), [])  # never falls back to the phone

    def test_orch_inbox_crlf_file_lines_survive(self):
        f = self.base / "orch_inbox.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b'{"ts": "a", "text": "one"}\r\n{"ts": "b", "text": "two"}\r\n')
        self.c.page("three", to="orch")
        self.assertEqual([r["text"] for r in self.inbox()], ["one", "two", "three"])

    def test_orch_inbox_wrong_shape_and_unclosed_nesting_are_dropped(self):
        f = self.base / "orch_inbox.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{}\n{"ts": "a", "text": 1}\n{"ts": "a", "text": "x", "n": NaN}\n{"a":' + "[" * 900 + "\n"
                     '{"ts": "a", "text": "ok"}\n', encoding="utf-8")
        self.c.page("new", to="orch")  # the unclosed 900 "[" line is a ValueError on 3.13, dropped
        self.assertEqual([r["text"] for r in self.inbox()], ["ok", "new"])

    def test_orch_inbox_recursion_error_line_is_dropped(self):
        f = self.base / "orch_inbox.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{"ts": "a", "text": "deep"}\n{"ts": "a", "text": "ok"}\n', encoding="utf-8")
        real = json.loads

        def loads(s, *a, **k):  # a nesting depth the 1000-char cap cannot reach on this interpreter
            if "deep" in s:
                raise RecursionError("maximum recursion depth exceeded")
            return real(s, *a, **k)
        with mock.patch.object(conveyor.json, "loads", loads):
            self.c.page("new", to="orch")
        self.assertEqual([r["text"] for r in self.inbox()], ["ok", "new"])

    # ---- PAGESPLIT1FIX2: a failed read never rewrites the inbox -------------------
    def page_with_bad_read(self, text, exc, at_open):
        real = open

        class BadRead:  # the open worked, the seek/read hits the error
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def seek(s, *a):
                return 0

            def read(s, *a):
                raise exc

        def fake(path, mode="r", *a, **k):
            if Path(path).name == "orch_inbox.jsonl" and mode == "rb":
                if at_open:
                    raise exc
                return BadRead()
            return real(path, mode, *a, **k)
        with mock.patch.object(conveyor, "open", fake, create=True):
            self.c.page(text, to="orch")

    def test_orch_inbox_read_oserror_keeps_inbox_and_logs(self):
        cases = ((True, PermissionError(13, "sharing violation")), (True, OSError(5, "EIO")),
                 (False, OSError(5, "EIO")), (False, PermissionError(13, "locked region")))
        for i in range(3):
            self.c.page(f"p{i}", to="orch")
        for i, (at_open, exc) in enumerate(cases):
            with self.subTest(at_open=at_open, exc=exc):
                self.page_with_bad_read(f"lost{i}", exc, at_open)
                self.assertEqual([r["text"] for r in self.inbox()], ["p0", "p1", "p2"])
        self.assertEqual([e["text"] for e in self.events() if e["event"] == "orch_inbox_fail"],
                         ["lost0", "lost1", "lost2", "lost3"])
        self.assertEqual(self.pending(), [])  # never falls back to the phone
        self.c.page("p3", to="orch")  # FileNotFoundError is the only "no inbox": a good read appends again
        self.assertEqual([r["text"] for r in self.inbox()], ["p0", "p1", "p2", "p3"])

    def test_orch_inbox_is_a_directory_logs_and_never_raises(self):
        d = self.base / "orch_inbox.jsonl"
        d.mkdir(parents=True)
        self.c.page("lost", to="orch")
        self.assertTrue(d.is_dir())
        self.assertEqual([e["text"] for e in self.events() if e["event"] == "orch_inbox_fail"], ["lost"])
        self.assertEqual(self.pending(), [])

    def test_each_listed_call_site_is_orch(self):
        calls = page_calls()
        for prefix in ORCH_SITES:
            hits = [c for c in calls if prefix in c[0]]
            self.assertEqual(len(hits), 1, prefix)
            self.assertEqual(hits[0][1], "orch", prefix)

    def test_other_call_sites_stay_salih(self):
        calls = page_calls()
        self.assertEqual(len(calls), 23)  # CONVPACK1: +1, STACKAUTO1's "temporary worktree not removed"; CIQUEUE1: +1
        rest = [c for c in calls if not any(p in c[0] for p in ORCH_SITES)]
        self.assertEqual(len(rest), 13)
        self.assertEqual([c for c in rest if c[1] is not None], [])  # no `to=`: today's phone path
        self.assertEqual(sum(c[1] == "orch" for c in calls), 10)


if __name__ == "__main__":
    unittest.main()
