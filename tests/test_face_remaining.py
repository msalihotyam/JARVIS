"""FACEREMSRC1B: jarvis.face.remaining reads <state_dir>/remaining.json into the item-13 view, never raising."""
import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import talk_remaining as tr
from jarvis.face import remaining, timefmt
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

NOW = 1_780_000_000  # 23:26:40 local at tz=180
SOURCE = Path(remaining.__file__)
EMPTY = {"title": "", "updatedLabel": "", "rows": []}


def row(**over):
    return {"part": "Beyin", "work": "Kalanlar dosyası", "status": "sürüyor", "tone": "normal", **over}


def doc(**over):
    return {"v": 1, "title": "Kalanlar", "updated": NOW - 600, "rows": [row()], **over}


def tree(base):
    return sorted(str(p) for p in Path(base).rglob("*"))


class _Dir(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()  # TEMP may be an 8.3 name; the path rule refuses "~1"
        self.state = self.base / "talk" / "state"
        self.state.mkdir(parents=True)
        self.file = self.state / remaining.NAME

    def put(self, value):
        data = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
        self.file.write_bytes(data)

    def read(self, now=NOW, tz=180):
        return remaining.read(self.state, now, tz)

    def assert_split(self, got, now=NOW, tz=180, *, state_dir=...):
        loaded, problem = remaining.load_doc(self.state if state_dir is ... else state_dir)
        self.assertEqual(got, remaining.Remaining(remaining.to_view(loaded, now, tz), problem))
        if problem:
            self.assertIsNone(loaded)


class ReadTests(_Dir):
    """A1, A3, A4: the view, its labels, the row cap and the missing file."""

    def test_valid_file_gives_the_view(self):
        self.put(doc())
        got = self.read()
        self.assertEqual(got.problem, "")
        self.assertEqual(got.view, {"title": "Kalanlar", "updatedLabel": "son güncelleme 23:16", "rows": [row()]})
        self.assert_split(got)

    def test_missing_file_gives_empty_view(self):
        self.assertEqual(self.read(), remaining.Remaining(EMPTY, "missing"))
        self.assert_split(self.read())

    def test_updated_label_same_day_is_clock_else_ago(self):
        for updated, tz, label in ((NOW - 84000, 180, "son güncelleme 00:06"), (NOW - 84000, 0, "dün"),
                                   (NOW - 3 * 86400, 180, "3 gün önce"), (NOW, 180, "son güncelleme 23:26")):
            with self.subTest(updated=updated, tz=tz):
                self.put(doc(updated=updated))
                got = self.read(tz=tz).view["updatedLabel"]
                self.assertEqual(got, label)
                same = label.startswith("son")
                self.assertEqual(got, "son güncelleme " + timefmt.clock(updated, tz) if same
                                 else timefmt.ago(updated, NOW, tz))
                self.assert_split(self.read(tz=tz), tz=tz)
        self.put(doc(updated=float(NOW - 600) + 0.5))
        self.assertEqual(self.read().view["updatedLabel"], "son güncelleme 23:16")
        self.assert_split(self.read())

    def test_hostile_now_and_tz_never_raise(self):
        self.put(doc())
        each(self, HOSTILE_NUMBERS + (-1, 4102444801, 1j, "x"), lambda now: self.assertEqual(
            (self.read(now=now).problem, self.read(now=now).view["updatedLabel"]), ("", "")))
        expected = self.read().view
        each(self, HOSTILE_NUMBERS + (-721, 841, 1j, 1.0), lambda tz: self.assertEqual(self.read(tz=tz).view, expected))
        each(self, HOSTILE_NUMBERS + (-1, 4102444801, 1j, "x"),
             lambda now: self.assert_split(self.read(now=now), now=now))
        each(self, HOSTILE_NUMBERS + (-721, 841, 1j, 1.0),
             lambda tz: self.assert_split(self.read(tz=tz), tz=tz))

    def test_text_limits(self):
        self.put(doc(title="t" * 100, rows=[row(part="p" * 50, work="w" * 200, status="s" * 30)]))
        view = self.read().view
        self.assertEqual(view["title"], "t" * 60)
        self.assertEqual(view["rows"], [row(part="p" * 40, work="w" * 160, status="s" * 24)])
        self.assert_split(self.read())

    def test_first_twenty_rows_after_skipping_empty_parts(self):
        rows = [row(part=p) for p in ("", "   ", "‮​", "\n\t")]
        rows += [row(part=f"p{i}", tone=("normal", "needs_you", "later")[i % 3]) for i in range(30)]
        self.put(doc(rows=rows))
        got = self.read()
        self.assertEqual(got.problem, "")
        self.assertEqual(got.view["rows"], rows[4:24])
        self.assert_split(got)

    def test_round_trip_with_the_writer(self):
        rows = [row(part=f"Parça {i}", tone=("normal", "needs_you", "later")[i % 3]) for i in range(20)]
        self.assertIsInstance(tr.write(self.state, "Kalanlar", rows, NOW), tr.Written)
        got = self.read()
        self.assertEqual(got.problem, "")
        self.assertEqual(got.view, {"title": "Kalanlar", "updatedLabel": "son güncelleme 23:26", "rows": rows})
        self.assert_split(got)

    def test_load_is_raw_and_fresh_and_to_view_leaves_it_unchanged(self):
        original = doc(title="t\u202e" + "x" * 70, rows=[row(part="\u200b")] + [row()] * 25)
        self.put(original)
        first, problem = remaining.load_doc(self.state)
        second, second_problem = remaining.load_doc(self.state)
        self.assertEqual((first, problem), (original, ""))
        self.assertEqual((second, second_problem), (original, ""))
        self.assertIs(type(first), dict)
        self.assertIsNot(first, second)
        self.assertIsNot(first["rows"], second["rows"])
        self.assertIsNot(first["rows"][0], second["rows"][0])

        with mock.patch.object(remaining, "open", create=True, side_effect=AssertionError) as spy:
            today = remaining.to_view(first, NOW)
            tomorrow = remaining.to_view(first, NOW + 86400)
        spy.assert_not_called()
        self.assertEqual(today, {"title": "t" + "x" * 59, "updatedLabel": "son güncelleme 23:16",
                                 "rows": [row()] * 20})
        self.assertEqual(tomorrow["updatedLabel"], "dün")
        today["rows"][0]["work"] = "changed"
        self.assertEqual(first, original)


class SizeTests(_Dir):
    """A4, N3: a full 64 KB file reads 20 rows; one byte more is too_large."""

    def full(self):
        rows, small = [], row(part="a", work="", status="")
        while len(json.dumps(doc(rows=rows + [small]))) <= remaining.MAX_BYTES:
            rows.append(small)
        return doc(rows=rows)

    def test_many_rows_in_64kb_give_exactly_twenty(self):
        full = self.full()
        self.assertGreaterEqual(len(full["rows"]), 500)
        data = json.dumps(full).encode()
        self.put(data.ljust(remaining.MAX_BYTES, b" "))  # trailing whitespace is valid JSON
        got = self.read()
        self.assertEqual(got.problem, "")
        self.assertEqual(len(got.view["rows"]), 20)
        self.assert_split(got)
        self.put(data.ljust(remaining.MAX_BYTES + 1, b" "))
        self.assertEqual(self.read(), remaining.Remaining(EMPTY, "too_large"))
        self.assert_split(self.read())

    def test_cap_is_the_spec_64kb(self):
        self.assertEqual(remaining.MAX_BYTES, 65536)

    def test_file_one_byte_over_the_cap_is_too_large(self):
        self.put(doc())
        os.truncate(self.file, 65537)  # C11: cap + 1, never a large file on disk
        self.assertEqual(self.read(), remaining.Remaining(EMPTY, "too_large"))
        self.assert_split(self.read())

    def reported(self, size):
        """Make fstat report `size` for the real file: no large file on disk (C11)."""
        real = os.fstat

        def fstat(fd):
            st = list(real(fd))
            st[6] = size  # st_size
            return os.stat_result(st)

        return mock.patch.object(remaining.os, "fstat", fstat)

    def spied(self):
        """Wrap open so every handle.read(...) call's arguments are recorded."""
        reads, real_open = [], open

        class Spy:
            def __init__(self, *a, **k):
                self.h = real_open(*a, **k)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.h.close()

            def fileno(self):
                return self.h.fileno()

            def read(self, *a):
                reads.append(a)
                return self.h.read(*a)

        return reads, mock.patch.object(remaining, "open", Spy, create=True)

    def test_huge_reported_size_is_too_large_without_reading_it(self):
        self.put(doc())  # small and valid: only the fstat gate can refuse it
        reads, spy = self.spied()
        with self.reported(10 * 1024 * 1024 * 1024), spy:
            self.assertEqual(self.read(), remaining.Remaining(EMPTY, "too_large"))
            self.assert_split(self.read())
        self.assertEqual(reads, [])

    def test_fstat_gate_is_at_the_cap(self):
        self.put(doc())
        with self.reported(65537):
            self.assertEqual(self.read(), remaining.Remaining(EMPTY, "too_large"))
            self.assert_split(self.read())
        with self.reported(65536):
            self.assertEqual(self.read().problem, "")
            self.assert_split(self.read())

    def test_read_is_bounded_to_cap_plus_one(self):
        self.put(doc())
        reads, spy = self.spied()
        with spy:
            self.assertEqual(self.read().problem, "")
        self.assertEqual(reads, [(65537,)])
        self.assert_split(self.read())

    def test_file_grown_after_fstat_is_too_large(self):
        self.put(json.dumps(doc()).encode().ljust(65537, b" "))
        with self.reported(10):  # fstat saw a small file; the bounded read sees cap + 1
            self.assertEqual(self.read(), remaining.Remaining(EMPTY, "too_large"))
            self.assert_split(self.read())


class ShapeTests(_Dir):
    """A2, A4, N1: anything off the exact format is the empty view with "malformed"; nothing raises."""

    def cases(self):
        good, stamp = json.dumps(doc()).encode(), str(NOW - 600).encode()
        out = [doc(v=v) for v in (2, 0, True, 1.0, "1", None)]
        out += [{k: v for k, v in doc().items() if k != key} for key in sorted(remaining.TOP_KEYS)]
        out += [doc(rows=[{k: v for k, v in row().items() if k != key}]) for key in sorted(remaining.ROW_KEYS)]
        out += [doc(extra=1), doc(rows=[row(extra="x")]), [doc()], "x", 1, None]
        out += [doc(title=t) for t in (1, None, ["t"], {"t": 1}, True)]
        out += [doc(updated=u) for u in (True, False, -1, 4102444801, 10**400, "1", None, [1])]
        out += [doc(rows=r) for r in ({}, "rows", None, 1, [row(), "row"], [row(), None], [[1]])]
        out += [doc(rows=[row(**{k: v})]) for k in ("part", "work", "status", "tone") for v in (1, None, ["x"], True)]
        out += [doc(rows=[row(tone=t)]) for t in ("urgent", "Normal", "normal ", "", "needs-you")]
        out += [doc(rows=[row()] * 25 + [row(tone="bad")])]  # a bad row after the first 20 still fails
        raw = [b"", b" ", good[:-1], good[: len(good) // 2], b"\xff\xfe", good.replace(b"Kalanlar", b"Kalan\xff"),
               b"\xef\xbb\xbf" + good, good + b"x", b"null", b"[]", deep_json().encode(),
               good.replace(b'"v": 1', b'"v": 1, "v": 1'),
               good.replace(b'"tone": "normal"', b'"tone": "normal", "tone": "later"'),
               good.replace(stamp, b"NaN"), good.replace(stamp, b"Infinity"),
               good.replace(stamp, b"1" + b"0" * 400), good.replace(stamp, b"1e400")]
        return out + raw + [s.encode() for s in HOSTILE_JSON]

    def test_shape_matrix_is_malformed(self):
        def check(value):
            self.put(value)
            self.assertEqual(self.read(), remaining.Remaining(EMPTY, "malformed"))
            self.assert_split(self.read())
        each(self, self.cases(), check)

    def test_to_view_refuses_malformed_documents(self):
        values = [value for value in self.cases() if not isinstance(value, bytes)]
        values += [doc(updated=u) for u in (float("nan"), float("inf"), float("-inf"))]
        each(self, values, lambda value: self.assertEqual(remaining.to_view(value, NOW), EMPTY))

    def test_to_view_refuses_non_plain_keys(self):
        class Key(str):
            pass

        values = [{Key(k): v for k, v in doc().items()}, doc(rows=[{Key(k): v for k, v in row().items()}])]
        each(self, values, lambda value: self.assertEqual(remaining.to_view(value, NOW), EMPTY))

    def test_a_directory_named_like_the_file_is_malformed(self):
        self.file.mkdir()
        self.assertEqual(self.read(), remaining.Remaining(EMPTY, "malformed"))
        self.assert_split(self.read())

    def test_file_opened_once_read_only_and_nothing_changes(self):
        self.put(doc())
        before = tree(self.base), self.file.read_bytes()
        with mock.patch.object(remaining, "open", create=True, wraps=open) as spy:
            self.assertEqual(self.read().problem, "")
        spy.assert_called_once_with(self.file, "rb")
        self.assertEqual((tree(self.base), self.file.read_bytes()), before)
        self.assert_split(self.read())
        with mock.patch.object(remaining, "open", create=True, side_effect=PermissionError) as spy:
            self.assertEqual(self.read(), remaining.Remaining(EMPTY, "malformed"))  # a locked file
        spy.assert_called_once()
        with mock.patch.object(remaining, "open", create=True, side_effect=PermissionError):
            self.assert_split(self.read())


class PathTests(_Dir):
    """A1, N2: a state_dir that is not an existing ...\\talk\\state is "path" and no file is opened."""

    def setUp(self):
        super().setUp()
        self.put(doc())
        for name in ("other/state", "good/talk/state"):
            (self.base / name).mkdir(parents=True)
            (self.base / name / remaining.NAME).write_bytes(json.dumps(doc()).encode())
        (self.base / "f" / "talk").mkdir(parents=True)
        (self.base / "f" / "talk" / "state").write_bytes(b"")

    def assertPath(self, state_dir):
        before = tree(self.base)
        with mock.patch.object(remaining, "open", create=True, wraps=open) as spy:
            self.assertEqual(remaining.read(state_dir, NOW), remaining.Remaining(EMPTY, "path"))
            self.assert_split(remaining.read(state_dir, NOW), state_dir=state_dir)
        spy.assert_not_called()
        self.assertEqual(tree(self.base), before)

    def test_hostile_corpus(self):
        base = str(self.base)
        each(self, [form for part in HOSTILE_PATH_PARTS for form in
                    (part, f"{base}\\{part}\\talk\\state", f"{base}\\good\\{part}\\talk\\state")], self.assertPath)

    def test_named_cases(self):
        base, state = str(self.base), str(self.state)

        class Bad:
            def __fspath__(self):
                raise RecursionError
        cases = [f"{base}\\other\\state", f"{base}\\f\\talk\\state", f"{base}\\talk", f"{base}\\x\\talk\\state",
                 state + ":stream", f"{base}\\GOOD~1\\talk\\state", f"{base}\\CON\\talk\\state",
                 f"{base}\\com1.txt\\talk\\state", "\\\\localhost\\C$\\talk\\state", "\\\\?\\" + state,
                 "\\\\.\\" + state, "\\talk\\state", "C:talk\\state", "talk\\state", state.encode(), None, 5,
                 state + "\x00", state + "\\", state + ".", f"{base}\\good\\..\\talk\\state", self.file, Bad()]
        each(self, cases, self.assertPath)

    def test_a_symlink_out_is_path(self):
        link = self.base / "lnk" / "talk"
        link.mkdir(parents=True)
        try:
            os.symlink(self.base / "other" / "state", link / "state", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"no symlink privilege: {exc}")
        self.assertPath(link / "state")
        self.assertPath(str(link / "state"))

    def test_the_good_state_dirs_read(self):
        self.assertEqual(remaining.read(self.base / "good" / "talk" / "state", NOW).problem, "")
        self.assertEqual(remaining.read(str(self.state), NOW).problem, "")
        for state_dir in (self.base / "good" / "talk" / "state", str(self.state)):
            self.assert_split(remaining.read(state_dir, NOW), state_dir=state_dir)


class CleanTests(_Dir):
    """N4: bidi, NUL and newline characters never reach any text field."""

    def test_hostile_text_is_cleaned_in_every_field(self):
        bad = set("\x00\n\r\x85  ") | {chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))}

        def check(text):
            text = text[:5000]  # the 100k entry would only test the size cap
            self.put(doc(title="t" + text, rows=[row(part="p" + text, work=text, status=text)]))
            got = self.read()
            self.assertEqual(got.problem, "")
            fields = [got.view["title"], got.view["updatedLabel"]] + [v for r in got.view["rows"] for v in r.values()]
            self.assertEqual(len(got.view["rows"]), 1)
            for value in fields:
                self.assertFalse(bad & set(value), repr(value))
                self.assertTrue(value.isprintable(), repr(value))
            self.assert_split(got)
        each(self, HOSTILE_TEXT + ("a\nb\tc", "a b", "x\x00\x00y"), check)


class StaticTests(unittest.TestCase):
    """N5, COMMON: read-only, no network, no process, no environment, no heartbeat."""

    def test_to_view_body_has_no_open_call(self):
        source = ast.parse(SOURCE.read_text(encoding="utf-8"))
        view = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "to_view")
        calls = {node.func.id for node in ast.walk(view) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name)}
        self.assertNotIn("open", calls)

    def test_source_is_read_only_and_offline(self):
        text = SOURCE.read_text(encoding="utf-8")
        tree_ = ast.parse(text)
        modes = [ast.literal_eval(n.args[1]) for n in ast.walk(tree_) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "open"]
        self.assertEqual(modes, ["rb"])
        writes = {"remove", "unlink", "replace", "rename", "mkdir", "makedirs", "rmdir", "write", "write_text",
                  "write_bytes", "touch", "truncate", "chmod", "symlink", "system", "popen", "startfile"}
        names = {n.attr for n in ast.walk(tree_) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree_) if isinstance(n, ast.Name)}
        self.assertEqual(names & writes, set())
        banned = ("socket", "http", "urllib", "subprocess", "requests", "ssl", "asyncio", "threading", "ctypes")
        for node in ast.walk(tree_):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for mod in mods:
                self.assertFalse(mod.split(".")[0] in banned, mod)
        for needle in ("environ", "getenv", "def heartbeat", "project_folders", "jarvis.db", "talk_" + "card"):
            self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
