"""CHARTPOL1: Astra-style chart: nice axis, smooth line, emphasised last point, optional headline/delta/range/unit."""

import json
import math
import os
import subprocess
import sys
import unittest
from pathlib import Path

from jarvis.face import md_blocks, view
from tests import test_face_reading_qml as reading
from tests.adversarial import each
from tests.test_chart_fence import body, fence
from tests.test_face_reading_qml import jarvis

# the row a 4-key block produced at base b8a13a1 (json.dumps, ensure_ascii=False)
OLD_ROW = ('[{"t": "chart", "level": 0, "spans": [], "items": [], "head": [], "rows": [], "align": [], "lang": "", '
           '"text": "", "type": "line", "title": "Satış", "labels": ["Oca", "Şub"], '
           '"series": [{"name": "2026", "values": [3.0, 4.5]}]}]')
OLD = {"type": "line", "series": [{"name": "2026", "values": [3, 4.5]}]}
FULL = dict(OLD, headline=36.5, delta=12.5, range_label="Son 30 gün", unit="TL")
ROOT = Path(__file__).resolve().parents[1]
# CHARTPOL1FFIX: builds one line chart in a child process, so a hanging tick loop is a timeout, never a hung suite
CHILD = """import json, sys
from tests.test_face_chartpol_qml import ChartpolQmlTest
t = ChartpolQmlTest()
t.setUp()
box = t.show(type="line", labels=["a", "b"], series=[{"name": "a", "values": json.loads(sys.argv[1])}])
axis = t.one("chartYAxis", box)
print(json.dumps({"ticks": t.call(box, "tickTexts"), "grid": t.call(box, "grid"), "max": t.js(box, "maxIntervals"),
                  "shown": [i.property("text") for i in t.items(under=axis) if i.inherits("QQuickText")]}))
t.tearDown()
"""


def chart_of(text):
    blocks = md_blocks.parse(fence(text) + "\n").blocks
    return blocks[0] if len(blocks) == 1 else None


def row(**change):
    return view.blocks_of("jarvis", fence(body(**change)))


class ChartpolParseTest(unittest.TestCase):
    def test_valid_optional_keys_reach_block_and_row(self):
        b = chart_of(body(**FULL))
        self.assertEqual((b.kind, b.headline, b.delta, b.range_label, b.unit), ("chart", 36.5, 12.5, "Son 30 gün", "TL"))
        r = row(**FULL)[0]
        self.assertEqual((r["headline"], r["delta"], r["range_label"], r["unit"]), (36.5, 12.5, "Son 30 gün", "TL"))

    def test_each_valid_value_alone(self):
        cases = ([("headline", v) for v in (0, -5, 7, 2.25, 1e12, -1e12)] + [("delta", v) for v in (0, -0.5, 3)]
                 + [("range_label", v) for v in ("", "x" * 40, "Son 7 gün")] + [("unit", u) for u in md_blocks.CHART_UNITS])

        def check(case):
            key, value = case
            b = chart_of(body(**{key: value}))
            self.assertEqual(b.kind, "chart", case)
            self.assertEqual(getattr(b, key), float(value) if key in ("headline", "delta") else value)
        each(self, cases, check)

    def test_every_refusal_row_turns_the_block_into_code(self):
        bad = {"headline": ("1", [1], {"v": 1}, None, True, False, math.nan, math.inf, -math.inf),
               "delta": ("1", [1], None, True, False, math.nan, math.inf, -math.inf),
               "range_label": ("x" * 41, 5, None, True, ["a"]),
               "unit": ("kg", "", "tl", "TL ", " %", 1, None, True, ["TL"])}
        cases = [json.dumps(dict(json.loads(body()), **{k: v}), ensure_ascii=False) for k, vs in bad.items() for v in vs]
        cases += [body(subtitle="x"), body(headline=1, extra=2), body().replace('"Satış"', '"Satış", "unit": "TL", "unit": "kg"'),
                  body(headline=1).replace("1}", "1e999}")]

        def check(text):
            self.assertEqual([b.kind for b in md_blocks.parse(fence(text) + "\n").blocks], ["code"], text[-60:])
        each(self, cases, check)

    def test_old_four_key_block_row_is_byte_identical(self):
        self.assertEqual(json.dumps(row(**OLD), ensure_ascii=False), OLD_ROW)
        self.assertFalse({"headline", "delta", "range_label", "unit"} & set(row(**OLD)[0]))

    def test_one_to_fifty_labels_and_one_to_four_series(self):
        cases = [(n, s) for n in (1, 2, 25, 50) for s in (1, 2, 3, 4)]

        def check(case):
            n, s = case
            series = [{"name": f"s{i}", "values": list(range(n))} for i in range(s)]
            b = chart_of(body(labels=[f"L{i}" for i in range(n)], series=series, headline=1, unit="count"))
            self.assertEqual((b.kind, len(b.labels), len(b.series)), ("chart", n, s))
        each(self, cases, check)
        self.assertEqual(chart_of(body(labels=["a"] * 51, series=[{"name": "a", "values": [1] * 51}], unit="x")).kind, "code")


class ChartpolQmlTest(unittest.TestCase):
    R = reading.ReadingViewTests
    setUp, tearDown, load, _close, at, items, one, js = (R.setUp, R.tearDown, R.load, R._close, R.at, R.items,
                                                        R.one, R.js)

    def show(self, width=900, **change):
        self.load([jarvis("j0", row(**change))])
        if width != 900:
            self.view.resize(width, 700)
            reading.pump(80)
        return self.one("chartBlock")

    def call(self, box, expr):
        return json.loads(self.js(box, "JSON.stringify(" + expr + ")"))

    def names(self, box):
        return [i.objectName() for i in self.items(under=box) if i.objectName()]

    def test_axis_ticks_are_nice_1_2_5_with_four_to_six_ticks(self):
        box = self.show(**OLD)
        self.assertEqual(self.call(box, "ticks(0, 4.5, 0)"), [0, 5, 1])
        self.assertEqual(self.call(box, "ticks(-3, 7, 0)"), [-1, 2, 5])
        for lo, hi in ((0, 4.5), (3, 4.5), (-3, 7), (0, 100), (0.01, 0.07), (5, 5), (0, 0), (-4, -4), (-1e12, 1e12),
                       (0, 1e12), (123, 98765), (-1.7e308, 1.7e308)):
            with self.subTest(lo=lo, hi=hi):
                a, b, step = self.call(box, f"ticks({lo}, {hi}, 0)")
                self.assertTrue(3 <= b - a <= 5)
                mantissa = step / 10 ** math.floor(math.log10(step))
                self.assertTrue(any(abs(mantissa - f) < 1e-9 for f in (1, 2, 5)), step)
                self.assertLessEqual(a * step, lo * (1 + 1e-12) if lo > 0 else lo)
                self.assertGreaterEqual(b * step, hi * (1 - 1e-12) if hi > 0 else hi)
                self.assertTrue(a >= 0 or lo < 0)  # below 0 only when the data is
        self.assertEqual(self.call(box, "grid"), [6, 9, 0.5])  # a line of 3..4.5 keeps a tight range above 0
        self.assertEqual(len([i for i in self.items(under=self.one("chartYAxis", box)) if i.inherits("QQuickText")]), 4)

    def test_formatter_per_unit(self):
        box = self.show(**OLD)
        cases = (('1234567, "count", 0', "1.234.567"), ('1e12, "count", 0', "1.000.000.000.000"), ('12.5, "%"', "12,5%"),
                 ('-0.001, "%"', "0,0%"), ('1.5, "s"', "1,5 s"), ('250, "ms"', "250 ms"), ('1234.5, "TL"', "₺1.234,50"),
                 ('-5, "TL"', "-₺5,00"), ('99.999, "USD"', "$100,00"), ('2.5, "x"', "2,5x"), ('1e12, "TL"', "₺1.000.000.000.000,00"),
                 ('0.25, "", 2', "0,25"), ('NaN, "TL"', ""), ('Infinity, "count", 0', ""))
        each(self, cases, lambda c: self.assertEqual(self.js(box, "fmt(" + c[0] + ")"), c[1], c[0]))

    def test_curve_never_overshoots_sampled(self):
        box = self.show(**OLD)
        for pts in ([[0, 0], [10, 10], [20, 10], [30, 0], [40, 5]], [[0, 5], [3, 0], [50, 1], [51, 40], [90, 39]],
                    [[0, 1], [10, 1], [20, 1]], [[0, 0], [10, 100]]):
            for i, c in enumerate(self.call(box, f"controls({json.dumps(pts)})")):
                (_, y0), (_, y1) = pts[i], pts[i + 1]
                for k in range(21):
                    t = k / 20
                    y = (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * c["ay"] + 3 * (1 - t) * t * t * c["by"] + t ** 3 * y1
                    self.assertTrue(min(y0, y1) - 1e-9 <= y <= max(y0, y1) + 1e-9, (pts, i, t, y))

    def test_last_point_is_emphasised(self):
        box = self.show(**OLD)
        small, last = self.js(box, "dotRadius(0, 5)"), self.js(box, "dotRadius(4, 5)")
        self.assertGreater(last, small)
        self.assertEqual(self.js(box, "dotRadius(3, 5)"), small)
        self.assertEqual(self.js(box, "dotRadius(0, 1)"), last)  # a single point is the last point

    def test_delta_tone_and_sign_per_sign(self):
        for delta, text, tone in ((3, "+3", "color_ok"), (-2.5, "-2,5%", "color_needs_you"), (0, "0", "color_text2")):
            with self.subTest(delta=delta):
                badge = self.one("chartDelta", self.show(delta=delta, **({"unit": "%"} if delta < 0 else {})))
                self.assertEqual(badge.property("text"), text)
                self.assertEqual(badge.property("tone").name().lower(), reading.TOKENS[tone].lower()[:7])
                self._close()

    def test_legend_hidden_for_one_series(self):
        self.assertNotIn("chartLegend", self.names(self.show(**OLD)))
        self._close()
        box = self.show(series=[{"name": "a", "values": [1, 2]}, {"name": "b", "values": [2, 1]}])
        self.assertIn("chartLegend", self.names(box))

    def test_header_headline_range_and_accessible_name(self):
        box = self.show(width=520, **FULL)
        self.assertEqual(self.one("chartHeadline", box).property("text"), "₺36,50")
        title, rng = self.one("chartTitle", box), self.one("chartRange", box)
        self.assertEqual(rng.property("text"), "Son 30 gün")
        self.assertLessEqual(title.property("x") + title.property("width"), rng.property("x"))
        self.assertLessEqual(rng.property("x") + rng.property("width"), box.property("width"))
        self.assertEqual(box.property("accessibleName"), "Satış, ₺36,50, +₺12,50")

    def test_old_block_draws_the_same_item_tree_without_header_extras(self):
        box = self.show(**OLD)
        tree = self.names(box)
        self.assertEqual(box.property("accessibleName"), "Satış")
        self._close()
        self.load([jarvis("j0", json.loads(OLD_ROW))])  # the base row bytes render the same tree
        self.assertEqual(self.names(self.one("chartBlock")), tree)
        self.assertEqual(tree, ["chartBlock", "chartTitle", "chartYAxis", "chartPlot", "chartAxis"])

    def test_flat_single_negative_and_huge_values_keep_a_sane_axis(self):
        cases = ((["a", "b"], [5, 5], "line"), (["a"], [5], "line"), (["a", "b"], [-3, -1], "line"),
                 (["a", "b"], [-3, 2], "bar"), (["a", "b"], [1e12, 2e12], "bar"), (["a", "b"], [0, 0], "line"))
        for labels, values, kind in cases:
            with self.subTest(values=values, kind=kind):
                box = self.show(type=kind, labels=labels, series=[{"name": "a", "values": values}], unit="count", headline=1e12)
                a, b, step = self.call(box, "grid")
                self.assertTrue(3 <= b - a <= 5 and step >= 1)
                self.assertTrue(a * step <= min(values) and b * step >= max(values))
                self.assertEqual(a < 0, min(values) < 0)
                head = self.one("chartHeadline", box)
                self.assertEqual(head.property("text"), "1.000.000.000.000")
                self.assertLessEqual(head.property("x") + head.property("width"), box.property("width"))
                self._close()

    def test_fifty_labels_are_thinned_and_never_overlap(self):
        labels = [f"Etiket-{i:02d}-uzun-ad" for i in range(50)]
        for width in (520, 900):
            with self.subTest(width=width):
                box = self.show(width=width, labels=labels, series=[{"name": "a", "values": list(range(50))}])
                axis = self.one("chartAxis", box)
                shown = sorted((t.property("x"), t.property("width")) for t in self.items(under=axis) if t.inherits("QQuickText"))
                self.assertTrue(1 < len(shown) < 50)
                self.assertTrue(all(x0 + w0 <= x1 for (x0, w0), (x1, _) in zip(shown, shown[1:])), shown)
                self.assertTrue(all(0 <= x and x + w <= axis.property("width") + 1e-6 for x, w in shown))
                self._close()

    def test_bars_with_three_and_four_series_draw(self):
        for n in (3, 4):
            with self.subTest(n=n):
                series = [{"name": f"s{i}", "values": [i + 1, -i, 2]} for i in range(n)]
                box = self.show(labels=["a", "b", "c"], series=series)
                self.assertEqual(len([t for t in self.items(under=self.one("chartLegend", box)) if t.inherits("QQuickText")]), n)
                self._close()

    def test_ticks_grid_within_safe_units(self):
        box = self.show(**OLD)
        safe, most = self.js(box, "safeUnits"), self.js(box, "maxIntervals")
        self.assertTrue(isinstance(safe, (int, float)) and 1 <= safe <= 1e15, safe)
        self.assertEqual(10 ** round(math.log10(safe)), safe)  # a power of ten
        cases = ((1e15, 1e15 + 1, 0), (-1e16, -1e16 + 2, 0), (1e16, 1e16 + 2, 0), (1e16, 1e16 + 2, 1),
                 (9007199254740992, 9007199254740994, 0), (-9007199254740994, -9007199254740992, 1),
                 (1e300, 1.0000000000000002e300, 0), (-1e300, 1e300, 0), (-1.7e308, 1.7e308, 0), (0, 5e-324, 0),
                 (1e-300, 3e-300, 0), (123, 98765, 0))

        def check(case):
            a, b, step = self.call(box, "ticks(%r, %r, %r)" % case)
            self.assertTrue(abs(a) <= safe and abs(b) <= safe, (case, a, b))
            self.assertTrue(a == int(a) and b == int(b) and 1 <= b - a <= most + 1 and step > 0, (case, a, b, step))
            self.assertEqual(self.js(box, f"steps([{a}, {b}, {step}])"), b - a)
        each(self, cases, check)
        # C1: a grid that is not a small whole count of intervals draws no ticks (a loop of -1 runs zero times)
        bad = ("[0, Infinity, 1]", "[-Infinity, 0, 1]", "[NaN, 1, 1]", "[0, 1e300, 1]", "[0, 2.5, 1]", "[3, 1, 1]",
               f"[0, {most + 2}, 1]")
        each(self, bad, lambda g: self.assertEqual(self.js(box, f"steps({g})"), -1, g))
        self.assertEqual(self.js(box, f"steps([0, {most + 1}, 1])"), most + 1)
        self.assertEqual(self.js(box, "steps([6, 9, 0.5])"), 3)

    def test_ordinary_grid_unchanged(self):
        bars = dict(type="bar", labels=["a", "b"], series=[{"name": "a", "values": [-3, 2]}], unit="count")
        for change, grid, texts in ((OLD, [6, 9, 0.5], ["3", "3,5", "4", "4,5"]),
                                    (FULL, [6, 9, 0.5], ["₺3,00", "₺3,50", "₺4,00", "₺4,50"]),
                                    (bars, [-3, 2, 1], ["-3", "-2", "-1", "0", "1", "2"])):
            with self.subTest(change=change):
                box = self.show(**change)
                self.assertEqual((self.call(box, "grid"), self.call(box, "tickTexts")), (grid, texts))
                axis = self.one("chartYAxis", box)
                self.assertEqual(sorted(t.property("text") for t in self.items(under=axis) if t.inherits("QQuickText")),
                                 sorted(texts))
                self._close()


class ChartpolHugeTest(unittest.TestCase):
    def test_huge_line_values_terminate_and_ticks_are_bounded(self):
        def check(values):
            env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
            try:
                done = subprocess.run([sys.executable, "-c", CHILD, json.dumps(values)], cwd=ROOT, env=env, capture_output=True,
                                      text=True, encoding="utf-8", errors="replace", timeout=60)
            except subprocess.TimeoutExpired:
                self.fail(f"a line chart of {values} did not finish creating in 60 s")
            self.assertEqual(done.returncode, 0, done.stderr[-300:])
            out = json.loads(done.stdout.strip().splitlines()[-1])
            ticks = out["ticks"]
            self.assertLessEqual(len(ticks), out["max"] + 2, ticks)
            self.assertEqual(sorted(out["shown"]), sorted(ticks))
            self.assertTrue(all(ticks) and len(set(ticks)) == len(ticks), ticks)  # an empty list is C1's "no ticks"
        each(self, [[1e16, 1e16 + 2], [9007199254740992, 9007199254740994]], check)


if __name__ == "__main__":
    unittest.main()
