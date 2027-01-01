"""CHARTFENCE1: a chart fence in a JARVIS answer is a chart in the face and one fixed line on the phone."""

import ast
import json
import pathlib
import sys
import threading
import unittest
from unittest import mock

from jarvis import talk_tg_out as out
from jarvis.face import md_blocks, view
from tests import test_face_reading_qml as reading
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each
from tests.test_face_reading_qml import jarvis
from tests.test_talk_tg_out import S, Clock, clean, ports, reply

from PySide6.QtGui import QColor  # noqa: E402  (after the offscreen setup of the window tests)

LINE = "[grafik: PC'de]"
BASE = {"type": "bar", "title": "Satış", "labels": ["Oca", "Şub"], "series": [{"name": "2026", "values": [3, 4.5]}]}
NL = chr(10)


def body(**change):
    return json.dumps(dict(BASE, **change), ensure_ascii=False)


def fence(text, lang="chart", mark="```", close=True):
    return NL.join([mark + lang, text] + ([mark] if close else []))


def parsed(text):
    return md_blocks.parse(text).blocks


def chart(n_labels=2, n_series=1, **change):
    labels = [f"l{i}" for i in range(n_labels)]
    series = [{"name": f"s{k}", "values": list(range(n_labels))} for k in range(n_series)]
    return body(**dict({"labels": labels, "series": series}, **change))


def padded(size, title="t"):
    """A valid chart body of exactly size UTF-8 bytes (JSON whitespace pads it)."""
    raw = body(title=title)
    return "{" + " " * (size - len(raw.encode("utf-8"))) + raw[1:]


def series(*items):
    return {"series": list(items)}


INVALID = (  # (rule, body text): every one stays today's code block
    ("missing type", json.dumps({k: v for k, v in BASE.items() if k != "type"})),
    ("missing title", json.dumps({k: v for k, v in BASE.items() if k != "title"})),
    ("missing labels", json.dumps({k: v for k, v in BASE.items() if k != "labels"})),
    ("missing series", json.dumps({k: v for k, v in BASE.items() if k != "series"})),
    ("unknown key", body(note="x")),
    ("duplicate key", body()[:-1] + ', "type": "line"}'),
    ("duplicate series key", body(series=[{"name": "a", "values": [1, 2]}]).replace('"values": [1, 2]', '"values": [1, 2], "name": "b"')),
    ("type pie", body(type="pie")),
    ("type upper", body(type="Bar")),
    ("type int", body(type=1)),
    ("type null", body(type=None)),
    ("title 81", body(title="x" * 81)),
    ("title int", body(title=1)),
    ("title list", body(title=["x"])),
    ("labels dict", body(labels={"a": 1})),
    ("labels str", body(labels="ab")),
    ("label int", body(labels=["a", 2])),
    ("label 41", body(labels=["a", "x" * 41])),
    ("labels 51", chart(51)),
    ("series empty", chart(2, 0)),
    ("series 5", chart(2, 5)),
    ("series dict", body(series={"name": "a", "values": [1, 2]})),
    ("series item list", body(**series([1, 2]))),
    ("series extra key", body(**series({"name": "a", "values": [1, 2], "color": "red"}))),
    ("series no name", body(**series({"values": [1, 2]}))),
    ("series no values", body(**series({"name": "a"}))),
    ("name 41", body(**series({"name": "x" * 41, "values": [1, 2]}))),
    ("name int", body(**series({"name": 1, "values": [1, 2]}))),
    ("values str", body(**series({"name": "a", "values": "12"}))),
    ("values short", body(**series({"name": "a", "values": [1]}))),
    ("values long", body(**series({"name": "a", "values": [1, 2, 3]}))),
    ("value bool", body(**series({"name": "a", "values": [True, 2]}))),
    ("value str", body(**series({"name": "a", "values": ["1", 2]}))),
    ("value null", body(**series({"name": "a", "values": [None, None]}))),
    ("value list", body(**series({"name": "a", "values": [[1], 2]}))),
    ("value NaN", body()[:-1].replace("[3, 4.5]", "[NaN, 4.5]") + "}"),
    ("value Infinity", body().replace("[3, 4.5]", "[Infinity, 4.5]")),
    ("value -Infinity", body().replace("[3, 4.5]", "[-Infinity, 4.5]")),
    ("value 1e400", body().replace("[3, 4.5]", "[1e400, 4.5]")),
    ("value 10**400", body().replace("[3, 4.5]", "[1" + "0" * 400 + ", 4.5]")),
    ("top list", json.dumps([BASE])),
    ("top str", json.dumps("chart")),
    ("not json", "{type: bar}"),
    ("trailing junk", body() + " x"),
    ("empty", ""),
    ("deep", deep_json(5000)),
    ("bytes 8193", padded(8193)),
)


class MdChartTest(unittest.TestCase):
    def test_a_valid_closed_fence_is_a_chart_block_with_the_validated_data(self):
        for mark, lang, kind in (("```", "chart", "bar"), ("~~~", "Chart", "line"), ("````", "chart extra", "bar")):
            with self.subTest(mark=mark, lang=lang):
                (b,) = parsed(fence(body(type=kind), lang, mark))
                self.assertEqual((b.kind, b.chart, b.title, b.labels), ("chart", kind, "Satış", ("Oca", "Şub")))
                self.assertEqual(b.series, (("2026", (3.0, 4.5)),))
                self.assertTrue(all(type(v) is float for _, vs in b.series for v in vs))
        crlf = fence(body()).replace(NL, chr(13) + NL)
        self.assertEqual(parsed(crlf), parsed(fence(body())))

    def test_every_invalid_body_is_todays_code_block(self):
        def check(case):
            rule, text = case
            self.assertEqual(parsed(fence(text)), (md_blocks.Block("code", language="chart", text=text),), rule)
        each(self, INVALID, check)

    def test_caps_are_inclusive_and_one_past_is_code(self):
        good = (chart(50), chart(2, 4), body(title="x" * 80), body(labels=["x" * 40, "b"]),
                body(**series({"name": "x" * 40, "values": [1, 2]})), padded(8192), chart(0))
        for text in good:
            with self.subTest(text=text[:60]):
                self.assertEqual(parsed(fence(text))[0].kind, "chart")
        for text in (padded(8193), chart(51), chart(2, 5)):  # negative 4
            (b,) = parsed(fence(text))
            self.assertEqual((b.kind, b.text), ("code", text))
        self.assertEqual(len(padded(8193).encode("utf-8")), 8193)

    def test_the_size_cap_counts_utf8_bytes_and_runs_before_json(self):
        wide = padded(8193, title="ş" * 40)  # fewer than 8193 characters, 8193 bytes
        self.assertLess(len(wide), 8193)
        with mock.patch.object(md_blocks.json, "loads", wraps=json.loads) as loads:
            self.assertEqual(parsed(fence(wide))[0].kind, "code")
            loads.assert_not_called()
            self.assertEqual(parsed(fence(padded(8192)))[0].kind, "chart")
            loads.assert_called_once()

    def test_nan_and_infinity_are_refused_inside_json_parse(self):
        # The later type checks would also drop a None, so pin the parse-time refusal itself.
        for raw in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    json.loads(f"[{raw}]", parse_constant=md_blocks._no_constant)
                text = body(**series({"name": "a", "values": [1, 1]})).replace("1, 1", f"{raw}, 1", 1)
                self.assertIn(raw, text)
                self.assertEqual(parsed(fence(text))[0].kind, "code")

    def test_json_and_math_reach_only_loads_and_isfinite(self):
        def reach(src):
            tree = ast.parse(src)
            bad = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module in ("json", "math")}
            bad |= {f"{n.value.id}.{n.attr}" for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                    and isinstance(n.value, ast.Name) and n.value.id in ("json", "math")} - {"json.loads", "math.isfinite"}
            return bad | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in (
                "open", "eval", "exec", "compile", "__import__", "getattr", "importlib")}
        self.assertEqual(reach(pathlib.Path(md_blocks.__file__).read_text(encoding="utf-8")), set())
        for hostile in ("from json import load", "json.load(f)", "getattr(json, 'load')(f)", "x = __import__",
                        "json.dump(1, f)", "from math import isfinite"):
            with self.subTest(hostile=hostile):
                self.assertTrue(reach(hostile))

    def test_an_unclosed_or_other_language_fence_stays_code(self):
        for text in (fence(body(), close=False), fence(body(), "json"), fence(body(), "charts"), fence(body(), "")):
            with self.subTest(text=text[:12]):
                self.assertEqual([b.kind for b in parsed(text)], ["code"])

    def test_hostile_json_numbers_and_text_never_raise_or_draw(self):
        each(self, HOSTILE_JSON, lambda raw: self.assertEqual(parsed(fence(raw))[0].kind, "code"))

        def number(v):
            try:
                text = body(**series({"name": "a", "values": [v, None if v is None else 1]}))
            except (ValueError, OverflowError):
                return
            got = parsed(fence(text))[0]
            self.assertEqual(got.kind, "chart" if type(v) is float and v == 0 else "code")  # -0.0 is a finite float
        each(self, HOSTILE_NUMBERS, number)

        def text(t):
            got = parsed(fence(body(title=t[:80], labels=[t[:40], "b"])))
            self.assertIn(got[0].kind, ("chart", "code"))
            if got[0].kind == "chart":
                self.assertEqual(got[0].title, t[:80])
        each(self, HOSTILE_TEXT, text)
        for junk in (None, 7, b"```chart", fence(chr(0) * 9000)):
            self.assertIsInstance(md_blocks.parse(junk).blocks, tuple)


class ViewChartTest(unittest.TestCase):
    def test_a_jarvis_chart_is_a_chart_dict(self):
        (d,) = view.blocks_of("jarvis", fence(body(type="line")))
        self.assertEqual((d["t"], d["type"], d["title"], d["labels"]), ("chart", "line", "Satış", ["Oca", "Şub"]))
        self.assertEqual(d["series"], [{"name": "2026", "values": [3.0, 4.5]}])
        self.assertEqual(json.loads(json.dumps(d)), d)

    def test_salih_text_and_invalid_bodies_are_never_charts(self):
        self.assertEqual([d["t"] for d in view.blocks_of("salih", fence(body()))], ["p"])
        (d,) = view.blocks_of("jarvis", fence(chart(51)))
        self.assertEqual((d["t"], d["lang"], d["text"]), ("code", "chart", chart(51)))
        self.assertNotIn("series", d)

    def test_other_kinds_are_unchanged(self):
        text = NL.join(["# Baş", "metin **kalın**", "- a", "| A | B |", "|---|---|", "| 1 | 2 |",
                        "> not", "---", fence("x = 1", "python"), fence("a,b" + NL + "1,2", "csv"), fence(chart(51))])
        with mock.patch.object(md_blocks, "_chart", lambda text, language: None):
            before = view.blocks_of("jarvis", text)
        self.assertEqual(json.dumps(view.blocks_of("jarvis", text)), json.dumps(before))


class QmlChartTest(unittest.TestCase):
    R = reading.ReadingViewTests
    setUp, tearDown, load, _close, at, items, one, js = (R.setUp, R.tearDown, R.load, R._close, R.at, R.items,
                                                        R.one, R.js)

    def test_bar_and_line_charts_draw_without_warnings(self):
        for kind in ("bar", "line"):
            with self.subTest(kind=kind):
                text = fence(body(type=kind, series=[{"name": "a", "values": [1, -2]}, {"name": "b", "values": [0, 5]}]))
                self.load([jarvis("j0", view.blocks_of("jarvis", text))])
                box = self.one("chartBlock")
                self.assertEqual(self.one("chartTitle", box).property("text"), "Satış")
                self.assertGreater(self.one("chartPlot", box).property("width"), 0)
                names = [i.property("text") for i in self.items(under=self.one("chartLegend", box)) if i.inherits("QQuickText")]
                self.assertEqual(names, ["a", "b"])
                axis = [i.property("text") for i in self.items(under=self.one("chartAxis", box)) if i.inherits("QQuickText")]
                self.assertEqual(sorted(axis), ["Oca", "Şub"])
                self.assertEqual(box.property("accessibleName"), "Satış")
                self._close()

    def test_no_data_or_malformed_dicts_draw_nothing_and_never_warn(self):
        bad = ({"t": "chart", "type": "bar", "title": "x", "labels": [], "series": []},  # K41
               {"t": "chart", "type": "line", "title": "x", "labels": ["a"]},
               {"t": "chart", "type": "bar", "title": "x", "labels": ["a", "b"],
                "series": [{"name": "a", "values": ["x", None]}, {"values": 3}]},
               {"t": "chart", "type": "pie", "labels": ["a"], "series": [{"name": "a", "values": [1]}]})
        self.load([jarvis("j0", [bad[0], bad[1]]), jarvis("j1", [bad[2], bad[3]])])
        self.assertEqual(len(self.items("chartBlock")), 2)  # only the two with labels and series

    def ink_rows(self):
        """The rows of the plot with a pixel unlike its top-left corner, from a grab of the window."""
        plot = self.one("chartPlot", self.one("chartBlock"))
        img, at = self.view.grabWindow(), plot.mapToScene(reading.QPointF(0, 0))
        dpr = img.devicePixelRatio()
        x0, y0, w, h = (round(n * dpr) for n in (at.x(), at.y(), plot.property("width"), plot.property("height")))
        bg = img.pixel(x0, y0)
        return sum(any(img.pixel(x, y) != bg for x in range(x0, x0 + w)) for y in range(y0, y0 + h))

    def test_all_zero_huge_and_one_point_data_still_draw(self):  # CDX F2 F3 F4: each was a blank plot
        cases = (("bar", ["a", "b"], [0, 0], 1), ("line", ["a", "b"], [0, 0], 4),
                 ("bar", ["a", "b"], [1.7e308, -1.7e308], 4), ("line", ["a", "b"], [1.7e308, -1.7e308], 4),
                 ("line", ["a"], [5], 4), ("bar", ["a"], [-1e308], 4))
        for kind, labels, values, rows in cases:
            with self.subTest(kind=kind, values=values):
                text = fence(body(type=kind, labels=labels, series=[{"name": "a", "values": values}]))
                self.load([jarvis("j0", view.blocks_of("jarvis", text))])
                self.assertGreaterEqual(self.ink_rows(), rows)
                self._close()

    def line_ink(self, values, others=()):
        """Per label, how many pixels of its slot's middle half hold the first line's colour in the window."""
        names = [{"name": n, "values": v} for n, v in zip("abc", (values, *others))]
        text = fence(body(type="line", labels=[f"l{i}" for i in range(len(values))], series=names))
        self.load([jarvis("j0", view.blocks_of("jarvis", text))])
        box = self.one("chartBlock")
        plot, tone = self.one("chartPlot", box), QColor(self.js(box, "String(tones[0])"))
        img, at = self.view.grabWindow(), plot.mapToScene(reading.QPointF(0, 0))
        dpr, slot = img.devicePixelRatio(), plot.property("width") / len(values)
        rows = range(round(at.y() * dpr), round((at.y() + plot.property("height")) * dpr))
        got = [sum(img.pixelColor(x, y) == tone for y in rows
                   for x in range(round((at.x() + slot * (i + 0.25)) * dpr), round((at.x() + slot * (i + 0.75)) * dpr)))
               for i in range(len(values))]
        self._close()
        return got

    def test_a_null_is_a_gap_in_a_line_in_the_window(self):
        whole, cut = self.line_ink([1, 2, 2, 2, 1]), self.line_ink([1, 2, None, 2, 1])
        self.assertTrue(all(whole), whole)
        self.assertEqual(cut[2], 0)
        self.assertTrue(all(cut[:2] + cut[3:]), cut)
        self.assertEqual(self.line_ink([None, 2, 1])[0], 0)  # a null at an end
        self.assertEqual(self.line_ink([2, 1, None])[2], 0)

    def test_a_lone_point_between_nulls_is_visible(self):
        got = self.line_ink([1, None, 3, None, 2])
        self.assertEqual([n > 0 for n in got], [True, False, True, False, True])

    def test_a_long_series_name_is_elided_inside_a_narrow_legend(self):  # CDX F5
        text = fence(body(series=[{"name": "W" * 40, "values": [1, 2]}, {"name": "b", "values": [2, 1]}]))  # CHARTPOL1: legend needs 2
        self.load([jarvis("j0", view.blocks_of("jarvis", text))])
        self.view.resize(360, 700)
        reading.pump(80)
        legend = self.one("chartLegend", self.one("chartBlock"))
        name = [i for i in self.items(under=legend) if i.inherits("QQuickText")][0]
        self.assertLessEqual(name.property("width"), legend.property("width"))
        self.assertTrue(name.property("truncated"))  # true only when elide cut the text (no maximumLineCount here)


class TelegramChartTest(unittest.TestCase):
    def send(self, text, flt=clean):
        log, client, _ = ports()
        out.step([reply(1, text)], log, client, Clock(), S, redact=flt)
        return [c[1]["text"] for c in client.calls]

    def test_a_valid_or_invalid_chart_fence_is_one_fixed_line(self):
        self.assertEqual(out.CHART_LINE, LINE)
        for inner in (body(), chart(51), "{bozuk", "", deep_json(50)):
            for mark in ("```", "~~~", "  ````"):
                with self.subTest(inner=inner[:20], mark=mark):
                    text = NL.join(["önce", mark + "Chart", inner, mark.strip(), "sonra"])
                    self.assertEqual(self.send(text), [NL.join(["önce", LINE, "sonra"])])

    def test_an_unclosed_chart_fence_is_replaced_to_the_end(self):
        self.assertEqual(self.send(NL.join(["a", "```chart", body(), "devam"])), [NL.join(["a", LINE])])

    def test_the_filter_scans_the_final_text_and_a_secret_outside_is_held(self):
        seen = []

        def spy(text):
            seen.append(text)
            return type("R", (), {"flagged": "GIZLI" in text})()
        self.assertEqual(self.send(NL.join(["x", fence(body())]), spy), [NL.join(["x", LINE])])
        self.assertEqual(seen, [NL.join(["x", LINE])])
        self.assertEqual(self.send(NL.join(["GIZLI", fence(body())]), spy), [out.HELD_LINE])

    def test_text_without_a_chart_fence_is_the_same_object(self):
        for text in ("chart kelimesi", fence("x", "python"), "", *HOSTILE_TEXT):
            self.assertIs(out._charts(text), text)
        self.assertEqual(self.send("düz cevap"), ["düz cevap"])
        for junk in (None, 7, ["```chart"]):
            self.assertIs(out._charts(junk), junk)

    def test_a_broken_scanner_never_leaks_or_raises(self):
        with mock.patch.object(out, "_charts", side_effect=RuntimeError("x")):
            sent = self.send(fence(body()))
        self.assertFalse(any("series" in str(t) for t in sent))

    def test_the_cdx_inputs_follow_the_enclosing_fence(self):  # CDX F1
        one = NL.join(["```text", "~~~chart", "```", "```chart", "~~~", '{"private":1}', "```"])
        self.assertEqual(self.send(one), [NL.join(["```text", "~~~chart", "```", LINE])])
        two = NL.join(["a", "```", "~~~chart", "```", "the rest of the answer"])
        self.assertEqual(self.send(two), [two])
        self.assertIs(out._charts(two), two)

    def test_every_enclosing_fence_shape_agrees_with_the_pc(self):
        b = body()
        cases = (  # (text, phone text): a chart line on the phone exactly where the PC draws a chart
            (NL.join(["```", "~~~chart", b, "~~~", "```", "sonra"]), None),
            (NL.join(["~~~", "```chart", b, "```", "~~~", "sonra"]), None),
            (NL.join(["````text", "```chart", b, "```", "````", "sonra"]), None),
            (NL.join(["~~~text", "```chart", b, "```", "sonra"]), None),  # unclosed outer: code to the end
            (NL.join(["```md", "~~~chart", b, "~~~"]), None),  # unclosed md: code, never read inside
            (NL.join(["````md", "önce", "```chart", b, "```", "````", "sonra"]), NL.join(["````md", "önce", LINE, "````", "sonra"])),
            (NL.join(["`````markdown", "````md", "```chart", b, "```", "````", "`````"]), None),  # md in md stays code
            (NL.join(["```text", "x", "```", "~~~chart", b, "~~~", "sonra"]), NL.join(["```text", "x", "```", LINE, "sonra"])),
            ("\r\n".join(["```text", "~~~chart", "```", "```chart", b, "```"]), NL.join(["```text", "~~~chart", "```", LINE])),
        )
        for text, phone in cases:
            with self.subTest(text=text[:30]):
                sent = out._charts(text)
                self.assertEqual(sent, text if phone is None else phone)
                drawn = sum(block.kind == "chart" for block in parsed(text))
                self.assertEqual(sent.split(NL).count(LINE), drawn)

    def test_hostile_text_inside_the_fence_never_reaches_the_phone(self):
        each(self, HOSTILE_TEXT, lambda t: self.assertEqual(out._charts(fence(t)), LINE))


class ChartRaceTest(unittest.TestCase):
    """A reply streams in; every prefix is code or the whole chart, and the phone never sees the JSON."""

    def test_every_streamed_prefix_is_code_or_the_full_chart(self):
        full = NL.join(["Rapor:", fence(body()), "son"])
        want = [b for b in parsed(full) if b.kind == "chart"]
        self.assertEqual(len(want), 1)
        for n in range(len(full) + 1):
            prefix = full[:n]
            charts = [b for b in parsed(prefix) if b.kind == "chart"]
            self.assertIn(charts, ([], want), n)
            phone = out._charts(prefix)
            self.assertNotIn('"series"', phone, n)
            if "```chart" in prefix:
                self.assertIn(LINE, phone, n)

    def test_two_windows_parsing_at_once_agree(self):  # the Predator and Nitro windows read the same answer
        text = NL.join([fence(body()), fence(chart(51)), fence(body(type="line"))])
        alone = view.blocks_of("jarvis", text)
        got, gate = [None] * 8, threading.Barrier(8)

        def run(i):
            gate.wait()
            got[i] = (view.blocks_of("jarvis", text), out._charts(text))
        threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(got, [(alone, NL.join([LINE, LINE, LINE]))] * 8)


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC_TEXTS = (fence(body()), fence(body(type="line"), "chart", "~~~"), fence(chart(51)), fence(padded(8193)),
              fence(chart(2, 5)), fence(body(), close=False), NL.join(["a", fence("{", "text"), "b"]),
              fence(body()).replace(NL, chr(13) + NL), fence(fence(body()), "md", "````"))


def chart_path():
    """The whole chart path for one answer: md parse, the face view and the phone copy."""
    return [(parsed(t), view.blocks_of("jarvis", t), out._charts(t)) for t in SPEC_TEXTS]


NET = ("socket.__new__", "socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind", "socket.getaddrinfo",
       "socket.gethostbyname", "urllib.Request", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
       "os.spawn", "os.startfile", "ctypes.dlopen")
FILES = ("open", "sqlite3.connect", "os.listdir", "os.scandir")
_AUDIT = {"thread": None, "seen": []}


def _hook(event, args):  # sys audit hooks cannot be removed, so this one records only the armed thread
    if _AUDIT["thread"] == threading.get_ident() and (event in FILES or event in NET):
        _AUDIT["seen"].append((event, str(args[0])[:80] if args else ""))


sys.addaudithook(_hook)


def audited():
    """Run the warm chart path again and return (result, audit events): aliased or import-time names cannot hide."""
    chart_path()  # warm every lazy import first
    _AUDIT["seen"] = []
    _AUDIT["thread"] = threading.get_ident()
    try:
        return chart_path(), list(_AUDIT["seen"])
    finally:
        _AUDIT["thread"] = None


class ChartSpecItemsTest(unittest.TestCase):
    """CHARTFENCE1 spec items by number (build/conveyor/prompts/CHARTFENCE1.md acceptance and negative_tests)."""

    def test_acceptance_3_blocks_qml_imports_no_qtcharts_or_webengine(self):
        qml = (ROOT / "jarvis" / "face" / "qml" / "Blocks.qml").read_text(encoding="utf-8")
        imports = [ln.split() for ln in qml.splitlines() if ln.split()[:1] == ["import"]]
        self.assertTrue(imports)
        self.assertLessEqual({i[1] for i in imports}, {"QtQuick", "QtQuick.Templates", "QtQuick.Shapes"})
        for path in sorted((ROOT / "jarvis").rglob("*.qml")):  # a Loader cannot pull them in from another file
            text = path.read_text(encoding="utf-8")
            for banned in ("QtCharts", "QtWebEngine", "QtWebView", "QtGraphs", "QtDataVisualization"):
                self.assertNotIn(banned, text, path.name)

    def test_acceptance_5_fence_taught_only_in_the_formats_file(self):
        # CHARTPROMPT1 supersedes "no brain prompt change": the fence is taught in exactly one place
        formats = (ROOT / "jarvis" / "brain_formats.md").resolve()
        brains = sorted((ROOT / "jarvis").glob("brain_*.py"))
        self.assertTrue(brains)
        for path in brains:
            text = path.read_text(encoding="utf-8").lower()
            for word in ("chart", "grafik", out.CHART_LINE.lower()):
                self.assertNotIn(word, text, path.name)
        teachers = []
        for path in (p for ext in ("py", "md", "txt", "json") for p in (ROOT / "jarvis").rglob("*." + ext)):
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            if any(word in text for word in ("```chart", "~~~chart")):
                teachers.append(path.resolve())
        self.assertEqual(teachers, [formats])
        self.assertIn("```chart", formats.read_text(encoding="utf-8"))

    def test_negative_2_the_chart_path_makes_no_network_or_model_call(self):
        got, seen = audited()
        self.assertEqual(got, chart_path())
        self.assertEqual([e for e in seen if e[0] in NET], [])
        # only json.loads and math.isfinite reach outside md_blocks: test_json_and_math_reach_only_loads_and_isfinite

    def test_negative_3_the_chart_path_opens_no_file(self):
        got, seen = audited()
        self.assertEqual(got, chart_path())
        self.assertEqual([e for e in seen if e[0] in FILES], [])

    def test_negative_4_8kib_plus_1_51_labels_5_series_are_code(self):
        self.assertEqual(len(padded(8193).encode("utf-8")), 8193)
        for text in (padded(8193), chart(51), chart(2, 5)):
            with self.subTest(text=text[:40]):
                self.assertEqual(parsed(fence(text)), (md_blocks.Block("code", language="chart", text=text),))
                self.assertNotIn("chart", [d.get("t") for d in view.blocks_of("jarvis", fence(text))])
                self.assertEqual(out._charts(fence(text)), LINE)


if __name__ == "__main__":
    unittest.main()
