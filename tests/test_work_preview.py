"""AC3PREVIEW1: checkpoint ref to a short redacted preview (jarvis/work_preview.py)."""

import unittest
from types import SimpleNamespace

from jarvis import work_preview
from jarvis.job_status import INPUT_LIMIT, SECRET_LINE
from jarvis.talk_redact import redact as real_redact
from jarvis.work_preview import MAX_DIFF_BYTES, PREVIEW_LIMIT, Preview, Refusal, build_preview

REF = "refs/jarvis/checkpoints/run-1/2"
# Built at run time, so no secret-looking literal sits in the tree.
SECRET = "pass" + "word = " + "hunter2" + "Xq9"


def show_all(_text):
    return SimpleNamespace(flagged=False)


def diff(path, *lines, hunk="@@ -1,2 +1,2 @@"):
    """One text file in the form of git diff-tree -p --binary --full-index."""
    return "\n".join((f"diff --git a/{path} b/{path}", f"index {'1' * 40}..{'2' * 40} 100644",
                      f"--- a/{path}", f"+++ b/{path}", hunk) + lines) + "\n"


def preview(text, redact=show_all):
    result = build_preview(REF, lambda _ref: text.encode("utf-8"), redact)
    assert type(result) is Preview, result
    return result.text


class WorkPreviewTest(unittest.TestCase):
    def test_protected_path_content_is_never_in_the_preview(self):
        # The redactor lets everything through, so only the path rule can hide the content.
        # src/data and the full-width name: first list only; .ssh, .jarvis: second list only.
        for path in ("data/x.txt", "src/data/x.txt", "\uff44ata/x.txt", "app/.env.local", "certs/server.pem",
                     ".ssh/config", "home/.jarvis/x.txt", ".SSH/config"):
            with self.subTest(path=path):
                self.assertEqual(preview(diff(path, "-old CONTENT", "+new CONTENT", "+more CONTENT")),
                                 f"1 dosya, +2 -1\n{path} +2 -1")

    def test_quoted_protected_name_is_still_protected(self):
        quoted = ('diff --git "a/x/\\303\\247.db" "b/x/\\303\\247.db"\n--- "a/x/\\303\\247.db"\n'
                  '+++ "b/x/\\303\\247.db"\n@@ -0,0 +1 @@\n+CONTENT\n')
        self.assertEqual(preview(quoted), "1 dosya, +1 -0\nx/\u00e7.db +1 -0")

    def test_secret_line_is_redacted(self):
        text = preview(diff("a.py", "+x = 1", "+" + SECRET) + diff("b.py", "+y = 2"), real_redact)
        self.assertEqual(text, f"2 dosya, +3 -0\na.py +2 -0\nb.py +1 -0\na.py:\n{SECRET_LINE}\nb.py:\n+y = 2")

    def test_secret_in_a_context_line_holds_the_excerpt(self):
        text = preview(diff("a.py", " " + SECRET, "+x = 1"), real_redact)
        self.assertEqual(text, f"1 dosya, +1 -0\na.py +1 -0\na.py:\n{SECRET_LINE}")

    def test_secret_file_name_holds_the_whole_preview(self):
        self.assertEqual(preview(diff(SECRET + ".txt", "+x"), real_redact), SECRET_LINE)

    def test_missing_or_odd_redactor_shows_no_content(self):
        def boom(_text):
            raise RuntimeError("x")
        for redact in (None, boom, lambda _t: None, lambda _t: SimpleNamespace(flagged=0)):
            with self.subTest(redact=redact):
                self.assertEqual(preview(diff("a.py", "+x"), redact), SECRET_LINE)

    def test_body_over_the_input_limit_is_held_unread(self):
        seen = []

        def spy(text):
            seen.append(len(text))
            return show_all(text)
        # The whole body is one line; its closing newline adds the last character.
        at, over = (diff("a.py", "+" + "x" * n) for n in (INPUT_LIMIT - 1, INPUT_LIMIT))
        self.assertIn("\n+xxx", preview(at, spy))
        self.assertIn(INPUT_LIMIT, seen)
        seen.clear()
        self.assertTrue(preview(over, spy).endswith("a.py:\n" + SECRET_LINE))
        self.assertLess(max(seen), 200)

    def test_binary_file_shows_name_only(self):
        raw = (f"diff --git a/img.png b/img.png\nnew file mode 100644\nindex {'0' * 40}..{'3' * 40}\n"
               "GIT binary patch\nliteral 12\nTcmZQzU|?imU|?ckU|;|M00IC2\n\nliteral 0\nHcmV?d00001\n\n")
        self.assertEqual(preview(raw + diff("a.py", "+x")), "2 dosya, +1 -0\nimg.png\na.py +1 -0\na.py:\n+x")
        self.assertEqual(preview("diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"),
                         "1 dosya, +0 -0\ni.png")

    def test_preview_is_cut_to_600_chars(self):
        self.assertEqual(PREVIEW_LIMIT, 600)
        room = 600 - len(preview(diff("a.py", "+")))
        exact, over = (preview(diff("a.py", "+" + "x" * n)) for n in (room, room + 1))
        self.assertEqual((len(exact), exact[-1]), (600, "x"))
        self.assertEqual((len(over), over[-2:]), (600, "x\u2026"))
        many = preview("".join(diff(f"f{n}.py", "+x") for n in range(300)))
        self.assertEqual((len(many), many[:16]), (600, "300 dosya, +300 "))

    def test_secret_across_the_cut_is_judged_before_the_cut(self):
        def only_whole(text):  # flags the final text only when the token is complete
            return SimpleNamespace(flagged="a.py" in text and "TOKEN-END" in text)
        self.assertEqual(preview(diff("a.py", "+" + "x" * 560 + "TOKEN-END"), only_whole), SECRET_LINE)

    def test_files_past_the_cut_are_not_read(self):
        seen = []

        def spy(text):
            seen.append(text)
            return show_all(text)
        preview(diff("a.py", "+" + "x" * 700) + diff("b.py", "+LATE"), spy)
        self.assertFalse([text for text in seen if "LATE" in text])

    def test_missing_checkpoint_gives_no_preview(self):
        calls = []
        for ref in (None, "", 7, b"a" * 40, "HEAD", "--output=x", "a" * 39, REF + "\n", REF + "/..",
                    "refs/heads/main"):
            with self.subTest(ref=ref):
                self.assertEqual(build_preview(ref, calls.append, show_all), Refusal("no_checkpoint"))
        self.assertEqual(calls, [])

        def gone(_ref):
            raise OSError("no such ref")
        for reader in (gone, None, lambda _ref: None, lambda _ref: diff("a.py", "+x")):
            with self.subTest(reader=reader):
                self.assertEqual(build_preview(REF, reader, show_all), Refusal("diff_unavailable"))

    def test_checkpoint_ref_and_commit_ids_reach_the_reader(self):
        for ref in (REF, "a" * 40, "0" * 64):
            seen = []
            result = build_preview(ref, lambda r: seen.append(r) or diff("a.py", "+x").encode(), show_all)
            self.assertEqual((type(result), seen), (Preview, [ref]))

    def test_diff_over_the_cap_is_refused(self):
        raw = diff("a.py", "+x").encode()
        full = raw + b" " * (MAX_DIFF_BYTES - len(raw))
        self.assertIs(type(build_preview(REF, lambda _r: full, show_all)), Preview)
        self.assertEqual(build_preview(REF, lambda _r: full + b" ", show_all), Refusal("diff_too_big"))

    def test_header_that_is_not_understood_is_refused(self):
        for pair in ("a/x b/y", "c/x b/x", "x x", "a/x  b/x", "a/ b/", "", '"a/\\q" "b/\\q"', '"a/\\777" "b/\\777"',
                     "a/x_b/x"):
            with self.subTest(pair=pair):
                raw = (diff("ok.py", "+x") + f"diff --git {pair}\n@@ -1 +1 @@\n+CONTENT\n").encode()
                self.assertEqual(build_preview(REF, lambda _r: raw, show_all), Refusal("bad_diff"))

    def test_diff_without_files_is_refused(self):
        for raw in (b"", b"\n", b"@@ -1 +1 @@\n+x\n"):
            self.assertEqual(build_preview(REF, lambda _r: raw, show_all), Refusal("no_files"))

    def test_file_list_and_counts_match_the_diff(self):
        raw = (diff("src/a.py", " keep", "--- x", "+++ y", "+z", "\\ No newline at end of file")
               + "diff --git a/dir b/c.txt b/dir b/c.txt\ndeleted file mode 100644\n"
                 "--- a/dir b/c.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-one\n-two\n"
               + "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n")
        self.assertEqual(preview(raw, real_redact),
                         "3 dosya, +2 -3\nsrc/a.py +2 -1\ndir b/c.txt +0 -2\nrun.sh +0 -0\n"
                         "src/a.py:\n--- x\n+++ y\n+z\ndir b/c.txt:\n-one\n-two")

    def test_control_and_hidden_characters_become_spaces(self):
        self.assertTrue(preview(diff("a.py", "+a\x1b[1m\u202eb\tc\r")).endswith("\n+a [1m b c "))
        # git quotes such a name; a line break in it must not fake a line of the list
        name = 'diff --git "a/x\\ny" "b/x\\ny"\n'
        self.assertEqual(preview(name + "@@ -0,0 +1 @@\n+k\n"), "1 dosya, +1 -0\nx y +1 -0\nx y:\n+k")
        self.assertEqual(preview(name + "Binary files differ\n"), "1 dosya, +0 -0\nx y")

    def test_module_opens_nothing_itself(self):
        with open(work_preview.__file__, encoding="utf-8") as file:
            source = file.read()
        for word in ("import os", "subprocess", "open(", "pathlib", "socket", "urllib"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
