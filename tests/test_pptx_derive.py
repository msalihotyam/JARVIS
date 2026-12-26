"""jarvis.pptx_derive: given deck bytes and edit steps give checked new bytes or a typed refusal (slice PPTXDERIVE1).

The decks and the stand-in for python-pptx are those of tests.test_first_use_ppt; python-pptx may be missing here.
"""
import builtins
import hashlib
import importlib.util
import io
import re
import sys
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

from jarvis import office_zip, pptx_verify
from jarvis.pptx_derive import CHECKED, Derived, Refused, derive_pptx
from tests.test_first_use_ppt import Library, google, libreoffice, members, powerpoint, shown
from tests.test_pptx_edit import add, delete, move, set_bullet, set_cell, set_title

GOOD = powerpoint().raw()
STEPS = [set_title(1, "Q1"), set_bullet(2, "Gider", "Maliyet"), set_cell(3, 1, 2, 2, "150"), add(3, "Son", "a"), move(4, 1)]
LINKS = "ppt/slides/_rels/slide1.xml.rels"
OWNERLESS = "ppt/slides/_rels/gone.xml.rels"  # a list of links whose slide is not in the file


class Deck(Library):
    """The stand-in with the two streams of the real library."""

    def __init__(self, stream):
        super().__init__(stream.read())

    def save(self, stream):
        stream.write(super().save())


def library(presentation=Deck):
    return mock.patch.dict(sys.modules, {"pptx": SimpleNamespace(Presentation=presentation)})


def packed(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as box:
        for name, blob in files.items():
            box.writestr(name, blob)
    return stream.getvalue()


def with_repeat(raw, name):
    """raw with the first link in the list `name` written twice, so its Id stands there twice."""
    files = members(raw)
    row = re.search(rb"<Relationship [^>]*/>", files[name])[0]
    files[name] = files[name].replace(row, row + row, 1)
    return packed(files)


def rewriting(change):
    """The stand-in with `change` done to the members it is about to write."""
    class Rewrites(Deck):
        def save(self, stream):
            own = io.BytesIO()
            super().save(own)
            files = members(own.getvalue())
            change(files)
            stream.write(packed(files))
    return Rewrites


class RefusalTests(unittest.TestCase):
    def refused(self, reason, data=GOOD, steps=STEPS, presentation=Deck):
        with library(presentation):
            self.assertEqual(derive_pptx(data, steps), Refused(reason))

    def test_gate_refusal_stops_before_the_library_loads(self):
        real, asked = builtins.__import__, []

        def watch(name, *args, **kwargs):
            asked.append(name)
            return real(name, *args, **kwargs)

        with library(), mock.patch.object(builtins, "__import__", watch):
            self.assertEqual(derive_pptx(b"PK\x03\x04 no archive", STEPS), Refused("not_office:zip"))
            self.assertNotIn("pptx", asked)
            self.assertIsInstance(derive_pptx(GOOD, STEPS), Derived)
            self.assertIn("pptx", asked)  # the watch does see the import

    def test_macro_deck_refused(self):
        deck = powerpoint()
        deck.put("ppt/vbaProject.bin", "application/vnd.ms-office.vbaProject", b"x")
        self.refused("macro", deck.raw(), presentation=mock.Mock(side_effect=AssertionError("opened")))

    def test_over_the_size_cap_refused(self):
        presentation = mock.Mock(side_effect=AssertionError("opened"))
        with mock.patch.object(office_zip, "MAX_INPUT", len(GOOD) - 1):
            self.refused("too_large", presentation=presentation)
        presentation.assert_not_called()

    def test_result_over_the_size_cap_refused(self):
        class Grows(Deck):
            def save(self, stream):
                super().save(stream)
                stream.write(bytes(len(GOOD)))

        with mock.patch.object(office_zip, "MAX_INPUT", len(GOOD) + 1):
            self.refused("result:too_large", presentation=Grows)

    def test_odd_data_refused(self):
        for odd in (None, "text", 7, bytearray(GOOD), memoryview(GOOD), io.BytesIO(GOOD), [GOOD]):
            with self.subTest(type(odd).__name__):
                self.refused("bad_input:data", odd)

    def test_repeated_id_refused_before_the_library_opens_the_file(self):
        loud = OWNERLESS.replace(".rels", ".RELS")
        ownerless = packed({**members(GOOD), OWNERLESS: members(GOOD)[LINKS]})
        capitals = packed({**members(GOOD), loud: members(GOOD)[LINKS]})
        presentation = mock.Mock(side_effect=AssertionError("opened"))
        for raw, name in ((GOOD, LINKS), (GOOD, "ppt/_rels/presentation.xml.rels"), (ownerless, OWNERLESS),
                          (capitals, loud)):
            with self.subTest(name):
                twice = with_repeat(raw, name)
                self.assertEqual(office_zip.check(twice, "a.pptx"), "pptx")
                self.refused("duplicate", twice, presentation=presentation)
        presentation.assert_not_called()

    def test_repeated_id_in_the_result_refused(self):
        def change(files):
            files.update(members(with_repeat(packed(files), LINKS)))

        self.refused("unverifiable:result", presentation=rewriting(change))

    def test_library_missing(self):
        with mock.patch.dict(sys.modules, {"pptx": None}):
            self.assertEqual(derive_pptx(GOOD, STEPS), Refused("library_missing"))

    def test_load_failed(self):
        self.refused("load_failed", presentation=mock.Mock(side_effect=KeyError("secret text")))

    def test_refused_step_gives_its_reason_and_no_bytes(self):
        with mock.patch.object(Deck, "save", side_effect=AssertionError("written")) as save:
            self.refused("target_missing", steps=[set_title(1, "Q1"), set_bullet(2, "not there", "x")])
            for odd in (None, {}, "x", 5, [], iter(STEPS)):
                with self.subTest(str(type(odd))):
                    self.refused("bad_input:steps", steps=odd)
        save.assert_not_called()

    def test_failed_check_returns_no_bytes(self):
        def change(files):
            name = next(name for name, blob in files.items() if b"Maliyet" in blob)
            files[name] = files[name].replace(b"Maliyet", b"Masraf")

        self.refused("check_failed", presentation=rewriting(change))

    def test_changed_picture_returns_no_bytes(self):
        def change(files):
            name = next(name for name in files if "/media/" in name)
            files[name] += b"x"

        self.refused("check_failed", presentation=rewriting(change))

    def test_added_part_returns_no_bytes(self):
        self.refused("check_failed", presentation=rewriting(lambda files: files.update({"ppt/more.xml": b"<a/>"})))

    def test_lost_part_that_no_link_leads_to_refused(self):
        deck = powerpoint()
        deck.put("ppt/loose.xml", "application/xml", "<a/>")
        for name, raw in (("part", deck.raw()), ("links", packed({**members(GOOD), OWNERLESS: members(GOOD)[LINKS]}))):
            with self.subTest(name):
                self.assertEqual(office_zip.check(raw, "a.pptx"), "pptx")
                self.refused("not_editable:lost", raw)

    def test_not_checked_returns_no_bytes(self):
        with mock.patch.object(pptx_verify, "compare_decks", return_value=pptx_verify.Refused("unverifiable:result")):
            self.refused("unverifiable:result")

    def test_only_a_match_counts(self):
        for odd in (None, True, "", "matched", pptx_verify.MISMATCH):
            with self.subTest(odd), mock.patch.object(pptx_verify, "compare_decks", return_value=odd):
                self.refused("check_failed")

    def test_unexpected_error_is_a_refusal(self):
        for error in (RuntimeError("secret text"), MemoryError(), RecursionError()):
            with self.subTest(type(error).__name__), mock.patch.object(Deck, "save", side_effect=error):
                self.refused("edit_failed")


class EditTests(unittest.TestCase):
    def derived(self, raw, *steps):
        with library():
            made = derive_pptx(raw, list(steps))
        self.assertIsInstance(made, Derived, made)
        return made

    def test_good_edit_returns_bytes_and_checked(self):
        made = self.derived(GOOD, *STEPS)
        self.assertIs(type(made.data), bytes)
        self.assertEqual((made.state, CHECKED), ("checked", "checked"))
        self.assertEqual(shown(made.data), [["Son", "a"], ["Q1", "Salih"], ["Hedefler", "Gelir büyüsün", "Maliyet", ""],
                                            ["Sayılar", "Ay", "Ciro", "Ekim", "150"]])
        self.assertEqual(office_zip.check(made.data, "a.pptx"), "pptx")
        self.assertNotIn("PK", repr(made))

    def test_input_bytes_unchanged(self):
        before, steps = hashlib.sha256(GOOD).hexdigest(), [dict(step) for step in STEPS]
        made = self.derived(GOOD, *STEPS)
        with library():
            derive_pptx(GOOD, [set_bullet(2, "not there", "x")])
        self.assertEqual(hashlib.sha256(GOOD).hexdigest(), before)
        self.assertNotEqual(hashlib.sha256(made.data).hexdigest(), before)
        self.assertEqual(STEPS, steps)

    def test_the_check_gets_the_given_bytes_the_steps_and_the_returned_bytes(self):
        with mock.patch.object(pptx_verify, "compare_decks", wraps=pptx_verify.compare_decks) as compare:
            made = self.derived(GOOD, *STEPS)
        compare.assert_called_once_with(GOOD, STEPS, made.data)

    def test_a_deleted_slide_is_no_lost_part(self):
        made = self.derived(GOOD, delete(2))
        self.assertEqual([slide[0] for slide in shown(made.data)], ["Q4 plan", "Sayılar"])
        self.assertFalse([name for name in members(made.data) if "/media/" in name])

    def test_decks_of_other_programs(self):
        for deck in (libreoffice(), google()):
            with self.subTest(shown(deck.raw())[0][0]):
                self.assertEqual(shown(self.derived(deck.raw(), set_title(1, "Yeni")).data)[0][0], "Yeni")

    def test_a_result_can_be_edited_again(self):
        first = self.derived(GOOD, set_title(1, "Bir"), add(1, "Ara", "x")).data
        self.assertEqual(shown(self.derived(first, set_bullet(2, "x", "y")).data)[:2], [["Bir", "Salih"], ["Ara", "y"]])


class RealLibraryTests(unittest.TestCase):
    """With python-pptx installed a real round trip, without it the refusal: no skip, as those are listed."""

    def test_round_trip_or_library_missing(self):
        if importlib.util.find_spec("pptx") is None:
            self.assertEqual(derive_pptx(GOOD, STEPS), Refused("library_missing"))
            return
        import pptx

        made = pptx.Presentation()
        slide = made.slides.add_slide(made.slide_layouts[1])
        slide.shapes.title.text = "old"
        slide.placeholders[1].text = "one"
        stream = io.BytesIO()
        made.save(stream)
        out = derive_pptx(stream.getvalue(), [set_title(1, "new"), set_bullet(1, "one", "two"), add(1, "Last", "x")])
        self.assertIsInstance(out, Derived, out)
        again = pptx.Presentation(io.BytesIO(out.data))
        self.assertEqual([[s.shapes.title.text, s.placeholders[1].text] for s in again.slides], [["new", "two"], ["Last", "x"]])


if __name__ == "__main__":
    unittest.main()
