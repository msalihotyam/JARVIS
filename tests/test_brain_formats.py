"""CHARTPROMPT1: the chart format is one versioned Turkish file, appended after the persona; argv carries only paths."""

import builtins
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import brain_runtime as br
from jarvis import brain_session as bs
from jarvis.face import md_blocks
from tests.adversarial import each

FLAG = "--append-system-prompt-file"
PROTECTED = ("jarvis.db", ".jarvis", ".env", "talk")
# sha256 of jarvis/brain_persona.md at base 9e9478b (LF bytes): this slice must not change the persona.
PERSONA_SHA256 = "a6570ff97bd27720433b64c7c7bef384efc58cfcb457fc69db4af6accaa44a1a"
FENCE = re.compile(r"^```(\S*)[ \t]*\r?$", re.MULTILINE)


def formats_text():
    return bs.FORMATS_PATH.read_bytes().decode("utf-8", errors="strict")


def example(text):
    """The JSON body of the file's one ```chart example."""
    return text.split("```chart", 1)[1].split("```", 1)[0].strip()


def persona_sha():
    return hashlib.sha256(bs.PERSONA_PATH.read_bytes().replace(b"\r\n", b"\n")).hexdigest()  # checkout may add CR


def prompt_files(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == FLAG]


class FormatsFileTest(unittest.TestCase):
    def test_size_and_strict_utf8(self):
        data = bs.FORMATS_PATH.read_bytes()
        self.assertEqual(bs.MAX_FORMATS_BYTES, 2048)
        self.assertLessEqual(len(data), bs.MAX_FORMATS_BYTES)
        self.assertLessEqual(len(data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")), 2048)  # CRLF checkout too
        data.decode("utf-8", errors="strict")

    def test_states_the_contract(self):
        text = formats_text()
        each(self, ('"type"', '"title"', '"labels"', '"series"', '"name"', '"values"', '"bar"', '"line"',
                    '"headline"', '"delta"', '"range_label"', '"unit"', "count, %, s, ms, TL, USD ya da x",
                    "80 karakter", "en çok 50", "40 karakter", "1 ile 4", "8 KiB", "NaN", "Infinity",
                    "yarım grafik yoktur", "kod olarak", "[grafik: PC'de]",
                    "Emoji kullanma; vurgu gerekiyorsa düz metin kullan."),
             lambda part: self.assertIn(part, text))

    def test_chart_only(self):
        text = formats_text()
        self.assertEqual([lang for lang in FENCE.findall(text) if lang], ["chart"])  # one fenced block, chart
        folded = text.casefold()
        each(self, ("salih", "jarvis", "emin değilim", "mcp__", "allowedtools", "izin ver", "yetki", "sen ", "sana"),
             lambda word: self.assertNotIn(word, folded))

    def test_example_parses_to_a_bar_chart(self):
        blocks = md_blocks.parse(formats_text()).blocks
        charts = [b for b in blocks if b.kind == "chart"]
        self.assertEqual(len(charts), 1)
        chart = charts[0]
        self.assertEqual((chart.chart, chart.title, chart.labels), ("bar", "Aylık satış", ("Oca", "Şub", "Mar")))
        self.assertEqual(chart.series, (("2026", (12.0, 15.5, 9.0)),))
        self.assertEqual((chart.headline, chart.delta, chart.unit, chart.range_label), (36.5, 12.5, "TL", ""))
        self.assertFalse([b for b in blocks if b.kind == "code"])

    def test_bad_variants_of_the_example_stay_code(self):
        good = json.loads(example(formats_text()))

        def variant(**over):
            return json.dumps({**good, **over}, ensure_ascii=False)
        series = good["series"][0]
        cases = (
            variant(series=[{**series, "values": [12, True, 9]}]),
            variant(series=[{**series, "values": [12, 15.5]}]),  # length mismatch
            variant(extra=1),  # unknown key
            variant(title="x" * 81),
            variant(type="pie"),
            variant(series=[]),
            example(formats_text()).replace("15.5", "NaN"),
            example(formats_text()).replace("15.5", "Infinity"),
            example(formats_text())[:-1],  # truncated JSON
            json.dumps({k: v for k, v in good.items() if k != "labels"}),  # missing key
            variant(title="x" * 9000),  # over the 8 KiB block cap
        )

        def check(body):
            blocks = md_blocks.parse("```chart\n" + body + "\n```\n").blocks
            self.assertEqual([b.kind for b in blocks], ["code"], body[:80])
        each(self, cases, check)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "repo").mkdir()

    def cfg(self, **over):
        return bs.BrainConfig(command=str(self.tmp / "claude.exe"), root=str(self.tmp / "repo"), model="opus",
                              tool_server_command=str(self.tmp / "python.exe"), **over)

    def build(self, **over):
        return bs.build(self.cfg(**over), {"SYSTEMROOT": "C:\\Windows"})

    def use(self, data):
        path = self.tmp / "formats.md"
        if data is not None:
            path.write_bytes(data)
        return mock.patch.object(bs, "FORMATS_PATH", path)


class FormatsArgvTest(Base):
    def test_persona_then_formats_each_once(self):
        shapes = (self.build(), self.build(effort="high"), bs.resume(self.cfg(resumable=True), "sess-1", {}))

        def check(result):
            argv = list(result.argv)
            self.assertEqual(prompt_files(argv), [str(bs.PERSONA_PATH), str(bs.FORMATS_PATH)])
            self.assertTrue(all(Path(p).is_absolute() for p in prompt_files(argv)))
            self.assertNotIn("--append-system-prompt", argv)
        each(self, shapes, check)

    def test_persona_bytes_unchanged(self):
        self.assertEqual(persona_sha(), PERSONA_SHA256)
        self.assertIs(type(self.build()), bs.BrainCommand)
        self.assertEqual(persona_sha(), PERSONA_SHA256)

    def test_no_format_text_in_argv(self):
        text = formats_text()
        argv = list(self.build().argv)
        each(self, [line for line in text.splitlines() if len(line) > 3] + [example(text)],
             lambda line: self.assertFalse(any(line in item for item in argv), line))
        with self.use("ğ".encode("utf-8") * 100):  # neutral text, same argv shape: no item depends on the text
            neutral = list(self.build().argv)
        self.assertEqual(argv[:argv.index(FLAG) + 3], neutral[:neutral.index(FLAG) + 3])
        self.assertEqual(neutral[-1], str(self.tmp / "formats.md"))

    def test_reads_only_the_two_files_and_starts_nothing(self):
        real, seen = builtins.open, []

        def spy(file, *args, **kwargs):
            seen.append(str(file))
            return real(file, *args, **kwargs)

        with mock.patch.object(builtins, "open", spy), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("spawned")) as popen, \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("ran")) as run:
            self.assertIs(type(self.build()), bs.BrainCommand)
        self.assertEqual(seen, [str(bs.PERSONA_PATH), str(bs.FORMATS_PATH)])
        each(self, PROTECTED, lambda part: self.assertFalse(any(part in s.lower() for s in seen), part))
        popen.assert_not_called()
        run.assert_not_called()


class FormatsRefusalTest(Base):
    CASES = [
        (None, "formats_missing"),
        (b"a" * 2049, "formats_too_large"),
        ("ş".encode("utf-8") * 1025, "formats_too_large"),
        (b"\xff", "formats_invalid"),
        ("ş".encode("utf-8")[:1], "formats_invalid"),  # truncated multi-byte sequence
        ("chart".encode("utf-16"), "formats_invalid"),
        (b"\xed\xa0\x80", "formats_invalid"),  # surrogate
        (b"", "formats_invalid"),
        (b" \r\n\t", "formats_invalid"),
        (b"\xef\xbb\xbf", "formats_invalid"),  # BOM only
        ("\u200b\u3000".encode("utf-8"), "formats_invalid"),
        (b"chart\x00", "formats_invalid"),
    ]

    def test_bad_file_refuses_with_typed_reason(self):
        def check(case):
            data, code = case
            with self.use(data), mock.patch.object(subprocess, "Popen", side_effect=AssertionError("spawned")):
                self.assertEqual(self.build(), bs.Refused(code))
                self.assertEqual(bs.resume(self.cfg(resumable=True), "sess-1", {}), bs.Refused(code))
        each(self, self.CASES, check)

    def test_directory_in_place_of_file_refused(self):
        with mock.patch.object(bs, "FORMATS_PATH", self.tmp / "repo"):
            self.assertEqual(self.build(), bs.Refused("formats_missing"))

    def test_exact_cap_accepted(self):
        data = b"a" * 2048
        with self.use(data):
            argv = list(self.build().argv)
        self.assertEqual(prompt_files(argv), [str(bs.PERSONA_PATH), str(self.tmp / "formats.md")])

    def test_persona_refusal_comes_first(self):
        with self.use(None), mock.patch.object(bs, "PERSONA_PATH", self.tmp / "absent.md"):
            self.assertEqual(self.build(), bs.Refused("persona_missing"))

    def test_runtime_refuses_and_runs_nothing(self):
        cli = str(self.tmp / "bin" / "claude.exe")
        with mock.patch.dict(os.environ, {"SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows")}, clear=True), \
                mock.patch.object(br.shutil, "which", return_value=cli):
            config = br.production_config({"brain_root": str(self.tmp / "repo")}, str(self.tmp / "fallback"))
            self.assertIs(type(config), bs.BrainConfig, config)
            with self.use(None), \
                    mock.patch.object(br.subprocess, "Popen", side_effect=AssertionError("spawned")) as popen:
                runner, argv_for, env = br.adapter(config, str(self.tmp / "service"))
                with self.assertRaises(ValueError) as caught:
                    argv_for(None, None)
                with self.assertRaises(RuntimeError):
                    runner(("claude",), stdin=b"x", timeout=1)
        self.assertIn("formats_missing", str(caught.exception))
        self.assertEqual(env, {})
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
