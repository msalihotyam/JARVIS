"""OFFICEZIP1: the gate before any library opens a given .docx or .pptx.

Every archive is built by hand in memory; no file, clock or library is used.
"""
from __future__ import annotations

import io
import struct
import tracemalloc
import unittest
import zipfile
import zlib
from unittest import mock

from jarvis import office_zip
from jarvis.office_zip import Readable, Refused, check, check_for_reading

PKG = "http://schemas.openxmlformats.org/package/2006/"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
OOXML = "application/vnd.openxmlformats-officedocument."
DOCX = OOXML + "wordprocessingml.document.main+xml"
PPTX = OOXML + "presentationml.presentation.main+xml"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def types(*rows: str, main: str = DOCX, part: str = "/word/document.xml") -> bytes:
    base = (f'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>'
            f'<Default Extension="png" ContentType="image/png"/>'
            f'<Override PartName="{part}" ContentType="{main}"/>')
    return f'{XML}<Types xmlns="{PKG}content-types">{base}{"".join(rows)}</Types>'.encode()


def rel(kind: str, target: str, extra: str = "", ident: str = "rId1") -> str:
    kind = kind if "://" in kind else REL + kind
    return f'<Relationship Id="{ident}" Type="{kind}" Target="{target}"{extra}/>'


def rels(*rows: str) -> bytes:
    return f'{XML}<Relationships xmlns="{PKG}relationships">{"".join(rows)}</Relationships>'.encode()


def member(name: str, data: bytes = b"<a/>", **kw) -> dict:
    return {"name": name, "data": data, **kw}


def pack(*members: dict, **end) -> bytes:
    """A ZIP whose every record can be told to lie."""
    out, central = b"", b""
    for m in members:
        out += m.get("before", b"")  # bytes that no member claims
        nb, body = m["name"].encode("utf-8"), m["data"]
        method, flags = m.get("method", 8), m.get("flags", 0)
        if method == 8:
            deflater = zlib.compressobj(9, zlib.DEFLATED, -15)
            packed = deflater.compress(body) + deflater.flush(m.get("flush", zlib.Z_FINISH)) + m.get("tail", b"")
        else:
            packed = body
        crc, usize = m.get("crc", zlib.crc32(body)), m.get("usize", len(body))
        sizes = m.get("local", (crc, len(packed), usize))
        at, lextra = m.get("at", len(out)), m.get("lextra", b"")
        out += struct.pack("<4s5H3L2H", b"PK\x03\x04", 20, m.get("lflags", flags), m.get("lmethod", method),
                           0, 0, *sizes, len(nb), m.get("lxlen", len(lextra))) + m.get("lname", nb) + lextra + packed + m.get("desc", b"")
        extra, note = m.get("extra", b""), m.get("note", b"")
        central += struct.pack("<4s6H3L5H2L", m.get("sig", b"PK\x01\x02"), 20, 20, flags, method, 0, 0, crc,
                               len(packed), usize, len(nb), len(extra), len(note), m.get("disk", 0), 0, 0,
                               at) + nb + extra + note
    out += end.get("after", b"")
    count = end.get("count", len(members))
    pad = end.get("pad", b"")
    return (out + central + pad + struct.pack(
        "<4s4H2LH", end.get("sig", b"PK\x05\x06"), end.get("disk", 0), end.get("first", 0), end.get("here", count), count,
        len(central) + len(pad) + end.get("grow", 0), len(out) + end.get("shift", 0), len(end.get("comment", b""))) + end.get("comment", b""))


def parts(*extra: dict, **swap: bytes) -> list[dict]:
    """A plain Word file; ``types``, ``root``, ``body`` and ``links`` replace a part."""
    return [
        member("[Content_Types].xml", swap.get("types", types())),
        member("_rels/.rels", swap.get("root", rels(rel("officeDocument", "word/document.xml")))),
        member("word/document.xml", swap.get("body", f"{XML}<w:document xmlns:w='urn:w'/>".encode())),
        member("word/_rels/document.xml.rels", swap.get("links", rels(rel("image", "media/image1.png")))),
        member("word/media/image1.png", b"\x89PNG"),
        *extra,
    ]


def docx(*extra: dict, **swap: bytes) -> bytes:
    return pack(*parts(*extra, **swap))


class Gate(unittest.TestCase):
    def refused(self, reason: str, raw: object, name: object = "a.docx") -> None:
        self.assertEqual(check(raw, name), Refused(reason))


class ContractTests(Gate):
    def test_zip_bomb(self):
        with mock.patch.object(zlib, "decompressobj", side_effect=AssertionError("inflated")):
            self.refused("zip_bomb", docx(*[member(f"word/m{i}.xml", usize=office_zip.MAX_UNZIPPED // 2)
                                            for i in range(2)]))

    def test_zip_bomb_that_lies_about_its_size_is_not_inflated(self):
        raw = docx(member("word/b.xml", bytes(32 * 1024 * 1024), usize=10))
        tracemalloc.start()
        try:
            self.refused("not_office:zip", raw)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_path_traversal(self):
        for name in ("../a.xml", "word/../../a.xml", "/a.xml", "word//a.xml", "word/./a.xml", "word/",
                     "word/.. /a.xml", "word/a.xml.", "..\\a.xml", "C:/a.xml", "word/%2e%2E/a.xml",
                     "word%2Fa.xml", "word%5ca.xml", "a\0.xml", "\u00f6.xml", "", "a" * 256):
            with self.subTest(name=name):
                self.refused("unsafe_name", docx(member(name)))

    def test_duplicate_member(self):
        self.refused("duplicate", docx(member("word/document.xml")))
        self.refused("duplicate", docx(member("Word/Document.XML")))
        self.refused("duplicate", docx(member("word/X.xml"), member("word/x.xml")))

    def test_dtd_or_entity(self):
        self.refused("dtd", docx(body=b'<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>'))
        self.refused("dtd", docx(body=b'<!DOCTYPE a SYSTEM "http://x/y.dtd"><a/>'))
        self.refused("dtd", docx(types=b"<!DOCTYPE Types><Types/>"))
        self.refused("dtd", docx(links=b"<!DOCTYPE Relationships><Relationships/>"))
        self.refused("not_office:xml", docx(body=b"<a>&x;</a>"))

    def test_dtd_in_a_part_known_as_xml_only_by_its_type(self):
        row = '<Override PartName="/word/x.dat" ContentType="application/x+XML ; charset=utf-8"/>'
        self.refused("dtd", docx(member("word/x.dat", b"<!DOCTYPE a><a/>"), types=types(row)))

    def test_dtd_in_xml_by_ending_only(self):
        row = '<Override PartName="/word/x.XML" ContentType="image/png"/>'
        self.refused("dtd", docx(member("word/x.XML", b"<!DOCTYPE a><a/>"), types=types(row)))

    def test_macro(self):
        self.refused("macro", docx(member("word/vbaProject.png")))
        self.refused("macro", docx(types=types(main="application/vnd.ms-word.document.macroEnabled.main+xml")))
        self.refused("macro", docx(links=rels(rel("http://schemas.microsoft.com/office/2006/relationships/vbaProject",
                                                  "x.png"))))
        for word in ("vbaData", "macrosheet"):
            self.refused("macro", docx(member(f"word/{word}.xml")))

    def test_embedded_object(self):
        for name in ("word/embeddings/x.png", "word/activeX/x.xml", "word/oleObject1.png", "word/activeX1.xml",
                     "word/afchunk.xml"):
            with self.subTest(name=name):
                self.refused("embedded", docx(member(name)))
        for kind in ("oleObject", "package", "control", "aFChunk"):
            with self.subTest(kind=kind):
                self.refused("embedded", docx(links=rels(rel(kind, "x.png"))))
        for data in (OLE + b"x", b"PK\x03\x04x"):
            self.refused("embedded", docx(member("word/media/image2.png", data)))

    def test_external_link_target(self):
        for extra, target in ((' TargetMode="External"', "https://example.org/"),
                              (' TargetMode="External"', "x.png"), (' TargetMode="external"', "x.png"),
                              ("", "http://example.org/x"), ("", "file:x"), ("", "//host/x"), ("", " //host/x"),
                              ("", "\\\\host\\x")):
            with self.subTest(target=target, extra=extra):
                self.refused("external", docx(links=rels(rel("hyperlink", target, extra))))
        self.refused("external", docx(root=rels(rel("officeDocument", "word/document.xml", ' TargetMode="External"'))))

    def test_internal_target_that_a_lenient_reader_takes_outside(self):
        for target in ("/&#9;/host/x", "&#9;//host/x", "/&#10;/host/x", "/&#13;/host/x", "x&#9;.png", "/&#127;/host/x",
                       "%2F%2Fhost/x", "%2f/host/x", "/%2Fhost/x", "file%3A//x", "http%3a%2f%2fhost", "%5C%5chost/x",
                       "%5C/host/x", "x%5Cy.png", "%5c/host/x", "%2Fhost/x", "x%3Ay", "x%3ay",
                       "\u200b//host/x", "\ufeff//host/x", "\u00a0//host/x", "\u3000//host/x", " \u200b//host/x",
                       "\u015f.png"):
            with self.subTest(target=target):
                self.refused("external", docx(links=rels(rel("image", target))))
        for target in ("media/image1.png", " media/image1.png ", "/word/media/image1.png", "media/a%20b.png",
                       "media/\u015f.png", "../x.png", "#bookmark", ""):
            with self.subTest(target=target):
                self.assertEqual(check(docx(links=rels(rel("image", target))), "a.docx"), "docx")

    def test_relationship_type_with_an_ignored_ending(self):
        for kind in ("package", "control", "Package"):
            for end in ("/", " ", "#", "//", "/#", "/ ", " /", "&#9;", "\u00a0"):
                with self.subTest(kind=kind, end=end):
                    self.refused("embedded", docx(links=rels(rel(kind + end, "x.png"))))
        self.refused("signed", docx(links=rels(rel("_xmlsignatures/", "x.png"))))
        self.assertEqual(check(docx(links=rels(rel("packages", "x.png"))), "a.docx"), "docx")
        main = rel("officeDocument", "word/document.xml")
        for end in ("/", " ", "#"):  # still a second main part
            self.refused("not_office:main", docx(root=rels(main, rel("officeDocument" + end, "word/document.xml"))))

    def test_encryption(self):
        self.refused("encrypted", OLE + bytes(600) + "EncryptedPackage".encode("utf-16-le"))
        for bit in (0x1, 0x40, 0x2000):
            with self.subTest(bit=bit):
                self.refused("encrypted", docx(member("word/x.xml", flags=bit)))

    def test_signature(self):
        self.refused("signed", docx(member("_xmlsignatures/sig1.xml")))
        kind = PKG + "relationships/digital-signature/origin"
        self.refused("signed", docx(root=rels(rel(kind, "x.png"))))
        self.refused("signed", docx(types=types(
            '<Default Extension="sigs" ContentType="application/vnd.openxmlformats-package.digital-signature-origin"/>')))

    def test_docx_named_pptx(self):
        self.refused("wrong_kind", docx(), "a.pptx")

    def test_clean_file_passes(self):
        self.assertEqual(check(docx(), "C:/x/Rapor.v2.DOCX"), "docx")
        deck = pack(member("[Content_Types].xml", types(main=PPTX, part="/ppt/presentation.xml")),
                    member("_rels/.rels", rels(rel("officeDocument", "/ppt/presentation.xml", ' TargetMode="Internal"'))),
                    member("ppt/presentation.xml"))
        self.assertEqual(check(deck, "a.pptx"), "pptx")
        self.refused("wrong_kind", deck)

    def test_clean_file_of_real_size_from_the_zip_library_passes(self):
        body = f"{XML}<w:document xmlns:w='urn:w'><w:body>".encode()
        body += b"<w:p w:rsidR='00A1'><w:r><w:t>metin</w:t></w:r></w:p>" * 40_000 + b"</w:body></w:document>"
        for streamed in (False, True):
            out = io.BytesIO()
            if streamed:  # no seek: sizes follow the data in a descriptor
                out.seekable = lambda: False  # type: ignore[method-assign]
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as made:
                for m in parts(body=body):
                    made.writestr(m["name"], m["data"])
            with self.subTest(streamed=streamed):
                self.assertEqual(check(out.getvalue(), "a.docx"), "docx")


class InputTests(Gate):
    def test_only_exact_types(self):
        class Text(str):
            pass
        for raw in (None, "x", bytearray(docx()), memoryview(docx())):
            self.refused("bad_input:data", raw)
        for name in (None, b"a.docx", Text("a.docx")):
            self.refused("bad_input:name", docx(), name)

    def test_only_the_two_endings(self):
        for name in ("", "docx.", "a.docm", "a.pptm", "a.dotx", "a.doc", "a.docx ", "a"):
            with self.subTest(name=name):
                self.refused("bad_input:name", docx(), name)

    def test_too_large(self):
        with mock.patch.object(office_zip, "MAX_INPUT", len(docx()) - 1):
            self.refused("too_large", docx())
        with mock.patch.object(office_zip, "MAX_INPUT", len(docx())):
            self.assertEqual(check(docx(), "a.docx"), "docx")

    def test_an_old_ole_document_is_not_office(self):
        self.refused("not_office:ole", OLE + bytes(600))

    def test_an_unforeseen_failure_is_refused(self):
        with mock.patch.object(office_zip, "_members", side_effect=MemoryError):
            self.refused("not_office:error", docx())


class ArchiveTests(Gate):
    def bad(self, raw: bytes) -> None:
        self.refused("not_office:zip", raw)

    def test_end_record(self):
        for raw in (b"", b"PK", bytes(100), docx()[:-1], docx() + b"x", docx()[:200]):
            self.bad(raw)
        for end in ({"sig": b"PK\x05\x05"}, {"comment": b"hi"}, {"disk": 1}, {"first": 1}, {"here": 4}, {"shift": 1}, {"grow": 1},
                    {"pad": b"x"}, {"count": 4}):
            with self.subTest(end=end):
                self.bad(pack(*parts(), **end))

    def test_a_comment_is_refused_even_when_its_bytes_are_missing(self):
        self.bad(docx()[:-2] + b"\1\0")

    def test_zip64_locator(self):
        self.bad(docx(member("word/x.xml", note=b"PK\x06\x07" + bytes(16))))
        self.assertEqual(check(docx(member("word/x.xml", note=b"PK\x06\x08" + bytes(16))), "a.docx"), "docx")

    def test_member_cap(self):
        with mock.patch.object(office_zip, "MAX_MEMBERS", 4):
            self.refused("too_large:members", docx())
        with mock.patch.object(office_zip, "MAX_MEMBERS", 5):
            self.assertEqual(check(docx(), "a.docx"), "docx")

    def test_central_entry(self):
        for lie in ({"sig": b"PK\x01\x03"}, {"disk": 1}, {"flags": 0x20}, {"method": 12}):
            with self.subTest(lie=lie):
                self.bad(docx(member("word/x.xml", **lie)))

    def test_extra_field(self):
        one = b"\x20\xa2\3\0abc"
        for side in ("extra", "lextra"):
            for extra in (b"\1\0\0\0", b"\x75\x70\0\0", b"\x20\xa2\5\0abc", b"\x20\xa2\0", one + b"\1\0\0\0",
                          one + b"\x75\x70\1\0a", one + b"\0", one + b"\x20\xa2\4\0abc"):
                with self.subTest(side=side, extra=extra):
                    self.bad(docx(member("word/x.xml", **{side: extra})))
            for extra in (one, one + one, bytes(4), one + bytes(8)):
                with self.subTest(side=side, extra=extra):
                    self.assertEqual(check(docx(member("word/x.xml", **{side: extra})), "a.docx"), "docx")

    def test_extra_field_is_walked_without_copies(self):
        class Watched(bytes):
            copies = 0

            def __getitem__(self, key):
                Watched.copies += 1
                return super().__getitem__(key)

        office_zip._extra(Watched(65532), 0, 65532)
        self.assertEqual(Watched.copies, 0)

    def walked(self, raw: bytes) -> tuple[object, int]:
        field = mock.Mock(size=4)
        field.unpack_from.side_effect = struct.Struct("<2H").unpack_from
        with mock.patch.object(office_zip, "_FIELD", field):
            return check(raw, "a.docx"), field.unpack_from.call_count

    def test_extra_field_costs_one_step_for_each_record(self):
        for side in ("extra", "lextra"):
            with self.subTest(side=side):
                self.assertEqual(self.walked(docx(member("word/x.xml", **{side: bytes(4000)}))), ("docx", 1000))

    def test_local_extra_fields_that_share_bytes_are_not_walked(self):
        # each header claims the later headers as its extra field
        nested = [member(f"word/x{i}.xml", b"", method=0, lxlen=20_000) for i in range(50)]
        raw = docx(*nested, member("word/z.xml", bytes(60_000), method=0))
        self.assertEqual(self.walked(raw), (Refused("not_office:zip"), 0))

    def test_local_header_repeats_the_central_entry(self):
        for lie in ({"lflags": 2}, {"lmethod": 0}, {"lname": b"word/y.xml"}, {"local": (1, 2, 3)},
                    {"local": (0, 0, 0)}, {"at": 1}):
            with self.subTest(lie=lie):
                self.bad(docx(member("word/x.xml", **lie)))

    def test_descriptor(self):
        crc = zlib.crc32(b"<a/>")
        good = struct.pack("<3L", crc, 4, 4)
        x = {"flags": 8, "method": 0, "local": (0, 0, 0)}
        for desc in (good, b"PK\x07\x08" + good):
            self.assertEqual(check(docx(member("word/x.xml", desc=desc, **x)), "a.docx"), "docx")
        self.bad(docx(member("word/x.xml", desc=b"PK\x07\x08" + struct.pack("<3L", crc, 4, 5), **x)))
        self.bad(docx(member("word/x.xml", desc=good, **{**x, "local": (1, 0, 0)})))

    def test_shared_bytes(self):
        inner = pack(member("word/y.xml", method=0))[:44]
        members = parts(member("word/x.xml", b"<a><!--" + inner + b"--></a>", method=0))
        at = pack(*members).index(inner)
        self.bad(pack(*members, member("word/y.xml", method=0, at=at)))

    def test_data_cannot_run_into_the_directory(self):
        self.bad(docx(member("word/x.xml", flags=8, method=0, local=(0, 0, 0))))

    def test_bytes_that_no_member_claims(self):
        spare = member("word/x.xml", b"<a>hidden</a>")
        hidden = pack(spare)[:-22]
        for extra in (b"\0", b"MZ", hidden):
            first, *rest = parts(spare)
            forms = {"before the first": pack({**first, "before": extra}, *rest),
                     "between two": pack(first, *rest[:-1], {**spare, "before": extra}),
                     "before the directory": pack(first, *rest, after=extra)}
            for where, raw in forms.items():
                with self.subTest(where=where, extra=extra[:4]):
                    self.bad(raw)
                    self.assertEqual(office_zip.check_for_reading(raw, "a.docx"), Refused("not_office:zip"))
        self.bad(pack(count=0, after=b"spare"))

    def test_member_data(self):
        for lie in ({"crc": 1}, {"usize": 3}, {"usize": 5}, {"tail": b"x"}, {"usize": 5, "method": 0}):
            with self.subTest(lie=lie):
                self.bad(docx(member("word/x.xml", **lie)))
        # every byte is there, the end of the stream is not
        self.bad(docx(member("word/x.xml", flush=zlib.Z_SYNC_FLUSH)))


class PartTests(Gate):
    def test_manifest_cap(self):
        for swap in ({"types": types() + b" " * office_zip.MAX_MANIFEST},
                     {"links": rels() + b" " * office_zip.MAX_MANIFEST}):
            self.refused("too_large:manifest", docx(**swap))
        big = member("word/x.RELS", rels() + b" " * office_zip.MAX_MANIFEST)
        self.refused("too_large:manifest", docx(big))
        self.assertEqual(check(docx(body=b"<a/>" + b" " * office_zip.MAX_MANIFEST), "a.docx"), "docx")

    def test_xml_caps(self):
        depth, wide = office_zip.MAX_DEPTH, office_zip.MAX_ATTRIBUTES
        for size, answer in ((0, "docx"), (1, Refused("too_large:xml"))):
            deep = b"<a>" * (depth + size) + b"</a>" * (depth + size)
            row = " ".join(f'a{i}=""' for i in range(wide + size))
            self.assertEqual(check(docx(body=deep), "a.docx"), answer)
            self.assertEqual(check(docx(body=f"<a {row}/>".encode()), "a.docx"), answer)
        with mock.patch.object(office_zip, "MAX_ELEMENTS", 10):  # types 5, root 2, body 1, links 2
            self.assertEqual(check(docx(), "a.docx"), "docx")
        with mock.patch.object(office_zip, "MAX_ELEMENTS", 9):
            self.refused("too_large:xml", docx())

    def test_relationship_cap_is_over_the_whole_file(self):
        with mock.patch.object(office_zip, "MAX_RELATIONSHIPS", 2):  # root 1, links 1; the rows of types are not counted
            self.assertEqual(check(docx(), "a.docx"), "docx")
            self.refused("too_large:xml", docx(member("word/_rels/x.xml.RELS", rels(rel("image", "x.png")))))
            # the row over the cap is counted before it is judged, and nothing after it is read
            over = rel("image", "x.png")
            for last in ('<Relationship a="b"/>', over + "<", over + rel("oleObject", "x.png")):
                with self.subTest(last=last[:40]):
                    self.refused("too_large:xml", docx(links=rels(over, last)))
        with mock.patch.object(office_zip, "MAX_RELATIONSHIPS", 1):
            self.refused("too_large:xml", docx())

    def test_rows_over_the_relationship_cap_are_never_kept(self):
        self.assertEqual(office_zip.MAX_RELATIONSHIPS, 20_000)
        row = '<Relationship Id="" Type="" Target=""/>'
        for over, answer, judged in ((0, "docx", 20_000), (1, Refused("too_large:xml"), 10_001)):
            raw = docx(member("word/_rels/x.xml.rels", rels(row * (9_999 + over))), links=rels(row * 10_000))
            with mock.patch.object(office_zip, "_AWAY", mock.Mock(match=mock.Mock(return_value=None))) as away:
                with self.subTest(over=over):
                    self.assertEqual(check(raw, "a.docx"), answer)
                    self.assertEqual(away.match.call_count, judged)  # none of the part that goes over

    def test_one_unfinished_tag_is_capped(self):
        big = b"x" * (office_zip.MAX_TAG + 2 * office_zip._CHUNK)
        blank = b" " * len(big)
        # each part is broken after the long tag: the cap must answer first
        for body in (b"<a b='" + big + b"'/><", b"<" + big + b"/><", b"<a" + blank + b"/><", b"<a></a" + blank + b"><",
                     b"<a><b/><c d='" + big, b"<!--" + big + b"--><", b"<?p " + big + b"?><",
                     ("<a b='" + "x" * (len(big) // 2) + "'/><").encode("utf-16")):
            with self.subTest(body=body[:12]):
                self.refused("too_large:xml", docx(body=body))

    def test_a_tag_of_many_attributes_is_refused_before_they_are_built(self):
        body = b"<a " + b" ".join(b"a%d=''" % i for i in range(400_000)) + b"/>"
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(office_zip._No, "too_large:xml"):
                office_zip._xml(body, [10])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_xml_is_fed_in_chunks(self):
        fed: list[int] = []
        real = office_zip.expat.ParserCreate

        class Parser:
            def __init__(self):
                object.__setattr__(self, "inner", real())

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def __setattr__(self, name, value):
                setattr(self.inner, name, value)

            def Parse(self, data, final):
                fed.append(len(data))
                return self.inner.Parse(data, final)

        with mock.patch.object(office_zip.expat, "ParserCreate", Parser):
            office_zip._xml(b"<a>" + b"x" * 200_000 + b"</a>", [10])
        self.assertEqual(sum(fed), 200_007)
        self.assertLessEqual(max(fed), 64 * 1024)

    def test_reader_works_without_reparse_deferral_switch(self):
        real = office_zip.expat.ParserCreate

        class Parser:
            def __init__(self):
                object.__setattr__(self, "inner", real())

            def __getattr__(self, name):
                if name == "SetReparseDeferralEnabled":
                    raise AttributeError(name)
                return getattr(self.inner, name)

            def __setattr__(self, name, value):
                setattr(self.inner, name, value)

        with mock.patch.object(office_zip.expat, "ParserCreate", Parser):
            self.assertEqual(check(docx(), "a.docx"), "docx")
            self.refused("dtd", docx(body=b"<!DOCTYPE a><a/>"))

    def test_neg_manifest_with_a_prefix_stays_refused_here(self):
        good = types().decode().replace("xmlns=", "xmlns:ct=")
        for tag in ("Types", "Default", "Override"):
            good = good.replace(f"<{tag} ", f"<ct:{tag} ").replace(f"</{tag}>", f"</ct:{tag}>")
        self.refused("not_office:manifest", docx(types=good.encode()))

    def test_long_parts_of_short_tags_and_long_text_pass(self):
        size = office_zip.MAX_TAG
        for body in (b"<a>" + b"x" * (3 * size) + b"</a>", b"<a><![CDATA[" + b"x" * (3 * size) + b"]]></a>",
                     b"<a>" + b"<b c='d'/>" * (2 * size // 10) + b"</a>", b"<a b='" + b"x" * (size - 9) + b"'/>",
                     b"<a>" + (b"<b c='" + b"x" * (size // 2) + b"'/>") * 5 + b"</a>",
                     # a legal tag that expat would look at again only after another 1 MiB, if it deferred
                     b"<a>" + b" " * 56000 + b"<b c='" + b"x" * 1000000 + b"'/>" + b"<b/>" * (size // 2) + b"</a>",
                     ("<a>" + "\u015f" * size + "</a>").encode("utf-8")):
            with self.subTest(body=body[:12]):
                self.assertEqual(check(docx(body=body), "a.docx"), "docx")

    def test_siblings_are_not_depth(self):
        self.assertEqual(check(docx(body=b"<a>" + b"<b/>" * 500 + b"</a>"), "a.docx"), "docx")

    def test_encoding_is_a_closed_list(self):
        self.refused("not_office:xml", docx(body=b'<?xml version="1.0" encoding="cp037"?><a/>'))
        self.refused("not_office:xml", docx(body=b'<?xml version="1.0" encoding="iso-8859-9"?><a/>'))
        for head in ('version="1.0"', 'version="1.0" encoding="US-ASCII"'):
            self.assertEqual(check(docx(body=f"<?xml {head}?><a/>".encode()), "a.docx"), "docx")
        wide = '<?xml version="1.0" encoding="UTF-16"?><a/>'.encode("utf-16")
        self.assertEqual(check(docx(body=wide), "a.docx"), "docx")

    def test_broken_xml(self):
        for body in (b"", b"<a>", b"<a/><b/>", b"x"):
            self.refused("not_office:xml", docx(body=body))

    def test_manifest_has_one_plain_form(self):
        good = types().decode()
        ns = f'xmlns="{PKG}content-types"'
        for bad in (good.replace("Types", "Type"), good.replace(ns, ""), good.replace(ns, 'xmlns="urn:x"'),
                    good.replace(ns, ns + ' a="b"'), good.replace("<Default ", '<Default a="b" ', 1),
                    good.replace("<Default ", "<default ", 1), good.replace("</Types>", "<a/></Types>"),
                    good.replace(' ContentType="image/png"', ""),
                    good.replace("</Types>", '<a><Default Extension="q" ContentType="q"/></a></Types>')):
            with self.subTest(bad=bad[60:200]):
                self.refused("not_office:manifest", docx(types=bad.encode()))
        self.assertEqual(check(docx(types=good.replace(ns, ns + ' xmlns:x="urn:x"').encode()), "a.docx"), "docx")
        nested = rel("image", "x.png")[:-2] + ">" + rel("image", "y.png") + "</Relationship>"
        self.refused("not_office:manifest", docx(links=rels(nested)))
        self.refused("not_office:manifest", docx(links=types()))

    def test_every_part_has_one_type(self):
        self.refused("not_office:types", docx(member("word/x.bin")))
        self.refused("not_office:types", pack(*parts()[1:]))
        self.refused("duplicate", docx(types=types('<Default Extension="PNG" ContentType="image/gif"/>')))
        self.refused("duplicate", docx(types=types(
            '<Override PartName="/Word/document.xml" ContentType="application/xml"/>')))

    def test_an_empty_type_is_refused(self):
        for empty in ("", " ", "&#9;", "\u00a0"):
            for row in (f'<Override PartName="/word/media/image1.png" ContentType="{empty}"/>',
                        f'<Default Extension="gif" ContentType="{empty}"/>'):
                with self.subTest(row=row):
                    self.refused("not_office:types", docx(types=types(row)))

    def test_types_ignore_case(self):
        row = '<Default Extension="GIF" ContentType="image/gif"/>'
        self.assertEqual(check(docx(member("word/a.gif"), types=types(row)), "a.docx"), "docx")

    def test_one_main_part_that_exists(self):
        main = rel("officeDocument", "word/document.xml")
        for root in (rels(), rels(main, main), rels(rel("officeDocument", "word/other.xml")),
                     rels(main.replace("schemas.openxmlformats.org", "purl.oclc.org"))):
            self.refused("not_office:main", docx(root=root))
        self.refused("not_office:main", docx(root=rels(rel("image", "word/media/image1.png")), links=rels(main)))
        self.refused("wrong_kind", docx(root=rels(rel("officeDocument", "word/media/image1.png"))))


BOOK = OOXML + "spreadsheetml.sheet"
CHART_TYPE = OOXML + "drawingml.chart+xml"
AWAY = ' TargetMode="External"'
SHEET = b"PK\x03\x04 not a real workbook: whoever opens it fails"


def chart_types(main: str = DOCX, part: str = "/word/document.xml", top: str = "word", book: str = BOOK) -> bytes:
    return types(f'<Default Extension="xlsx" ContentType="{book}"/>',
                 f'<Override PartName="/{top}/charts/chart1.xml" ContentType="{CHART_TYPE}"/>', main=main, part=part)


def chart(*more: str, top: str = "word", target: str = "../embeddings/Sheet1.xlsx", kind: str = "package",
          mode: str = "", sheet: bytes = SHEET, book: str = "Sheet1.xlsx", **kw) -> list[dict]:
    """A chart, its relationships (``more`` after the workbook's) and the workbook, in that order."""
    return [
        member(f"{top}/charts/chart1.xml", b"<c:chartSpace xmlns:c='urn:c'/>"),
        member(f"{top}/charts/_rels/chart1.xml.rels", rels(rel(kind, target, mode), *more)),
        member(f"{top}/embeddings/{book}", sheet, **kw),
    ]


def deck(*extra: dict, links: bytes | None = None, **swap) -> bytes:
    return pack(
        member("[Content_Types].xml", chart_types(PPTX, "/ppt/presentation.xml", "ppt")),
        member("_rels/.rels", rels(rel("officeDocument", "ppt/presentation.xml"))),
        member("ppt/presentation.xml"),
        member("ppt/slides/slide1.xml"),
        member("ppt/slides/_rels/slide1.xml.rels", links or rels(rel("chart", "../charts/chart1.xml"))),
        *(extra or chart(top="ppt", **swap)))


class ReadingTests(Gate):
    """``check_for_reading``: two things more than ``check``, and nothing else."""

    def reads(self, raw: bytes, links: int = 0, charts: int = 0, name: str = "a.docx") -> None:
        self.assertEqual(check_for_reading(raw, name), Readable(name.rpartition(".")[2], links, charts))

    def unread(self, reason: str, raw: object, name: object = "a.docx") -> None:
        self.assertEqual(check_for_reading(raw, name), Refused(reason))
        self.assertIsInstance(check(raw, name), Refused)

    def test_a_document_with_web_links_is_readable(self):
        targets = ("https://example.org/a?b=c&amp;d#e", "http://example.org", "mailto:a@example.org?subject=x%20y",
                   "HTTPS://EXAMPLE.ORG/", "https://example.org/a b", "https://\u00f6rnek.example/\u015f")
        self.reads(docx(links=rels(*[rel("hyperlink", t, AWAY, f"rId{i}") for i, t in enumerate(targets)])), links=6)
        # links are counted over all parts, a place inside the document is not one of them
        notes = member("word/_rels/footnotes.xml.rels", rels(rel("hyperlink", targets[0], AWAY)))
        self.reads(docx(notes, links=rels(rel("hyperlink", targets[1], AWAY), rel("hyperlink", "#top"))), links=2)

    def test_a_deck_with_a_chart_is_readable(self):
        self.reads(deck(), charts=1, name="a.pptx")
        self.reads(deck(links=rels(rel("chart", "../charts/chart1.xml"),
                                   rel("hyperlink", "https://example.org", AWAY, "rId2"))), 1, 1, "a.pptx")
        self.reads(docx(*chart(), types=chart_types()), charts=1)

    def test_the_order_of_the_archive_and_the_form_of_the_target_do_not_matter(self):
        self.reads(docx(*chart()[::-1], types=chart_types()), charts=1)
        for target in ("/word/embeddings/Sheet1.xlsx", "../Embeddings/sheet1.XLSX", " ../embeddings/Sheet1.xlsx ",
                       "../../word/embeddings/Sheet1.xlsx"):
            with self.subTest(target=target):
                self.reads(docx(*chart(target=target), types=chart_types()), charts=1)
        for book in ("Microsoft Excel (1) - a..b.xlsx", ".x.xlsx", "Tablo%20%C3%A7.xlsx", "a&amp;b,[1]=~.xlsx"):
            with self.subTest(book=book):
                self.reads(docx(*chart(book=book.replace("&amp;", "&"), target="../embeddings/" + book),
                                types=chart_types()), charts=1)

    def test_what_check_accepts_is_readable(self):
        self.reads(docx())
        self.reads(docx(links=rels(rel("image", "missing.xlsx"))))  # no workbook in the file, so nothing to guard
        self.reads(docx(chart()[0], types=chart_types()), charts=1)  # a chart that has no workbook
        self.assertEqual(check(docx(chart()[0], types=chart_types()), "a.docx"), "docx")

    def test_neg_check_still_refuses_both(self):
        for target in ("https://example.org/", "http://example.org/", "mailto:a@example.org"):
            self.refused("external", docx(links=rels(rel("hyperlink", target, AWAY))))
        self.refused("embedded", deck(), "a.pptx")
        self.refused("embedded", docx(*chart(), types=chart_types()))
        self.refused("embedded", docx(*chart()[:2], types=chart_types()))

    def test_neg_external_image_template_and_data_link_refused(self):
        for kind in ("image", "attachedTemplate", "frame", "subDocument", "externalLink", "mailMergeSource", "video",
                     "officeDocument", "Hyperlink", "hyperlink/", "http://purl.oclc.org/ooxml/officeDocument/relationships/hyperlink"):
            with self.subTest(kind=kind):
                self.unread("external", docx(links=rels(rel(kind, "https://example.org/x", AWAY))))
        # the data of a chart that lives in another file, beside its own workbook or not
        for kind in ("oleObject", "package"):
            with self.subTest(kind=kind):
                self.unread("embedded", docx(*chart(rel(kind, "https://example.org/x.xlsx", AWAY, "rId2")),
                                             types=chart_types()))
        self.unread("embedded", docx(*chart(mode=AWAY), types=chart_types()))

    def test_neg_file_unc_and_script_targets_refused(self):
        for target in ("file:///C:/a.docx", "\\\\host\\share", "//host/share", "javascript:alert(1)", "ms-word:ofe|u|https://x",
                       "ms-msdt:/id", "ftp://example.org/", "data:text/html,x", "vbscript:x", "a.docx", "#top", "",
                       "https:", "https://", "https:///x", "https:/example.org", "https:\\\\host\\x", "https://\\host",
                       "https://host\\x", "https://?x", "mailto:", "mailto:?x", " https://example.org",
                       "&#9;https://example.org", "https://a&#10;b", "https://a&#127;b", "https://a&#133;b",
                       "http\u017f://example.org", "xhttps://example.org", "file:x?https://example.org"):
            with self.subTest(target=target):
                self.unread("external", docx(links=rels(rel("hyperlink", target, AWAY))))
        for mode in ("", ' TargetMode="Internal"', ' TargetMode="external"', ' TargetMode="External "'):
            with self.subTest(mode=mode):
                self.unread("external", docx(links=rels(rel("hyperlink", "https://example.org/", mode))))

    def test_neg_workbook_without_a_chart_refused(self):
        sheet = chart()[2]
        own = rels(rel("package", "embeddings/Sheet1.xlsx"))
        self.unread("embedded", docx(sheet, types=chart_types()))  # nobody names it
        self.unread("embedded", docx(sheet, links=own, types=chart_types()))
        self.unread("embedded", docx(*chart(), links=own, types=chart_types()))  # a chart and the document
        self.unread("embedded", docx(*chart(), root=rels(rel("officeDocument", "word/document.xml"),
                                                         rel("package", "word/embeddings/Sheet1.xlsx")), types=chart_types()))
        # a second one that the chart does not name, and a chart that names none that is there
        self.unread("embedded", docx(*chart(), member("word/embeddings/Sheet2.xlsx", SHEET), types=chart_types()))
        self.unread("embedded", docx(*chart(target="../embeddings/Sheet2.xlsx"), types=chart_types()))
        self.unread("embedded", docx(*chart(target="../media/image1.png")[:2], types=chart_types()))
        # the relationships of a chart count only from the place that is the chart's own
        stray = member("word/charts/chart1.xml.rels", rels(rel("package", "../embeddings/Sheet1.xlsx")))
        self.unread("embedded", docx(chart()[0], stray, sheet, types=chart_types()))
        # nor from a folder whose name only ends like the right one and, cut, spells the chart's
        glued = types(f'<Default Extension="xlsx" ContentType="{BOOK}"/>',
                      f'<Override PartName="/word/xchart1.xml" ContentType="{CHART_TYPE}"/>')
        stray = member("word/x_rels/chart1.xml.rels", rels(rel("package", "embeddings/Sheet1.xlsx")))
        self.unread("embedded", docx(member("word/xchart1.xml"), stray, sheet, types=glued))
        # a part is a chart by its type, not by its name
        plain = types(f'<Default Extension="xlsx" ContentType="{BOOK}"/>')
        self.unread("embedded", docx(*chart(), types=plain))

    def test_neg_workbook_used_as_something_else_refused(self):
        for target in ("embeddings/Sheet1.xlsx", "/word/embeddings/sheet1.XLSX", "embeddings/Sheet1%2Exlsx"):
            with self.subTest(target=target):
                self.unread("embedded", docx(*chart(), links=rels(rel("image", target)), types=chart_types()))
        for kind in ("package/", "Package", "oleObject"):
            with self.subTest(kind=kind):
                self.unread("embedded", docx(*chart(kind=kind), types=chart_types()))

    def test_neg_other_target_that_a_reader_may_take_for_the_workbook_refused(self):
        for target in ("embeddings/Sheet1.xlsx?x.png", "embeddings/Sheet1.xlsx#x.png", "embeddings/Sheet1.xlsx;x.png",
                       "embeddings/Sheet1.xlsx/x/..", "embeddings/Sheet1.xlsx/.", "embeddings/Sheet1.xlsx/",
                       "embeddings/Sheet1.xlsx%00.png", "embeddings/Sheet1.xlsx%23.png", "embeddings/Sheet1.xlsx%3Fx.png",
                       "embeddings/\u017fheet1.xlsx.png", "../../word/embeddings/Sheet1.xlsx.png",
                       "embeddings/Sheet1.xlsx", "embeddings/Sheet1.%78lsx"):
            with self.subTest(target=target):
                self.unread("embedded", docx(*chart(), links=rels(rel("image", target)), types=chart_types()))

    def test_picture_named_xlsx_png_is_accepted(self):
        for name in ("report.xlsx.png", "Sheet1.xlsx.png", "my report.xlsx (2).png", "Budget.XLSX-1.png"):
            for target in ("media/" + name, "/word/media/" + name, "../word/media/" + name.replace(" ", "%20")):
                with self.subTest(target=target):
                    self.reads(docx(*chart(), member("word/media/" + name, b"\x89PNG\r\n"),
                                    links=rels(rel("image", target)), types=chart_types()), charts=1)

    def test_an_extended_chart_is_a_chart(self):
        kinds = types(f'<Default Extension="xlsx" ContentType="{BOOK}"/>',
                      '<Override PartName="/word/charts/chart1.xml" ContentType="application/vnd.ms-office.chartex+xml"/>')
        self.reads(docx(*chart(), types=kinds), charts=1)
        self.reads(docx(chart()[0], types=kinds), charts=1)
        self.unread("embedded", docx(*chart(target="../embeddings/Sheet2.xlsx"), types=kinds))
        self.unread("embedded", docx(*chart(), types=kinds.replace(b"chartex", b"chartstyle")))

    def test_neg_workbook_target_that_leaves_the_file_refused(self):
        # each one folds back to the name of the workbook when its ".." parts are resolved as a path
        for target in ("https://evil.example/../../../embeddings/Sheet1.xlsx", "file:///../../embeddings/Sheet1.xlsx",
                       "file://host/../../../embeddings/Sheet1.xlsx", "file:/../../embeddings/Sheet1.xlsx",
                       "\\\\host\\share/../../embeddings/Sheet1.xlsx", "javascript:x/../../embeddings/Sheet1.xlsx",
                       "ms-excel:ofe|u|x/../../embeddings/Sheet1.xlsx", "///word/embeddings/Sheet1.xlsx",
                       "a&#10;b/../../embeddings/Sheet1.xlsx", " file:/../../embeddings/Sheet1.xlsx",
                       "x%3A/../../embeddings/Sheet1.xlsx", "//word/embeddings/Sheet1.xlsx"):
            with self.subTest(target=target):
                self.assertEqual(check_for_reading(docx(*chart(target=target), types=chart_types()), "a.docx"),
                                 Refused("external"))
                self.assertEqual(check_for_reading(deck(target=target.replace("word", "ppt")), "a.pptx"),
                                 Refused("external"))

    def test_neg_workbook_target_that_is_not_a_plain_path_refused(self):
        for target in ("x?/../../embeddings/Sheet1.xlsx", "x#/../../embeddings/Sheet1.xlsx",
                       "x\u00e9/../../embeddings/Sheet1.xlsx", "a b/../../embeddings/Sheet1.xlsx",
                       "x/../../embeddings/Sheet1.xlsx", "../x/../embeddings/Sheet1.xlsx",
                       "/x/../word/embeddings/Sheet1.xlsx", "/../word/embeddings/Sheet1.xlsx",
                       "../embeddings/./Sheet1.xlsx", "../embeddings//Sheet1.xlsx", "..//embeddings/Sheet1.xlsx",
                       "../embeddings/Sheet1.xlsx/", "../embeddings/Sheet1.xlsx/.", "../embeddings/x/../Sheet1.xlsx",
                       "../embeddings/\u017fheet1.xlsx", "../embeddings/Sheet1.xlsx?x", "../embeddings/Sheet1.xlsx#x", ""):
            with self.subTest(target=target):
                self.unread("embedded", docx(*chart(target=target), types=chart_types()))
        # one step above the root, and far above it
        for climb in (3, 6):
            with self.subTest(climb=climb):
                self.unread("embedded", docx(*chart(target="../" * climb + "word/embeddings/Sheet1.xlsx"),
                                             types=chart_types()))

    def test_neg_workbook_name_that_another_reader_takes_for_a_second_one_refused(self):
        # the member has this very name, but a hash or ";" ends the path and an escape is decoded
        for book in ("Sheet1.xlsx#.xlsx", "Sheet1.xlsx;.xlsx", "Sheet%31.xlsx", "Sheet1.xlsx%23.xlsx",
                     "Sheet1.xlsx%00.xlsx", "%252e%252e%252fx.xlsx", "Sheet1%.xlsx", "Sheet1%2.xlsx",
                     "Sheet1%8g.xlsx"):
            with self.subTest(book=book):
                self.unread("embedded", docx(*chart(book=book, target="../embeddings/" + book), types=chart_types()))

    def test_neg_only_a_plain_workbook_in_its_own_place(self):
        for kind in ("application/vnd.ms-excel.sheet.binary.main", OOXML + "oleObject", OOXML + "wordprocessingml.document"):
            with self.subTest(kind=kind):
                self.unread("embedded", docx(*chart(), types=chart_types(book=kind)))
        self.unread("macro", docx(*chart(), types=chart_types(book="application/vnd.ms-excel.sheet.macroEnabled.12")))
        for book in ("Sheet1.png", "Sheet1.xlsx.png", "a/Sheet1.xlsx", "_rels/Sheet1.xlsx.rels", "oleObject1.xlsx"):
            with self.subTest(book=book):
                self.unread("embedded", docx(*chart(book=book, target="../embeddings/" + book), types=chart_types()))
        self.unread("macro", docx(*chart(book="vbaProject.xlsx", target="../embeddings/vbaProject.xlsx"), types=chart_types()))
        # another ending stays refused, also when the manifest calls the part a workbook
        png = types(f'<Override PartName="/word/embeddings/Sheet1.png" ContentType="{BOOK}"/>',
                    f'<Override PartName="/word/charts/chart1.xml" ContentType="{CHART_TYPE}"/>')
        self.unread("embedded", docx(*chart(book="Sheet1.png", target="../embeddings/Sheet1.png"), types=png))
        media = member("word/media/Sheet1.xlsx", SHEET)
        self.unread("embedded", docx(*chart(target="../media/Sheet1.xlsx")[:2], media, types=chart_types()))

    def test_neg_ole_beside_a_chart_refused(self):
        for name in ("word/embeddings/oleObject1.png", "word/activeX/activeX1.xml", "word/afchunk.xml"):
            with self.subTest(name=name):
                self.unread("embedded", docx(*chart(), member(name), types=chart_types()))
        for kind in ("oleObject", "control", "aFChunk"):
            with self.subTest(kind=kind):
                self.unread("embedded", docx(*chart(), links=rels(rel(kind, "x.png")), types=chart_types()))
        for data in (OLE + b"x", SHEET):
            self.unread("embedded", docx(*chart(), member("word/media/image2.png", data), types=chart_types()))
        # an encrypted or old workbook is an OLE file under the name of a workbook
        for data in (OLE + b"x", b"", b"<a/>"):
            self.unread("embedded", docx(*chart(sheet=data), types=chart_types()))

    def test_neg_other_refusals_stay(self):
        link = rels(rel("hyperlink", "https://example.org", AWAY))
        self.unread("macro", docx(member("word/vbaProject.png"), links=link))
        self.unread("signed", docx(member("_xmlsignatures/a.xml"), links=link))
        self.unread("dtd", docx(body=b"<!DOCTYPE a><a/>", links=link))
        self.unread("wrong_kind", docx(links=link), "a.pptx")
        self.unread("bad_input:data", None)
        many = rels(*[rel("hyperlink", "https://example.org", AWAY, f"r{i}") for i in range(3)])
        with mock.patch.object(office_zip, "MAX_RELATIONSHIPS", 3):  # with the one of the root
            self.unread("too_large:xml", docx(links=many))

    def test_the_workbook_is_measured_and_never_opened(self):
        # junk after four bytes: whatever opened or parsed it would fail
        with mock.patch.object(office_zip, "_xml", wraps=office_zip._xml) as parsed:
            self.reads(docx(*chart(), types=chart_types()), charts=1)
        self.assertNotIn(SHEET, [call.args[0] for call in parsed.call_args_list])
        self.unread("zip_bomb", docx(*chart(usize=office_zip.MAX_UNZIPPED), types=chart_types()))
        for lie in ({"usize": 10}, {"crc": 1}):
            with self.subTest(lie=lie):
                self.unread("not_office:zip", docx(*chart(**lie), types=chart_types()))

    def test_the_answer_holds_no_target(self):
        token = "s3cr3t"
        good = check_for_reading(docx(links=rels(rel("hyperlink", f"https://example.org/?t={token}", AWAY))), "a.docx")
        self.assertEqual(vars(good), {"kind": "docx", "links": 1, "charts": 0})
        for kind, target, mode in (("hyperlink", f"ftp://example.org/{token}", AWAY),
                                   ("image", f"https://example.org/{token}", AWAY), ("package", f"{token}.xlsx", "")):
            with self.subTest(kind=kind):
                bad = check_for_reading(docx(links=rels(rel(kind, target, mode))), "a.docx")
                self.assertIsInstance(bad, Refused)
                self.assertNotIn(token, repr(bad))


if __name__ == "__main__":
    unittest.main()
