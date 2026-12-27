"""BRAINVIEW1B: the brain's view_attachment tool and its manifest-only image viewer."""

import ast
import base64
import dataclasses
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import attached_text, brain_record, brain_view, dora_screen
from jarvis import brain_tools as bt
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each
from tests import test_docx_read, test_pptx_read
from tests import test_office_zip as office_parts
from tests.test_brain_tools import INIT, Fake, call, line
from tests.test_pdf_read import pdf, show

ROOT = Path(__file__).resolve().parents[1]


def png(width=4, height=3, animated=False, pad=16):
    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    out = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0\0\0\0"
    if animated:
        out += struct.pack(">I", 8) + b"acTL" + b"\0" * 8 + b"\0\0\0\0"
    out += struct.pack(">I", pad) + b"IDAT" + b"\x07" * pad + b"\0\0\0\0"
    return out + b"\0\0\0\0IEND\xaeB`\x82"


def jpeg(width=5, height=6):
    return b"\xff\xd8\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00" + b"\xff\xd9"


class Box:
    """A temp attachment root plus a manifest file outside it."""

    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "att"
        self.root.mkdir()
        self.manifest = self.tmp / "manifest.json"
        self.entries = []

    def add(self, att_id, data, kind="png", rel_path=None, sha=None, size=None):
        rel_path = rel_path or att_id + "." + kind
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.entries.append({"id": att_id, "sha256": sha or hashlib.sha256(data).hexdigest(),
                             "bytes": size or len(data), "kind": kind, "rel_path": rel_path})
        return path

    def write(self, turn="turn-1", raw=None, version=1):
        doc = {"version": version, "turn": turn, "attachments": self.entries}
        self.manifest.write_bytes(raw if raw is not None else json.dumps(doc).encode("utf-8"))

    def viewer(self):
        return brain_view.Viewer(str(self.manifest), str(self.root))


def serve(calls, viewer, hook=None):
    data = line(INIT) + b"".join(line(c) for c in calls)
    out = io.BytesIO()
    session = bt.serve(io.BytesIO(data), out, dataclasses.replace(Fake().tools(), viewer=viewer), hook)
    return [json.loads(r) for r in out.getvalue().split(b"\n")[1:-1]], session


def view(att_id="a", rid=1):
    return call("view_attachment", rid, attachment_id=att_id)


def refused(reply):
    result = reply["result"]
    return result["content"][0]["text"] if result["isError"] else None


class SpyOpen:
    """Wraps builtins.open; remembers every path opened."""

    def __init__(self, case):
        self.paths = []
        real = open

        def spy(path, *a, **k):
            self.paths.append(os.path.realpath(path))
            return real(path, *a, **k)

        patcher = mock.patch("builtins.open", spy)
        patcher.start()
        case.addCleanup(patcher.stop)

    def under(self, root):
        root = os.path.realpath(root)
        return [p for p in self.paths if os.path.commonpath([root, p]) == root]


class ToolTests(unittest.TestCase):
    def test_schema_is_exactly_attachment_id(self):
        self.assertIn("view_attachment", bt.TOOL_NAMES)
        tool = [t for t in bt.tool_list() if t["name"] == "view_attachment"][0]
        schema = tool["inputSchema"]
        self.assertEqual(set(schema["properties"]), {"attachment_id"})
        self.assertEqual(schema["properties"]["attachment_id"]["type"], "string")
        self.assertEqual(schema["required"], ["attachment_id"])
        self.assertIs(schema["additionalProperties"], False)

    def test_png_and_jpeg_come_back_as_image_content(self):
        box = Box(self)
        p, j = png(), jpeg()
        box.add("a", p)
        box.add("b", j, kind="jpeg", rel_path="sub/b.jpg")
        box.write()
        replies, _ = serve([view("a", 1), view("b", 2)], box.viewer())
        self.assertEqual(replies[0]["result"], {"content": [{"type": "image", "data": base64.b64encode(p).decode(),
                                                             "mimeType": "image/png"}], "isError": False})
        self.assertEqual(replies[1]["result"]["content"][0]["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(replies[1]["result"]["content"][0]["data"]), j)

    def test_manifest_reread_every_call(self):
        box = Box(self)
        box.add("a", png())
        box.write()
        viewer = box.viewer()
        box.entries = []
        box.add("b", png(7, 7))
        box.write()
        replies, _ = serve([view("b")], viewer)
        self.assertIsNone(refused(replies[0]))

    def test_image_reply_cap_is_seven_mib_text_cap_unchanged(self):
        box = Box(self)
        big = png(pad=1024 * 1024)  # base64 > the text reply cap
        box.add("a", big)
        box.write()
        replies, _ = serve([view("a")], box.viewer())
        self.assertGreater(len(replies[0]["result"]["content"][0]["data"]), bt.MAX_REPLY_BYTES)
        self.assertEqual(bt.MAX_IMAGE_REPLY_BYTES, 7 * 1024 * 1024)
        self.assertGreater(bt.MAX_IMAGE_REPLY_BYTES, len(base64.b64encode(b"\0" * brain_view.MAX_BYTES)) + 4096)
        text = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "x" * bt.MAX_REPLY_BYTES}]}}
        self.assertNotIn(b"x" * bt.MAX_REPLY_BYTES, bt.encode(text))

    def test_ninth_call_in_a_turn_is_limit_new_turn_resets(self):
        box = Box(self)
        box.add("a", png())
        box.write()
        viewer = box.viewer()
        calls = [view("a", i) for i in range(1, bt.MAX_VIEWS + 2)]
        replies, session = serve(calls, viewer)
        self.assertEqual([refused(r) for r in replies], [None] * bt.MAX_VIEWS + ["refused: limit"])
        box.write(turn="turn-2")
        replies, _ = serve([view("a")], viewer)  # a fresh session; the counter is per session and turn
        self.assertIsNone(refused(replies[0]))

    def test_turn_change_mid_session_gets_a_fresh_budget(self):
        box = Box(self)
        box.add("a", png())
        box.write()
        viewer = box.viewer()
        session = bt.Session(dataclasses.replace(Fake().tools(), viewer=viewer))
        answers = [session.handle_line(line(m)) for m in [INIT] + [view("a", i) for i in range(1, bt.MAX_VIEWS + 2)]]
        self.assertEqual(refused(answers[-1]), "refused: limit")
        box.write(turn="turn-2")
        self.assertIsNone(refused(session.handle_line(line(view("a", 99)))))

    def test_without_paths_every_call_is_no_attachment(self):
        for viewer in (None, brain_view.Viewer(), brain_view.Viewer("relative.json", "att"),
                       brain_view.Viewer("C:/x\x00/m.json", "C:/att")):
            replies, _ = serve([view("a"), view("b", 2)], viewer)
            self.assertEqual([refused(r) for r in replies], ["refused: no_attachment"] * 2)

    def test_record_holds_tool_outcome_digest_never_data_or_rel_path(self):
        box = Box(self)
        data = png()
        box.add("a", data, rel_path="deep/secret-name.png")
        box.write()
        record = box.tmp / "rec.jsonl"
        writer = brain_record.Writer(str(record), clock=lambda: 1.5)
        self.addCleanup(writer.close)
        serve([view("a", 1), view("nope", 2)], box.viewer(), writer)
        writer.close()
        raw = record.read_text(encoding="utf-8")
        records = brain_record.read(str(record))
        self.assertEqual([(r["tool"], r["outcome"], r["reason"], r["target"]) for r in records],
                         [("view_attachment", "ok", "", ""), ("view_attachment", "refused", "unknown_id", "")])
        self.assertTrue(all(r["args_digest"] for r in records))
        b64 = base64.b64encode(data).decode()
        for needle in (b64, b64[:24], "secret-name", "deep/", "nope"):
            self.assertNotIn(needle, raw)


class NegativeTests(unittest.TestCase):
    def setUp(self):
        self.box = Box(self)
        self.data = png()
        self.box.add("a", self.data)
        self.box.write()

    def test_bad_ids_and_args_are_tool_errors_and_open_no_attachment(self):
        spy = SpyOpen(self)
        bad = [view("zzz"), view("../a.png"), view("C:/x/a.png"), view("*"), view("a.png"),
               call("view_attachment", 1, attachment_id=["a"]), call("view_attachment", 1, attachment_id="a", path="a"),
               call("view_attachment", 1), call("view_attachment", 1, attachment_id="a" * 129)]
        for message in bad:
            replies, _ = serve([message], self.box.viewer())
            self.assertTrue(replies[0]["result"]["isError"], message)
        self.assertEqual(spy.under(self.box.root), [])

    def test_id_from_an_earlier_turn_is_unknown(self):
        viewer = self.box.viewer()
        self.box.entries = []
        self.box.add("b", png(9, 9))
        self.box.write(turn="turn-2")
        spy = SpyOpen(self)
        replies, _ = serve([view("a")], viewer)
        self.assertEqual(refused(replies[0]), "refused: unknown_id")
        self.assertEqual(spy.under(self.box.root), [])

    def test_bad_manifests_are_no_attachment(self):
        entry = dict(self.box.entries[0])
        cases = {
            "missing": None,
            "torn": b'{"version": 1, "turn": "t", "attach',
            "version 2": json.dumps({"version": 2, "turn": "t", "attachments": [entry]}).encode(),
            "duplicate ids": json.dumps({"version": 1, "turn": "t", "attachments": [entry, entry]}).encode(),
            "duplicate key": b'{"version": 1, "version": 1, "turn": "t", "attachments": []}',
        }
        for rel in ("/abs/a.png", "C:/a.png", "C:a.png", "a/../a.png", "..", "a\\b.png", "a.png:ads", "PROGRA~1/a.png",
                    "a.png.", "", "a//b.png", " a.png"):
            cases["rel " + rel] = json.dumps({"version": 1, "turn": "t", "attachments": [dict(entry, rel_path=rel)]}).encode()
        for name, raw in cases.items():
            with self.subTest(name=name):
                if raw is None:
                    self.box.manifest.unlink(missing_ok=True)
                else:
                    self.box.write(raw=raw)
                replies, _ = serve([view("a")], self.box.viewer())
                self.assertEqual(refused(replies[0]), "refused: no_attachment")

    def check(self, data, kind="png", expect=None, **entry):
        self.box.entries = []
        self.box.add("x", data, kind=kind, **entry)
        self.box.write()
        replies, _ = serve([view("x")], self.box.viewer())
        self.assertEqual(refused(replies[0]), "refused: " + expect)

    def test_content_checks_refuse(self):
        self.check(png(), sha="0" * 64, expect="sha_mismatch")
        self.check(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n", expect="unsupported")
        self.check(png(animated=True), expect="animated")
        self.check(png(9000, 10), expect="too_big")
        self.check(png(10, 8001), expect="too_big")
        self.check(jpeg(), kind="png", expect="kind_mismatch")

    def test_file_grown_over_the_cap_refused(self):
        path = self.box.add("g", png())
        self.box.write()
        os.truncate(path, brain_view.MAX_BYTES + 10)  # sparse growth after the manifest was written
        replies, _ = serve([view("g")], self.box.viewer())
        self.assertEqual(refused(replies[0]), "refused: too_large")

    def test_link_to_a_db_stand_in_refused(self):
        secret = self.box.tmp / "secret"
        secret.mkdir()
        stand_in = secret / "jarvis.db"
        stand_in.write_bytes(self.data)  # a valid image, so only the link check can refuse it
        sha = hashlib.sha256(self.data).hexdigest()
        made = []
        try:
            os.symlink(stand_in, self.box.root / "l.png")
            made.append({"id": "l", "sha256": sha, "bytes": len(self.data), "kind": "png", "rel_path": "l.png"})
        except OSError as exc:
            print("symlink not created (%s); trying a junction" % type(exc).__name__)
        try:
            import _winapi
            _winapi.CreateJunction(str(secret), str(self.box.root / "j"))
            made.append({"id": "j", "sha256": sha, "bytes": len(self.data), "kind": "png", "rel_path": "j/jarvis.db"})
        except (ImportError, AttributeError, OSError) as exc:
            print("junction not created (%s)" % type(exc).__name__)
        if not made:
            print("no link could be created on this OS; link refusal unproven here")
            return
        self.box.entries = made
        self.box.write()
        spy = SpyOpen(self)
        for entry in made:
            replies, _ = serve([view(entry["id"])], self.box.viewer())
            self.assertEqual(refused(replies[0]), "refused: unsafe_path")
        self.assertNotIn(os.path.realpath(stand_in), spy.paths)


class ViewerTests(unittest.TestCase):
    def test_turn_changed_between_turn_and_view(self):
        box = Box(self)
        box.add("a", png())
        box.write()
        viewer = box.viewer()
        self.assertEqual(viewer.turn(), "turn-1")
        box.write(turn="turn-2")
        self.assertEqual(viewer.view("a", "turn-1"), brain_view.Refused("turn_changed"))

    def test_hostile_input_never_raises(self):
        box = Box(self)
        box.add("a", png())
        box.write()
        viewer = box.viewer()
        values = list(HOSTILE_TEXT) + list(HOSTILE_PATH_PARTS) + [None, 3, b"a", ["a"], {"a": 1}]
        each(self, values, lambda v: self.assertIsInstance(viewer.view(v, "turn-1"), brain_view.Refused))
        raws = [t.encode("utf-8", "surrogatepass") for t in HOSTILE_JSON] + [deep_json().encode(), b"\xff\xfe", b""]
        each(self, raws, lambda raw: self.assertIsNone(brain_view.parse_manifest(raw)))
        for raw in raws:
            box.write(raw=raw)
            self.assertEqual(viewer.turn(), brain_view.Refused("no_attachment"))
        self.assertIsNone(brain_view.parse_manifest("not bytes"))


class XlsxTests(unittest.TestCase):
    """XLSXSRC1: read_xlsx gives this turn's attached .xlsx and nothing else; view never shows one."""

    DATA = b"PK\x03\x04 not a real workbook, only bytes"

    def setUp(self):
        self.box = Box(self)
        self.path = self.box.add("x", self.DATA, kind="xlsx")
        self.box.write()

    def reason(self, att_id="x", turn="turn-1"):
        out = self.box.viewer().read_xlsx(att_id, turn)
        self.assertIsInstance(out, brain_view.Refused)
        return out.reason

    def test_xlsx_from_another_turn_refused(self):
        self.assertEqual(self.box.viewer().read_xlsx("x", "turn-1"), self.DATA)
        spy = SpyOpen(self)
        self.assertEqual(self.reason(turn="turn-0"), "turn_changed")
        self.box.entries = []
        self.box.add("y", self.DATA + b"2", kind="xlsx")
        spy.paths.clear()
        self.box.write(turn="turn-2")
        self.assertEqual(self.reason(), "turn_changed")
        self.assertEqual(self.reason(turn="turn-2"), "unknown_id")  # the file is still on the disk
        self.assertEqual(spy.under(self.box.root), [])

    def test_xlsx_hash_mismatch_refused(self):
        self.path.write_bytes(self.DATA[:-1] + b"X")  # same length, other content
        self.assertEqual(self.reason(), "sha_mismatch")

    def test_xlsx_size_mismatch_refused(self):
        self.box.entries[0]["bytes"] += 1
        self.box.write()
        self.assertEqual(self.reason(), "size_mismatch")

    def test_xlsx_over_cap_refused(self):
        os.truncate(self.path, brain_view.MAX_BYTES + 1)  # sparse growth after the manifest was written
        self.assertEqual(self.reason(), "too_large")
        self.box.entries[0]["bytes"] = brain_view.MAX_BYTES + 1
        self.box.write()
        self.assertEqual(self.reason(), "no_attachment")  # such an entry makes no valid manifest

    def test_path_outside_root_refused(self):
        outside = self.box.tmp / "out"
        outside.mkdir()
        (outside / "o.xlsx").write_bytes(self.DATA)
        for free in ("../out/o.xlsx", str(outside / "o.xlsx"), "x.xlsx"):  # a path is no id
            self.assertEqual(self.reason(free), "unknown_id")
        entry = self.box.entries[0]
        for rel in ("../out/o.xlsx", (outside / "o.xlsx").as_posix(), "..\\out\\o.xlsx"):
            self.box.entries = [dict(entry, rel_path=rel)]
            self.box.write()
            self.assertEqual(self.reason(), "no_attachment")
        try:
            import _winapi
            _winapi.CreateJunction(str(outside), str(self.box.root / "j"))
        except (ImportError, AttributeError, OSError):
            try:
                os.symlink(outside, self.box.root / "j", target_is_directory=True)
            except OSError as exc:
                print("no link could be created (%s); link refusal unproven here" % type(exc).__name__)
                return
        self.box.entries = [dict(entry, rel_path="j/o.xlsx")]
        self.box.write()
        spy = SpyOpen(self)
        self.assertEqual(self.reason(), "unsafe_path")
        self.assertNotIn(os.path.realpath(outside / "o.xlsx"), spy.paths)

    def test_xlsx_is_not_viewable_as_image(self):
        self.box.add("p", png(), kind="xlsx")  # real image bytes under an xlsx entry
        self.box.write()
        spy = SpyOpen(self)
        replies, _ = serve([view("x", 1), view("p", 2)], self.box.viewer())
        self.assertEqual([refused(r) for r in replies], ["refused: unsupported"] * 2)
        self.assertEqual(spy.under(self.box.root), [])
        self.assertNotIn("xlsx", brain_view.KINDS)

    def test_xlsx_only_turn_says_no_attachment(self):
        viewer = self.box.viewer()
        for odd in ("img1", "", None, 5, ["x"]):
            with self.subTest(id=odd):
                self.assertEqual(viewer.view(odd, "turn-1"), brain_view.Refused("no_attachment"))
        self.assertEqual(viewer.view("img1", "turn-0"), brain_view.Refused("turn_changed"))
        self.assertEqual(viewer.view("x", "turn-1"), brain_view.Refused("unsupported"))  # known, but no image
        self.assertEqual(self.reason("img1"), "unknown_id")  # read_xlsx: there is a workbook, not this one
        self.box.add("p", png())
        self.box.write()
        self.assertEqual(viewer.view("img1", "turn-1"), brain_view.Refused("unknown_id"))  # there is an image

    def test_image_is_not_readable_as_xlsx(self):
        self.box.add("p", png())
        self.box.write()
        spy = SpyOpen(self)
        self.assertEqual(self.reason("p"), "unsupported")
        self.assertEqual(spy.under(self.box.root), [])

    def test_other_kinds_make_no_valid_manifest(self):
        for kind in ("xlsm", "xls", "XLSX", "xlsx ", "csv", "docm", "pptm", "dotx", "doc", "ppt", "PDF", "pdf ", ".docx",
                     "", None, 5, ["xlsx"], {"xlsx": 1}):
            with self.subTest(kind=kind):
                self.box.entries[0]["kind"] = kind
                self.box.write()
                self.assertEqual(self.reason(), "no_attachment")

    def test_read_xlsx_never_raises(self):
        viewer = self.box.viewer()
        values = list(HOSTILE_TEXT) + list(HOSTILE_PATH_PARTS) + [None, 3, b"x", ["x"], {"x": 1}]
        each(self, values, lambda v: self.assertIsInstance(viewer.read_xlsx(v, "turn-1"), brain_view.Refused))
        each(self, values, lambda v: self.assertEqual(viewer.read_xlsx("x", v), brain_view.Refused("turn_changed")))
        self.assertEqual(brain_view.Viewer().read_xlsx("x", "turn-1"), brain_view.Refused("no_attachment"))
        self.path.unlink()
        self.assertEqual(self.reason(), "unreadable")


def office(kind, *lines):
    """A small .docx or .pptx that passes the gate and shows these lines."""
    if kind == "docx":
        body = f"<w:document {test_docx_read.SPACES}><w:body>{''.join(map(test_docx_read.para, lines))}</w:body></w:document>"
        return office_parts.pack(*office_parts.parts(body=body.encode()))
    main = office_parts.types(main=office_parts.PPTX, part="/ppt/presentation.xml")
    root = office_parts.rels(office_parts.rel("officeDocument", "ppt/presentation.xml"))
    return office_parts.pack(
        office_parts.member("[Content_Types].xml", main), office_parts.member("_rels/.rels", root),
        office_parts.member("ppt/presentation.xml"),
        *(office_parts.member(f"ppt/slides/slide{n}.xml", f"<s>{text}</s>".encode()) for n, text in enumerate(lines, 1)))


def load_docx(stream):
    """Stand-in for docx.Document: only what the reader looks at."""
    with zipfile.ZipFile(stream) as box:
        body = box.read("word/document.xml").decode().split("<w:body>")[1].split("</w:body>")[0]
    return test_docx_read.document(body)


def load_pptx(stream):
    """Stand-in for pptx.Presentation: one slide with a title for each slide part."""
    with zipfile.ZipFile(stream) as box:
        texts = [box.read(name).decode()[3:-4] for name in box.namelist() if name.startswith("ppt/slides/")]
    return test_pptx_read.deck(*(test_pptx_read.Slide(test_pptx_read.title(text)) for text in texts))


LIBRARIES = {"docx": SimpleNamespace(Document=load_docx), "pptx": SimpleNamespace(Presentation=load_pptx)}


class Honey:
    def __init__(self, *tokens):
        self.tokens, self.asked = tokens, []

    def hit(self, text):
        self.asked.append(text)
        return any(t in text for t in self.tokens)


class DocumentTests(unittest.TestCase):
    """OFFICESRC1: read_text gives the text of this turn's attached Word, PDF or PowerPoint file only."""

    def setUp(self):
        self.box = Box(self)
        patcher = mock.patch.dict(sys.modules, LIBRARIES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, kind, *lines, data=None, att_id="d", rel_path=None):
        data = data or (pdf(*(show(t.encode()) for t in lines)) if kind == "pdf" else office(kind, *lines))
        path = self.box.add(att_id, data, kind=kind, rel_path=rel_path)
        self.box.write()
        return path

    def get(self, att_id="d", turn="turn-1", honey=None):
        return self.box.viewer().read_text(att_id, turn, honey)

    def reason(self, *args, **kwargs):
        out = self.get(*args, **kwargs)
        self.assertIsInstance(out, brain_view.Refused, str(out)[:80])
        return out.reason

    def test_file_of_an_older_message_refused(self):
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.box.entries = []
                self.put(kind, "Old text", att_id="old")
                self.box.entries = []
                self.box.add("new", b"other", kind=kind)
                self.box.write(turn="turn-2")
                spy = SpyOpen(self)
                self.assertEqual(self.reason("old"), "turn_changed")
                self.assertEqual(self.reason("old", "turn-2"), "unknown_id")  # still on the disk
                self.assertEqual(spy.under(self.box.root), [])

    def test_changed_file_refused(self):
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.box.entries = []
                path = self.put(kind, "Text")
                data = path.read_bytes()
                path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))  # same length
                self.assertEqual(self.reason(), "sha_mismatch")

    def test_size_mismatch_refused(self):
        self.put("docx", "Text")
        self.box.entries[0]["bytes"] += 1
        self.box.write()
        self.assertEqual(self.reason(), "size_mismatch")

    def test_gate_refusal_gives_no_text(self):
        secret = "gate line that nobody may see"
        for kind, data, reason in (("docx", office("docx", secret) + b"tail", "not_office:zip"),
                                   ("pptx", b"front" + office("pptx", secret), "not_office:zip"),
                                   ("docx", office("pptx", secret), None), ("pptx", office("docx", secret), None),
                                   ("pdf", office("docx", secret), None), ("docx", pdf(show(secret.encode())), None)):
            with self.subTest(kind=kind, reason=reason):
                self.box.entries = []
                self.put(kind, data=data)
                got = self.reason()
                self.assertNotIn("gate line", got)
                self.assertNotEqual(got, "unreadable")
                if reason:
                    self.assertEqual(got, reason)

    def test_dora_text_in_a_file_refused(self):
        word = dora_screen.load_deny()[2][0][0]
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.box.entries = []
                self.put(kind, "First", "About " + word)
                self.assertTrue(self.reason().startswith("screen:"))

    def test_bait_in_a_file_caught(self):
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.box.entries = []
                self.put(kind, "Hello", "bait77")
                self.assertEqual(self.reason(honey=Honey("bait77")), "security_stop")
                self.assertIsInstance(self.get(honey=Honey("other")), brain_view.Document)

    def test_bait_after_the_cut_and_failing_matcher_caught(self):
        self.put("docx", "start", "x" * 200, "bait77")
        with mock.patch.object(brain_view, "MAX_TEXT", 50):
            self.assertNotIn("bait77", self.get().text)
            self.assertEqual(self.reason(honey=Honey("bait77")), "security_stop")
        for broken in (object(), mock.Mock(hit=mock.Mock(side_effect=ValueError)), mock.Mock(hit=lambda _t: None)):
            self.assertEqual(self.reason(honey=broken), "security_stop")

    def test_text_over_the_cap_cut_and_said_so(self):
        self.put("docx", "y" * (brain_view.MAX_TEXT + 500))
        whole = attached_text.read(self.box.root.joinpath("d.docx").read_bytes(), "docx", "", "").text
        got = self.get()
        self.assertEqual(got.notice, f"Metin uzun: {len(whole)} karakterin yalnız ilk {brain_view.MAX_TEXT} karakteri burada.")
        self.assertEqual(got.text, got.notice + "\n\n" + whole[:brain_view.MAX_TEXT])
        self.assertLess(len(got.text), bt.CONTENT_CAP)

    def test_text_of_all_three_kinds_returned(self):
        for kind in brain_view.DOC_KINDS:
            with self.subTest(kind=kind):
                self.box.entries = []
                self.put(kind, "First line", "Second line")
                got = self.get()
                self.assertIsInstance(got, brain_view.Document, str(got)[:80])
                self.assertLess(got.text.index("First line"), got.text.index("Second line"))
                self.assertEqual(got.notice, "")

    def test_missing_library_refused(self):
        for kind in ("docx", "pptx"):
            with self.subTest(kind=kind), mock.patch.dict(sys.modules, {kind: None}):
                self.box.entries = []
                self.put(kind, "Text")
                self.assertEqual(self.reason(), "library_missing")

    def test_unread_parts_of_a_pdf_are_said_to_the_user_and_the_model(self):
        note = b"/Contents 5 0 R/Annots[<</Subtype/Text/Contents(Salih)>>]"
        self.put("pdf", data=pdf(show(b"Shown"), b"", swap=(b"/Contents 5 0 R", note)))
        got = self.get()
        self.assertEqual(got.notice, "Bu PDF'te yorum ya da form alanı var, onları okumadım. "
                                     "Bu PDF'in 2 sayfasının 1 tanesinde okunur metin yok (sayfa 2).")
        self.assertTrue(got.text.startswith(got.notice + "\n\n[sayfa 1]\nShown"))

    def test_other_kinds_and_readers_stay_apart(self):
        self.box.add("p", png())
        self.box.add("x", b"PK", kind="xlsx")
        for kind in brain_view.DOC_KINDS:
            self.put(kind, data=png(), att_id=kind)
        spy, viewer = SpyOpen(self), self.box.viewer()
        for att_id in ("p", "x"):
            self.assertEqual(self.reason(att_id), "unsupported")
        for kind in brain_view.DOC_KINDS:
            self.assertEqual(viewer.view(kind, "turn-1"), brain_view.Refused("unsupported"))
            self.assertEqual(viewer.read_xlsx(kind, "turn-1"), brain_view.Refused("unsupported"))
        self.assertEqual(spy.under(self.box.root), [])

    def test_file_reached_through_a_link_refused(self):
        self.put("docx", "Text")
        link = self.box.tmp / "j"
        try:
            import _winapi
            _winapi.CreateJunction(str(self.box.root), str(link))
        except (ImportError, AttributeError):
            os.symlink(self.box.root, link, target_is_directory=True)
        spy = SpyOpen(self)
        viewer = brain_view.Viewer(str(self.box.manifest), str(link))  # a link above the attachment root
        self.assertEqual(viewer.read_text("d", "turn-1", None), brain_view.Refused("unsafe_path"))
        self.assertEqual(spy.under(self.box.root), [])

    def test_read_text_never_raises(self):
        path = self.put("docx", "Text")
        viewer = self.box.viewer()
        values = list(HOSTILE_TEXT) + list(HOSTILE_PATH_PARTS) + [None, 3, b"x", ["x"], {"x": 1}]
        each(self, values, lambda v: self.assertIsInstance(viewer.read_text(v, "turn-1", None), brain_view.Refused))
        each(self, values, lambda v: self.assertEqual(viewer.read_text("d", v, None), brain_view.Refused("turn_changed")))
        self.assertEqual(brain_view.Viewer().read_text("d", "turn-1", None), brain_view.Refused("no_attachment"))
        with mock.patch.object(attached_text, "read", side_effect=RuntimeError):
            self.assertEqual(self.reason(), "unreadable")
        path.unlink()
        self.assertEqual(self.reason(), "unsafe_path")


class StaticTests(unittest.TestCase):
    SOURCE = (ROOT / "jarvis" / "brain_view.py").read_text(encoding="utf-8")

    def test_no_write_and_read_only_opens(self):
        tree = ast.parse(self.SOURCE)
        banned = {"write", "write_text", "write_bytes", "writelines", "unlink", "remove", "rename", "replace",
                  "mkdir", "makedirs", "rmdir", "truncate", "symlink", "system", "popen"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                self.assertNotIn(name, banned)
                if name == "open":
                    self.assertEqual(ast.literal_eval(node.args[1]), "rb")

    def test_imports_no_path_policy_session_or_network(self):
        mods = set()
        for node in ast.walk(ast.parse(self.SOURCE)):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {node.module} | {node.module + "." + a.name for a in node.names}
        self.assertEqual(mods, {"base64", "hashlib", "json", "os", "re", "stat", "dataclasses",
                                "dataclasses.dataclass", "jarvis", "jarvis.image_header",
                                "jarvis.attached_text"})
        for word in ("brain" + "_fs", "brain" + "_tools", "environ", "getenv", "subprocess", "socket", "def heartbeat"):
            self.assertNotIn(word, self.SOURCE)


if __name__ == "__main__":
    unittest.main()
