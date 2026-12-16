"""FACEGEO1: window geometry for the face's three states (jarvis/face/geometry.py). Pure; no Qt, file or network."""

import unittest

from jarvis.face import geometry as g
from tests.adversarial import HOSTILE_NUMBERS, each

SCALES = (1, 1.25, 1.5, 1.75, 2)
HD = (0, 0, 1920, 1040)  # 1080p minus a 40 px taskbar, device pixels
LEFT_4K = (-3840, 0, 3840, 2120)  # secondary screen left of the primary


def inside(r, area, s):
    """r (logical) lies inside area (device pixels) at scale s."""
    x, y, w, h = area
    return x <= r.x * s and y <= r.y * s and (r.x + r.width) * s <= x + w and (r.y + r.height) * s <= y + h


class AcceptanceTests(unittest.TestCase):
    def test_1_whole_logical_pixels(self):
        for state in g.STATES:
            for s in SCALES:
                r = g.rect(state, HD, s)
                self.assertEqual(len(r), 4)
                self.assertTrue(all(type(v) is int for v in r), (state, s, r))

    def test_2_ring_default_bottom_right_and_saved(self):
        self.assertEqual(g.rect("ring", HD, 1), (1920 - 16 - 76, 1040 - 16 - 76, 76, 76))
        self.assertEqual(g.rect("ring", HD, 1, (100, 200)), (100, 200, 76, 76))
        self.assertEqual(g.rect("ring", HD, 1, (1870, 1000)), (1920 - 76, 1040 - 76, 76, 76))  # centre on, edge off: clamped

    def test_3_reader_right_aligned_and_narrow_screen(self):
        # ASTRAFIX5 caps (was FACECILA13 K43 760 x clamp(H - 2m), before that 880 x (height - 48))
        self.assertEqual(g.rect("reader", HD, 1), (1920 - 62 - 768, 96, 768, 848))  # 16:9 class
        self.assertEqual(g.rect("reader", (0, 0, 900, 1040), 1), (900 - 62 - 736, 83, 736, 874))  # 16:10 class
        self.assertEqual(g.rect("reader", HD, 2), (960 - 8 - 768, 8, 768, 504))  # 520 high: h = H - 16, m = 8
        self.assertEqual(g.rect("reader", HD, 2.5), (0, 8, 768, 400))  # 768 wide: w = W, x = work-area x

    def test_3b_reader_880_wide_from_880_up_margin_shrinks(self):  # test id kept; ASTRAFIX5 width rows
        # width -> reader (logical) at H 1040 (16:10 class, m 62, 874 high): w = min(736, W), x = max(left, right - m - w)
        for width, x, w in ((600, 0, 600), (736, 0, 736), (760, 0, 736), (798, 0, 736), (799, 1, 736),
                            (900, 102, 736), (1000, 202, 736)):
            with self.subTest(width=width):
                self.assertEqual(g.rect("reader", (0, 0, width, 1040), 1), (x, 83, w, 874))
        self.assertEqual(g.rect("reader", (0, 0, 1366, 728), 1.5), (910 - 8 - 768, 8, 768, 469))  # 910 x 485 logical
        self.assertEqual(g.rect("reader", [HD, (-900, 0, 900, 1040)], 1, (-500, 500)), (-900 + 900 - 62 - 736, 83, 736, 874))
        for width in range(1300, 1420, 3):  # device px; logical band ~743..1136 across scales, origin off-zero
            for s in (1.25, 1.5, 1.75):
                area = (-width * 2 + 1, 7, width, 1040)
                with self.subTest(width=width, s=s):
                    r, full = g.rect("reader", area, s), g.rect("full", area, s)
                    self.assertEqual(r, g.reading_geometry(tuple(full)))
                    self.assertLessEqual(r.width, full.width)  # ASTRAFIX5: never wider than the work area
                    self.assertGreaterEqual(r.x, full.x)
                    if full.width >= r.width:
                        self.assertTrue(inside(r, area, s), r)

    def test_3c_reader_880_wide_from_320_high_vertical_margin_shrinks(self):  # test id kept; FACECILA13 K43 height rows
        # height -> (x, y, w, h) at W 1920: m = round(0.06 H), h = min(cap h, round(share H)), else h = H - 16, m = 8
        for height, want in ((76, (1144, 8, 768, 60)), (680, (1144, 8, 768, 664)), (727, (1144, 8, 768, 711)),
                             (728, (1108, 51, 768, 626)), (1032, (1090, 92, 768, 848)),
                             (1152, (1115, 136, 736, 880)), (1252, (1109, 186, 736, 880))):  # 1152 up: 16:10 class
            with self.subTest(height=height):
                self.assertEqual(g.rect("reader", (0, 0, 1920, height), 1), want)
        self.assertEqual(g.rect("reader", (0, 0, 900, 319), 1), (124, 8, 768, 303))
        self.assertEqual(g.rect("reader", (0, 0, 5120, 1440), 4), (1280 - 8 - 768, 8, 768, 344))  # 32:9 at 400 %: 1280x360
        self.assertEqual(g.rect("reader", [HD, (-900, 0, 900, 350)], 1, (-500, 100)), (-776, 8, 768, 334))
        for height in range(400, 560, 7):  # device px; logical ~228..448 across scales, odd origin
            for s in (1.25, 1.5, 1.75):
                area = (-2001, -height - 3, 1700, height)
                with self.subTest(height=height, s=s):
                    r, full = g.rect("reader", area, s), g.rect("full", area, s)
                    self.assertEqual(r, g.reading_geometry(tuple(full)))
                    self.assertTrue(inside(r, area, s), r)
                    self.assertEqual((r.y - full.y, full.y + full.height - r.y - r.height), (8, 8))

    def test_4_full_is_the_work_area(self):
        self.assertEqual(g.rect("full", HD, 1), (0, 0, 1920, 1040))
        self.assertEqual(g.rect("full", (0, 0, 1920, 1040), 1.25), (0, 0, 1536, 832))

    def test_5_minimums_and_inside_at_every_scale(self):
        for area in (HD, LEFT_4K, (0, 0, 1366, 728), (7, 3, 1281, 1017)):
            for s in SCALES:
                for state in g.STATES:
                    r, full = g.rect(state, area, s, (10**6, 10**6)), g.rect("full", area, s)
                    with self.subTest(area=area, s=s, state=state):
                        if state == "reader":  # ASTRAFIX5: never wider than the work area
                            self.assertLessEqual(r.width, full.width)
                            self.assertGreaterEqual(r.x, full.x)
                            self.assertTrue(full.y <= r.y and r.y + r.height <= full.y + full.height, r)
                            if full.width >= r.width:
                                self.assertTrue(inside(r, area, s), r)
                            continue
                        self.assertTrue(inside(r, area, s), r)
                        self.assertGreaterEqual(r.width, 360 if state == "full" else g.RING)  # was g.READER_MIN
                        self.assertGreaterEqual(r.height, 320 if state == "full" else g.RING)

    def test_6_ring_screen_used_removed_screen_falls_back_to_primary(self):
        screens = [HD, LEFT_4K]
        on_left = (-1000, 500)
        self.assertEqual(g.rect("ring", screens, 1, on_left), (-1000, 500, 76, 76))
        self.assertEqual(g.rect("reader", screens, 1, on_left), (-127 - 768, 636, 768, 848))  # ASTRAFIX5: m 127, 16:9 cap
        self.assertEqual(g.rect("full", screens, 1, on_left), (-3840, 0, 3840, 2120))
        self.assertEqual(g.rect("full", [HD], 1, on_left), (0, 0, 1920, 1040))  # left screen unplugged
        self.assertEqual(g.rect("ring", [HD], 1, on_left), (1828, 948, 76, 76))

    def test_7_ring_rect_is_the_bare_disc_and_its_top_left_round_trips(self):
        # FACECILA7-PS: QML grows the ring window left/up from this rect and ring_moved saves the disc's
        # top-left, so the rect stays the RING x RING disc and an on-screen top-left comes back unchanged
        cases = [(HD, s, pos) for s in SCALES for pos in ((0, 0), (100, 200), (500, 300))]
        R = g.RING
        cases += [(HD, 1, (1920 - R, 1040 - R)), (HD, 1, (0, 1040 - R)), (HD, 1, (1920 - R, 0)),
                  (LEFT_4K, 1, (-3840, 0)), (LEFT_4K, 1, (-R, 2120 - R)), ([HD, LEFT_4K], 1, (-3840, 2120 - R))]
        for area, s, pos in cases:
            with self.subTest(area=area, s=s, pos=pos):
                r = g.rect("ring", area, s, pos)
                self.assertEqual(r, (*pos, g.RING, g.RING))
                self.assertEqual(g.rect("ring", area, s, (r.x, r.y)), r)

    def test_7b_disc_clamped_for_itself_at_the_left_and_top_edges(self):
        # FACECILA7-PS: a top-left just off the left/top edge (centre on screen) clamps the disc to that edge;
        # the grown dock window is QML's, not geometry's (parent OPEN ISSUE: no left/top clamp for it)
        self.assertEqual(g.rect("ring", HD, 1, (-30, 500)), (0, 500, 76, 76))
        self.assertEqual(g.rect("ring", HD, 1, (500, -30)), (500, 0, 76, 76))
        self.assertEqual(g.rect("ring", LEFT_4K, 1, (-3870, -30)), (-3840, 0, 76, 76))

    def test_7c_old_72_24_saved_places_stay_or_clamp_inside(self):
        # ASTRAFIX6: a top-left saved with the old 72 hit and 24 margin comes back whole inside the work area
        for pos, want in (((1824, 944), (1824, 944)), ((1848, 968), (1844, 964)), ((0, 968), (0, 964)),
                          ((1848, 0), (1844, 0))):
            with self.subTest(pos=pos):
                r = g.rect("ring", HD, 1, pos)
                self.assertEqual(r, (*want, g.RING, g.RING))
                self.assertTrue(inside(r, HD, 1), r)
        from tests import adversarial
        for n in adversarial.HOSTILE_NUMBERS:
            with self.subTest(n=repr(n)[:40]):
                r = g.rect("ring", HD, 1, (n, n))
                self.assertEqual(r[2:], (g.RING, g.RING))
                self.assertTrue(inside(r, HD, 1), r)

    def test_7d_ring_hit_is_the_68_disc_plus_two_space_4(self):
        from jarvis.face.tokens import as_qml_dict
        t = as_qml_dict()
        self.assertEqual((76, 68, 16), (g.RING, t["size_ring"], g.MARGIN))
        self.assertEqual(g.RING, t["size_ring"] + 2 * t["space_4"])
        self.assertEqual(20, g.MARGIN + t["space_4"])  # the disc edge 20 px from the work-area edge

    def test_8_astrafix5_caps_examples_and_class_boundary(self):
        # Tasarim examples (full work area ratio), then W/H exactly 1.7 is the 16:9 class
        for area, want in (((0, 0, 1440, 900), (352, 72, 736, 756)), ((0, 0, 1366, 768), (299, 54, 768, 660)),
                           ((0, 0, 1700, 1000), (466, 76, 768, 848)), ((0, 0, 1699, 1000), (481, 80, 736, 840))):
            with self.subTest(area=area):
                self.assertEqual(g.card_slot(area, "center"), want)
        # CARD_SAFE is the smallest card of the table: no table row is narrower or shorter
        table = ((2560, 1552), (1920, 1152), (1920, 1032), (2560, 1392), (1366, 728), (2560, 1504), (3840, 2112))
        cards = [g.card_slot((0, 0, w, h), "right") for w, h in table]
        self.assertEqual(g.CARD_SAFE[2:], (min(c[2] for c in cards), min(c[3] for c in cards)))


class NegativeTests(unittest.TestCase):
    def refused(self, *args):
        with self.assertRaises(g.GeometryRefused):
            g.rect(*args)

    def test_1_bad_work_area_or_scale_refused(self):
        for area in ((0, 0, 0, 1040), (0, 0, 1920, -1), (0, 0, float("nan"), 1040), (float("nan"), 0, 1920, 1040),
                     (), [], (0, 0, 1920), "0,0,1920,1040", None, [HD, (0, 0, 0, 0)], (0, 0, 50, 50)):
            with self.subTest(area=area):
                self.refused("full", area, 1)
        for s in (0, -1, float("nan"), 0.5, 6):
            with self.subTest(scale=s):
                self.refused("full", HD, s)
        each(self, HOSTILE_NUMBERS, lambda v: self.refused("full", HD, v))
        each(self, HOSTILE_NUMBERS, lambda v: self.refused("full", (0, 0, v, 1040), 1))
        self.assertTrue(issubclass(g.GeometryRefused, ValueError))

    def test_2_saved_position_off_every_screen_gives_default_corner(self):
        default = g.rect("ring", HD, 1)
        for pos in ((-5000, -5000), (10**6, 0), (5000, 5000), (float("nan"), 0), (True, 1), ("1", "2"), (1,), None,
                    (10**400, 0), "100,200"):
            with self.subTest(pos=pos):
                self.assertEqual(g.rect("ring", HD, 1, pos), default)

    def test_3_tiny_work_area_reader_is_full_never_negative(self):
        # ASTRAFIX5 (was K43 760 kept): w = min(cap, W), x never left of the work area, h = H - 16 when short
        for area, want in (((0, 0, 300, 1040), (0, 83, 300, 874)), ((0, 0, 1920, 300), (1144, 8, 768, 284)),
                           ((0, 0, 76, 76), (0, 8, 76, 60)), ((0, 0, 100, 80), (0, 8, 100, 64))):
            for s in (1,):
                with self.subTest(area=area):
                    self.assertEqual(g.rect("reader", area, s), want)
                    self.assertTrue(min(want) >= 0)
                    ring = g.rect("ring", area, s)
                    self.assertTrue(min(ring) >= 0 and inside(ring, area, s), ring)

    def test_4_fractional_scale_no_overflow(self):
        for area in ((0, 0, 1921, 1041), (1, 1, 1919, 1039), (-3841, -7, 3843, 2161), (3, 5, 2559, 1399)):
            for s in (1.25, 1.75):
                for state in g.STATES:
                    with self.subTest(area=area, s=s, state=state):
                        self.assertTrue(inside(g.rect(state, area, s), area, s))

    def test_5_unknown_state_refused(self):
        for state in ("", "Ring", "mini", None, 1, b"ring", ("ring",)):
            with self.subTest(state=state):
                self.refused(state, HD, 1)

    def test_5b_unknown_state_refused_without_formatting_it(self):
        # FACEGEO1FIX2: the refusal never builds the input's repr (huge int, raising __repr__/__eq__, str subclass)
        class Loud:
            def __repr__(self):
                raise RuntimeError("repr called")

        class LoudStr(str):
            def __repr__(self):
                raise RuntimeError("repr called")

            def __eq__(self, other):
                raise RuntimeError("eq called")

            __hash__ = str.__hash__

        for state in (10**5000, Loud(), LoudStr("ring"), LoudStr("x"), "x" * 10**6):
            with self.subTest(state=type(state).__name__):
                with self.assertRaises(g.GeometryRefused) as caught:
                    g.rect(state, HD, 1)
                self.assertEqual(str(caught.exception), "unknown state")

    def test_6_huge_and_negative_origins(self):
        far = (2**31 - 4000, -(2**31), 3840, 2160)
        for s in SCALES:
            for state in g.STATES:
                with self.subTest(s=s, state=state):
                    self.assertTrue(inside(g.rect(state, far, s), far, s))
                    self.assertTrue(inside(g.rect(state, LEFT_4K, s), LEFT_4K, s))
        self.refused("full", (2**31, 0, 1920, 1040), 1)
        self.refused("full", (10**400, 0, 1920, 1040), 1)
