"""DOCXOUT1: Word producer from structured content, bytes only (jarvis/studio_docx.py)."""

import ast
import builtins
import datetime
import importlib.util
import io
import json
import os
import pathlib
import random
import sys
import tempfile
import tracemalloc
import types
import unittest
import zipfile
from unittest import mock

from jarvis import studio_deps, studio_docx
from jarvis.studio_deps import STUDIO_MISSING, Refused
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

render = studio_docx.render_docx
MISSING = Refused(STUDIO_MISSING)


class StrSub(str):
    pass


class DictSub(dict):
    pass


class ListSub(list):
    pass


class IntSub(int):
    pass


def bad(field):
    return Refused("bad_input:" + field)


def doc(*blocks, title="Rapor"):
    return {"title": title, "blocks": list(blocks)}


def para(text="p"):
    return {"type": "paragraph", "text": text}


def head(text="h", level=1):
    return {"type": "heading", "text": text, "level": level}


def table(rows, **extra):
    return {"type": "table", "rows": rows, **extra}


SAMPLE = doc(
    head("Bir", 1),
    head("İki", 2),
    head("Üç", 3),
    para("satır a\nsatır b"),
    table([["Ad", "Not"], ["Ali"], ["Ayşe", "90"]], header=True),
    table([["x"]]),
)


def lib_missing():
    """find_spec reports every module missing: the real require() refuses."""
    return mock.patch.object(importlib.util, "find_spec", return_value=None)


class ContractTests(unittest.TestCase):
    """Every GİRDİ SÖZLEŞMESİ line, judged with the library reported missing."""

    def check(self, value, expected):
        with lib_missing():
            self.assertEqual(render(value), expected)

    def test_doc_is_dict_with_exactly_title_and_blocks(self):
        self.check(doc(), MISSING)
        self.check([("title", "x"), ("blocks", [])], bad("doc"))
        self.check({"title": "x", "blocks": [], "extra": 1}, bad("doc"))
        self.check({"blocks": []}, bad("title"))
        self.check({"title": "x"}, bad("blocks"))

    def test_title_length_after_strip_and_no_newline(self):
        self.check(doc(title="x" * 200), MISSING)
        self.check(doc(title="  " + "x" * 200 + "  "), MISSING)
        self.check(doc(title="x" * 201), bad("title"))
        self.check(doc(title=""), bad("title"))
        self.check(doc(title="   "), bad("title"))
        self.check(doc(title="a\nb"), bad("title"))
        self.check(doc(title="a\rb"), bad("title"))
        self.check(doc(title=StrSub("x")), bad("title"))
        self.check(doc(title="x\n"), bad("title"))
        self.check(doc(title="\r x"), bad("title"))

    def test_docx_long_list_copies_at_most_limit_plus_one(self):
        huge = [para()] * 2_000_000
        for value, field in (({"title": "x", "blocks": huge}, "blocks"), (doc(table(huge)), "rows"),
                             (doc(table([huge])), "rows")):
            tracemalloc.start()
            try:
                self.check(value, bad(field))
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 1_000_000, field)

    def test_raw_title_bounded_before_strip(self):
        self.check(doc(title=" " * 400 + "x" * 200 + " " * 400), MISSING)
        self.check(doc(title=" " * 1000 + "x"), bad("title"))
        self.check(doc(title="x" + " " * 1000), bad("title"))
        self.check(doc(title=" " * 500 + "x" + " " * 500), bad("title"))
        self.check(doc(title=" " * 10**6 + "x"), bad("title"))
        self.check(doc(title=" " * 10 + "\x0b" + " " * 10 + "x"), bad("title"))
        self.assertEqual(studio_docx.MAX_TITLE_RAW, 1000)

    def test_exact_types_only_no_subclasses(self):
        self.check(DictSub(doc()), bad("doc"))
        self.check(doc(DictSub(para())), bad("blocks"))
        self.check({"title": "x", "blocks": ListSub([para()])}, bad("blocks"))
        self.check(doc(table(ListSub([["x"]]))), bad("rows"))
        self.check(doc(table([ListSub(["x"])])), bad("rows"))
        self.check(doc(head("x", IntSub(1))), bad("level"))
        self.check(doc(DictSub(), table([["x"]])), bad("blocks"))

    def test_blocks_list_of_zero_to_500(self):
        self.check(doc(*[para()] * 500), MISSING)
        self.check(doc(*[para()] * 501), bad("blocks"))
        self.check({"title": "x", "blocks": (para(),)}, bad("blocks"))
        self.check(doc("not a block"), bad("blocks"))

    def test_block_type(self):
        self.check(doc({"text": "x"}), bad("block_type"))
        self.check(doc({"type": "image", "text": "x"}), bad("block_type"))
        self.check(doc({"type": StrSub("paragraph"), "text": "x"}), bad("block_type"))

    def test_heading_text_and_level(self):
        self.check(doc(head("x" * 500, 3)), MISSING)
        self.check(doc(head("", 1)), bad("text"))
        self.check(doc(head("x" * 501, 1)), bad("text"))
        for level in (0, 4, -1, True, 1.0):
            self.check(doc(head("x", level)), bad("level"))
        self.check(doc({"type": "heading", "text": "x"}), bad("level"))
        self.check(doc({"type": "heading", "level": 1}), bad("text"))

    def test_paragraph_text(self):
        self.check(doc(para(""), para("x" * 20000)), MISSING)
        self.check(doc(para("x" * 20001)), bad("text"))
        self.check(doc({"type": "paragraph"}), bad("text"))

    def test_table_rows_cells_and_header(self):
        self.check(doc(table([[""] * 50] * 1000, header=False)), MISSING)
        self.check(doc(table([["x" * 4000]])), MISSING)
        self.check(doc(table([])), bad("rows"))
        self.check(doc(table([["x"]] * 1001)), bad("rows"))
        self.check(doc(table([[]])), bad("rows"))
        self.check(doc(table([["x"] * 51])), bad("rows"))
        self.check(doc(table([("x",)])), bad("rows"))
        self.check(doc(table("x")), bad("rows"))
        self.check(doc({"type": "table"}), bad("rows"))
        self.check(doc(table([["x" * 4001]])), bad("cell"))
        self.check(doc(table([[1]])), bad("cell"))
        self.check(doc(table([["x"]], header=1)), bad("header"))

    def test_unknown_keys_name_the_block_type(self):
        self.check(doc(dict(head(), style="x")), bad("heading"))
        self.check(doc(dict(para(), href="x")), bad("paragraph"))
        self.check(doc(table([["x"]], merge=True)), bad("table"))

    def test_total_characters_at_most_500000(self):
        self.check(doc(*[para("x" * 20000)] * 24, para("x" * 19999), title="T"), MISSING)
        self.check(doc(*[para("x" * 20000)] * 25, title="T"), bad("too_much"))
        self.check(doc(table([["x" * 4000] * 50] * 3), title="T"), bad("too_much"))

    def test_total_cells_capped_at_one_full_table(self):
        full = table([[""] * 50] * 1000)
        self.check(doc(full), MISSING)
        self.check(doc(full, table([[""]])), bad("too_much"))

    def test_cells_charged_as_rows_times_widest_row(self):
        ragged = table([[""] * 50] + [[""]] * 999)  # 1049 supplied, 50000 rendered
        wide_last = table([[""]] * 999 + [[""] * 50])
        self.check(doc(ragged), MISSING)
        self.check(doc(wide_last), MISSING)
        self.check(doc(ragged, table([[""]])), bad("too_much"))
        self.check(doc(table([[""]]), wide_last), bad("too_much"))
        self.check(doc(ragged, ragged), bad("too_much"))
        self.check(doc(*[ragged] * 47), bad("too_much"))  # the review case: 49303 supplied, 2350000 rendered
        self.check(doc(*[table([[""] * 50, [""]])] * 500), MISSING)  # 500 x 100 = 50000
        self.check(doc(table([[""] * 2] + [[""]] * 999), table([[""] * 50] * 961)), bad("too_much"))  # 49051 supplied, 50050 rendered


HOSTILE_VALUES = tuple(v for v in HOSTILE_NUMBERS if v != "1") + (
    StrSub("x"),  # str subclass
    b"x",  # bytes
    [["x"]],  # nested lists
    {"x": 1},  # dict where a list or str is expected
    "x" * 10**6,  # 10**6-char string
)
NON_LIST = tuple(v for v in HOSTILE_VALUES if type(v) is not list)

# XML 1.0 cannot carry these; tab, LF and CR stay allowed
CONTROL = (
    [chr(c) for c in range(0x00, 0x09)]
    + ["\x0b", "\x0c"]
    + [chr(c) for c in range(0x0E, 0x20)]
    + ["\ud800", "\udbff", "\udc00", "\udfff", "￾", "￿"]
)


class HostileInputTests(unittest.TestCase):
    """tests.adversarial corpus in every field: a bad_input refusal, never an exception."""

    def refused(self, value, field=None):
        with lib_missing():
            out = render(value)
        self.assertIsInstance(out, Refused)
        if field is None:
            self.assertTrue(out.reason.startswith("bad_input:"), out)
        else:
            self.assertEqual(out, bad(field))

    def test_hostile_values_in_every_field(self):
        each(self, HOSTILE_VALUES, lambda v: self.refused(v, "doc"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc(title=v), "title"))
        each(self, HOSTILE_VALUES, lambda v: self.refused({"title": "x", "blocks": v}))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc(v)))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc({"type": v, "text": "x"}), "block_type"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc(para(v)), "text"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc(head(v)), "text"))
        each(self, HOSTILE_VALUES + ("1",), lambda v: self.refused(doc(head("x", v)), "level"))
        each(self, NON_LIST, lambda v: self.refused(doc(table(v)), "rows"))
        each(self, NON_LIST, lambda v: self.refused(doc(table([v])), "rows"))
        each(self, HOSTILE_VALUES, lambda v: self.refused(doc(table([[v]])), "cell"))
        each(self, HOSTILE_VALUES[2:] + ("1",), lambda v: self.refused(doc(table([["x"]], header=v)), "header"))

    def test_hostile_text_never_raises(self):
        def check(text):
            with lib_missing():
                self.assertIn(render(doc(para(text))), (MISSING, bad("text")))
                self.assertIn(render(doc(table([[text]]))), (MISSING, bad("cell")))

        each(self, HOSTILE_TEXT, check)

    def test_xml_invalid_control_characters_refused(self):
        def check(ch):
            self.refused(doc(title="T" + ch), "title")
            self.refused(doc(title=ch + "T"), "title")
            self.refused(doc(para("a" + ch)), "text")
            self.refused(doc(head("a" + ch)), "text")
            self.refused(doc(table([["a" + ch]])), "cell")

        each(self, CONTROL, check)

    def test_tab_newline_carriage_return_allowed_in_text(self):
        with lib_missing():
            self.assertEqual(render(doc(para("a\tb\nc\rd"), table([["a\nb"]]))), MISSING)


class MissingLibraryTests(unittest.TestCase):
    """Negative 1: validation first, then require(); the library is imported only past both."""

    def test_valid_input_refused_studio_missing(self):
        for value in (SAMPLE, doc(), doc(para(""))):
            with lib_missing(), mock.patch.dict(sys.modules, {"docx": None}):
                self.assertEqual(render(value), MISSING)

    def test_invalid_input_refused_before_the_probe(self):
        with lib_missing() as find_spec:
            self.assertEqual(render(doc(head("x", 9))), bad("level"))
            find_spec.assert_not_called()
            render(SAMPLE)
            find_spec.assert_called()

    def test_module_imports_without_the_library(self):
        tree = ast.parse(pathlib.Path(studio_docx.__file__).read_text(encoding="utf-8"))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {a.name for n in top for a in n.names} | {n.module for n in top if isinstance(n, ast.ImportFrom)}
        self.assertNotIn("docx", names)


class _Run:
    bold = None


class _Para:
    def __init__(self):
        self.runs = [_Run()]


class _Cell:
    def __init__(self):
        self.value, self.paragraphs = None, [_Para()]

    @property
    def text(self):
        return self.value

    @text.setter
    def text(self, value):
        self.value, self.paragraphs = value, [_Para()]


class _Table:
    def __init__(self, rows, cols):
        self.rows = [types.SimpleNamespace(cells=[_Cell() for _ in range(cols)]) for _ in range(rows)]

    def dump(self):
        return [[[c.text, c.paragraphs[0].runs[0].bold] for c in r.cells] for r in self.rows]


class _Document:
    """Stand-in for python-docx: records the calls and saves them as a zip."""

    def __init__(self):
        self.core_properties = types.SimpleNamespace()
        self.body = []

    def add_heading(self, text, level):
        self.body.append(["heading", text, level])

    def add_paragraph(self, text):
        self.body.append(["paragraph", text])

    def add_table(self, rows, cols):
        self.body.append(_Table(rows, cols))
        return self.body[-1]

    def save(self, stream):
        body = [b.dump() if isinstance(b, _Table) else b for b in self.body]
        props = {k: str(v) for k, v in vars(self.core_properties).items()}
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("body.json", json.dumps(body))
            z.writestr("props.json", json.dumps(props, sort_keys=True))


def fake_library(document=_Document):
    fake = types.ModuleType("docx")
    fake.Document = document
    return mock.patch.dict(sys.modules, {"docx": fake})


def present():
    return mock.patch.object(studio_deps, "require", return_value=None)


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.infolist(), json.loads(z.read("body.json")), json.loads(z.read("props.json"))


class FakeLibraryRenderTests(unittest.TestCase):
    """Rendering, determinism and caps against a stand-in library (the studio extra is optional)."""

    def render(self, value):
        with present(), fake_library():
            return render(value)

    def test_rendering_maps_every_block(self):
        _, body, props = unpack(self.render(SAMPLE))
        self.assertEqual(body[0], ["heading", "Rapor", 0])
        self.assertEqual(body[1:4], [["heading", "Bir", 1], ["heading", "İki", 2], ["heading", "Üç", 3]])
        self.assertEqual(body[4], ["paragraph", "satır a\nsatır b"])
        self.assertEqual(body[5], [
            [["Ad", True], ["Not", True]], [["Ali", None], ["", None]], [["Ayşe", None], ["90", None]]])
        self.assertEqual(body[6], [[["x", None]]])
        self.assertEqual(props["title"], "Rapor")
        self.assertEqual(props["author"], "JARVIS")
        self.assertEqual(props["created"], "2000-01-01 00:00:00+00:00")
        self.assertEqual(props["modified"], "2000-01-01 00:00:00+00:00")

    def test_title_is_stripped(self):
        _, body, props = unpack(self.render(doc(title="  Başlık ")))
        self.assertEqual((body[0][1], props["title"]), ("Başlık", "Başlık"))

    def test_two_renders_byte_identical_across_clock(self):
        with mock.patch("time.time", return_value=1_000_000_000.0):
            first = self.render(SAMPLE)
        with mock.patch("time.time", return_value=1_900_000_000.0):
            second = self.render(SAMPLE)
        self.assertEqual(first, second)
        infos, _, _ = unpack(first)
        self.assertEqual([i.filename for i in infos], ["[Content_Types].xml", "body.json", "props.json"])
        self.assertEqual({i.date_time for i in infos}, {(1980, 1, 1, 0, 0, 0)})

    def test_output_over_cap_refused_too_large(self):
        with mock.patch.object(studio_docx, "MAX_BYTES", 10):
            self.assertEqual(self.render(SAMPLE), Refused("too_large"))
        size = len(self.render(SAMPLE))
        with mock.patch.object(studio_docx, "MAX_BYTES", size):
            self.assertIsInstance(self.render(SAMPLE), bytes)

    def test_real_2_mib_cap_with_the_constant_intact(self):
        self.assertEqual(studio_docx.MAX_BYTES, 2 * 1024 * 1024)

        def blob(size):
            class Big(_Document):
                def save(self, stream):
                    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
                        z.writestr("blob.bin", random.Random(0).randbytes(size))  # incompressible
            return Big

        for size, over in ((2 * 1024 * 1024, True), (2 * 1024 * 1024 - 4096, False)):
            with present(), fake_library(blob(size)):
                result = render(SAMPLE)
            if over:
                self.assertEqual(result, Refused("too_large"))
            else:
                self.assertIsInstance(result, bytes)
                self.assertLessEqual(len(result), studio_docx.MAX_BYTES)

    def test_require_probes_exactly_docx(self):
        with mock.patch.object(studio_deps, "require", return_value=None) as require, fake_library():
            self.assertIsInstance(render(SAMPLE), bytes)
        require.assert_called_once_with("docx")

    def test_caller_lists_snapshotted_before_render(self):
        def source():
            return doc(table([["a", "b"], ["c"]]), para("p"))

        clean = self.render(source())
        value = source()
        rows = value["blocks"][0]["rows"]

        def mutate(kind):
            value["blocks"].append(para("late"))
            value["blocks"][1]["text"] = "changed"
            rows[0][0] = "Z"
            rows[0].extend(["y"] * 60)
            rows[1].clear()
            rows.append(["late"] * 50)
            rows.clear()
            return None

        with mock.patch.object(studio_deps, "require", side_effect=mutate), fake_library():
            self.assertEqual(render(value), clean)

    def test_library_error_refused_render_failed(self):
        class Broken(_Document):
            def add_paragraph(self, text):
                raise ValueError("lxml says no")

        with present(), fake_library(Broken):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))
        with present(), mock.patch.dict(sys.modules, {"docx": None}):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))

    def test_unexpected_validation_error_refused_not_raised(self):
        with mock.patch.object(studio_docx, "_validate", side_effect=RecursionError):
            self.assertEqual(render(SAMPLE), Refused("render_failed"))


def no_file_writes():
    """open() in a write mode, tempfile and os.replace/os.rename all fail while active."""
    real_open = builtins.open

    def guarded(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise AssertionError("file write attempted: %r" % (file,))
        return real_open(file, mode, *args, **kwargs)

    boom = mock.Mock(side_effect=AssertionError("file write attempted"))
    patches = [mock.patch.object(builtins, "open", guarded), mock.patch.object(io, "open", guarded)]
    patches += [mock.patch.object(os, name, boom) for name in ("replace", "rename")]
    patches += [mock.patch.object(tempfile, name, boom) for name in (
        "mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile")]
    return patches


class NoFileWriteTests(unittest.TestCase):
    """Negative 5: render creates no file; it would get render_failed if it tried."""

    def run_guarded(self, *outer):
        patches = list(outer) + no_file_writes()
        for p in patches:
            p.start()
        try:
            return render(SAMPLE)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_fake_library_render_writes_nothing(self):
        self.assertIsInstance(self.run_guarded(present(), fake_library()), bytes)

    def test_installed_or_missing_library_render_writes_nothing(self):
        out = self.run_guarded()
        self.assertTrue(out == MISSING or isinstance(out, bytes), out)

    def test_temp_dir_stays_empty(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TMP": tmp, "TEMP": tmp}):
            with mock.patch.object(tempfile, "tempdir", tmp), present(), fake_library():
                self.assertIsInstance(render(SAMPLE), bytes)
            self.assertEqual(os.listdir(tmp), [])


class RealLibraryTests(unittest.TestCase):
    """Negative 4: with the studio extra installed this is a real python-docx round trip;
    without it (CI, a machine without the extra) the same call must give the studio refusal.
    In-body branch instead of skipUnless: the runner allows only listed skips."""

    def test_round_trip_or_studio_refusal(self):
        out = render(SAMPLE)
        if studio_deps.require("docx") is not None:
            self.assertEqual(out, MISSING)
            return
        import docx

        self.assertIsInstance(out, bytes)
        self.assertEqual(render(SAMPLE), out)
        d = docx.Document(io.BytesIO(out))
        props = d.core_properties
        self.assertEqual((props.title, props.author), ("Rapor", "JARVIS"))
        stamp = datetime.datetime(2000, 1, 1)
        self.assertEqual(props.created.replace(tzinfo=None), stamp)
        self.assertEqual(props.modified.replace(tzinfo=None), stamp)
        paras = [(p.style.name, p.text) for p in d.paragraphs]
        self.assertEqual(paras, [
            ("Title", "Rapor"), ("Heading 1", "Bir"), ("Heading 2", "İki"), ("Heading 3", "Üç"),
            ("Normal", "satır a\nsatır b")])
        first, second = d.tables
        self.assertEqual([[c.text for c in r.cells] for r in first.rows],
                         [["Ad", "Not"], ["Ali", ""], ["Ayşe", "90"]])
        self.assertTrue(all(c.paragraphs[0].runs[0].bold for c in first.rows[0].cells))
        self.assertFalse(any(c.paragraphs[0].runs[0].bold for c in first.rows[1].cells))
        self.assertEqual(second.cell(0, 0).text, "x")
        with zipfile.ZipFile(io.BytesIO(out)) as z:
            for name in z.namelist():
                self.assertNotRegex(name.lower(), "vbaproject|oleobject|embeddings")
                if name.endswith(".rels"):
                    self.assertNotIn(b'TargetMode="External"', z.read(name))


class SourceTests(unittest.TestCase):
    """Negative 6: no subprocess/socket/urllib/requests/http import and no open( call."""

    def test_module_source_has_no_io_escape_hatch(self):
        source = pathlib.Path(studio_docx.__file__).read_text(encoding="utf-8")
        self.assertNotIn("open(", source)
        banned = {"subprocess", "socket", "urllib", "requests", "http"}
        for node in ast.walk(ast.parse(source)):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                self.assertNotIn(name.split(".")[0], banned)


if __name__ == "__main__":
    unittest.main()
