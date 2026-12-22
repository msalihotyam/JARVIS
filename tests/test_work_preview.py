"""AC3PREVIEW1: checkpoint ref to a short redacted preview (jarvis/work_preview.py).

Every diff comes from a real commit in a temporary repository, read by the
production Git runner; a broken answer is a real one that is then damaged.
"""

import os
import subprocess
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from jarvis import stage_git, work_preview
from jarvis.job_status import SECRET_LINE
from jarvis.talk_redact import redact as real_redact
from jarvis.work_preview import (HIDDEN_NAME, MAX_BLOB_BYTES, MAX_DIFF_BYTES, PREVIEW_LIMIT, Preview, Refusal,
                                 build_preview)

REF = "refs/jarvis/checkpoints/run-1/2"
# Built at run time, so no secret-looking literal sits in the tree.
VALUE = "hunter2" + "Xq9"
WORD = "pass" + "word"
SECRET = f"{WORD} = {VALUE}"
LINK, SUBMODULE, PROGRAM = "120000", "160000", "100755"


def show_all(text):
    return SimpleNamespace(flagged=False, text=text)


class _RepoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="work-preview-")
        cls.addClassCleanup(temp.cleanup)
        cls.repo = Path(temp.name)
        cls.plumb("init", "-q")
        cls.git = staticmethod(partial(stage_git.run, cls.repo))

    @classmethod
    def plumb(cls, *args, data=b""):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        # protectNTFS off: a name Windows refuses can still sit in a commit.
        return subprocess.run(["git", "-c", "core.protectNTFS=false", *args], cwd=cls.repo, env=env, input=data,
                              check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout

    def commit(self, *trees):
        """One commit per {name: content or (mode, content)}, each on the one before; REF is the last."""
        out = []
        for tree in trees:
            out.append(f"commit {REF}\ncommitter t <t@t> 0 +0000\ndata 0\n\ndeleteall\n".encode())
            for name, content in tree.items():
                mode, data = content if type(content) is tuple else ("100644", content)
                data = data.encode() if type(data) is str else data
                name = "".join(f"\\{byte:03o}" for byte in (name.encode() if type(name) is str else name))
                out.append(f'M {mode} {data.decode()} "{name}"\n'.encode() if mode == SUBMODULE else
                           f'M {mode} inline "{name}"\ndata {len(data)}\n'.encode() + data + b"\n")
        self.plumb("fast-import", "--quiet", "--force", data=b"".join(out))

    def result(self, old, new, redact=real_redact, git=None):
        self.commit(old, new)
        return build_preview(REF, git or self.git, redact)

    def preview(self, old, new, redact=real_redact, git=None):
        result = self.result(old, new, redact, git)
        self.assertIs(type(result), Preview, result)
        return result.text

    def recorder(self):
        calls = []

        def git(*args):
            calls.append(args)
            return self.git(*args)
        return git, calls

    def asked(self, calls, path, commit=REF):
        """What git was asked about the content of one file: its size (-s), its text (blob)."""
        oid = self.git("rev-parse", f"{commit}:{path}").decode().strip()
        return [call[1] for call in calls if call[0] == "cat-file" and call[2] == oid]

    def damaged(self, command, change):
        """The real runner, but change() gets the answer of one kind of call."""
        return lambda *args: change(self.git(*args)) if command in args else self.git(*args)


class WorkPreviewTest(_RepoTest):
    def test_protected_path_content_is_never_in_the_preview(self):
        # The redactor lets everything through, so only the path rule can hide the content.
        # src/data and the full-width name: _ALSO_PROTECTED only; .ssh, .jarvis: work_plan's list only.
        # The last two rows: spelled as Windows would still open them; ab:c.pem is caught as written.
        for path in ("data/x.txt", "src/data/x.txt", "\uff44ata/x.txt", "app/.env.local", "certs/server.pem",
                     ".ssh/config", "home/.jarvis/x.txt", ".SSH/config", "x/\u00e7.db",
                     ".ssh\\config", ".ssh /config", "home/.jarvis::$DATA/x", "CLAUDE.md.",
                     ".\u017f\u017fh/config", "\uff0emcp.json", "ab:c.pem"):
            with self.subTest(path=path):
                git, calls = self.recorder()
                text = self.preview({path: "old CONTENT\n"}, {path: "new CONTENT\nmore CONTENT\n"}, show_all, git)
                self.assertEqual(text, f"1 dosya, +2 -1\n{path} +2 -1\n{path}:\n{SECRET_LINE}")
                self.assertFalse([call for call in calls if call[0] == "cat-file"])

    def test_every_protected_name_rule_counts(self):
        for name in ("src/data", ".netrc", "a/.pypirc", "talk/state/x", "build/conveyor/a.json", "build/conveyor/a.jsonl",
                     "x.sqlite2", "x-wal", "x-shm", "x-journal", ".jarv\u0131s/x", "x.db. ", "x.pem:s"):
            with self.subTest(name):
                self.assertTrue(work_preview._is_protected(name))
        for name in ("src/database.py", "metadata/x.py", "talk/states.py", "build/conveyor/notes/a.md", "journal.py"):
            with self.subTest(name):
                self.assertFalse(work_preview._is_protected(name))

    def test_secret_line_is_redacted(self):
        text = self.preview({"c": ""}, {"c": "", "a.py": f"x = 1\n{SECRET}\n", "b.py": "y = 2\n"})
        self.assertEqual(text, f"2 dosya, +3 -0\na.py +2 -0\nb.py +1 -0\na.py:\n{SECRET_LINE}\nb.py:\n+y = 2")

    def test_missing_or_odd_redactor_shows_no_content(self):
        def boom(_text):
            raise RuntimeError("x")
        self.commit({}, {"a.py": "x\n"})
        for redact in (None, boom, lambda _t: None, lambda t: SimpleNamespace(flagged=0, text=t),
                       lambda _t: SimpleNamespace(flagged=False), lambda _t: SimpleNamespace(flagged=False, text="")):
            with self.subTest(redact=redact):
                self.assertEqual(build_preview(REF, self.git, redact), Preview(SECRET_LINE))

    def test_binary_file_shows_name_only(self):
        text = self.preview({"i.png": b"\0\1"}, {"i.png": b"\0\2", "img.png": b"\0CONTENT", "z.py": "x\n"}, show_all)
        self.assertEqual(text, "3 dosya, +1 -0\ni.png\nimg.png\nz.py +1 -0\n"
                               f"i.png:\n{SECRET_LINE}\nimg.png:\n{SECRET_LINE}\nz.py:\n+x")

    def test_preview_is_cut_to_600_chars(self):
        self.assertEqual(PREVIEW_LIMIT, 600)
        room = 600 - len(self.preview({}, {"a.py": "\n"}, show_all))
        exact, over = (self.preview({}, {"a.py": "x" * n + "\n"}, show_all) for n in (room, room + 1))
        self.assertEqual((len(exact), exact[-1]), (600, "x"))
        self.assertEqual((len(over), over[-2:]), (600, "x\u2026"))
        many = self.preview({}, {f"f{n}.py": "x\n" for n in range(300)}, show_all)
        self.assertEqual((len(many), many[:16]), (600, "300 dosya, +300 "))

    def test_secret_across_the_cut_is_judged_before_the_cut(self):
        def only_whole(text):  # flags the final text only when the token is complete
            return SimpleNamespace(flagged="a.py" in text and "TOKEN-END" in text, text=text)
        self.assertEqual(self.preview({}, {"a.py": "x" * 560 + "TOKEN-END\n"}, only_whole), SECRET_LINE)

    def test_files_past_the_cut_are_not_read(self):
        seen = []

        def spy(text):
            seen.append(text)
            return show_all(text)
        git, calls = self.recorder()
        self.preview({}, {"a.py": "x" * 700 + "\n", "b.py": "LATE\n"}, spy, git)
        self.assertFalse([text for text in seen if "LATE" in text])
        self.assertEqual((self.asked(calls, "a.py"), self.asked(calls, "b.py")), (["-s", "blob"], []))
        seen.clear()
        calls.clear()
        self.preview({}, {f"{n:03}.py": "x\n" for n in range(300)}, spy, git)
        self.assertNotIn("200.py", seen)
        self.assertEqual([call for call in calls if call[0] == "cat-file"], [])

    def test_missing_checkpoint_gives_no_preview(self):
        git, calls = self.recorder()
        for ref in (None, "", 7, b"a" * 40, "HEAD", "--output=x", "a" * 39, REF + "\n", REF + "/..",
                    "refs/heads/main"):
            with self.subTest(ref=ref):
                self.assertEqual(build_preview(ref, git, show_all), Refusal("no_checkpoint"))
        self.assertEqual(calls, [])
        self.commit({}, {"a.py": "x\n"})
        for ref in ("refs/jarvis/checkpoints/gone/1", "a" * 40, "0" * 64):
            self.assertEqual(build_preview(ref, git, show_all), Refusal("diff_unavailable"))
        for reader in (None, lambda *_a: None, lambda *_a: b"", lambda *_a: "a" * 40,
                       self.damaged("--raw", lambda raw: raw.decode()), self.damaged("-p", lambda raw: raw.decode()),
                       self.damaged("rev-parse", lambda oid: b"-" + oid)):
            with self.subTest(reader=reader):
                self.assertEqual(build_preview(REF, reader, show_all), Refusal("diff_unavailable"))

    def test_first_commit_is_refused(self):
        self.commit({"a.py": "x\n"})
        self.assertEqual(build_preview(REF, self.git, show_all), Refusal("diff_unavailable"))

    def test_ref_and_commit_id_give_the_same_preview_and_the_ref_is_read_once(self):
        self.commit({"a.py": (PROGRAM, "x\n")}, {"a.py": (PROGRAM, "y\n")})
        git, calls = self.recorder()
        by_ref = build_preview(REF, git, show_all)
        self.assertEqual(by_ref, Preview("1 dosya, +1 -1\na.py +1 -1\na.py:\n-x\n+y"))
        self.assertEqual(len([call for call in calls if REF in " ".join(call)]), 1)
        oid = self.git("rev-parse", REF).decode().strip()
        self.assertEqual(build_preview(oid, self.git, show_all), by_ref)

    def test_diff_over_the_cap_is_refused(self):
        self.commit({}, {"a.py": "x\n"})
        for command in ("--raw", "-p"):
            size = len(self.git("diff-tree", "-r", command, "--no-abbrev", REF + "^", REF))
            if command == "-p":
                full = self.damaged(command, lambda raw: raw.ljust(MAX_DIFF_BYTES))
                self.assertIs(type(build_preview(REF, full, show_all)), Preview, size)
            over = self.damaged(command, lambda raw: raw.ljust(MAX_DIFF_BYTES + 1))
            self.assertEqual(build_preview(REF, over, show_all), Refusal("diff_too_big"))

    def test_header_that_is_not_understood_is_refused(self):
        self.commit({}, {"ok.py": "x\n", "z": "CONTENT\n"})
        for pair in ("a/x b/y", "c/z b/z", "z z", "a/z  b/z", "a/ b/", "", '"a/\\q" "b/\\q"', '"a/\\777" "b/\\777"',
                     "a/z_b/z", "a/other b/other", "a/z b/y"):
            with self.subTest(pair=pair):
                git = self.damaged("-p", lambda raw: raw.replace(b"a/z b/z", pair.encode()))
                self.assertEqual(build_preview(REF, git, show_all), Refusal("bad_diff"))
        unlisted = self.damaged("-p", lambda raw: raw + b"diff --git a/new b/new\n@@ -0,0 +1 @@\n+x\n")
        self.assertEqual(build_preview(REF, unlisted, show_all), Refusal("bad_diff"))
        early = self.damaged("-p", lambda raw: b"Binary files a and b differ\n" + raw)
        self.assertEqual(build_preview(REF, early, show_all), build_preview(REF, self.git, show_all))

    def test_list_that_is_not_understood_is_refused(self):
        self.commit({}, {"a.py": "x\n", "b.py": "y\n"})
        for change in (lambda raw: raw[:-1], lambda raw: raw + raw, lambda raw: raw + b"x\0", lambda raw: b"",
                       lambda raw: raw.replace(b" A", b" X"), lambda raw: raw.replace(b"b.py", b""),
                       lambda raw: raw + raw.replace(b".py", b".txt")):
            with self.subTest(raw=change(b":x A\0b.py\0")):
                self.assertEqual(build_preview(REF, self.damaged("--raw", change), show_all), Refusal("bad_diff"))

    def test_commit_without_changes_is_refused(self):
        self.assertEqual(self.result({"a": "x\n"}, {"a": "x\n"}), Refusal("no_files"))

    def test_file_list_and_counts_match_the_diff(self):
        old = {"dir b/c.txt": "one\ntwo\n", "run.sh": "x\n", "src/a.py": "keep\n-- x\n"}
        new = {"run.sh": (PROGRAM, "x\n"), "src/a.py": "keep\n++ y\nz"}
        self.assertEqual(self.preview(old, new),
                         "3 dosya, +2 -3\ndir b/c.txt +0 -2\nrun.sh +0 -0\nsrc/a.py +2 -1\n"
                         "dir b/c.txt:\n-one\n-two\nsrc/a.py:\n--- x\n+++ y\n+z")

    def test_control_and_hidden_characters_become_spaces(self):
        text = self.preview({}, {"a.py": "a\x1b[1m\u202eb\tc\r\n"}, show_all)
        self.assertTrue(text.endswith("\n+a [1m b c "), text)

    def test_module_opens_nothing_itself(self):
        with open(work_preview.__file__, encoding="utf-8") as file:
            source = file.read()
        for word in ("import os", "subprocess", "open(", "pathlib", "socket", "urllib"):
            self.assertNotIn(word, source)


class WholeFileRedactionTest(_RepoTest):
    """AC3PREVIEW1FIX: the redactor judges whole files and raw names, never a cut-out."""

    def assert_held(self, old, new, *values):
        text = self.preview({"f": old}, {"f": new})
        for value in (VALUE, *values):
            self.assertNotIn(value, text)
        self.assertTrue(text.endswith(f"\nf:\n{SECRET_LINE}"), text)

    def test_secret_far_below_its_key_line_is_hidden(self):  # CLREV F1
        keys = [f"k{n:02}" + "Zx9" * 7 for n in range(11)]
        old = "".join(["import os\n", "API_KEYS = [\n", *(f'    "{key}",\n' for key in keys[:10]), "]\n"])
        self.assert_held(old, old.replace(keys[7], keys[10]), keys[7], keys[10])
        block = f"{WORD}: |\n" + "".join(f"  part{n}\n" for n in range(12))
        self.assert_held(block, block.replace("part8", VALUE), "part8")

    def test_old_and_new_side_are_judged_apart(self):  # CDX F2
        self.assert_held("Bearer\n<unset>\n", f"Bearer\n{VALUE}\n")
        self.assert_held(f"Bearer\n{VALUE}\n", "Bearer\n<unset>\n")

    def test_secret_under_an_open_bracket_and_comments_is_hidden(self):  # CDX F3
        head = f"{WORD} = (\n    # one\n    # two\n    # three\n    # four\n"
        self.assert_held(f'{head}    "{VALUE}"\n)\n', f'{head}    "{VALUE}Z"\n)\n')

    def test_secret_in_an_unchanged_line_hides_the_excerpt(self):
        far = "line\n" * 40
        self.assert_held(f"{SECRET}\n{far}x = 1\n", f"{SECRET}\n{far}x = 2\n", "x = ")

    def test_file_that_is_not_utf8_is_hidden(self):  # CDX F9
        for line in ("\u015fifre=", "\u015eifre: "):
            for encoding in ("cp1254", "utf-8"):
                with self.subTest(line=line, encoding=encoding):
                    self.assert_held("x\n", f"x\n{line}{VALUE}\n".encode(encoding))
        self.assert_held("caf\u00e9\nx\n".encode("cp1254"), "x\n", "caf")

    def test_name_is_judged_raw_and_shown_whole_or_not_at_all(self):  # CDX F1
        names = [f"pass{c}word={VALUE}" for c in ("\u200b", "\u00ad", "\t", "")]
        names += ["x\ny", "x\u202ey", b"x\xff", b"\xfeifre=" + VALUE.encode()]
        for name in names:
            with self.subTest(name=name):
                git, calls = self.recorder()
                self.assertEqual(self.preview({}, {name: "k\n"}, git=git),
                                 f"1 dosya, +1 -0\n{HIDDEN_NAME} +1 -0\n{HIDDEN_NAME}:\n{SECRET_LINE}")
                self.assertFalse([call for call in calls if call[0] == "cat-file"])
        self.assertEqual(self.preview({}, {"x\ny": b"\0"}), f"1 dosya, +0 -0\n{HIDDEN_NAME}\n{HIDDEN_NAME}:\n{SECRET_LINE}")
        self.assertIn("\n\u00e7 d.py:\n+k", self.preview({}, {"\u00e7 d.py": "k\n"}))

    def test_name_flagged_only_as_it_is_shown_closes_the_commit(self):
        old, new = {"c": ""}, {"c": "", "a.py": "print(1)\n", "bin/token": "hello\n"}
        expected = f"2 dosya, +2 -0\na.py +1 -0\n{HIDDEN_NAME} +1 -0\na.py:\n{SECRET_LINE}\n{HIDDEN_NAME}:\n{SECRET_LINE}"
        self.assertEqual(self.preview(old, new), expected)
        for form in ("bin/token +0 -0", "bin/token:"):
            with self.subTest(form=form):
                self.assertEqual(self.preview(old, new, lambda t, form=form: SimpleNamespace(flagged=t == form, text=t)),
                                 expected)

    def test_two_names_that_are_not_utf8_stay_two_files(self):
        self.assertTrue(self.preview({}, {b"\xfe": "a\n", b"\xff": "b\n"}).startswith("2 dosya, +2 -0\n"))

    def test_type_change_is_one_file(self):  # CDX F6
        for old, new in (("one\ntwo\n", (LINK, "target")), ((LINK, "target"), "one\ntwo\n"),
                         ((LINK, "target"), (LINK, "other"))):
            with self.subTest(old=old, new=new):
                text = self.preview({"x": old}, {"x": new}, show_all)
                added, removed, _ = self.git("diff-tree", "-r", "--numstat", REF + "^", REF).decode().split()
                self.assertEqual(text, f"1 dosya, +{added} -{removed}\nx +{added} -{removed}\nx:\n{SECRET_LINE}")

    def test_files_are_the_ones_of_name_status(self):
        old = {"gone": "x\n", "keep": "k\n", "moved": "same\n" * 9, "type": "x\n", "mode": "x\n", "\u00e7": "x\n"}
        new = {"keep": "k\n", "renamed": "same\n" * 9, "type": (LINK, "x"), "mode": (PROGRAM, "x\n"), "\u00e7": "y\n"}
        lines = self.preview(old, new).split("\n")
        parts = self.git("diff-tree", "-r", "--name-status", "-z", REF + "^", REF).decode().split("\0")
        self.assertEqual("".join(parts[:-1:2]), "DMDATM")
        self.assertEqual(lines[0].split()[0], "6")
        self.assertEqual([line.rsplit(" ", 2)[0] for line in lines[1:7]], parts[1::2])

    def test_submodule_is_hidden(self):
        text = self.preview({"s": (SUBMODULE, "1" * 40)}, {"s": (SUBMODULE, "2" * 40)}, show_all)
        self.assertEqual(text, f"1 dosya, +1 -1\ns +1 -1\ns:\n{SECRET_LINE}")

    def test_file_over_the_cap_is_hidden_unread(self):
        at = "x\n" * (MAX_BLOB_BYTES // 2)
        self.assertIn("\nf:\n+y", self.preview({"f": at[2:]}, {"f": "y\n" + at[2:]}, show_all))
        # The side over the cap is only asked for its size; the one at the cap is read.
        for old, new, asked in ((at, "y\n" + at, (["-s", "blob"], ["-s"])), ("y\n" + at, at, (["-s"], []))):
            seen = []
            git, calls = self.recorder()
            text = self.preview({"f": old}, {"f": new}, lambda t: seen.append(len(t)) or show_all(t), git)
            self.assertTrue(text.endswith(f"\nf:\n{SECRET_LINE}"), text)
            self.assertLessEqual(max(seen), MAX_BLOB_BYTES)
            self.assertEqual((self.asked(calls, "f", REF + "^"), self.asked(calls, "f")), asked)

    def test_unreadable_file_is_hidden_and_the_next_one_shown(self):
        self.commit({}, {"a": "CONTENT\n", "b": "y\n"})
        first = self.git("rev-parse", REF + ":a").decode().strip()

        def broken(answer):
            def git(*args):
                if first in args and args[1] == at:
                    return answer()
                return self.git(*args)
            return git

        def gone():
            raise OSError("gone")
        for at, answers in (("-s", (gone, lambda: None, lambda: b"", lambda: b"x")), ("blob", (gone, lambda: None))):
            for answer in answers:
                with self.subTest(at=at):
                    self.assertTrue(build_preview(REF, broken(answer), show_all).text
                                    .endswith(f"\na:\n{SECRET_LINE}\nb:\n+y"))

    def test_text_the_redactor_changes_without_a_flag_is_hidden(self):
        def silent(text):
            return SimpleNamespace(flagged=False, text=text.replace("CONTENT", "***"))
        self.assertEqual(self.preview({}, {"a": "CONTENT\n", "b": "y\n"}, silent),
                         f"2 dosya, +2 -0\na +1 -0\nb +1 -0\na:\n{SECRET_LINE}\nb:\n+y")


class ClosedCommitTest(_RepoTest):
    """AC3PREVIEW1FIX2: one protected or hidden name closes the whole commit."""

    # The usual .netrc form: no = or :, so the redactor alone lets it through.
    LINES = ("machine example.invalid", "login someone", f"{WORD} {VALUE}")
    BODY = "".join(line + "\n" for line in LINES)
    PATHS = (".netrc", "talk/state/a.txt", "data/x.txt")

    def check(self, old, new, names, redacts=(show_all, real_redact), trees=0):
        """Every file: its name line, the counts git gives and the hidden line; nothing of a file is read."""
        for redact in redacts:
            git, calls = self.recorder()
            text = self.preview(old, new, redact, git)
            stat = [row.split(b"\t")[:2] for row in
                    self.git("diff-tree", "-r", "--numstat", "--no-renames", REF + "^", REF).splitlines()]
            stat = [(int(added), int(removed)) for added, removed in stat]
            self.assertEqual(len(stat), len(names))
            lines = [f"{len(names)} dosya, +{sum(a for a, _ in stat)} -{sum(r for _, r in stat)}"]
            lines += [f"{name} +{added} -{removed}" for name, (added, removed) in zip(names, stat)]
            lines += [line for name in names for line in (name + ":", SECRET_LINE)]
            self.assertEqual(text.split("\n"), lines)
            for line in (*self.LINES, VALUE, "CONTENT"):
                self.assertNotIn(line, text)
            self.assertEqual([call for call in calls if call[0] == "cat-file"], [])
            self.assertEqual(len([call for call in calls if call[0] == "ls-tree"]), trees)

    def test_the_fixture_is_only_hidden_by_the_rule(self):
        text = self.preview({}, {"x.txt": self.BODY})
        self.assertEqual(text, "1 dosya, +3 -0\nx.txt +3 -0\nx.txt:\n" + "".join(f"+{line}\n" for line in self.LINES)[:-1])

    def test_protected_file_moved_edited_or_split_is_hidden(self):  # CLREV F1
        edited = self.BODY.replace("someone", "other")
        for path in self.PATHS:
            for case, new in (("moved", {"x.txt": self.BODY}), ("edited", {"x.txt": edited}),
                              ("split", {"x.txt": self.BODY[:40], "y.txt": self.BODY[40:]})):
                with self.subTest(path=path, case=case):
                    self.check({path: self.BODY}, new, sorted([path, *new]))

    def test_plain_file_that_becomes_protected_is_hidden(self):
        self.check({"x.txt": self.BODY}, {".netrc": self.BODY + "more\n"}, [".netrc", "x.txt"])

    def test_copy_of_an_untouched_protected_file_is_hidden(self):
        for path in self.PATHS:
            same = {path: self.BODY, "b.py": "CONTENT\n"}
            for case, old, new, names in (
                    ("new file", {}, {"b.py": "y\n", "x.txt": self.BODY}, ["b.py", "x.txt"]),
                    ("over a file", {"x.txt": "CONTENT\n"}, {"x.txt": self.BODY}, ["x.txt"]),
                    ("old side", {"x.txt": self.BODY}, {"x.txt": "CONTENT 2\n"}, ["x.txt"]),
                    ("removed", {"x.txt": self.BODY}, {}, ["x.txt"]),
                    ("mode only", {"x.txt": self.BODY}, {"x.txt": (PROGRAM, self.BODY)}, ["x.txt"])):
                with self.subTest(path=path, case=case):
                    self.check({**same, **old}, {**same, **new}, names, trees=1)

    def test_hidden_name_beside_a_harmless_change_closes_the_commit(self):
        for name in ("x\ny", b"z\xff", f"{WORD}={VALUE}"):
            with self.subTest(name=name):
                self.check({"a.py": "x\n"}, {"a.py": "CONTENT\n", name: self.BODY}, ["a.py", HIDDEN_NAME], [real_redact])
                same = {name: self.BODY}
                self.check(same, {**same, "a.py": self.BODY}, ["a.py"], [real_redact], trees=1)

    def test_every_file_gets_the_hidden_line(self):
        old = {".netrc": "CONTENT\n", "gone": "CONTENT\n", "mode": "CONTENT\n"}
        new = {".netrc": self.BODY, "empty": "", "mode": (PROGRAM, "CONTENT\n")}
        self.check(old, new, [".netrc", "empty", "gone", "mode"])

    def test_protected_file_that_is_binary_or_a_link_closes_the_commit(self):
        git, calls = self.recorder()
        text = self.preview({"a.py": "x\n"}, {"a.py": "CONTENT\n", "data/n.bin": "\0"}, show_all, git)
        self.assertEqual(text, f"2 dosya, +1 -1\na.py +1 -1\ndata/n.bin\na.py:\n{SECRET_LINE}\ndata/n.bin:\n{SECRET_LINE}")
        self.assertFalse([call for call in calls if call[0] == "cat-file"])
        same = {"data/l": (LINK, "CONTENT")}
        self.check(same, {**same, "a.py": "CONTENT\n", "l": (LINK, "CONTENT")}, ["a.py", "l"], trees=1)

    def test_nothing_is_read_when_the_names_fill_the_preview_exactly(self):
        git, calls = self.recorder()
        name = "n" * (PREVIEW_LIMIT - len("2 dosya, +2 -0\n.netrc +1 -0\n +1 -0\n"))
        self.preview({}, {".netrc": "CONTENT\n", name: "CONTENT\n"}, show_all, git)
        self.assertEqual({call[0] for call in calls}, {"rev-parse", "diff-tree"})

    def test_open_commit_reads_nothing_without_room_for_an_excerpt_character(self):  # CDX F10, F11
        names = len("2 dosya, +2 -0\na +1 -0\n +1 -0\n")
        # size: what the name lines take, each with its line break. "a:", a break and "+" need four more
        # places, and the last place of a cut preview is the ellipsis.
        for size, end in ((595, "\na:\n+x"), (596, "\na:\n\u2026"), (600, "n +1 -0\u2026"), (601, "n +1 -0")):
            with self.subTest(size=size):
                git, calls = self.recorder()
                long = "n" * (size - names)
                text = self.preview({}, {"a": "x\n", long: "y\n"}, show_all, git)
                self.assertEqual((len(text), text[-len(end):]), (600, end))
                self.assertEqual(self.asked(calls, long), [])
                if size == 595:
                    self.assertEqual(self.asked(calls, "a"), ["-s", "blob"])
                else:
                    self.assertEqual({call[0] for call in calls}, {"rev-parse", "diff-tree"})

    def test_first_file_without_room_ends_the_reading(self):
        # The short name after it would have room, but its excerpt is past the cut.
        for length, read in ((283, True), (284, False)):
            with self.subTest(length=length):
                git, calls = self.recorder()
                text = self.preview({}, {"n" * length: "x\n", "z": "y\n"}, show_all, git)
                self.assertEqual((len(text), text.endswith(":\n+x")), (600, read))
                self.assertEqual({call[0] for call in calls} - {"rev-parse", "diff-tree"},
                                 {"ls-tree", "cat-file"} if read else set())

    def test_copy_behind_a_mode_change_without_room_is_hidden(self):
        # The long name has no excerpt, so z decides whether the parent's tree is read.
        long, same = "m" * 284, {".netrc": self.BODY}
        git, calls = self.recorder()
        text = self.preview({**same, long: "k\n"}, {**same, long: (PROGRAM, "k\n"), "z": self.BODY}, git=git)
        self.assertEqual({call[0] for call in calls}, {"rev-parse", "diff-tree", "ls-tree"})
        self.assertEqual(text, f"2 dosya, +3 -0\n{long} +0 -0\nz +3 -0\n{long}:\n{SECRET_LINE}"[:599] + "\u2026")

    def merge(self, old, other, new):
        """The id of a merge with the tree new and the parents old and other, and the id of other."""
        self.commit(other)
        other = self.git("rev-parse", REF).decode().strip()
        self.commit(old, new)
        return self.plumb("-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", REF + "^{tree}",
                          "-p", REF + "^", "-p", other).decode().strip(), other

    def test_protected_file_of_another_parent_closes_a_merge(self):
        same = {"a.py": "x\n"}
        for name in (*self.PATHS, "x\ny"):
            for case, body in (("moved", self.BODY), ("edited", self.BODY.replace("someone", "other"))):
                with self.subTest(name=name, case=case):
                    git, calls = self.recorder()
                    ref, _ = self.merge(same, {**same, name: self.BODY}, {**same, "x.txt": body})
                    self.assertEqual(build_preview(ref, git, real_redact),
                                     Preview(f"1 dosya, +3 -0\nx.txt +3 -0\nx.txt:\n{SECRET_LINE}"))
                    self.assertFalse([call for call in calls if call[0] == "cat-file"])

    def test_merge_without_such_a_path_shows_its_excerpts(self):
        same = {".netrc": self.BODY, "a.py": "x\n"}
        ref, other = self.merge(same, {**same, "b.py": "z\n"}, {**same, "b.py": "z\n", "c.py": "w\n"})
        shown = Preview("2 dosya, +2 -0\nb.py +1 -0\nc.py +1 -0\nb.py:\n+z\nc.py:\n+w")
        closed = Preview(f"2 dosya, +2 -0\nb.py +1 -0\nc.py +1 -0\nb.py:\n{SECRET_LINE}\nc.py:\n{SECRET_LINE}")

        def gone(_raw):
            raise OSError("gone")

        def padded(size):  # one more valid entry, so only the size can close the commit
            return lambda raw: raw + raw.split(b"\0")[0] + b"\0" + b"n" * (size - len(raw) - raw.index(b"\0") - 2) + b"\0"
        for case, change, expected in (
                ("as it is", lambda raw: raw, shown), ("raises", gone, closed), ("none", lambda raw: None, closed),
                ("cut", lambda raw: raw[:-1], closed),
                ("at the cap", padded(MAX_DIFF_BYTES), shown), ("over the cap", padded(MAX_DIFF_BYTES + 1), closed)):
            with self.subTest(case):
                self.assertEqual(build_preview(ref, self.damaged(other, change), show_all), expected)

    def test_commit_without_such_a_path_shows_its_excerpts(self):
        git, calls = self.recorder()
        same = {path: self.BODY for path in self.PATHS} | {"x\ny": "k\n", "sub": (SUBMODULE, "1" * 40)}
        text = self.preview({**same, "a.py": "x\n"}, {**same, "a.py": "y\n", "b.py": "z\n"}, git=git)
        self.assertEqual(text, "2 dosya, +2 -1\na.py +1 -1\nb.py +1 -0\na.py:\n-x\n+y\nb.py:\n+z")
        parent = self.git("rev-parse", REF + "^").decode().strip()
        self.assertEqual([call for call in calls if call[0] == "ls-tree"], [("ls-tree", "-r", "-z", "--full-tree", parent)])

    def test_tree_is_not_read_without_room_for_an_excerpt(self):
        git, calls = self.recorder()
        self.preview({}, {f"{n:03}.py": "x\n" for n in range(300)}, show_all, git)
        self.assertEqual({call[0] for call in calls}, {"rev-parse", "diff-tree"})

    def test_tree_that_cannot_be_read_closes_the_commit(self):
        self.commit({"k": "k\n", "l": "l\n"}, {"k": "k\n", "l": "l\n", "a.py": "CONTENT\n"})
        closed = Preview(f"1 dosya, +1 -0\na.py +1 -0\na.py:\n{SECRET_LINE}")
        shown = Preview("1 dosya, +1 -0\na.py +1 -0\na.py:\n+CONTENT")

        def gone(_raw):
            raise OSError("gone")

        def padded(size):  # one more valid entry, so only the size can close the commit
            head = b"100644 blob " + b"1" * 40 + b"\t"
            return lambda raw: raw + head + b"n" * (size - len(raw) - len(head) - 1) + b"\0"
        for case, change, expected in (
                ("as it is", lambda raw: raw, shown), ("raises", gone, closed), ("none", lambda raw: None, closed),
                ("text", lambda raw: raw.decode(), closed), ("cut", lambda raw: raw[:-1], closed),
                ("cut in the last entry", lambda raw: raw[:-9], closed), ("only a part", lambda raw: b"x", closed),
                ("empty entry", lambda raw: raw + b"\0", closed), ("no id", lambda raw: raw.replace(b"blob ", b"blob x"), closed),
                ("no name", lambda raw: raw.replace(b"\tk", b"\t"), closed),
                ("at the cap", padded(MAX_DIFF_BYTES), shown), ("over the cap", padded(MAX_DIFF_BYTES + 1), closed)):
            with self.subTest(case):
                self.assertEqual(build_preview(REF, self.damaged("ls-tree", change), show_all), expected)


class NameFormTest(_RepoTest):
    """AC3PREVIEW1FIX3: a name is protected when any of its forms is."""

    LINES, BODY, check = ClosedCommitTest.LINES, ClosedCommitTest.BODY, ClosedCommitTest.check
    NAMES = ("id_rsa\u0301", ".env\u0303",  # a mark after the protected prefix
             ".netrc\u0301", ".ne\u0301trc", "data\u0301/x", "x.pe\u0301m", ".netrc\ufe0f",  # a mark in or after the word
             ".n\u00e9trc", ".jarv\u0130s/x",  # composed
             "\uff0e\uff4e\uff45\uff54\uff52\uff43", "\uff0e\uff4e\uff45\u0301trc",  # fullwidth, with a mark too
             ".n\u00e9trc. ", ".netrc\u0301:s",  # as Windows would open it
             "build/conveyor/a\uff0fb.jsonl")  # protected as written and in NFC: NFKC makes a folder of a

    def test_content_of_a_protected_form_is_hidden(self):  # CDX F3
        for name in self.NAMES:
            with self.subTest(name=ascii(name)):
                same = {name: self.BODY}
                self.check({}, same, [name])
                self.check(same, {"x.txt": self.BODY + "more\n"}, sorted([name, "x.txt"]))
                self.check(same, {**same, "x.txt": self.BODY}, ["x.txt"], trees=1)

    def test_harmless_names_with_marks_show_their_excerpts(self):
        for name in ("g\u00fcnl\u00fck.txt", "\u00f6zet_\u015f.md", "gu\u0308nlu\u0308k.txt"):
            with self.subTest(name=ascii(name)):
                self.assertEqual(self.preview({}, {name: "x = 1\n"}), f"1 dosya, +1 -0\n{name} +1 -0\n{name}:\n+x = 1")


if __name__ == "__main__":
    unittest.main()
