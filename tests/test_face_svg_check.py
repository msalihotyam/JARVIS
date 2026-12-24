"""CHATPIC1: the closed-list check of an .svg that a model wrote."""
import dataclasses
import unittest
import unittest.mock
from xml.etree import ElementTree

from jarvis.face import svg_check
from jarvis.face.svg_check import Refused, check
from tests.adversarial import HOSTILE_TEXT

NS = 'xmlns="http://www.w3.org/2000/svg"'
CHART = f'''<?xml version="1.0" encoding="UTF-8"?>
<svg {NS} width="600" height="300" viewBox="0 0 600 300">
<!-- a bar chart, a line and a ring -->
<title>Aylık satış</title><desc>javascript: http://example.invalid is only text here</desc>
<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#4f8ef7"/>
<stop offset="100%" stop-color="#1c3f94" stop-opacity="0.8"/></linearGradient></defs>
<rect width="100%" height="100%" fill="#fff"/>
<g stroke="#ddd" stroke-width="1"><line x1="40" y1="50" x2="300" y2="50" stroke-dasharray="4 4"/></g>
<rect x="60" y="120" width="40" height="130" rx="4" fill="url(#g)"/>
<polyline points="60,120 120,80 200,140" fill="none" stroke="crimson" stroke-width="2" stroke-linejoin="round"/>
<circle cx="430" cy="150" r="70" fill="none" stroke="#e67e22" stroke-width="30" stroke-dasharray="220 440"
 stroke-dashoffset="-220" transform="rotate(-90 430 150)"/>
<path d="M520,40 l30,0 a10,10 0 0 1 10,10 v20 h-40 z" fill="rgb(20,120,200)" fill-opacity=".5"/>
<text x="150" y="30" dy=".35em" font-family="'Segoe UI', Arial, sans-serif" font-size="18" font-weight="bold"
 text-anchor="middle">Aylık satış &amp; k&#226;r<tspan font-size="11" fill="gray">bin TL</tspan></text>
</svg>'''.encode()


def svg(body="", head='viewBox="0 0 100 100"'):
    return f"<svg {NS} {head}>{body}</svg>".encode()


class Case(unittest.TestCase):
    def refused(self, code, data):
        self.assertIn(code, svg_check.CODES)
        self.assertEqual(check(data), Refused(code), data[:200] if isinstance(data, bytes) else type(data))

    def passes(self, data):
        """Accepted, and the text that Qt gets is itself accepted and written the same way again."""
        written = check(data)
        self.assertIs(type(written), bytes, written)
        self.assertEqual(check(written), written)
        return written


class RefusedContentTests(Case):
    def test_script_refused(self):
        self.refused("element", svg("<script>1</script>"))
        self.refused("element", svg("<SCRIPT/>"))
        self.refused("element", svg("<g><style>a{}</style></g>"))

    def test_on_attribute_refused(self):
        self.refused("attribute", svg('<rect onload="x()"/>'))
        self.refused("attribute", svg("", 'viewBox="0 0 9 9" onload="x()"'))
        self.refused("attribute", svg('<rect ONCLICK="1"/>'))

    def test_http_href_refused(self):
        self.refused("attribute", svg('<rect href="http://example.invalid/a"/>'))
        self.refused("attribute", svg('<g xlink:href="https://example.invalid/a"/>'))
        self.refused("element", svg('<image href="http://example.invalid/a.png"/>'))
        self.refused("element", svg('<a href="http://example.invalid/a"/>'))

    def test_file_href_refused(self):
        self.refused("element", svg('<image href="file:///C:/a.png"/>'))
        self.refused("attribute", svg('<linearGradient id="a" href="file:///C:/a.svg#b"/>'))

    def test_data_href_refused(self):
        self.refused("element", svg('<image href="data:image/png;base64,AAAA"/>'))
        self.refused("attribute", svg('<path href="data:,x"/>'))

    def test_css_url_outside_refused(self):
        for value in ("url(http://example.invalid/a)", "url(file:///a#b)", "url('#a')", "url( #a)", "URL(#a)",
                      "url(#a) red", "url(//h/a#b)", "url(#a", "url(#a)url(#b)"):
            self.refused("value", svg(f'<linearGradient id="a"/><rect fill="{value}"/>'))
        self.refused("attribute", svg('<rect style="fill:url(http://example.invalid/a)"/>'))

    def test_url_outside_a_paint_refused(self):
        self.refused("value", svg('<linearGradient id="a"><stop stop-color="url(#a)"/></linearGradient>'))
        self.refused("value", svg('<rect width="url(#a)"/>'))

    def test_doctype_refused(self):
        for start in ("<!DOCTYPE svg>", "<!doctype svg>", '<!DocType svg SYSTEM "http://example.invalid/d">'):
            self.refused("doctype", start.encode() + svg())

    def test_entity_refused(self):
        self.refused("doctype", b'<!DOCTYPE svg [<!ENTITY a "b">]>' + svg("<text>&a;</text>"))
        self.refused("doctype", b'<!eNTITY a "b">' + svg())
        self.refused("broken", svg("<text>&a;</text>"))

    def test_doctype_refused_before_the_parser_is_made(self):
        def none(*_args):
            raise AssertionError("parsed")
        with unittest.mock.patch.object(svg_check.expat, "ParserCreate", none):
            self.refused("doctype", b'<!DOCTYPE svg [<!ENTITY a "b">]>' + svg())
            self.refused("doctype", svg("<title><!ENTITY</title>"))

    def test_processing_instruction_refused(self):
        self.refused("instruction", b'<?xml-stylesheet href="http://example.invalid/a.css"?>' + svg())
        self.refused("instruction", svg("<?php 1 ?>"))

    def test_foreign_object_refused(self):
        self.refused("element", svg("<foreignObject><p>a</p></foreignObject>"))

    def test_use_refused(self):
        self.refused("element", svg('<g id="a"/><use href="#a"/>'))
        self.refused("element", svg("<symbol/>"))

    def test_animation_refused(self):
        for name in ("animate", "animateTransform", "animateMotion", "animateColor", "set"):
            self.refused("element", svg(f'<rect><{name} attributeName="x"/></rect>'))

    def test_unknown_element_refused(self):
        for name in ("filter", "pattern", "mask", "clipPath", "marker", "video", "RECT", "svg:rect", "x"):
            self.refused("element", svg(f"<{name}/>"))

    def test_only_an_outer_svg_is_accepted(self):
        self.refused("element", b"<g/>")
        self.refused("element", b"<html/>")
        self.refused("element", svg(svg().decode()))

    def test_unknown_attribute_refused(self):
        for pair in ('style="fill:red"', 'class="a"', 'filter="url(#a)"', 'clip-path="url(#a)"', 'cx="1"', 'Fill="red"',
                     'xmlns:a="b"', 'xml:base="b"', 'marker-end="url(#a)"'):
            self.refused("attribute", svg(f"<rect {pair}/>"))
        self.refused("attribute", svg('<g stroke-dasharray="4"/>'))   # would reach every line below it uncounted

    def test_a_place_on_a_tspan_refused(self):
        for name in ("x", "y", "dx", "dy"):   # Qt ignores it, the lines of a label would run into each other
            self.refused("attribute", svg(f'<text>a<tspan {name}="9">b</tspan></text>'))
        self.refused("attribute", svg('<text dx="9">a</text>'))
        for value in ("20", "1.2em", "1em", ".5", "10.5em"):
            self.refused("value", svg(f'<text dy="{value}">a</text>'))

    def test_text_outside_a_text_element_refused(self):
        self.refused("text", svg("hello"))
        self.refused("text", svg("<g><![CDATA[a]]></g>"))
        self.refused("text", svg("<text>a</text>b"))


class RefusedValueTests(Case):
    def test_number_outside_its_pattern_refused(self):
        for value in ("", " 1", "1 ", "1e5", "1E+2", "1234567", "nan", "inf", "0x1", "1,5", "--1", "1px2", "1em", "١",
                      "calc(1px)", "1;2", "1%%", "1\u00a0"):
            self.refused("value", svg(f'<rect x="{value}"/>'))

    def test_colour_outside_its_pattern_refused(self):
        for value in ("", "#12", "#12345", "#ggg", "Red", "notacolour", "rgb(1,2)", "rgb(1,2,3,4,5)", "rgb(1%,2%,3%)",
                      "hsl(1,2,3)", "inherit", "var(--a)", "red;", "red url(#a)", "transparent"):
            self.refused("value", svg(f'<rect fill="{value}"/>'))
        self.refused("value", svg('<linearGradient><stop stop-color="none"/></linearGradient>'))

    def test_path_data_outside_its_pattern_refused(self):
        for value in ("M0 0 X1", "M0 0;", "M 1e9 0", "M0 0 L 12345678 1", "url(#a)", "M0 0\u2028"):
            self.refused("value", svg(f'<path d="{value}"/>'))
        for value in ("M0 0", "1,2;", "1 2e5"):
            self.refused("value", svg(f'<polygon points="{value}"/>'))

    def test_transform_outside_its_pattern_refused(self):
        for value in ("scale(2)", "matrix(1 0 0 1 0 0)", "skewX(9)", "translate(1", "rotate()", "translate(1 2 3 4)",
                      "Translate(1)", "rotate(1) scale(2)", " ".join(["rotate(1)"] * 9)):
            self.refused("value", svg(f'<g transform="{value}"/>'))
            self.refused("value", svg(f'<linearGradient gradientTransform="{value}"/>'))

    def test_font_outside_the_list_refused(self):
        for value in ("Comic Sans MS", "url(a)", "Arial;", "'Arial", "Arial'", "", ",", "'Arial\", serif"):
            value = value.replace('"', "&quot;")
            self.refused("value", svg(f'<text font-family="{value}">a</text>'))

    def test_wrong_namespace_refused(self):
        self.refused("value", b'<svg xmlns="http://www.w3.org/1999/xhtml" viewBox="0 0 9 9"/>')

    def test_reference_without_a_gradient_refused(self):
        self.refused("reference", svg('<rect fill="url(#a)"/>'))
        self.refused("reference", svg('<rect id="a" fill="url(#a)"/>'))
        self.refused("reference", svg('<linearGradient id="A"/><rect stroke="url(#a)"/>'))
        self.passes(svg('<rect fill="url(#a)"/><radialGradient id="a"/>'))

    def test_id_used_twice_refused(self):
        self.refused("reference", svg('<linearGradient id="a"/><rect id="a"/>'))


class RefusedBytesTests(Case):
    def test_only_bytes_are_read(self):
        class Bytes(bytes):
            pass
        for data in (None, "", CHART.decode(), 1, [], {}, bytearray(CHART), memoryview(CHART), Bytes(CHART)):
            self.refused("bad_data", data)

    def test_too_big_refused(self):
        room = svg_check.MAX_BYTES - len(CHART)
        self.assertEqual(svg_check.MAX_BYTES, 512 * 1024)
        self.passes(CHART + b" " * room)
        self.refused("too_large", CHART + b" " * (room + 1))

    def test_other_encoding_refused(self):
        self.refused("not_utf8", CHART.decode().encode("utf-16"))
        self.refused("not_utf8", CHART.decode().encode("cp1254"))
        for name in ("UTF-16", "UTF-7", "iso-8859-9", "utf8"):
            self.refused("not_utf8", f'<?xml version="1.0" encoding="{name}"?>'.encode() + svg())

    def test_doctype_hidden_by_zero_bytes_refused(self):
        hidden = '<!DOCTYPE svg [<!ENTITY a "b">]>' + svg("<text>&a;</text>").decode()
        for name in ("utf-16-le", "utf-16-be"):   # both are valid UTF-8, and expat would read them as UTF-16
            self.refused("not_utf8", hidden.encode(name))
            self.refused("not_utf8", svg().decode().encode(name))
        self.refused("not_utf8", svg("<text>\0</text>"))

    def test_broken_xml_refused(self):
        for data in (b"", b" ", b"<svg", svg("<g>"), svg("</g>"), svg() + svg(), svg('<g id="a" id="b"/>'),
                     svg("\x01"), svg("<!-- a -- b -->"), CHART[:-1], CHART[: len(CHART) // 2].rsplit(b"<", 1)[0]):
            self.refused("broken", data)

    def test_hostile_text_never_raises_and_never_comes_back(self):
        for text in HOSTILE_TEXT:
            raw = str(text).encode("utf-8", "surrogatepass")
            for data in (raw, svg().replace(b"></svg>", b' id="' + raw + b'"></svg>'), svg("<" + "g/>") + raw):
                result = check(data)
                self.assertTrue(type(result) is bytes or type(result) is Refused and result.code in svg_check.CODES)

    def test_refusal_is_a_frozen_record_of_one_code(self):
        self.assertEqual([one.name for one in dataclasses.fields(Refused)], ["code"])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            Refused("size").code = "x"


class LimitTests(Case):
    def test_too_many_elements_refused(self):
        self.assertEqual(svg_check.MAX_ELEMENTS, 5000)
        self.passes(svg("<g/>" * 4999))
        self.refused("too_many", svg("<g/>" * 5000))

    def test_too_deep_refused(self):
        self.assertEqual(svg_check.MAX_DEPTH, 32)
        self.passes(svg("<g>" * 31 + "</g>" * 31))
        self.refused("too_deep", svg("<g>" * 32 + "</g>" * 32))

    def test_picture_without_a_usable_size_refused(self):
        for head in ("", 'width="100"', 'height="100"', 'width="100%" height="100%"', 'width="100" height="50%"',
                     'width="0" height="9"', 'viewBox="0 0 0 9"', 'viewBox="0 0 9 -9"',
                     'viewBox="0 0 9 .5"', 'viewBox="0 0 0 0" width="9" height="9"'):
            self.refused("size", svg("", head))
        self.refused("value", svg("", 'viewBox="0 0 9"'))
        self.refused("value", svg("", 'width="9" height="-9"'))
        self.passes(svg("", 'width="100px" height="50"'))
        self.passes(svg("", 'viewBox="-5,-5,1,1"'))

    def test_letters_out_of_proportion_refused(self):
        self.passes(svg('<text font-size="100px">a</text>'))
        self.refused("size", svg('<text font-size="100.1">a</text>'))
        self.refused("size", svg('<g font-size="101"><g><text>a</text></g></g>'))       # inherited
        self.refused("size", svg('<text>a<tspan font-size="101">b</tspan></text>'))
        self.refused("size", svg("<text>a</text>", 'viewBox="0 0 9 9"'))                # the start size of Qt
        self.passes(svg('<g font-size="101"><text font-size="9">a</text></g>'))
        for size in ("0", "-1", "-5px"):
            self.refused("size", svg(f'<g font-size="{size}"/>'))

    def test_line_width_out_of_proportion_refused(self):
        self.passes(svg('<rect stroke-width="100"/>'))
        self.refused("size", svg('<rect stroke-width="101"/>'))
        self.refused("size", svg('<g stroke-width="-1"/>'))
        self.passes(svg("<rect/>", 'viewBox="0 0 1 1"'))

    def test_too_many_dashed_elements_refused(self):
        line = '<line stroke-dasharray="4"/>'
        self.assertEqual(svg_check.MAX_DASHED, 50)
        self.passes(svg(line * 50 + '<line stroke-dasharray="none"/>' * 9))
        self.refused("too_many", svg(line * 51))

    def test_too_long_dashed_paths_refused(self):
        self.assertEqual(svg_check.MAX_DASHED_CHARS, 1000)
        half = '<path stroke-dasharray="4" d="{}"/>'.format("M1 1" * 125)
        points = '<polyline stroke-dasharray="4" points="{}"/>'.format("1 1 " * 125)
        self.passes(svg(half + points))
        self.refused("too_many", svg(half + points + '<path stroke-dasharray="4" d="M1 1"/>'))
        self.refused("too_many", svg(points * 2 + '<polygon stroke-dasharray="4" points="1 1"/>'))
        self.passes(svg('<path d="{}"/>'.format("M1 1" * 2500)))

    def test_too_long_outlines_refused(self):
        self.assertEqual(svg_check.MAX_SHAPE_CHARS, 10000)
        half = '<path d="{}"/>'.format("M1 1" * 1250)
        points = '<polyline points="{}"/>'.format("1 1 " * 1250)
        self.passes(svg(half + points))
        self.refused("too_many", svg(half + points + '<path d="M1 1"/>'))
        self.refused("too_many", svg(points * 2 + '<polygon points="1 1"/>'))

    def test_too_many_letters_with_a_line_refused(self):
        self.assertEqual(svg_check.MAX_LINED_LETTERS, 500)
        many = "a b\n" * 125
        lined = f'<text stroke="red">{many}</text>'
        self.passes(svg(lined * 2 + f"<text>{many * 9}</text>"))
        self.refused("too_many", svg(lined * 2 + '<text stroke="red">a</text>'))
        self.refused("too_many", svg(f'<g stroke="red"><text>{many * 2}<tspan>a</tspan></text></g>'))
        self.refused("too_many", svg(f"<text>{many * 3}</text>", 'viewBox="0 0 100 100" stroke="#123456"'))
        self.passes(svg(f'<g stroke="red"><text stroke="none">{many * 9}<tspan>a</tspan></text></g>'))

    def test_letter_with_a_line_wider_than_itself_refused(self):
        self.passes(svg('<text font-size="9" stroke="red" stroke-width="9">a</text>'))
        self.refused("size", svg('<text font-size="9" stroke="red" stroke-width="9.1">a</text>'))
        self.refused("size", svg('<g stroke="red" stroke-width="9"><text>a<tspan font-size="8">b</tspan></text></g>'))
        self.passes(svg('<text font-size="9" stroke-width="50">a</text>'))

    def test_wide_dashed_line_refused(self):
        self.passes(svg('<circle stroke-width="25" stroke-dasharray="50"/>'))
        self.refused("size", svg('<circle stroke-width="25.1" stroke-dasharray="50"/>'))
        self.refused("size", svg('<g stroke-width="26"><circle stroke-dasharray="50"/></g>'))

    def test_too_fine_dashes_refused(self):
        self.passes(svg('<line stroke-width=".1" stroke-dasharray=".1 .1"/>'))
        self.refused("size", svg('<line stroke-width=".1" stroke-dasharray=".1 .09"/>'))   # against the picture
        self.passes(svg('<line stroke-width="20" stroke-dasharray="5"/>'))
        self.refused("size", svg('<line stroke-width="20" stroke-dasharray="4.9"/>'))      # against the line
        self.passes(svg('<line stroke-width="20" stroke-dasharray="5 0 5 0 1 4"/>'))
        self.refused("size", svg('<line stroke-width="20" stroke-dasharray="5 0 5 0 1 3.9"/>'))  # on average
        self.refused("size", svg('<line stroke-width="20" stroke-dasharray="{}"/>'.format("0 " * 1000 + "50")))
        self.refused("size", svg('<line stroke-dasharray="0"/>'))
        self.refused("size", svg('<line stroke-dasharray="-1 9"/>'))
        self.refused("value", svg('<line stroke-dasharray=""/>'))


# The two drawings of the last review: the first ended Qt's process, the second never came back.
FLAT = (f'<svg {NS} viewBox="0 0 999999 1.1"><text font-family="serif" font-style="italic" font-size="999999" '
        'y="100">W</text></svg>').encode()
FAR_AWAY = (f'<svg {NS} opacity="0.5" viewBox="0 0 100 100"><defs><linearGradient id="a" x1="100" y1="100" y2="1.1">'
            '<stop offset="0" stop-color="red"/><stop offset="1" stop-color="blue"/></linearGradient></defs>'
            '<g stroke="url(#a)"><text font-size="1.1">W</text><polyline points="0,25 0.5,999999"/></g></svg>').encode()


class DistanceTests(Case):
    """The sides of the picture and every distance in it stay in proportion."""

    def test_neg_flat_picture_with_huge_letters_refused(self):
        self.assertEqual(svg_check.MAX_RATIO, 20)
        self.refused("size", FLAT)
        for wide, high in ((2000, 100), (30, 1.5)):
            self.passes(svg("", f'viewBox="0 0 {wide} {high}"'))
            self.passes(svg("", f'viewBox="0 0 {high} {wide}"'))
            self.passes(svg("", f'width="{wide}px" height="{high}"'))
            self.refused("size", svg("", f'viewBox="0 0 {wide + .1} {high}"'))
            self.refused("size", svg("", f'viewBox="0 0 {high} {wide + .1}"'))
            self.refused("size", svg("", f'width="{high}" height="{wide + .1}"'))

    def test_neg_coordinates_far_outside_refused(self):
        self.assertEqual(svg_check.FAR, 10)
        self.refused("size", FAR_AWAY)
        both = [(name, f'{key}="{{}}"') for name, keys in (
            ("rect", "x y width height rx ry"), ("circle", "cx cy r"), ("line", "x1 y1 x2 y2"), ("text", "x y"),
            ("linearGradient", "x1 y1 x2 y2"), ("radialGradient", "cx cy fx fy r"), ("g", "font-size"),
            ("line", "stroke-dashoffset")) for key in keys.split()]
        both += [("polyline", 'points="1 1 {} 2"'), ("polygon", 'points="1 {}"'), ("path", 'd="M1 1h{}"'),
                 ("path", 'd="M1 1C1 2 3 4 5-{}"'), ("path", 'd="M0 0a{} 5 0 0 1 9 9"'),
                 ("path", 'd="M0 0a5 {} 0 0 1 9 9"'), ("path", 'd="M0 0a5 5 0 01{} 9"'),
                 ("path", 'd="M0 0A5 5 0 0 1 9 9 5 5 0 10 9 {}"'), ("path", 'd="M0 0A5 5 0 0 1 9 9L{} 1"'),
                 ("line", 'stroke-dasharray="50 {}"'), ("g", 'transform="translate({})"'),
                 ("g", 'transform="translate(1 {})"'), ("g", 'transform="rotate(9 {} 1)"'),
                 ("g", 'transform="rotate(9),translate(1 1) rotate(9 1 {})"'),
                 ("linearGradient", 'gradientTransform="translate(-{})"')]
        for name, form in both:
            with self.subTest(element=name, form=form):
                self.passes(element(name, form.format("1000")))
                self.refused("size", element(name, form.format("1000.1")))
        for name, form in both[:6]:  # the other sign, a unit and a share of the longer side
            if form[0] in "xy":
                self.refused("size", element(name, form.format("-1000.1px")))
            self.passes(element(name, form.format("1000%")))
            self.refused("size", element(name, form.format("1000.1%")))
        self.passes(svg("", 'viewBox="-1000 1000 100 5"'))
        self.refused("size", svg("", 'viewBox="-1000.1 0 100 100"'))
        self.passes(svg('<rect x="2000"/>', 'viewBox="0 0 10 200"'))  # it is the longer side that counts

    def test_neg_wide_line_of_an_element_that_draws_nothing_refused(self):
        self.passes(svg('<g stroke-width="100"/>'))
        self.refused("size", svg('<g stroke-width="100.1"><g stroke-width="1"/></g>'))

    def test_an_angle_is_no_distance(self):
        self.passes(svg('<g transform="rotate(5000) rotate(-5000 1 1)"/><path d="M0 0A5 5 5000 0 1 9 9"/>'))
        self.passes(svg("", 'width="5000" height="5000" viewBox="0 0 10 10"'))  # the size on a page, not written for Qt


def png(wide=2, high=2, more=b""):
    """The outside of a PNG: signature, header and end mark, with anything between them."""
    head = wide.to_bytes(4, "big") + high.to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + head + more + b"\0\0\0\0IEND\xaeB`\x82"


class WholePngTests(unittest.TestCase):
    def test_neg_only_a_whole_png_within_the_caps(self):
        self.assertEqual((svg_check.MAX_SIDE, svg_check.MAX_PNG_BYTES), (1600, 16 * 1024 * 1024))
        whole, room = svg_check.whole_png, svg_check.MAX_PNG_BYTES - len(png())
        for good in (png(), png(1, 1600), png(1600, 1), png(more=bytes(room))):
            self.assertTrue(whole(good))
        for bad in (png(more=bytes(room + 1)), png(1601, 1), png(1, 1601), png(0, 1), png(1, 0), png(2**32 - 1, 1),
                    png()[:-1], png() + b"\0", png()[1:], png().replace(b"IHDR", b"IDAT"), b"", b"\x89PNG\r\n\x1a\n",
                    bytearray(png()), memoryview(png()), png().decode("latin-1"), None, 5, [png()]):
            self.assertFalse(whole(bad), str(bad)[:60])


# Written out here a second time on purpose: a change of the module's own tables has to be made in two places.
DRAWING = "title desc path polyline polygon rect circle ellipse line linearGradient radialGradient g defs text"
SHAPES = "path polyline polygon rect circle ellipse line"
INSIDE = {"": "svg", "svg": DRAWING, "g": DRAWING, "defs": DRAWING, "text": "title desc tspan",
          "tspan": "title desc tspan", "linearGradient": "stop", "radialGradient": "stop", "stop": "", "title": "",
          "desc": ""} | dict.fromkeys(SHAPES.split(), "title desc")
AROUND = {"": (), "svg": (), "tspan": ("svg", "text"), "stop": ("svg", "linearGradient")}   # else directly in the svg
DRAWN = ("id transform fill stroke color opacity fill-opacity stroke-opacity stroke-width stroke-miterlimit fill-rule "
         "stroke-linecap stroke-linejoin ")
LETTERS = DRAWN + "font-size font-family font-weight font-style text-anchor dominant-baseline "
SHAPE = DRAWN + "stroke-dasharray stroke-dashoffset "
GRADIENT = "id gradientUnits gradientTransform spreadMethod "
ATTRIBUTES = {
    "svg": LETTERS + "width height xmlns viewBox version preserveAspectRatio", "g": LETTERS, "defs": "id",
    "title": "id", "desc": "id", "tspan": LETTERS.replace("transform ", ""), "text": LETTERS + "x y dy",
    "path": SHAPE + "d", "polyline": SHAPE + "points", "polygon": SHAPE + "points",
    "rect": SHAPE + "x y width height rx ry", "circle": SHAPE + "cx cy r", "ellipse": SHAPE + "cx cy rx ry",
    "line": SHAPE + "x1 y1 x2 y2", "linearGradient": GRADIENT + "x1 y1 x2 y2",
    "radialGradient": GRADIENT + "cx cy fx fy r", "stop": "id offset stop-color stop-opacity"}
COLOURS = (["red", "#fff", "#A0b1C2", "rgb(1,2,3)", "rgb( 0, 255 ,9 )", "rgba(1,2,3,.5)", "rgba(1,2,3,1)"],
           ["", "Red", "#ffff", "rgb(1,2)", "rgb(1,2,3,.5)", "rgba(1,2,3)", "rgb(256,1,1)", "rgb(-1,1,1)",
            "rgba(1,2,3,1.5)", "rgba(1,2,3,-1)", "RGB(1,2,3)", "red blue", "url(#a) red", "inherit"])
PLACE = (["0", "-1", "+1.5", "10px", "5%", "-.5e-2", "1000"], ["", "1em", "1pt", "1 2", "1,", "1000000", "1e3"])
LENGTH = (["0", "1.5", "10px", "5%"], ["-5", "-0.1px", "-1%", "1em", "", "1 2", "1000000"])
SHARE = (["0", "1", ".5", "0.25"], ["1.1", "-0.1", "50%", "1px", "", "1 0"])
TURNS = (["translate(1)", "translate(1 2)", "translate(1,-2)", "rotate(9)", "rotate(9 1 2)", "rotate(1), translate(2)"],
         ["", "translate()", "translate(1 2 3)", "translate(1,,2)", "rotate(1 2)", "rotate(1 2 3 4)", "scale(1)",
          "Rotate(9)", "rotate(9deg)", "rotate(9"])
PAIRS = (["", "1 2", "1,2 3,4", "1-2.5.5 3", " 1 2 "], ["1", "1 2 3", ",,,,", "1,,2", "1 2,", ",1 2", "M1 2", "1px 2"])
PATHS = (["", "M1 2", "m1 2 3 4z", "M1 2L3 4 5 6H7 8V9", "M0 0C1 2 3 4 5 6S1 2 3 4Q1 2 3 4T5 6Z",
          "M0 0A5 5 0 0 1 9 9", "M0 0a5 5 0 1010 10"],
         ["M", "M 10", "M1 2 3", "L1 2", "z", "M1 2L", "M1 2L3", "M1 2H", "M1 2V", "M1 2C1 2 3 4 5", "M1 2S1 2 3",
          "M1 2Q1 2 3", "M1 2T1", "M1 2z1", "M0 0A5 5 0 2 1 9 9", "M0 0A5 5 0 0 1 9", "M0 0A5 5 0 0 9 9",
          "M1,,2", ",M1 2", "M1 2B1 2", "M1 2 NaN 3"])
# attribute: (accepted, refused); a word list is checked with other case and other text as well.
FORMS = {
    "id": (["a", "_b-1.C", "a" * 64], ["", "1a", "a b", "a" * 65, "é", "a#b", "-a"]),
    "transform": TURNS, "gradientTransform": TURNS, "points": PAIRS, "d": PATHS,
    "fill": (COLOURS[0] + ["none", "currentColor"], COLOURS[1] + ["None", "url(a)", "url(#1)"]),
    "stroke": (COLOURS[0] + ["none", "currentColor"], COLOURS[1] + ["None", "url(a)", "url(#1)"]),
    "color": (COLOURS[0], COLOURS[1] + ["none", "currentColor"]),
    "stop-color": (COLOURS[0], COLOURS[1] + ["none", "currentColor"]),
    "stroke-miterlimit": (["1", "4", "10.5"], ["0", "0.9", "-4", "4px", "4%", ""]),
    "stroke-width": (["0", "2", "1.5px"], ["1%", "1em", "", "1 2", "thin"]),
    "font-size": (["2", "9.5px"], ["9%", "1em", "", "9 9", "small", "9pt"]),
    "stroke-dasharray": (["none", "40", "40 30", "40,30, 20"], ["", "4px", "4%", "None", "4,,4", "4 "]),
    "stroke-dashoffset": (["0", "-220", "1.5"], ["1px", "1%", "", "1 2"]),
    "font-family": (["Arial", "arial, 'Segoe UI', sans-serif", "Courier New"],
                    ["", "Wingdings", "Arial,", "'Arial", "Arial Arial", "Arial;serif", ", ".join(["Arial"] * 9)]),
    "dy": ([".35em", "-0.5em", "0.35em"], ["1em", "1.5em", ".35", "5px", "", "+.3em"]),
    "offset": (["0", "1", ".5", "0%", "100%"], ["1px", "1.1", "101%", "-1%", "-0.1", "50", ""]),
    "viewBox": (["0 0 100 100", "-5,-5,100,100"], ["0 0 100", "0 0 100 100 1", "", "0,,0 9 9", "0 0 9px 9"]),
} | dict.fromkeys(("x", "y", "cx", "cy", "fx", "fy", "x1", "y1", "x2", "y2"), PLACE) | dict.fromkeys(
    ("width", "height", "r", "rx", "ry"), LENGTH) | dict.fromkeys(
    ("opacity", "fill-opacity", "stroke-opacity", "stop-opacity"), SHARE)
WORDS = {
    "fill-rule": "nonzero evenodd", "stroke-linecap": "butt round square", "stroke-linejoin": "miter round bevel",
    "font-weight": "normal bold bolder lighter 100 900", "font-style": "normal italic oblique",
    "text-anchor": "start middle end", "dominant-baseline": "auto middle central hanging alphabetic",
    "gradientUnits": "userSpaceOnUse objectBoundingBox", "spreadMethod": "pad reflect repeat", "version": "1.1",
    "preserveAspectRatio": "xMidYMid", "xmlns": "http://www.w3.org/2000/svg"}
for _name, _words in WORDS.items():
    _swapped = [word.swapcase() for word in _words.split() if word.swapcase() != word]
    FORMS[_name] = (_words.split(), ["", "x", "inherit", "1.2", "0", "950", "xMinYMin", _words + " x"] + _swapped)


def element(name, attributes="", body=""):
    """A drawing with this one element at a place where it may stand."""
    if name == "svg":
        return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" {attributes}>{body}</svg>'.encode()
    text = f"<{name} {attributes}>{body}</{name}>"
    for outer in reversed(AROUND.get(name, ("svg",))[1:]):
        text = f"<{outer}>{text}</{outer}>"
    return svg(text)


class GrammarTests(Case):
    """Which element stands in which, and one full form for every attribute."""

    def test_every_pair_outside_the_table_refused(self):
        self.assertEqual({outer: set(inner) for outer, inner in svg_check._INSIDE.items()},
                         {outer: set(inner.split()) for outer, inner in INSIDE.items()})
        self.assertEqual(set(svg_check._ELEMENTS), set(INSIDE) - {""})
        refused = 0
        for outer in INSIDE:
            for inner in set(INSIDE) - {""}:
                data = element(outer, "", f"<{inner}/>") if outer else f'<{inner} {NS} viewBox="0 0 9 9"/>'.encode()
                with self.subTest(outer=outer, inner=inner):
                    if inner in INSIDE[outer].split():
                        self.passes(data)
                    else:
                        refused += 1
                        self.refused("element", data)
        self.assertEqual(refused, 18 * 17 - sum(len(inner.split()) for inner in INSIDE.values()))

    def test_every_attribute_outside_the_list_of_its_element_refused(self):
        self.assertEqual({name: set(forms) for name, forms in svg_check._ELEMENTS.items()},
                         {name: set(text.split()) for name, text in ATTRIBUTES.items()})
        for name, text in ATTRIBUTES.items():
            for attribute in set(FORMS) - set(text.split()) - {"xmlns"}:
                with self.subTest(element=name, attribute=attribute):
                    self.refused("attribute", element(name, f'{attribute}="{FORMS[attribute][0][-1]}"'))

    def test_every_attribute_has_one_full_form(self):
        self.assertEqual({one for text in ATTRIBUTES.values() for one in text.split()}, set(FORMS))
        for name, text in ATTRIBUTES.items():
            for attribute in text.split():
                good, bad = FORMS[attribute]
                near = [value for one in good for value in (one + ";", ";" + one, "\u00a0" + one, one + "(")]
                near += [] if attribute in ("fill", "stroke") else ["url(#a)"]
                for value in good + bad + near:
                    data = element(name, f'{attribute}="{value}"')
                    if attribute in ("xmlns", "viewBox"):   # they stand there already
                        data = element(name).replace(dict(xmlns=b"http://www.w3.org/2000/svg", viewBox=b"0 0 100 100")[
                            attribute], value.encode(), 1)
                    with self.subTest(element=name, attribute=attribute, value=value[:80]):
                        if value in good:
                            self.passes(data)
                        else:
                            self.refused("value", data)


# The three drawings of the review, and other ways to put a skipped element between a size and its letters.
MISPLACED = [svg(body, head) for body, head in (
    ('<tspan font-size="10"><text y="50">A</text></tspan>', 'viewBox="0 0 100 100" font-size="1000"'),
    ('<tspan font-size="10"><text y="50">A</text></tspan>', 'viewBox="0 0 100 100" font-size="900"'),
    ('<g stroke="black" stroke-width="100"><tspan stroke-width="0.1"><path stroke-dasharray="1" d="M0 0H99"/>'
     '</tspan></g>', 'viewBox="0 0 100 100"'),
    ('<tspan font-size="10"><tspan><text>A</text></tspan></tspan>', 'viewBox="0 0 100 100" font-size="999999"'),
    ('<g font-size="999999"><tspan font-size="10"><g><text>A</text></g></tspan></g>', 'viewBox="0 0 100 100"'),
    ('<text font-size="999999"><tspan font-size="9"><text>A</text></tspan></text>', 'viewBox="0 0 100 100"'),
    ('<g font-size="999999"><stop font-size="9"><text>A</text></stop></g>', 'viewBox="0 0 100 100"'))]


class ResolvedTests(Case):
    """The size and the line width that count for a painted element are the ones that Qt reads."""

    def test_a_size_behind_a_misplaced_element_refused(self):
        for data in MISPLACED:
            self.assertIn(check(data), (Refused("element"), Refused("size"), Refused("attribute")), data[:80])
        for data in MISPLACED[:3]:
            self.refused("element", data)

    def test_an_inherited_size_out_of_proportion_refused(self):
        for size in ("font-size", "stroke-width"):
            inner = '<text>A</text>' if size == "font-size" else '<path d="M0 0H9"/>'
            self.refused("size", svg(f'<g {size}="999999"><g>{inner}</g></g>'))
            self.refused("size", svg(inner, f'viewBox="0 0 100 100" {size}="999999"'))
            self.refused("size", svg(f'<text>a<tspan {size}="999999">b</tspan></text>'))
            self.refused("size", svg(f'<text {size}="-1">a</text>'))
            self.passes(svg(f'<g {size}="50"><g {size}="2">{inner}</g></g>'))
        self.passes(svg('<g font-size="1000"><g font-size="2"><text>A</text></g><rect/></g>'))

    def test_the_counted_values_stand_on_every_painted_element(self):
        body = ('<g font-size="9" stroke-width="3"><text>a<tspan font-size="8">b</tspan></text><rect/>'
                '<g stroke-width="2"><path d="M1 1"/><text stroke-width="4">c</text></g></g><text>d</text><line/>')
        root = ElementTree.fromstring(self.passes(svg(body)))
        seen = [(one.tag.split("}")[1], one.get("font-size"), one.get("stroke-width")) for one in root.iter()]
        self.assertEqual(seen, [
            ("svg", None, None), ("g", None, None), ("text", "9", "3"), ("tspan", "8", "3"), ("rect", None, "3"),
            ("g", None, None), ("path", None, "2"), ("text", "9", "4"), ("text", "16", "1"), ("line", None, "1")])

    def test_a_tspan_in_a_tspan_is_written_beside_it(self):
        written = self.passes(svg('<text font-size="9">a<tspan fill="red" font-size="5">b<tspan stroke-width="2">c'
                                  '</tspan>d</tspan>e</text>'))
        spans = ElementTree.fromstring(written)[0]
        self.assertEqual([(one.text, one.get("fill"), one.get("font-size"), one.get("stroke-width"), len(one))
                          for one in spans],
                         [("b", "red", "5", "1", 0), ("c", "red", "5", "2", 0), ("d", "red", "5", "1", 0)])
        self.assertEqual((spans.text, spans[-1].tail), ("a", "e"))


class WrittenTests(Case):
    def test_only_accepted_words_are_written(self):
        written = self.passes(b'<?xml version="1.0"?>' + svg(
            '<!--WORD1--><title id="WORD2">WORD3</title><desc>WORD4</desc><g id="WORD5"><rect id="WORD6"/></g>'
            '<linearGradient id="kept"/><rect fill="url(#kept)"/><text>&lt;a&gt; &amp;amp; "x"</text>',
            'viewBox="5 5 90 90" width="7" height="7" version="1.1"'))
        self.assertNotIn(b"WORD", written)
        self.assertNotIn(b"<?xml", written)
        root = ElementTree.fromstring(written)
        self.assertEqual(root[-1].text, '<a> &amp; "x"')
        self.assertEqual((root.get("width"), root.get("height"), root.get("version")), (None, None, None))
        self.assertIn(b'id="kept"', written)

    def test_text_without_a_single_change_is_not_given_back(self):
        """The bytes of the model never come back, even when they are the very form that is written."""
        data = self.passes(CHART)
        self.assertNotEqual(data, CHART)
        self.assertNotIn(b"javascript", data)


class AcceptedTests(Case):
    def test_plain_chart_passes(self):
        self.passes(CHART)
        self.passes(b"\xef\xbb\xbf" + CHART)

    def test_declaration_without_an_encoding_passes(self):
        self.passes(b'<?xml version="1.0"?>' + svg())

    def test_words_in_text_are_only_text(self):
        self.passes(svg("<text>&lt;script&gt; javascript: onload= url(http://example.invalid)</text>"))


if __name__ == "__main__":
    unittest.main()
