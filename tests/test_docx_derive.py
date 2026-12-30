"""DOCXDERIVE1: Word bytes and edit steps to checked new bytes.

The library is played by a small stand-in that reads and writes real ZIP bytes, so the gate, the editor and the
check all run for real. RealLibraryTests does the same with python-docx where it is installed.
"""

import builtins
import hashlib
import importlib.util
import io
import sys
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

from jarvis import docx_edit, docx_verify, office_zip
from jarvis.docx_derive import CHECKED, Derived, Refused, derive_docx
from tests.test_docx_verify import SPACE, Builder, Element, add, cell, delete, par, replace, table
from tests.test_office_zip import member, pack, rel, rels, types

W = "{" + SPACE + "}"
MAIN = "word/document.xml"
STYLES = "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"
RAW_TEXT = ElementTree.Element.text.__get__


def source(*body, extra=()):
    """A Word file with a styles part, and a picture that only the links of the document lead to."""
    text = f'<w:document xmlns:w="{SPACE}"><w:body>{"".join(body)}<w:sectPr/></w:body></w:document>'
    return pack(
        member("[Content_Types].xml", types(f'<Override PartName="/word/styles.xml" ContentType="{STYLES}"/>')),
        member("_rels/.rels", rels(rel("officeDocument", MAIN))),
        member(MAIN, text.encode()),
        member("word/_rels/document.xml.rels",
               rels(rel("styles", "styles.xml"), rel("image", "media/image1.png", ident="rId2"))),
        member("word/styles.xml", f'<w:styles xmlns:w="{SPACE}"/>'.encode()),
        member("word/media/image1.png", b"\x89PNG"),
        *extra,
    )


GOOD = source(par("old text"), par("A"), table([par("x"), par("y")]))
STEPS = [replace(), add(), cell(at=(1, 1, 2))]


class Node(Element):
    """An element that makes and copies elements of its own class, as those of python-docx do."""

    def makeelement(self, tag, attrib):
        return Node(tag, attrib)

    def __deepcopy__(self, memo):
        return twin(self, Node)


def twin(node, kind):
    new = kind(node.tag, dict(node.attrib))
    new.text, new.tail = RAW_TEXT(node), node.tail
    if kind is Node:
        new.nsmap = node.nsmap
    new.extend([twin(child, kind) for child in node])
    return new


class FakeDocument:
    """What docx.Document gives, as far as the editor and the check look at it."""

    def __init__(self, stream):
        with zipfile.ZipFile(stream) as box:
            self.files = {name: box.read(name) for name in box.namelist()}
        parser = ElementTree.XMLParser(target=Builder())
        self.element = twin(ElementTree.fromstring(self.files[MAIN], parser), Node)
        self.element.body = self.element.find(W + "body")
        self.part = SimpleNamespace(partname="/" + MAIN, content_type="main", rels={}, part_related_by=self.related)
        others = [SimpleNamespace(partname="/" + name, content_type="part", blob=blob, rels={})
                  for name, blob in self.files.items() if self.loaded(name)]
        self.part.package = SimpleNamespace(rels={}, iter_parts=lambda: [self.part, *others])

    @staticmethod
    def loaded(name):
        """The library follows links; the part "word/orphan.xml" of these tests has none."""
        return name not in (MAIN, "[Content_Types].xml", "word/orphan.xml") and not name.endswith(".rels")

    def related(self, kind):
        return SimpleNamespace(element=ElementTree.fromstring(self.files["word/styles.xml"]))

    def save(self, stream):
        self.files[MAIN] = ElementTree.tostring(twin(self.element, ElementTree.Element))
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as box:
            for name, blob in self.files.items():
                if name != "word/orphan.xml":
                    box.writestr(name, blob)


def library(document=FakeDocument):
    return mock.patch.dict(sys.modules, {"docx": SimpleNamespace(Document=document)})


def texts(data):
    root = ElementTree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read(MAIN))
    return ["".join(node.text or "" for node in p.iter(W + "t")) for p in root.iter(W + "p")]


class RefusalTests(unittest.TestCase):
    def refused(self, reason, data=GOOD, steps=STEPS, document=FakeDocument):
        with library(document):
            self.assertEqual(derive_docx(data, steps), Refused(reason))

    def test_gate_refusal_stops_before_the_library_loads(self):
        real, asked = builtins.__import__, []

        def watch(name, *args, **kwargs):
            asked.append(name)
            return real(name, *args, **kwargs)

        document = mock.Mock(side_effect=AssertionError("opened"))
        with library(document), mock.patch.object(builtins, "__import__", watch):
            self.assertEqual(derive_docx(b"PK\x03\x04 no archive", STEPS), Refused("not_office:zip"))
            self.assertNotIn("docx", asked)
            derive_docx(GOOD, STEPS)
            self.assertIn("docx", asked)  # the watch does see the import

    def test_over_the_size_cap_refused(self):
        document = mock.Mock(side_effect=AssertionError("opened"))
        with mock.patch.object(office_zip, "MAX_INPUT", len(GOOD) - 1):
            self.refused("too_large", document=document)
        document.assert_not_called()

    def test_result_over_the_size_cap_refused(self):
        class Grows(FakeDocument):
            def save(self, stream):
                super().save(stream)
                stream.write(bytes(len(GOOD)))

        with mock.patch.object(office_zip, "MAX_INPUT", len(GOOD) + 1):
            self.refused("result:too_large", document=Grows)

    def test_odd_data_refused(self):
        for odd in (None, "text", 7, bytearray(GOOD), memoryview(GOOD), io.BytesIO(GOOD), [GOOD]):
            with self.subTest(type(odd).__name__):
                self.refused("bad_input:data", odd)

    def test_library_missing(self):
        with mock.patch.dict(sys.modules, {"docx": None}):
            self.assertEqual(derive_docx(GOOD, STEPS), Refused("library_missing"))

    def test_load_failed(self):
        self.refused("load_failed", document=mock.Mock(side_effect=KeyError("secret text")))

    def test_refused_step_gives_its_reason_and_no_bytes(self):
        with mock.patch.object(FakeDocument, "save", side_effect=AssertionError("written")) as save:
            self.refused("target_missing", steps=[replace(), replace("not there")])
            for odd in (None, {}, "x", 5, iter(STEPS)):
                with self.subTest(odd):
                    self.refused("bad_input:steps", steps=odd)
        save.assert_not_called()

    def test_lost_part_refused(self):
        self.refused("not_editable:lost", source(par("old"), extra=[member("word/orphan.xml")]), [replace()])

    def test_lost_list_of_links_refused(self):
        class Drops(FakeDocument):
            """Leaves out the links of a part that is not in the file, as the library does."""

            def save(self, stream):
                self.files = {name: blob for name, blob in self.files.items() if "ghost" not in name}
                super().save(stream)

        for name in ("word/_rels/ghost.xml.rels", "_rels/ghost.xml.rels", "word/_rels/ghost.xml.RELS"):
            for count in (1, 3):
                rows = [rel("image", "media/image1.png", ident=f"rId{i}") for i in range(count)]
                with self.subTest(name, count=count):
                    given = source(par("old"), extra=[member(name, rels(*rows))])
                    self.assertEqual(office_zip.check(given, "a.docx"), "docx")
                    self.refused("not_editable:lost", given, [replace()], Drops)

    def test_lost_row_of_a_kept_list_refused(self):
        ghost = "word/_rels/ghost.xml.rels"
        first, second = rel("image", "media/image1.png"), rel("image", "media/image1.png", ident="rId2")
        given = source(par("old"), extra=[member(ghost, rels(first, second))])
        renamed = rel("image", "media/image1.png", ident="rid2")
        for what, left in {"all": rels(), "one": rels(first), "renamed": rels(first, renamed)}.items():
            class Thins(FakeDocument):
                kept = left

                def save(self, stream):
                    self.files[ghost] = self.kept
                    super().save(stream)

            with self.subTest(what):
                self.refused("not_editable:lost", given, [replace()], Thins)

    def test_rels_outside_rels_folder_is_checked(self):
        class Drops(FakeDocument):
            def save(self, stream):
                self.files = {name: blob for name, blob in self.files.items() if "ghost" not in name}
                super().save(stream)

        for name in ("word/ghost.rels", "word/other/ghost.xml.rels", "ghost.RELS", "word/x_rels/ghost.xml.rels"):
            for rows in ([], [rel("image", "media/image1.png")]):
                with self.subTest(name, rows=len(rows)):
                    given = source(par("old"), extra=[member(name, rels(*rows))])
                    self.assertEqual(office_zip.check(given, "a.docx"), "docx")
                    self.refused("not_editable:lost", given, [replace()], Drops)
                    with library():  # kept: nothing is lost
                        self.assertEqual(derive_docx(given, [replace()]).state, CHECKED)

    def test_changed_link_target_is_refused(self):
        before = rel("image", "media/image1.png")
        changes = {
            "target": rel("image", "styles.xml"),
            "same name in another folder": rel("image", "image1.png"),
            "type": rel("styles", "media/image1.png"),
        }
        ghost = "word/_rels/ghost.xml.rels"  # the library loads no part for it, so only this check sees a change
        for what, after in changes.items():
            class Turns(FakeDocument):
                row = after

                def save(self, stream):
                    self.files[ghost] = rels(self.row)
                    super().save(stream)

            with self.subTest(what):
                data = source(par("old"), extra=[member(ghost, rels(before)), member("word/image1.png")])
                self.assertEqual(office_zip.check(data, "a.docx"), "docx")
                self.refused("not_editable:lost", data, [replace()], Turns)

    def test_folded_part_is_not_called_checked(self):
        """Folding makes each of these the name of the part, but it names a folder or another part."""
        for target in ("styles.xml/", "styles.xml/.", "styles.xml/x/..", "/word//styles.xml", "media//../styles.xml"):
            class Turns(FakeDocument):
                row = rel("styles", target)

                def save(self, stream):
                    self.files["word/_rels/document.xml.rels"] = rels(self.row, rel("image", "media/image1.png", ident="rId2"))
                    super().save(stream)

            with self.subTest(target):
                self.refused("not_editable:lost", GOOD, STEPS, Turns)

    def test_same_inside_target_written_in_another_way_is_kept(self):
        class Respells(FakeDocument):
            def save(self, stream):
                self.files["word/_rels/document.xml.rels"] = rels(
                    rel("styles", "/word/styles.xml"), rel("image", "../word/./media/image1.png", ident="rId2"))
                super().save(stream)

        with library(Respells):
            self.assertEqual(derive_docx(GOOD, STEPS).state, CHECKED)

    def test_repeated_id_refused_before_the_library_opens_the_file(self):
        image = rel("image", "media/image1.png")
        repeats = {
            "same row twice": [image, image],
            "other target": [image, rel("image", "styles.xml")],
            "other type": [image, rel("styles", "media/image1.png")],
            "not side by side": [image, rel("image", "styles.xml", ident="rId2"), image],
            "written as a reference": [image, rel("image", "styles.xml", ident="rId&#49;")],
        }
        document = mock.Mock(side_effect=AssertionError("opened"))
        for what, rows in repeats.items():
            for name in ("word/_rels/styles.xml.rels", "word/_rels/ghost.xml.rels", "word/_rels/styles.xml.RELS"):
                with self.subTest(what, name=name):
                    given = source(par("old"), extra=[member(name, rels(*rows))])
                    self.assertEqual(office_zip.check(given, "a.docx"), "docx")  # the gate lets a repeated Id through
                    self.refused("duplicate", given, [replace()], document)
        with mock.patch.dict(sys.modules, {"docx": None}):
            self.assertEqual(derive_docx(given, [replace()]), Refused("duplicate"))  # not even imported
        document.assert_not_called()

    def test_repeated_id_in_the_result_refused(self):
        class Doubles(FakeDocument):
            def save(self, stream):
                row = rel("image", "media/image1.png", ident="rId2")
                self.files["word/_rels/document.xml.rels"] = rels(rel("styles", "styles.xml"), row, row)
                super().save(stream)

        self.refused("result:duplicate", document=Doubles)

    def test_repeated_id_with_another_target_in_the_result_refused(self):
        class Doubles(FakeDocument):
            def save(self, stream):
                self.files["word/_rels/document.xml.rels"] = rels(
                    rel("styles", "styles.xml"), rel("image", "media/image1.png", ident="rId2"),
                    rel("image", "styles.xml", ident="rId2"))
                super().save(stream)

        self.refused("result:duplicate", document=Doubles)

    def test_failed_check_returns_no_bytes(self):
        class Meddles(FakeDocument):
            def save(self, stream):
                self.element.body.remove(self.element.body.find(W + "tbl"))
                super().save(stream)

        self.refused("check_failed", document=Meddles)

    def test_changed_other_part_returns_no_bytes(self):
        class Meddles(FakeDocument):
            def save(self, stream):
                self.files["word/media/image1.png"] = b"\x89PNX"
                super().save(stream)

        self.refused("check_failed", document=Meddles)

    def test_not_checked_returns_no_bytes(self):
        with mock.patch.object(docx_verify, "compare_docs", return_value=docx_verify.Refused("unverifiable:result")):
            self.refused("unverifiable:result")

    def test_only_a_match_counts(self):
        for odd in (None, True, "", "matched"):
            with self.subTest(odd), mock.patch.object(docx_verify, "compare_docs", return_value=odd):
                self.refused("check_failed")

    def test_unexpected_error_is_a_refusal(self):
        for error in (RuntimeError("secret text"), MemoryError(), RecursionError()):
            with self.subTest(type(error).__name__), mock.patch.object(FakeDocument, "save", side_effect=error):
                self.refused("edit_failed")


class EditTests(unittest.TestCase):
    def test_good_edit_returns_bytes_and_checked(self):
        with library():
            made = derive_docx(GOOD, STEPS)
        self.assertIsInstance(made, Derived)
        self.assertIs(type(made.data), bytes)
        self.assertEqual((made.state, CHECKED), ("checked", "checked"))
        self.assertEqual(texts(made.data), ["new text", "A", "new", "x", "new"])
        self.assertEqual(office_zip.check(made.data, "a.docx"), "docx")
        self.assertNotIn("PK", repr(made))

    def test_input_bytes_unchanged(self):
        before, steps = hashlib.sha256(GOOD).hexdigest(), [dict(step) for step in STEPS]
        with library():
            made = derive_docx(GOOD, STEPS)
            derive_docx(GOOD, [replace("not there")])
        self.assertEqual(hashlib.sha256(GOOD).hexdigest(), before)
        self.assertNotEqual(hashlib.sha256(made.data).hexdigest(), before)
        self.assertEqual(STEPS, steps)

    def test_both_documents_are_loaded_anew_for_the_check(self):
        edited, compared = [], []

        def edit(document, steps):
            edited.append(document)
            return docx_edit.Edited(1)

        def compare(original, steps, result):
            compared.extend((original, result))
            return docx_verify.MATCH

        with library(), mock.patch.object(docx_edit, "apply_steps", edit), \
                mock.patch.object(docx_verify, "compare_docs", compare):
            self.assertIsInstance(derive_docx(GOOD, STEPS), Derived)
        self.assertEqual(len({id(one) for one in edited + compared}), 3)

    def test_long_document(self):
        lines = [par(f"Paragraph {i}. " + "Some words of a usual length stand here. " * 8) for i in range(400)]
        with library():
            made = derive_docx(source(*lines, par("old"), par("A")), [replace(), delete()])
        self.assertIsInstance(made, Derived)
        self.assertEqual((len(texts(made.data)), texts(made.data)[-1]), (401, "new"))

    def test_ids_that_differ_or_stand_in_two_lists_are_not_repeated(self):
        rows = [rel("image", "media/image1.png", ident=one) for one in ("rId1", "rid1", "rId1 ", "rId01")]
        given = source(par("old"), extra=[member("word/_rels/styles.xml.rels", rels(*rows))])
        with library():
            self.assertIsInstance(derive_docx(given, [replace()]), Derived)

    def test_a_list_of_links_is_no_lost_part(self):
        class Tidy(FakeDocument):
            """Writes no empty list of links, as the library does."""

            def save(self, stream):
                del self.files["word/_rels/styles.xml.rels"]
                super().save(stream)

        given = source(par("old"), extra=[member("word/_rels/styles.xml.rels", rels())])
        with library(Tidy):
            self.assertIsInstance(derive_docx(given, [replace()]), Derived)


class RealLibraryTests(unittest.TestCase):
    """With python-docx installed a real round trip, without it the refusal: no skip, as those are listed."""

    def test_round_trip_or_library_missing(self):
        if importlib.util.find_spec("docx") is None:
            self.assertEqual(derive_docx(GOOD, STEPS), Refused("library_missing"))
            return
        import docx

        made = docx.Document()
        made.add_paragraph("old text")
        made.add_paragraph("A")
        made.add_table(1, 2).cell(0, 0).text = "x"
        stream = io.BytesIO()
        made.save(stream)
        out = derive_docx(stream.getvalue(), [replace(), add(), cell(at=(1, 1, 1))])
        self.assertIsInstance(out, Derived, out)
        again = docx.Document(io.BytesIO(out.data))
        self.assertEqual([p.text for p in again.paragraphs], ["new text", "A", "new"])
        self.assertEqual(again.tables[0].cell(0, 0).text, "new")


if __name__ == "__main__":
    unittest.main()
