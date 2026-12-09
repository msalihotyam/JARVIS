"""N5PERSONA1: the brain persona is one versioned Turkish file, passed as the appended system prompt."""

import builtins
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_session as bs
from tests.adversarial import each
from tests.test_brain_session_pin import GOLDEN, TMP

FLAG = "--append-system-prompt"
PROTECTED = ("jarvis.db", ".jarvis", ".env", "talk")


def persona_bytes():
    return bs.PERSONA_PATH.read_bytes()


# Singular "sen" pronoun forms; the verb suffix -sin/-sın is not checked (it collides with olsun, kalsın).
SEN_FORMS = re.compile(r"(?<![^\W_])(?:sen(?:in(?:le|ki\w*|dir)?|i|de(?:ki\w*)?|den|ce|le|siz|sin)?"
                       r"|sana(?:dir)?)(?![^\W_])")  # matched after ı/I/İ -> i


def singular_you(text):
    return SEN_FORMS.findall(text.translate(str.maketrans("İIı", "iii")).lower())


class PersonaFileTest(unittest.TestCase):
    def test_size_and_strict_utf8(self):
        data = persona_bytes()
        self.assertLessEqual(len(data), bs.MAX_PERSONA_BYTES)
        self.assertEqual(bs.MAX_PERSONA_BYTES, 2048)
        data.decode("utf-8", errors="strict")

    def test_addresses_salih_with_siz(self):
        text = persona_bytes().decode("utf-8")
        self.assertIn("Salih", text)
        self.assertRegex(text, r"(?<!\w)'siz'(?!\w)")

    def test_never_uses_singular_sen(self):
        self.assertEqual(singular_you(persona_bytes().decode("utf-8")), [])

    def test_singular_sen_check_catches_every_form(self):
        each(self, ("sen", "Sen", "SEN", "sana", "Sana", "seni", "senin", "SENİN", "SENIN", "seninle", "sende",
                    "senden", "sence", "senle", "seninki", "seninkiler", "sendeki", "sensin", "sensiz", "senindir",
                    "sanadır", "_sen_", "sen_", "\"sen\"", "(sana)", "sen."),
             lambda word: self.assertNotEqual(singular_you("Merhaba " + word + " bugün"), [], word))
        each(self, ("siz", "sizin", "Sizinle", "olsun", "kalsın", "sensör", "sendika", "esen", "kesen", "hasena", "senil",
                    "sene", "Sena", "sanki"),
             lambda word: self.assertEqual(singular_you(word), [], word))

    def test_says_emin_degilim_when_unsure(self):
        self.assertIn('"emin değilim"', persona_bytes().decode("utf-8"))

    def test_turkish_default(self):
        self.assertIn("varsayılan dil Türkçe", persona_bytes().decode("utf-8"))

    def test_no_tool_authority_or_permission_words(self):
        text = persona_bytes().decode("utf-8").casefold()
        each(self, ("allowedTools", "mcp__", "izin ver", "yetki"),
             lambda word: self.assertNotIn(word.casefold(), text))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "repo").mkdir()

    def build(self, model="opus", **over):
        config = bs.BrainConfig(command=str(self.tmp / "claude.exe"), root=str(self.tmp / "repo"), model=model,
                                tool_server_command=str(self.tmp / "python.exe"), **over)
        return bs.build(config, {"SYSTEMROOT": "C:\\Windows"})


class PersonaArgvTest(Base):
    def test_argv_carries_persona_once_in_append_form(self):
        argv = list(self.build().argv)
        self.assertEqual(argv.count(FLAG), 1)
        self.assertNotIn("--system-prompt", argv)
        self.assertEqual(argv[argv.index(FLAG) + 1], persona_bytes().decode("utf-8"))

    def test_rest_of_argv_unchanged(self):
        argv = list(self.build().argv)
        i = argv.index(FLAG)
        rest = [part.replace(str(self.tmp), TMP).replace(str(self.tmp).replace("\\", "\\\\"), TMP)
                for part in argv[:i] + argv[i + 2:]]
        g = GOLDEN.index(FLAG)
        self.assertEqual(rest, GOLDEN[:g] + GOLDEN[g + 2:])

    def test_same_persona_whatever_the_model(self):
        a, b = (list(self.build(model=m).argv) for m in ("opus", "claude-sonnet-5-5"))
        self.assertEqual(a[a.index(FLAG) + 1], b[b.index(FLAG) + 1])
        diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        self.assertEqual(diff, [a.index("--model") + 1])

    def test_no_process_started(self):
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("spawned")) as popen, \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("ran")) as run:
            self.assertIs(type(self.build()), bs.BrainCommand)
        popen.assert_not_called()
        run.assert_not_called()

    def test_reads_only_the_persona_once_per_build(self):
        real, seen = builtins.open, []

        def spy(file, *args, **kwargs):
            seen.append(str(file))
            return real(file, *args, **kwargs)

        with mock.patch.object(builtins, "open", spy):
            self.assertIs(type(self.build()), bs.BrainCommand)
        self.assertEqual(seen, [str(bs.PERSONA_PATH)])
        each(self, PROTECTED, lambda part: self.assertFalse(any(part in s.lower() for s in seen), part))


class PersonaRefusalTest(Base):
    def use(self, data):
        path = self.tmp / "persona.md"
        if data is not None:
            path.write_bytes(data)
        return mock.patch.object(bs, "PERSONA_PATH", path)

    def test_bad_file_refuses_with_typed_reason(self):
        cases = [
            (None, "persona_missing"),
            (b"a" * (bs.MAX_PERSONA_BYTES + 1), "persona_too_large"),
            ("ş".encode("utf-8") * 1500, "persona_too_large"),
            (b"\xff\xfe bozuk", "persona_invalid"),
            ("ş".encode("utf-8")[:1], "persona_invalid"),  # truncated multi-byte sequence
            ("siz".encode("utf-16"), "persona_invalid"),
            (b"", "persona_invalid"),
            (b" \r\n\t", "persona_invalid"),
            (b"siz\x00", "persona_invalid"),
        ]

        def check(case):
            data, code = case
            with self.use(data):
                self.assertEqual(self.build(), bs.Refused(code))

        each(self, cases, check)

    def test_directory_in_place_of_file_refused(self):
        with mock.patch.object(bs, "PERSONA_PATH", self.tmp / "repo"):
            self.assertEqual(self.build(), bs.Refused("persona_missing"))

    def test_exact_cap_accepted(self):
        data = b"a" * bs.MAX_PERSONA_BYTES
        with self.use(data):
            argv = self.build().argv
        self.assertEqual(argv[argv.index(FLAG) + 1], data.decode("ascii"))

    def test_resume_also_refuses(self):
        with self.use(None):
            self.assertEqual(bs.resume(bs.BrainConfig(command=str(self.tmp / "claude.exe"),
                                                      root=str(self.tmp / "repo"), model="opus", resumable=True,
                                                      tool_server_command=str(self.tmp / "python.exe")),
                                       "sess-1", {}), bs.Refused("persona_missing"))


if __name__ == "__main__":
    unittest.main()
