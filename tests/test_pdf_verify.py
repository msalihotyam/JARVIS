"""The asked document against the text read back from its PDF (PDFVERIFY1)."""

import copy
import unittest
from unittest import mock

from jarvis import pdf_verify
from jarvis.pdf_verify import MATCH, MISMATCH, Refused, compare_document


def para(text):
    return {"type": "paragraph", "text": text}


def head(text):
    return {"type": "heading", "text": text, "level": 1}


def table(*rows):
    return {"type": "table", "rows": [list(row) for row in rows], "header": True}


def doc(*blocks, title="Rapor"):
    return {"title": title, "blocks": list(blocks)}


# A two-page A4 PDF of the PDF maker, read with QtPdf (Windows, PySide6). The last
# line of page 1 lies on the page boundary, so it is at the start of page 2 too.
_T = "tutar şubat ayında gider-gelir "
REAL = doc(
    head("Özet"),
    para("Kira ve gider-gelir farkı şubat ayında well-known bir düzeye indi, ek ödeme yok. " * 3),
    table(["Kalem", "Tutar"], ["Kira", "-1200"], ["", "90"]),
    para("Not: \ufb01yat e\u0301 değişmedi."),
    para("ek satır\n" * 20),
    *[para("Kapanış %d: " % i + _T * 8) for i in range(6)],
    title="Aylık rapor",
)
_LINE_1 = _T * 2 + "tutar şubat ayında gider- gelir " + (_T * 3).strip() + "\r\n"
_LINE_2 = (_T * 2).strip() + "\r\n"
REAL_PAGES = [
    "Aylık rapor\r\nÖzet\r\n"
    "Kira ve gider-gelir farkı şubat ayında well-known bir düzeye indi, ek ödeme yok. "
    "Kira ve gider- gelir farkı şubat ayında well-known bir düzeye indi, ek ödeme yok. "
    "Kira ve gider-gelir farkı\r\n"
    "şubat ayında well-known bir düzeye indi, ek ödeme yok. Kalem Tutar\r\nKira -1200\r\n90\r\n"
    "Not: fiyat \xe9 değişmedi. " + "ek satır\r\n" * 20
    + "".join("Kapanış %d: " % i + _LINE_1 + _LINE_2 for i in range(4))
    + "Kapanış 4: " + _LINE_1 + "1",
    "gelir " + (_T * 3).strip() + "\r\n" + _LINE_2 + "Kapanış 5: " + _LINE_1 + _LINE_2 + "2",
]

# The same maker and reader: page 1 ends inside the second table row. The first
# cell goes on on page 2 and repeats its boundary line; the other two are done.
_LEFT = "Elma ve armut fiyatı bu ay arttı "
_RIGHT = "Pazar yerinde satış yapan kişi sayısı geçen aya göre azaldı "
SPLIT = doc(para("ek\n" * 39), table(["A1", "B1", "C1"], [_LEFT * 3, "kısa", _RIGHT * 2]), para("son"))
SPLIT_PAGES = [
    "Rapor\r\n" + "ek\r\n" * 39 + "A1 B1 C1\r\n"
    "Elma ve armut fiyatı bu ay\r\narttı Elma ve armut fiyatı bu\r\nay arttı Elma ve armut fiyatı\r\n"
    "kısa Pazar yerinde satış yapan kişi sayısı geçen aya göre\r\n"
    "azaldı Pazar yerinde satış yapan kişi sayısı geçen aya\r\ngöre azaldı\r\n1",
    "ay arttı Elma ve armut fiyatı\r\nbu ay arttı\r\nson\r\n2",
]


class MismatchTests(unittest.TestCase):
    def differs(self, asked, pages):
        self.assertEqual(compare_document(asked, pages), MISMATCH)

    def test_empty_text_fails(self):
        for pages in ([], [""], ["", ""], ["1"], [" \r\n1", "\r\n2"]):
            with self.subTest(pages=pages):
                self.differs(doc(para("metin")), pages)
                self.differs(doc(), pages)

    def test_one_missing_paragraph_fails(self):
        asked = doc(para("bir"), para("iki"), para("son"))
        for text in ("bir\r\nson", "iki\r\nson", "bir\r\niki"):
            self.differs(asked, ["Rapor\r\n" + text + "\r\n1"])
        for at, block in enumerate(REAL["blocks"]):
            with self.subTest(at=at):  # the PDF lacks nothing, so ask for one block more
                more = REAL["blocks"][:at] + [para("Eksik.")] + REAL["blocks"][at:]
                self.differs({"title": REAL["title"], "blocks": more}, REAL_PAGES)

    def test_one_missing_table_cell_fails(self):
        asked = doc(table(["Ad", "Not"], ["Ali", "90"]))
        self.assertEqual(compare_document(asked, ["Rapor\r\nAd Not\r\nAli 90\r\n1"]), MATCH)
        for text in ("Not\r\nAli 90", "Ad\r\nAli 90", "Ad Not\r\n90", "Ad Not\r\nAli"):
            self.differs(asked, ["Rapor\r\n" + text + "\r\n1"])

    def test_wrong_page_order_fails(self):
        asked = doc(para("bir"), para("iki"))
        self.assertEqual(compare_document(asked, ["Rapor\r\nbir\r\n1", "iki\r\n2"]), MATCH)
        self.differs(asked, ["iki\r\n2", "Rapor\r\nbir\r\n1"])
        self.differs(asked, ["iki", "Rapor\r\nbir"])
        self.differs(REAL, REAL_PAGES[::-1])

    def test_a_missing_or_doubled_page_fails(self):
        self.differs(REAL, REAL_PAGES[:1])
        self.differs(REAL, REAL_PAGES[1:])
        self.differs(REAL, [REAL_PAGES[0], REAL_PAGES[0][:-1] + "2", REAL_PAGES[1][:-1] + "3"])

    def test_missing_title_changed_or_added_text_fails(self):
        asked = doc(para("tutar -5 m² olur"))
        self.assertEqual(compare_document(asked, ["Rapor\r\ntutar -5 m² olur\r\n1"]), MATCH)
        for text in ("tutar -5 m² olur", "Rapor tutar 5 m² olur", "Rapor tutar -5 m2 olur",
                     "Rapor Tutar -5 m² olur", "Rapor tutar -5 m² olur ek", "x Rapor tutar -5 m² olur"):
            with self.subTest(text=text):
                self.differs(asked, [text + "\r\n1"])

    def test_only_the_pages_own_number_is_taken_off_and_once(self):
        asked = doc(para("toplam"))
        for text in ("toplam\r\n2", "toplam 1\r\n1", "toplam\r\n11"):
            self.differs(asked, ["Rapor " + text])

    def test_a_repeat_longer_than_a_line_fails(self):
        line = "".join(chr(0x4E00 + i) for i in range(pdf_verify.MAX_REPEAT + 1))
        asked = doc(para(line + "son"))
        self.assertEqual(compare_document(asked, ["Rapor" + line + "1", line[1:] + "son2"]), MATCH)
        self.differs(asked, ["Rapor" + line + "1", line + "son2"])

    def test_a_repeat_reaches_no_further_than_the_page_before(self):
        self.differs(doc(para("abc")), ["Rapora1", "b2", "abc3"])

    def test_a_repeat_runs_up_to_the_end_of_the_page_before(self):
        asked = doc(para("Toplam 100 TL. Son"))
        for pages, answer in ((("Rapor Toplam 100 TL.", "100 TL. Son"), MATCH),
                              (("Rapor Toplam 100 TL.", "Toplam 100", "TL. Son"), MISMATCH),
                              (("Rapor Toplam 100 TL.", "Toplam", "Son"), MISMATCH)):
            pages = [page + "\r\n%d" % number for number, page in enumerate(pages, 1)]
            self.assertEqual(compare_document(asked, pages), answer)


class SplitRowTests(unittest.TestCase):
    """A table row that the page end cuts: each cell goes on by itself."""

    ASKED = doc(table(["a1 a2 a3", "b1 b2 b3", "c1"], ["d1", "d2"]))

    def judge(self, answer, *pages, asked=None):
        numbered = [page + "\r\n%d" % number for number, page in enumerate(pages, 1)]
        self.assertEqual(compare_document(asked or self.ASKED, numbered), answer)

    def test_a_split_row_passes(self):
        two = doc(table(["sol bir sol iki", "sag bir sag iki"]))
        self.judge(MATCH, "Rapor\r\nsol bir sag bir", "sol iki sag iki", asked=two)
        self.judge(MATCH, "Rapor a1 b1 c1", "a2 a3 b2 b3 d1 d2")
        self.judge(MATCH, "Rapor a1 a2 a3 b1 c1", "b2 b3 d1 d2")
        self.judge(MATCH, "Rapor a1 b1 b2 b3 c1", "a2 a3 d1 d2")

    def test_a_row_over_three_pages_and_two_cut_rows_pass(self):
        self.judge(MATCH, "Rapor a1 b1 c1", "a2 b2", "a3 b3 d1 d2")
        self.judge(MATCH, "Rapor a1 b1 c1", "a2 a3 b2 b3 d d", "1 2")

    def test_each_cell_may_repeat_its_own_end(self):
        self.judge(MATCH, "Rapor a1 a2 b1 b2 c1", "a2 a3 b2 b3 d1 d2")
        self.judge(MATCH, "Rapor a1 a2 a3 b1 b2 c1", "a3 b2 b3 c1 d1 d2")

    def test_a_real_split_row_and_every_damage_to_it(self):
        before = copy.deepcopy((SPLIT, SPLIT_PAGES))
        self.assertEqual(compare_document(SPLIT, SPLIT_PAGES), MATCH)
        self.assertEqual((SPLIT, SPLIT_PAGES), before)
        for at, page in enumerate(SPLIT_PAGES):
            words = page.split()[:-1]
            for word in range(len(words)):
                for put in ([], [words[word]] * 2, [words[word], "x"], words[word:word + 2] * 2):
                    if not put and (at, word) in ((0, 60), (1, 0)):
                        continue  # the ends of the repeated line are still there once
                    bad = words[:word] + put + words[word + max(1, len(put) // 2):]
                    with self.subTest(page=at, word=word, put=put):
                        pages = list(SPLIT_PAGES)
                        pages[at] = " ".join(bad) + "\r\n%d" % (at + 1)
                        self.assertEqual(compare_document(SPLIT, pages), MISMATCH)
        self.assertEqual(compare_document(SPLIT, SPLIT_PAGES[::-1]), MISMATCH)

    def test_missing_text_in_a_split_row_fails(self):
        for pages in (("Rapor a1 b1 c1", "a2 b2 b3 d1 d2"), ("Rapor a1 b1 c1", "a3 b2 b3 d1 d2"),
                      ("Rapor a1 b1 c1", "a2 a3 b2 d1 d2"), ("Rapor a1 b1 c1", "a2 a3 b3 d1 d2"),
                      ("Rapor a1 b1", "a2 a3 b2 b3 d1 d2"), ("Rapor a1 c1", "a2 a3 b2 b3 d1 d2"),
                      ("Rapor a1 b1 c1", "a2 a3 b2 b3"), ("Rapor a1 b1 c1", "a2 a3 b2 b3 d2"),
                      ("Rapor a1 b1 c1", "a2 a3", "d1 d2"), ("Rapor a1 b1 c1",)):
            with self.subTest(pages=pages):
                self.judge(MISMATCH, *pages)

    def test_reordered_or_added_text_in_a_split_row_fails(self):
        for pages in (("Rapor b1 a1 c1", "a2 a3 b2 b3 d1 d2"), ("Rapor a1 c1 b1", "a2 a3 b2 b3 d1 d2"),
                      ("Rapor a1 b1 c1", "b2 b3 a2 a3 d1 d2"), ("Rapor a1 b1 c1", "a3 a2 b2 b3 d1 d2"),
                      ("Rapor a2 b1 c1", "a1 a3 b2 b3 d1 d2"), ("Rapor a1 b1 c1", "a2 a3 x b2 b3 d1 d2"),
                      ("Rapor a1 b1 c1 x", "a2 a3 b2 b3 d1 d2"), ("Rapor a1 b1 c1", "d1 a2 a3 b2 b3 d2"),
                      ("a2 a3 b2 b3 d1 d2", "Rapor a1 b1 c1"), ("a1 b1 c1", "Rapor a2 a3 b2 b3 d1 d2")):
            with self.subTest(pages=pages):
                self.judge(MISMATCH, *pages)

    def test_only_a_page_end_cuts_a_row(self):
        self.judge(MISMATCH, "Rapor a1 b1 c1 a2 a3 b2 b3 d1 d2")
        self.judge(MISMATCH, "Rapor a1 b1 a2 a3 b2 b3 c1 d1 d2")
        self.judge(MISMATCH, "Rapor a1 b1 c1", "a2 b2 a3 b3 d1 d2")

    def test_only_cells_of_one_row_are_cut(self):
        self.judge(MISMATCH, "Rapor a1 b1", "a2 b2", asked=doc(table(["a1 a2"], ["b1 b2"])))
        self.judge(MISMATCH, "Rapor a1 b1", "a2 b2", asked=doc(para("a1 a2"), para("b1 b2")))

    def test_a_repeat_in_a_cell_is_no_longer_than_a_line(self):
        line = "".join(chr(0x4E00 + i) for i in range(pdf_verify.MAX_REPEAT + 1))
        asked = doc(table([line + "son", "b1 b2"]))
        self.judge(MATCH, "Rapor" + line + "b1", line[1:] + "son b2", asked=asked)
        self.judge(MISMATCH, "Rapor" + line + "b1", line + "son b2", asked=asked)

    def test_a_repeat_in_a_cell_reaches_no_further_than_the_page_before(self):
        self.judge(MISMATCH, "Rapor a1 b1 c1", "a2 b2", "a1 a2 a3 b3 d1 d2")

    def test_a_repeat_in_a_cell_is_no_longer_than_its_last_piece(self):
        # Page 3 shows one "b" of the first cell, so page 4 can repeat only that.
        asked = doc(table(["cabb", "wxyz"]))
        self.judge(MATCH, "Rapor cw", "abx", "by", "bz", asked=asked)
        self.judge(MISMATCH, "Rapor cw", "abx", "by", "bbz", asked=asked)

    def test_a_row_with_every_cell_finished_is_not_cut(self):
        for rows, *pages in (([["Kira 1200", "Fatura 90"]], "Rapor Kira 1200 Fatura 90", "Kira 1200 son"),
                             ([["AC", "BD"]], "Rapor ACBD", "AB", "CD son"),
                             ([["ab", "b"]], "Rapor ab", "ab", "ab son"),
                             ([["AC", "BD"]], "Rapor A B", "C D", "C D son")):
            self.judge(MISMATCH, *pages, asked=doc(table(*rows), para("son")))

    def test_a_cell_with_nothing_on_the_page_is_not_cut_there(self):
        # The last cell cannot be left out of page 1 to make up for a lost "a".
        asked = doc(table(["cab", "a", "a"]))
        self.judge(MATCH, "Rapor caaa", "b", asked=asked)
        self.judge(MATCH, "Rapor caa", "ab", asked=asked)
        self.judge(MISMATCH, "Rapor caa", "ba", asked=asked)

    def test_a_short_repeat_does_not_hide_a_longer_one(self):
        # Two ways to read page 2 end at different places; the page after may
        # start at a place that only the later end, with its longer repeat, allows.
        self.judge(MATCH, "aba", "bb", "bbba", "b", asked=doc(table(["abb", "a"], ["bb", "b", "ba"]), title=""))
        self.judge(MATCH, "baa", "abaa", "b", "b", asked=doc(table(["bab", "a", "a"], ["a", "ab"]), title=""))
        asked = doc(table(["bb", "a"], ["aaa", "abb", "a"], ["b", "a"]), title="")
        self.judge(MATCH, "ba", "bbaaaabba", "aba", "aba", asked=asked)

    def test_empty_cells_take_no_part(self):
        self.judge(MATCH, "Rapor a1 b1", "a2 b2", asked=doc(table(["", "a1 a2", " ", "b1 b2", ""])))

    def test_a_cell_that_starts_with_a_combining_mark(self):
        asked = doc(table(["e", "\u0301x"], ["a1 a2", "b1 b2"]))
        self.judge(MATCH, "Rapor \xe9x a1 a2 b1 b2", asked=asked)
        self.judge(MISMATCH, "Rapor \xe9x a1 b1", "a2 b2", asked=asked)  # fails closed
        asked = doc(table(["0", "\u0301x"], ["ab", "cd"]))  # this one also reads as uncut text
        self.judge(MATCH, "Rapor 0\u0301x a c", "b d", asked=asked)
        # One place off, a cut row would hide the lost "c" behind one "a" too many.
        asked = doc(table(["e", "\u0301x"], ["aa", "ba"]), para("cd"))
        self.judge(MISMATCH, "Rapor \xe9x a a b", "a a d", asked=asked)

    def test_cells_that_repeat_the_same_text(self):
        asked = doc(table(["0 0 0", "0 0 0", "1 1"]))
        self.judge(MATCH, "Rapor 0 0 1", "0 0 0 0 1", asked=asked)
        self.judge(MISMATCH, "Rapor 0 0 1", "0 0 1", asked=asked)

    def test_wrong_text_before_a_cut_row_fails(self):
        asked = doc(para("ek"), table(["a1 a2", "b1 b2"]))
        self.judge(MATCH, "Rapor ek a1 b1", "a2 b2", asked=asked)
        self.judge(MISMATCH, "Rapor ex a1 b1", "a2 b2", asked=asked)

    def test_an_unfinished_cell_shows_new_text_on_every_page(self):
        asked = doc(table(["a1 a2", "b1 b2", "b9 c2"]))
        self.judge(MATCH, "Rapor a1 b1 b9", "a2 b2 c2", asked=asked)
        self.judge(MISMATCH, "Rapor a1 b9", "a2 b1 b2 c2", asked=asked)
        self.judge(MISMATCH, "Rapor a1 b1 b9", "a2 c2", "b2", asked=asked)

    def test_a_lost_end_that_the_next_pages_also_show_is_a_known_limit(self):
        asked = doc(table(["a1 a2. a3", "b1."]))
        self.judge(MATCH, "Rapor a1 b1.", "a2.", "a2. a3", asked=asked)
        # The dot of b1 is lost, but the dot of a2 stands where it could go on.
        self.judge(MATCH, "Rapor a1 b1", "a2.", "a2. a3", asked=asked)
        self.judge(MISMATCH, "Rapor a1 b1", "a2.", "a3", asked=asked)
        # Page 2 reads the same when the first cell goes on and when the second
        # cell repeats its end and the first one lost its own.
        asked = doc(table(["Kira ödendi", "Fatura ödendi"]))
        self.judge(MATCH, "Rapor Kira Fatura ödendi", "ödendi", asked=asked)
        self.judge(MISMATCH, "Rapor Kira Fatura ödendi", "", asked=asked)
        self.judge(MISMATCH, "Rapor a1 b", "a2.", "a2. a3", asked=asked)


class NotCheckedTests(unittest.TestCase):
    def refused(self, asked, pages, field):
        answer = compare_document(asked, pages)
        self.assertEqual(answer, Refused("bad_input:" + field))
        self.assertNotIn(answer, (MATCH, MISMATCH))

    def test_an_unreadable_result_is_not_checked_never_checked(self):
        class Pages(list):
            pass

        class Text(str):
            pass

        for pages in (None, Refused("x"), "Rapor", b"Rapor", ("Rapor",), {"Rapor": 1}, 3,
                      Pages(["Rapor"]), [None], [b"Rapor"], ["Rapor", 2], [Text("Rapor")]):
            with self.subTest(pages=repr(pages)):
                self.refused(doc(), pages, "pages")

    def test_a_glyph_the_reader_cannot_name_is_not_checked(self):
        for char in "\x00\x01\x08\x0e\x1c\x1f\x7f\x85\x92\x9f\ufffd":
            with self.subTest(char=ascii(char)):
                self.refused(doc(para("a\U0001f600")), ["Rapor\r\na" + char + "\r\n1"], "pages")
                self.refused(doc(para("a" + char)), ["Rapor\r\na\r\n1"], "asked")

    def test_too_many_pages_or_too_much_read_text(self):
        most = pdf_verify.MAX_PAGES
        self.assertEqual(compare_document(doc(), ["Rapor"] + [""] * (most - 1)), MATCH)
        self.refused(doc(), ["Rapor"] + [""] * most, "pages")
        room = pdf_verify.MAX_READ_CHARS - 5
        self.assertEqual(compare_document(doc(), ["Rapor", " " * room]), MATCH)
        self.refused(doc(), ["Rapor", " " * (room + 1)], "pages")

    def test_endlessly_repeating_text_stops_at_the_cap(self):
        asked = doc(para("x" * 400_000), title="x")
        self.refused(asked, ["x" * 1000] * pdf_verify.MAX_PAGES, "pages")

    def test_an_endlessly_repeating_cut_row_stops_at_the_cap(self):
        asked = doc(table(["x" * 4000] * 4 + ["yy"]))
        self.refused(asked, ["Rapor" + "x" * 5000 + "y1", "x" * 11_000 + "y2"], "pages")

    def test_the_kept_places_of_a_cut_row_count_towards_the_cap(self):
        asked = doc(table(["x" * 20_000] + ["xx"] * 3))
        with mock.patch.object(pdf_verify, "MAX_TRIES", 500_000):
            self.refused(asked, ["Rapor" + "x" * 20_000 + "\n1", "xx\n2"], "pages")

    def test_the_length_of_a_cell_counts_towards_the_cap(self):
        # Each of the many ways to share out the zeros lays the long cell again.
        long = "".join(chr(0x4E00 + i % 20_000) for i in range(20_000))
        asked = doc(table([long, "yz"] + ["0" * 6] * 6))
        pages = ["Rapor" + long[0] + "y" + "0" * 18, long[1:]]
        self.assertEqual(compare_document(asked, pages), MISMATCH)
        with mock.patch.object(pdf_verify, "MAX_TRIES", 1_000_000):
            self.refused(asked, pages, "pages")

    def test_asked_document_of_the_wrong_shape(self):
        class Dict(dict):
            pass

        for asked in (None, [], "Rapor", Dict(doc()), {}, {"title": "Rapor"}, {**doc(), "x": 1},
                      {**doc(), 1: 1}):
            with self.subTest(asked=repr(asked)):
                self.refused(asked, ["Rapor"], "asked")
        self.refused({"title": None, "blocks": []}, ["Rapor"], "title")
        for blocks in (None, (), "x", {}):
            self.refused({"title": "Rapor", "blocks": blocks}, ["Rapor"], "blocks")

    def test_asked_block_of_the_wrong_shape(self):
        for block in (None, "x", [], {}, {"type": "paragraph"}, {"type": [], "text": "x"},
                      {"type": "image", "text": "x"}, {**para("x"), "level": 1}, {**para("x"), 1: 1},
                      {"type": "heading", "text": "x"}, {"type": "table"},
                      {**table(["x"]), "text": "x"}):
            with self.subTest(block=repr(block)):
                self.refused(doc(block), ["Rapor x"], "block")
        self.refused(doc(para(None)), ["Rapor"], "text")
        self.refused(doc({"type": "table", "rows": ("x",)}), ["Rapor x"], "rows")
        self.refused(doc({"type": "table", "rows": ["x"]}), ["Rapor x"], "row")
        for cell in (None, 1, True, b"x"):
            self.refused(doc(table([cell])), ["Rapor"], "cell")

    def test_a_key_with_its_own_equality_is_never_compared(self):
        class Key:
            def __hash__(self):
                return hash("type")

            def __eq__(self, other):
                raise RuntimeError("compared")

        self.refused(doc({Key(): "paragraph", "text": "x"}), ["Rapor x"], "block")
        self.refused({Key(): "Rapor", "blocks": []}, ["Rapor"], "asked")

    def test_an_asked_document_without_visible_text(self):
        for title in ("", "  \n", "\u200b\u00ad"):
            self.refused(doc(para(" "), title=title), [""], "asked")

    def test_asked_caps_are_inclusive(self):
        page = ["Rapor"]
        for at_cap, over, field in (
            (doc(*[para("")] * pdf_verify.MAX_BLOCKS),
             doc(*[para("")] * (pdf_verify.MAX_BLOCKS + 1)), "blocks"),
            (doc(table(*[[]] * pdf_verify.MAX_ROWS)),
             doc(table(*[[]] * (pdf_verify.MAX_ROWS + 1))), "rows"),
            (doc(table([""] * pdf_verify.MAX_COLUMNS)),
             doc(table([""] * (pdf_verify.MAX_COLUMNS + 1))), "row"),
            (doc(table(*[[""] * 50] * 1000)),
             doc(table(*[[""] * 50] * 1000), table([""])), "cells"),
            (doc(para(" " * (pdf_verify.MAX_CHARS - 5))),
             doc(para(" " * (pdf_verify.MAX_CHARS - 4))), "asked"),
        ):
            with self.subTest(field=field):
                self.assertEqual(compare_document(at_cap, page), MATCH)
                self.refused(over, page, field)

    def test_a_reason_holds_no_document_text(self):
        for asked, pages in ((doc(para("gizli\x01")), ["x"]), (doc(), ["gizli\x01"]),
                             (doc({"type": "gizli"}), ["x"])):
            self.assertNotIn("gizli", compare_document(asked, pages).reason)


class MatchTests(unittest.TestCase):
    def same(self, asked, pages):
        self.assertEqual(compare_document(asked, pages), MATCH)

    def test_line_wrapping_alone_passes(self):
        asked = doc(para("uzun bir satir\nve digeri"), table(["Ad", "", "Not"]))
        for text in ("Rapor\r\nuzun bir\r\nsatir\r\nve digeri\r\nAd Not\r\n1",
                     "Rapor uzun bir satir ve digeri Ad Not 1",
                     "Rapor\nu\nzun bir sa\r\ntir\tve\xa0digeri\n\nAd\nNot"):
            with self.subTest(text=text):
                self.same(asked, [text])

    def test_a_real_two_page_pdf_with_a_line_on_the_page_boundary(self):
        before = copy.deepcopy((REAL, REAL_PAGES))
        self.same(REAL, REAL_PAGES)
        self.assertEqual((REAL, REAL_PAGES), before)

    def test_a_document_of_one_repeating_line_over_many_pages(self):
        asked = doc(*[para("0 0 0")] * 400)
        pages = ["Rapor\r\n" + "0 0 0\r\n" * 50 + "1"]
        pages += ["0 0 0\r\n" * 51 + str(number) for number in range(2, 9)]
        self.same(asked, pages)

    def test_a_repeating_table_whose_rows_are_not_cut(self):
        asked = doc(table(*[["x" * 1000] * 4] * 40))
        self.same(asked, [("Rapor" if n == 1 else "") + "x" * 16_000 + str(n) for n in range(1, 11)])

    def test_a_page_number_that_the_reader_breaks(self):
        asked = doc(*[para("satır")] * 11)
        pages = ["Rapor satır\r\n1"] + ["satır\r\n%d" % number for number in range(2, 11)]
        self.same(asked, pages + ["satır 1\r\n1"])
        self.assertEqual(compare_document(asked, pages + ["satır 1"]), MISMATCH)

    def test_a_hyphen_at_a_line_end(self):
        self.same(doc(para("state-of-the-art a-a")), ["Rapor\r\nstate-of\ufffethe-art a-a\r\n1"])
        self.same(doc(para("a-a-"), para("b")), ["Rapor\r\na-a\ufffe1", "b\r\n2"])

    def test_composed_letters_ligatures_and_glyphless_characters(self):
        self.same(doc(para("e\u0301 \u00adsoft\u00adhy \u200bzw \u2764\ufe0f")),
                  ["Rapor\r\n\xe9 softhy zw \u2764\r\n1"])
        self.same(doc(para("\ufb00 \ufb01 \ufb02 \ufb03 \ufb04 \ufb05 \ufb06")),
                  ["Rapor\r\nff fi fl ffi ffl \u017ft st\r\n1"])

    def test_text_that_ends_like_a_page_number(self):
        self.same(doc(para("toplam 1")), ["Rapor\r\ntoplam 1\r\n1"])

    def test_a_page_number_joined_to_a_last_line_that_ends_in_a_digit(self):
        for last in ("Total 10", "toplam 1", "toplam"):
            for between in ("", " ", "\r\n"):
                with self.subTest(last=last, between=between):
                    self.same(doc(para(last)), ["Rapor " + last + between + "1"])
                    self.same(doc(para(last), para("son 2")),
                              ["Rapor " + last + between + "1", "son 2" + between + "2"])
        # Only one number is taken off: a lost or added digit still shows.
        for text in ("Total 11", "Total 1001", "Total 1011"):
            self.assertEqual(compare_document(doc(para("Total 10")), ["Rapor " + text]), MISMATCH)

    def test_white_space_after_the_page_number(self):
        self.same(doc(para("bir"), para("iki")), ["Rapor\r\nbir\r\n1\r\n", "iki\r\n2 "])

    def test_the_three_answers_are_distinct(self):
        self.assertEqual(len({MATCH, MISMATCH, Refused("x")}), 3)


if __name__ == "__main__":
    unittest.main()
