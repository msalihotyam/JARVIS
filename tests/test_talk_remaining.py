"""TALKREMAIN1: the Kalanlar file writer (jarvis/talk_remaining.py)."""

import ast
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import talk_remaining as tr
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

NOW = 1_780_000_000
OLD = b'{"old":true}\n'
REMOVED = set(range(0x00, 0x20)) | set(range(0x7F, 0xA0)) | set(range(0x202A, 0x202F)) \
    | set(range(0x2066, 0x206A)) | {0x200E, 0x200F, 0x200B, 0x200C, 0x200D, 0xFEFF, 0x061C}


class StrSub(str):
    pass


def row(**over):
    base = {"part": "Beyin", "work": "Kalanlar dosyası", "status": "sürüyor", "tone": "normal"}
    base.update(over)
    return base


def tree(root):
    """Every path under root with its bytes (None for a directory)."""
    out = {}
    for dirpath, dirs, files in os.walk(root):
        for d in dirs:
            out[os.path.join(dirpath, d)] = None
        for f in files:
            p = os.path.join(dirpath, f)
            out[p] = Path(p).read_bytes()
    return out


class _Dir(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()  # TEMP may be an 8.3 short name
        self.state = self.base / "talk" / "state"
        self.state.mkdir(parents=True)
        self.target = self.state / tr.NAME

    def write(self, title="Kalanlar", rows=..., now=NOW, state=None):
        return tr.write(self.state if state is None else state, title, [row()] if rows is ... else rows, now)

    def doc(self):
        return json.loads(self.target.read_bytes().decode("utf-8"))


class WriteTests(_Dir):
    """A1, A2, A6, N4 (first half)."""

    def test_written_bytes_and_exact_format(self):
        got = self.write(rows=[row(), row(part="Yüz", work="", status="", tone="needs_you")])
        data = self.target.read_bytes()
        self.assertEqual(got, tr.Written(len(data)))
        doc = json.loads(data.decode("utf-8"))
        self.assertEqual(data, (json.dumps(doc, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")) + "\n").encode("utf-8"))
        self.assertTrue(data.endswith(b"}\n") and not data.endswith(b"\n\n"))
        self.assertIn("dosyası".encode("utf-8"), data)  # ensure_ascii off
        self.assertEqual(doc, {"v": 1, "title": "Kalanlar", "updated": NOW, "rows": [
            row(), {"part": "Yüz", "work": "", "status": "", "tone": "needs_you"}]})

    def test_round_trip_schema_no_duplicate_keys(self):
        def no_dupes(pairs):
            keys = [k for k, _ in pairs]
            self.assertEqual(len(keys), len(set(keys)))
            return dict(pairs)

        self.write(rows=[row(tone=t) for t in sorted(tr.TONES)])
        doc = json.loads(self.target.read_bytes().decode("utf-8"), object_pairs_hook=no_dupes)
        self.assertEqual(set(doc), {"v", "title", "updated", "rows"})
        self.assertIs(type(doc["updated"]), int)
        for r in doc["rows"]:
            self.assertEqual(set(r), tr.ROW_KEYS)
            self.assertTrue(all(type(v) is str for v in r.values()))

    def test_limits_at_the_edge_are_accepted(self):
        got = self.write("t" * 60, [row(part="p" * 40, work="w" * 160, status="s" * 24)] * 20, 4102444800)
        self.assertIsInstance(got, tr.Written)
        doc = self.doc()
        self.assertEqual((len(doc["rows"]), doc["updated"], doc["title"]), (20, 4102444800, "t" * 60))
        self.assertIsInstance(self.write(rows=[], now=0), tr.Written)
        self.assertEqual(self.doc()["rows"], [])

    def test_float_now_is_int_and_negative_zero_is_zero(self):
        self.write(now=12.9)
        self.assertEqual(self.doc()["updated"], 12)
        self.write(now=-0.0)
        self.assertEqual(self.doc()["updated"], 0)

    def test_replaces_old_file_and_writes_only_the_target(self):
        self.target.write_bytes(OLD)
        self.assertIsInstance(self.write(), tr.Written)
        self.assertEqual(sorted(os.listdir(self.state)), [tr.NAME])
        self.assertEqual(sorted(os.listdir(self.base)), ["talk"])
        self.assertEqual(self.doc()["title"], "Kalanlar")

    def test_pathlike_and_str_dir_both_work(self):
        self.assertIsInstance(self.write(state=str(self.state)), tr.Written)
        self.assertIsInstance(self.write(state=self.state), tr.Written)

    def test_mapping_rows_other_than_dict_are_copied(self):
        from types import MappingProxyType

        self.assertIsInstance(self.write(rows=[MappingProxyType(row())]), tr.Written)


class CleanTests(_Dir):
    """A3, N5."""

    def test_clean_rules(self):
        self.assertEqual(tr.clean("a؜b"), "ab")  # F6: ARABIC LETTER MARK is a bidi control
        self.assertEqual(tr.clean("  a‮\x00b\r\n\tc   d​﻿ \x85 "), "ab c d")
        self.assertEqual(tr.clean("x⁦y⁩‎z‏"), "xyz")
        self.assertEqual(tr.clean("a\x1b[31mb\x7f"), "a[31mb")

    def test_i9_every_format_character_is_dropped(self):
        """REMAININGADD1FIX3 F2 I9: the whole Cf category (word joiner, soft hyphen, tags) goes, not only a list."""
        for c in "⁠⁡⁪⁯᠎­\U000e0041￹؀":
            self.assertEqual(tr.clean(f"a {c} b{c}"), "a b", hex(ord(c)))
        self.assertEqual(tr.clean("a️b͏cㅤd"), "a️b͏cㅤd")  # not Cf: kept by design
        self.assertIsInstance(self.write("a⁠b", [row(work="x­y")]), tr.Written)
        self.assertEqual(("ab", "xy"), (self.doc()["title"], self.doc()["rows"][0]["work"]))
        self.target.write_bytes('{"v":1,"title":"a⁠b","updated":1,"rows":[]}'.encode())
        self.assertEqual(tr.Refused("list_corrupt"), tr.read_rows(str(self.state)))

    def test_every_text_field_is_cleaned_in_the_file(self):
        dirty = " a‮b\x00c\nd\te‍ "
        self.write(dirty, [row(part=dirty, work=dirty, status=dirty, tone="‮normal\x00\n")])
        doc = self.doc()
        self.assertEqual(doc["title"], "abc d e")
        self.assertEqual(doc["rows"], [{"part": "abc d e", "work": "abc d e", "status": "abc d e",
                                        "tone": "normal"}])

    def test_hostile_text_is_cleaned_or_refused_by_name(self):
        def check(text):
            for field in ("title", "part", "work", "status"):
                got = self.write(text, [row()]) if field == "title" else self.write(rows=[row(**{field: text})])
                if isinstance(got, tr.Refused):
                    self.assertEqual(got, tr.Refused(field))
                    continue
                data = self.target.read_bytes().decode("utf-8")
                self.assertFalse(REMOVED & {ord(c) for c in data[:-1]}, field)

        each(self, HOSTILE_TEXT, check)

    def test_lone_surrogate_is_refused_not_raised(self):
        self.assertEqual(self.write("a\ud800b"), tr.Refused("title"))
        self.assertEqual(self.write(rows=[row(work="a\udfffb")]), tr.Refused("work"))


class RefuseTests(_Dir):
    """A4, N1: every bad field is a named Refused and the target bytes do not change."""

    def setUp(self):
        super().setUp()
        self.target.write_bytes(OLD)

    def assertRefused(self, reason, **kw):
        before = tree(self.base)
        self.assertEqual(self.write(**kw), tr.Refused(reason))
        self.assertEqual(tree(self.base), before)
        self.assertEqual(self.target.read_bytes(), OLD)

    def test_title(self):
        each(self, ("", " \n\t​", "t" * 61, 5, True, StrSub("x"), None, b"x"),
             lambda v: self.assertRefused("title", title=v))

    def test_text_fields(self):
        bad = {"part": ("", "‮", "p" * 41), "work": ("w" * 161,), "status": ("s" * 25,)}
        for field, values in bad.items():
            each(self, values + (3, True, StrSub("x"), None),
                 lambda v, f=field: self.assertRefused(f, rows=[row(**{f: v})]))

    def test_tone(self):
        each(self, ("urgent", "", "Normal", "needs you", True, None, StrSub("normal")),
             lambda v: self.assertRefused("tone", rows=[row(tone=v)]))

    def test_rows(self):
        each(self, ([row()] * 21, (row(),), None, "x", row(), True),
             lambda v: self.assertRefused("rows", rows=v))

    def test_row_shape(self):
        extra, missing = row(more="x"), row()
        del missing["tone"]
        odd_key = {**row(), 1: "x"}
        del odd_key["tone"]
        each(self, (extra, missing, odd_key, {StrSub("part"): "x", "work": "", "status": "", "tone": "normal"},
                    ["part"], "row", None, 1),
             lambda v: self.assertRefused("row", rows=[row(), v]))

    def test_row_whose_items_raise(self):
        class Bad(dict):
            def items(self):
                raise RuntimeError("boom")

        self.assertRefused("row", rows=[Bad(row())])

    def test_rows_changed_during_the_check(self):
        """TALKREMAIN1FIX: a row whose items() edits the caller's list is refused as "rows", never written."""
        class Edits(dict):
            def items(self):
                self.change(self.rows)
                return super().items()

        cases = {
            "grow past 20": (20, lambda rs: rs.extend([row()] * 10)),
            "grow under 20": (1, lambda rs: rs.append(row())),
            "append bad row": (2, lambda rs: rs.append("bad")),
            "shrink": (3, lambda rs: rs.clear()),
            "replace in place": (3, lambda rs: rs.__setitem__(1, row())),
        }
        for name, (count, change) in cases.items():
            with self.subTest(name):
                first = Edits(row())
                rows = [first] + [row() for _ in range(count - 1)]
                first.rows, first.change = rows, change
                self.assertRefused("rows", rows=rows)

    def test_now(self):
        values = [v for v in HOSTILE_NUMBERS if not (type(v) is float and v == 0)]
        each(self, values + [-1, 4102444801, 4102444800.5, -0.5, 1j],
             lambda v: self.assertRefused("now", now=v))

    def test_too_large(self):
        with mock.patch.object(tr, "MAX_BYTES", 100):
            self.assertRefused("too_large", rows=[row()] * 3)


class PathTests(unittest.TestCase):
    """A1 path rule, N2: hostile state_dir is Refused("path") and creates nothing."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        (self.base / "other" / "state").mkdir(parents=True)
        (self.base / "f" / "talk").mkdir(parents=True)
        (self.base / "f" / "talk" / "state").write_bytes(b"")
        (self.base / "good" / "talk" / "state").mkdir(parents=True)

    def assertPath(self, state_dir):
        before = tree(self.base)
        self.assertEqual(tr.write(state_dir, "t", [row()], NOW), tr.Refused("path"))
        self.assertEqual(tree(self.base), before)

    def test_hostile_corpus(self):
        def check(part):
            self.assertPath(part)
            self.assertPath(f"{self.base}\\{part}\\talk\\state")
            self.assertPath(f"{self.base}\\good\\{part}\\talk\\state")

        each(self, HOSTILE_PATH_PARTS, check)

    def test_named_cases(self):
        good = self.base / "good" / "talk" / "state"
        each(self, (
            str(self.base / "other" / "state"),  # outside talk/state
            str(self.base / "f" / "talk" / "state"),  # a file, not a directory
            str(self.base / "good" / "talk"),  # one part short
            str(good / "x"),  # missing directory: never created
            str(good) + ":stream",  # ADS
            str(good).replace("good", "GOOD~1"),  # short name
            str(good).replace("good", "CON"),  # reserved name
            str(good).replace("good", "com1.txt"),  # reserved name with extension
            "\\\\localhost\\C$\\talk\\state",  # UNC
            "\\\\?\\" + str(good),  # extended-length prefix
            "\\\\.\\" + str(good),  # device namespace
            str(good)[2:],  # root-relative, no drive
            str(good)[:2] + "talk\\state",  # drive-relative
            "talk\\state",  # relative
            str(good).encode(), None, 5, str(good) + "\x00",
        ), self.assertPath)

    def test_hostile_pathlike(self):
        class Bad:
            def __fspath__(self):
                raise RuntimeError("boom")

        os.PathLike.register(Bad)
        self.assertPath(Bad())

    def test_good_dir_is_accepted(self):
        self.assertIsInstance(tr.write(self.base / "good" / "talk" / "state", "t", [row()], NOW), tr.Written)


class IoTests(_Dir):
    """A5, N3: a failed write leaves no temp file and the old target intact."""

    def setUp(self):
        super().setUp()
        self.target.write_bytes(OLD)

    def assertIo(self, name):
        with mock.patch.object(tr.os, name, side_effect=OSError("boom")):
            self.assertEqual(self.write(), tr.Refused("io"))
        self.assertEqual(os.listdir(self.state), [tr.NAME])
        self.assertEqual(self.target.read_bytes(), OLD)

    def test_replace_fails(self):
        self.assertIo("replace")

    def test_fsync_fails(self):
        self.assertIo("fsync")

    def test_temp_name_and_same_dir(self):
        seen = []
        real = os.replace

        def spy(src, dst):
            seen.append((Path(src), Path(dst)))
            return real(src, dst)

        with mock.patch.object(tr.os, "replace", side_effect=spy):
            self.assertIsInstance(self.write(), tr.Written)
        (src, dst), = seen
        self.assertEqual((src.parent, dst), (self.state, self.target))
        prefix, hexpart, suffix = src.name[:len(tr.NAME) + 1], src.name[len(tr.NAME) + 1:-4], src.name[-4:]
        self.assertEqual((prefix, suffix), (tr.NAME + ".", ".tmp"))
        int(hexpart, 16)
        self.assertEqual(os.listdir(self.state), [tr.NAME])


class BusyTests(_Dir):
    """REMAINBUSY1: a same-user reader holding remaining.json open while the writer replaces it.
    The retry sleep is injected (tr.time); the holder thread is synchronised by events, never by wall time."""

    def setUp(self):
        super().setUp()
        self.target.write_bytes(OLD)
        self.opened, self.release, self.closed = threading.Event(), threading.Event(), threading.Event()
        self.sleeps = []

    def hold(self, timeout):
        def run():
            with open(self.target, "rb"):
                self.opened.set()
                self.release.wait(timeout)
            self.closed.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)  # runs before the temp dir cleanup: the handle is closed first
        self.addCleanup(self.release.set)
        self.assertTrue(self.opened.wait(10))

    def fake_time(self, on_sleep):
        def sleep(seconds):
            self.sleeps.append(seconds)
            on_sleep()
        return mock.patch.object(tr, "time", mock.Mock(sleep=sleep))

    def test_reader_releases_within_budget(self):
        self.hold(60)  # never released by wall time: the fake clock lets go after about 300 ms
        release_at = 8  # 8 sleeps x 0.04 s = 0.32 s of fake time
        held, closed = [], []  # recorded, not asserted: the writer turns any exception into Refused("io")

        def wait_for_reader():
            held.append(not self.closed.is_set())
            if len(self.sleeps) == release_at:
                self.release.set()
                closed.append(self.closed.wait(10))

        with self.fake_time(wait_for_reader):
            got = self.write(title="Yeni")
        self.assertIsInstance(got, tr.Written)
        self.assertEqual(closed, [True])
        self.assertEqual(held[:release_at], [True] * release_at)  # every replace before the release met the open reader
        # an extra PermissionError after the release (AV or indexer) is allowed while the budget lasts
        self.assertEqual(self.sleeps[:release_at], [tr._BUSY_WAIT_SECONDS] * release_at)
        self.assertLess(len(self.sleeps), tr._BUSY_RETRIES)
        self.assertEqual(self.doc()["title"], "Yeni")
        self.assertEqual(os.listdir(self.state), [tr.NAME])

    def test_reader_holds_past_budget(self):
        self.hold(60)
        calls = []
        real = os.replace

        def spy(src, dst):
            calls.append(1)
            return real(src, dst)

        with self.fake_time(lambda: None), mock.patch.object(tr.os, "replace", side_effect=spy):
            got = self.write(title="Yeni")
        self.assertFalse(self.closed.is_set())  # still held for the whole budget
        self.assertEqual(got, tr.Refused("io"))
        self.assertEqual(len(calls), tr._BUSY_RETRIES)
        self.assertEqual(self.sleeps, [tr._BUSY_WAIT_SECONDS] * (tr._BUSY_RETRIES - 1))
        self.release.set()
        self.assertTrue(self.closed.wait(10))
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(os.listdir(self.state), [tr.NAME])

    def test_budget_constants(self):
        self.assertEqual((tr._BUSY_RETRIES, tr._BUSY_WAIT_SECONDS), (25, 0.04))

    def test_other_os_errors_are_not_retried(self):
        for error in (FileNotFoundError, NotADirectoryError, OSError, IsADirectoryError):
            with self.subTest(error=error.__name__):
                self.sleeps.clear()
                with self.fake_time(lambda: None), \
                        mock.patch.object(tr.os, "replace", side_effect=error("x")) as replace:
                    self.assertEqual(self.write(), tr.Refused("io"))
                self.assertEqual((replace.call_count, self.sleeps), (1, []))
                self.assertEqual(self.target.read_bytes(), OLD)
                self.assertEqual(os.listdir(self.state), [tr.NAME])

    def test_missing_folder_after_the_check(self):
        missing = self.base / "gone" / "talk" / "state"
        with self.fake_time(lambda: None):
            self.assertEqual(tr._replace(b"{}\n", missing), tr.Refused("io"))
        self.assertEqual(self.sleeps, [])
        self.assertFalse(missing.exists())


class StaticTests(unittest.TestCase):
    """N6 and the common rules, by AST over the module source."""

    @classmethod
    def setUpClass(cls):
        cls.src = Path(tr.__file__).read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.src)

    def test_imports(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, {"json", "math", "os", "re", "secrets", "time", "collections", "dataclasses",
                                     "pathlib", "msvcrt", "fcntl", "unicodedata"})

    def test_no_forbidden_names(self):
        for word in ("rmtree", "subprocess", "socket", "urllib", "environ", "getenv", "project_folders",
                     "def heartbeat", "face.port", "talk_" + "card", "unlink", "rmdir", "mkdir"):
            self.assertNotIn(word, self.src, word)

    def test_remove_only_the_temp_path(self):
        calls = [n for n in ast.walk(self.tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr in ("remove", "unlink")]
        self.assertEqual(len(calls), 1)
        self.assertEqual([ast.unparse(a) for a in calls[0].args], ["tmp"])

    def test_records_are_frozen(self):
        for rec in (tr.Written(1), tr.Refused("x")):
            with self.assertRaises(Exception):
                rec.reason = "y"


class LockTests(_Dir):
    """REMAININGADD1FIX2 F1 (the cross-process lock) and F4 (a link at remaining.json)."""

    def hold(self, folder=None):
        fd = os.open((folder or self.state) / tr.LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        tr._os_lock(fd)

        def release():
            tr._os_lock(fd, unlock=True)
            os.close(fd)
        return release

    def fresh(self, name):
        folder = self.base / name / "talk" / "state"
        folder.mkdir(parents=True)
        return folder

    def junction(self):
        make = getattr(__import__("_winapi") if os.name == "nt" else None, "CreateJunction", None)
        if make is None:
            self.skipTest("no junctions here")
        return make

    def test_busy_after_the_bounded_wait_then_free(self):
        sleeps, calls = [], []
        release = self.hold()
        with mock.patch.object(tr, "time", mock.Mock(sleep=sleeps.append)):
            self.assertEqual(tr.Refused("busy"), tr.with_lock(str(self.state), lambda: calls.append(1)))
        self.assertEqual(([], [tr._LOCK_WAIT_SECONDS] * (tr._LOCK_TRIES - 1)), (calls, sleeps))
        release()
        self.assertEqual("ok", tr.with_lock(str(self.state), lambda: "ok"))
        self.assertEqual(tr.Refused("path"), tr.with_lock("talk\\state", lambda: calls.append(1)))
        self.assertEqual([], calls)

    def test_a_raising_action_is_io_and_the_lock_is_released(self):
        def boom():
            raise RuntimeError("x")
        self.assertEqual(tr.Refused("io"), tr.with_lock(str(self.state), boom))
        sleeps = []
        with mock.patch.object(tr, "time", mock.Mock(sleep=sleeps.append)):
            self.assertEqual("ok", tr.with_lock(str(self.state), lambda: "ok"))
        self.assertEqual([], sleeps)

    def test_the_service_edit_is_busy_while_another_writer_holds_the_lock(self):
        from jarvis.face import proposals
        release = self.hold()
        self.addCleanup(release)
        with mock.patch.object(tr, "time", mock.Mock(sleep=lambda s: None)):
            self.assertEqual(proposals.Refused("busy"), proposals.add(str(self.state), "x", NOW))
        self.assertFalse(self.target.exists())

    def test_a_junction_at_the_lock_path_is_refused(self):
        make, calls = self.junction(), []
        state, other = self.fresh("a"), self.base / "other"
        other.mkdir()
        make(str(other), str(state / tr.LOCK_NAME))
        self.assertEqual(tr.Refused("io"), tr.with_lock(str(state), lambda: calls.append(1)))
        self.assertEqual([], calls)

    def test_a_file_symlink_at_the_lock_path_is_refused_and_never_followed(self):
        """REMAININGADD1FIX3 F1: Windows has no O_NOFOLLOW, so only the pre-open lstat stops os.open following a link."""
        calls, state = [], self.fresh("d")
        link_stat = os.stat_result((0o120777,) + (0,) * 9)  # S_IFLNK: runs without symlink privilege
        with mock.patch("os.lstat", return_value=link_stat):
            self.assertEqual(tr.Refused("io"), tr.with_lock(str(state), lambda: calls.append(1)))
        self.assertEqual(([], []), (calls, os.listdir(state)))
        outside = self.base / "outside.bin"
        try:
            os.symlink(outside, state / tr.LOCK_NAME)  # dangling: following it would create outside.bin
        except OSError:
            self.skipTest("no symlink privilege")
        self.assertEqual(tr.Refused("io"), tr.with_lock(str(state), lambda: calls.append(1)))
        self.assertEqual([], calls)
        self.assertFalse(outside.exists())

    def test_i7_a_link_planted_between_lstat_and_open_is_refused(self):
        """REMAININGADD1FIX3 F2 I7: the lock path is re-checked after os.open; the action never runs under it."""
        calls, real, seen = [], os.lstat, []
        link_stat = os.stat_result((0o120777,) + (0,) * 9)

        def lstat(path, *args, **kwargs):
            if not str(path).endswith(tr.LOCK_NAME):
                return real(path, *args, **kwargs)
            seen.append(path)
            if len(seen) == 1:
                raise FileNotFoundError(path)  # nothing there yet: the link lands after this check
            return link_stat
        with mock.patch("os.lstat", side_effect=lstat):
            self.assertEqual(tr.Refused("io"), tr.with_lock(str(self.state), lambda: calls.append(1)))
        self.assertEqual(([], 2), (calls, len(seen)))
        self.assertEqual("ok", tr.with_lock(str(self.state), lambda: "ok"))  # a real plain lock file passes

    def test_f4_a_link_at_remaining_json_is_list_corrupt(self):
        make = self.junction()
        state, gone = self.fresh("b"), self.base / "gone"
        gone.mkdir()
        make(str(gone), str(state / tr.NAME))
        gone.rmdir()  # a dangling junction: never read as a missing list
        self.assertEqual(tr.Refused("list_corrupt"), tr.read_rows(str(state)))
        state = self.fresh("c")
        good = self.base / "good.json"
        good.write_bytes(b'{"v":1,"title":"Kalanlar","updated":1,"rows":[]}')
        try:
            os.symlink(good, state / tr.NAME)
        except OSError:
            return  # no symlink privilege: the junction case above still ran
        self.assertEqual(tr.Refused("list_corrupt"), tr.read_rows(str(state)))


if __name__ == "__main__":
    unittest.main()
