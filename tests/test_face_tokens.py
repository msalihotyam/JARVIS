"""FACETOKENS1: locked design values, contrast pairs and the font plan of the new face."""
from __future__ import annotations

import ast
import re
import sys
import unittest
from types import SimpleNamespace
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

from jarvis.face import tokens
from jarvis.face.tokens import (
    ALIAS, ASTRA, ASTRA_PAIRS, CONTROL_PAIRS, FONT_DIR, MIN_CONTROL_CONTRAST, PAIRS, ROLES, TOKENS, Refusal,
    as_qml_dict, contrast, font_plan, motion,
)
from tests.adversarial import HOSTILE_PATH_PARTS, HOSTILE_TEXT, each
from tests.loose_wrappers import class_name

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "jarvis" / "face" / "tokens.py"

#: ASTRA1AR: the Astra dark spec (JARVIS-Tasarim) plus the three sRGB mixes, written out on the test side.
ASTRA_SPEC = {
    "canvas": "#15171D", "side": "#111319", "panel": "#191C24", "field": "#1E212A", "float": "#252935",
    "inset": "#12151C", "bubble": "#252D40", "selected": "#242D42", "hover": "#242834", "pressed": "#303747",
    "line": "#292C36", "border": "#353A47", "rim": "#656F84", "ink": "#F0F2F8", "body": "#DCE0EB",
    "secondary": "#B9C0D1", "muted": "#9AA4B8", "accent": "#A6BDFF", "focus": "#ADC9FF", "violet": "#8293FF",
    "ice": "#80DFFF", "spark": "#F1FCFF", "action": "#AFC3FF", "over_action": "#C4D3FF",
    "down_action": "#91ADF8", "on_action": "#121C37", "success": "#69D6AE", "warning": "#F3C887",
    "danger": "#FF999E", "warn_bg": "#342D24", "danger_bg": "#382429", "grid": "#363B48", "data": "#91ACFF",
    "point": "#BCD0FF", "chart_fill": "#749AFF", "disabled": "#818A9F", "dim_surface": "#303541",
    "scroll": "#525A6D", "done_node": "#1C2C2C", "diff_plus": "#212F32", "approved": "#233235",
}
#: ASTRAMAP1 section 1: old key -> Astra key; the old key is an alias with the Astra value.
ALIAS_SPEC = {
    "base": "canvas", "surface1": "panel", "surface2": "float", "surface3": "inset", "line1": "line",
    "line2": "border", "line_menu": "rim", "text1": "ink", "text2": "secondary", "text3": "muted",
    "text_soft": "body", "accent": "accent", "accent_ink": "on_action", "accent_surface": "selected",
    "needs_you": "warning", "error": "danger", "ok": "success", "disabled_glyph": "disabled",
    "needs_you_surface": "warn_bg", "danger_surface": "danger_bg",
}
#: ASTRAMAP1 "none" / emin değilim: these old keys keep their old value.
KEPT = {
    "needs_you_ink": "#2A1C03", "accent_line": "#1D3A4A", "link": "#7FD4F7", "link_hover": "#B5E6FB",
    "needs_you_line": "#3A2F18", "danger_line": "#4A262B", "danger_text": "#F2B5BA", "danger_strong": "#FFD9DC",
}
COLORS = {**{old: ASTRA_SPEC[new] for old, new in ALIAS_SPEC.items()}, **KEPT, **ASTRA_SPEC}
#: EK5 (approval card, notice): name -> (value, role). danger_glyph #F2777F is error; control 44 is size.control_min.
EK5_COLORS = {
    "needs_you_surface": ("#342D24", "surface"), "needs_you_line": ("#3A2F18", "line"),
    "danger_surface": ("#382429", "surface"), "danger_line": ("#4A262B", "line"),
    "danger_text": ("#F2B5BA", "text"), "danger_strong": ("#FFD9DC", "text"),
}
EK5_SIZE = {"chip": 24, "glyph": 18}
EK5_PAIRS = (("needs_you", "needs_you_surface"), ("danger_text", "danger_surface"),
             ("danger_strong", "danger_surface"))
COLORS.update({n: v for n, (v, _) in EK5_COLORS.items()})
RADIUS = {"panel": 12, "composer": 16, "control": 12, "code": 5, "pill": 999, "button": 10,
          **{str(n): n for n in (4, 5, 7, 8, 9, 10, 11, 12, 16, 18, 20)}, "round_percent": 50}  # ASTRA1B
SPACE = (2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 28, 32, 40, 48)  # ASTRA1B: was 4..24
DURATIONS = {"breathe": 4000, "swell": 700, "arc": 1200, "arc2": 2400, "arc3": 3200,
             "ripple": 1600, "ask": 1600}
RING = {
    "rim_w": 1, "press_ms": 70, "bar_still": 7,
    "box": 68, "outer_w": 1.5, "main_r": 26, "main_w": 2.5,
    "outer_r": 29.5, "orbit_outer_w": 0.9, "inner_r": 21.5, "orbit_inner_w": 1,
    "ready_r": 15.5, "ready_w": 1.5, "core_r": 7.5,
    "listen_r": 17, "listen_w": 1.5, "bar_count": 36, "bar_step": 10,
    "bar_r": 20, "bar_min": 2, "bar_max": 10, "bar_w": 2,
    "busy_count": 3, "busy_sweep": 100, "busy_gap": 20,
    "ask_count": 2, "ask_sweep": 154, "ask_gap": 26,
    "dot_r": 2.65, "dot_step": 9, "shield_w": 2.2,
    "badge_size": 22, "badge_w": 1.5, "count_size": 26, "count_w": 3,
}
TYPE_EXTRA = {"label_weight": 600, "label_caps": 1, "label_spacing_em": 0.04, "num_weight": 600,
              "num_unit_weight": 500, "mono_weight": 500}
SIZE_EXTRA = {"pane_header": 56, "tab": 36, "bar": 8, "tick_w": 2, "tick_h": 16}
#: EK4 (right pane table, Konular rail). size.rail 320 already existed; spec "small" 12.5/18 is pane_small.
EK4_TYPE = {"pane_title": (17, 26), "table": (14, 22), "pane_small": (12.5, 18),
            "rail_title": (15, 22), "rail_title_selected": (15, 22)}
EK4_WEIGHT = {"pane_title_weight": 600, "table_weight": 400, "pane_small_weight": 400,
              "rail_title_weight": 500, "rail_title_selected_weight": 600}
EK4_SIZE = {"col_part": 170, "col_status": 150, "mark": 28, "badge": 8}
#: FACEATTCHIP1 EK (attachment chip, attach menu): line_menu equals neither line1 nor line2.
ATTCH_COLORS = {"line_menu": ("#656F84", "line")}
ATTCH_SIZE = {"attach_name_max": 240, "attach_menu_w": 252}
COLORS.update({n: v for n, (v, _) in ATTCH_COLORS.items()})
SIZE_EXTRA.update(ATTCH_SIZE)
#: FACECILA4B (ÖN K55): EK1 clamp lines, EK6 ghost button height, EK4 the new font group's pill size.
K55_SIZE = {"salih_clamp_lines": 8, "ghost_h": 28}
K55_FONT = {"size_pill": 13}
#: EK3 spec names that main already holds under its own name (main's name wins, no duplicate).
EK3_SAME = {
    "pane": ("surface3", "#12151C"), "tile": ("surface1", "#191C24"), "ok": ("ok", "#69D6AE"),
    "faint": ("disabled_glyph", "#818A9F"), "chip_now_fill": ("accent_surface", "#242D42"),
    "chip_now_line": ("accent_line", "#1D3A4A"), "line1": ("line1", "#292C36"),
    "line2": ("line2", "#353A47"), "surface2": ("surface2", "#252935"), "text": ("text1", "#F0F2F8"),
    "text2": ("text2", "#B9C0D1"), "text_soft": ("text_soft", "#DCE0EB"),
    "muted": ("text3", "#9AA4B8"), "accent": ("accent", "#A6BDFF"),
    "needs_you": ("needs_you", "#F3C887"),
}
SANS = ("Inter-Regular.ttf", "Inter-Medium.ttf", "Inter-SemiBold.ttf")
MONO = ("JetBrainsMono-Regular.ttf", "JetBrainsMono-Medium.ttf", "JetBrainsMono-SemiBold.ttf")
ALL_FONTS = [str(FONT_DIR / n) for n in SANS + MONO]


def bad_hex(colors):
    """Colour names whose value is not exactly #RRGGBB (upper-case hex)."""
    return [k for k, v in colors.items() if not (type(v) is str and re.fullmatch(r"#[0-9A-F]{6}", v))]


def untested(colors, roles, pairs):
    """Colours with no role, and text/surface colours that no PAIRS entry uses."""
    used = {name for pair in pairs for name in pair}
    return sorted(k for k in colors
                  if k not in roles or (roles[k] in ("text", "surface") and k not in used))


def translucent(flat):
    """Keys/values that smell of blending: gradient, rgba, opacity, alpha, or #RRGGBBAA."""
    words = ("gradient", "rgba", "opacity", "alpha")
    hits = []
    for k, v in flat.items():
        text = f"{k} {v}".lower()
        if any(w in text for w in words) or re.search(r"#[0-9a-f]{8}\b", text):
            hits.append(k)
    return hits


def non_numeric(flat):
    """Keys of a flat QML dict that must be numbers but are not exactly int or float (bool counts as bad)."""
    text_keys = {k for k in flat if k.startswith("color_") or k.startswith("type_family_")}
    return sorted(k for k, v in flat.items() if k not in text_keys and type(v) not in (int, float))


class AcceptanceTest(unittest.TestCase):
    def test_tokens_are_immutable(self):
        with self.assertRaises(TypeError):
            TOKENS["color"]["base"] = "#000000"  # type: ignore[index]
        with self.assertRaises(TypeError):
            TOKENS["extra"] = {}  # type: ignore[index]
        for group in TOKENS.values():
            for value in group.values():
                self.assertIn(type(value), (str, int, float, tuple))

    def test_locked_values(self):
        self.assertEqual(dict(TOKENS["color"]), COLORS)
        self.assertEqual(dict(TOKENS["type"]), {
            "body": (16, 26), "h2": (22, 30), "h3": (17, 26), "code": (14.5, 22),
            "small": (13, 20), "label": (12.5, 16),
            "turn": (16, 26), "cell": (15, 24), "meta": (13, 20), "control": (14, 20),
            "family_sans": "Inter", "family_mono": "JetBrains Mono",
            "num": (28, 34), "num_unit": (17, 26), "mono": (13, 20), **TYPE_EXTRA,
            **EK4_TYPE, **EK4_WEIGHT, **astra1b_type(),
        })
        self.assertEqual(dict(TOKENS["shadow"]), SHADOW_SPEC)
        self.assertEqual(dict(TOKENS["radius"]), RADIUS)
        self.assertEqual(dict(TOKENS["space"]), {str(n): n for n in SPACE})
        self.assertEqual(dict(TOKENS["size"]), {
            "ring": 68, "control_min": 44, "reading_col": (736, 736), "reader_width": 880,
            "rail": 320, "pane": 600, "composer_radius": 16, "mini_box": 460, **SIZE_EXTRA,
            **EK4_SIZE, **EK5_SIZE, **K55_SIZE,
        })
        self.assertEqual(dict(TOKENS["font"]), K55_FONT)
        self.assertEqual(dict(TOKENS["motion"]), {
            "fast": 120, "medium": 180, "window": 240, "out": 110, "curve": (0.2, 0.0, 0.0, 1.0),
            "out_curve": (0.4, 0.0, 1.0, 1.0), **DURATIONS,
        })
        self.assertEqual(dict(TOKENS["ring"]), RING)

    def test_motion_reduced_is_zero(self):
        self.assertEqual(motion(), {"fast": 120, "medium": 180, "window": 240, "out": 110,
                                    "curve": (0.2, 0.0, 0.0, 1.0), "out_curve": (0.4, 0.0, 1.0, 1.0),
                                    **DURATIONS})
        for reduced in (True, None, 1, "yes", "false", 0):  # anything but False is still
            m = motion(reduced)
            self.assertEqual((m["fast"], m["medium"], m["window"], m["out"]), (0, 0, 0, 0), reduced)
            self.assertEqual({k: m[k] for k in DURATIONS}, dict.fromkeys(DURATIONS, 0), reduced)
            self.assertEqual(m["curve"], (0.2, 0.0, 0.0, 1.0), reduced)
            self.assertEqual(m["out_curve"], (0.4, 0.0, 1.0, 1.0), reduced)

    def test_as_qml_dict_flat_and_stable(self):
        flat = as_qml_dict()
        for k, v in flat.items():
            self.assertRegex(k, r"^[a-z][a-z0-9_]*$")
            self.assertIn(type(v), (str, int, float), k)
        expected = {f"color_{n}" for n in COLORS}
        expected |= {f"type_{s}_{p}" for s in ("body", "h2", "h3", "code", "small", "label",
                                               "turn", "cell", "meta", "control",
                                               "num", "num_unit", "mono")
                     for p in ("size", "line")}
        expected |= {f"radius_{n}" for n in RADIUS} | {f"space_{n}" for n in SPACE}
        expected |= {"type_family_sans", "type_family_mono", "size_reading_col_min",
                     "size_reading_col_max", "motion_fast", "motion_medium", "motion_window", "motion_out",
                     "motion_out_x1", "motion_out_y1", "motion_out_x2", "motion_out_y2",
                     "motion_curve_x1", "motion_curve_y1", "motion_curve_x2", "motion_curve_y2"}
        expected |= {f"size_{n}" for n in ("ring", "control_min", "reader_width", "rail",
                                           "pane", "composer_radius", "mini_box")}
        expected |= {f"type_{n}" for n in TYPE_EXTRA} | {f"size_{n}" for n in SIZE_EXTRA}
        expected |= {f"motion_{n}" for n in DURATIONS} | {f"ring_{n}" for n in RING}
        expected |= {f"type_{n}_{p}" for n in EK4_TYPE for p in ("size", "line")}
        expected |= {f"type_{n}" for n in EK4_WEIGHT} | {f"size_{n}" for n in EK4_SIZE}
        expected |= {f"size_{n}" for n in EK5_SIZE}
        expected |= {f"size_{n}" for n in K55_SIZE} | {f"font_{n}" for n in K55_FONT}
        for n, v in astra1b_type().items():  # ASTRA1B
            expected |= {f"type_{n}_size", f"type_{n}_line"} if isinstance(v, tuple) else {f"type_{n}"}
        expected |= {f"shadow_{n}_{p}" for n in SHADOW_SPEC
                     for p in ("x", "y", "blur", "ink_r", "ink_g", "ink_b", "ink_a")}
        self.assertEqual(set(flat), expected)
        self.assertEqual((flat["type_code_size"], flat["size_reading_col_max"]), (14.5, 736))
        self.assertEqual((flat["type_turn_line"], flat["radius_pill"], flat["space_24"],
                          flat["color_link_hover"]), (26, 999, 24, "#B5E6FB"))
        flat["color_base"] = "#FFFFFF"
        self.assertEqual(as_qml_dict()["color_base"], "#15171D")

    def test_ek2_ek3_exact_values(self):
        flat = as_qml_dict()
        self.assertEqual(flat["color_needs_you_ink"], "#2A1C03")
        for spec, (name, value) in EK3_SAME.items():
            self.assertEqual(flat[f"color_{name}"], value, spec)
        for n, v in RING.items():
            self.assertEqual(flat[f"ring_{n}"], v, n)
        for n, v in DURATIONS.items():
            self.assertEqual(flat[f"motion_{n}"], v, n)
        for n, v in {"fast": 120, "medium": 180, "window": 240, "out": 110, "curve_x1": 0.2, "curve_y1": 0.0,
                     "curve_x2": 0.0, "curve_y2": 1.0, "out_x1": 0.4, "out_y1": 0.0, "out_x2": 1.0,
                     "out_y2": 1.0}.items():  # MOTIONBASE1
            self.assertEqual(flat[f"motion_{n}"], v, n)
        for n, v in TYPE_EXTRA.items():
            self.assertEqual(flat[f"type_{n}"], v, n)
        for n, v in SIZE_EXTRA.items():
            self.assertEqual(flat[f"size_{n}"], v, n)
        self.assertEqual({k: flat[k] for k in ("type_label_size", "type_label_line", "type_num_size",
                                               "type_num_line", "type_num_unit_size",
                                               "type_num_unit_line", "type_mono_size",
                                               "type_mono_line", "size_pane")},
                         {"type_label_size": 12.5, "type_label_line": 16, "type_num_size": 28,
                          "type_num_line": 34, "type_num_unit_size": 17, "type_num_unit_line": 26,
                          "type_mono_size": 13, "type_mono_line": 20, "size_pane": 600})

    def test_ek4_exact_values(self):
        flat = as_qml_dict()
        self.assertEqual({k: v for k, v in flat.items() if k.startswith(("type_pane_", "type_table_",
                                                                            "type_rail_"))}, {
            "type_pane_title_size": 17, "type_pane_title_line": 26, "type_pane_title_weight": 600,
            "type_table_size": 14, "type_table_line": 22, "type_table_weight": 400,
            "type_pane_small_size": 12.5, "type_pane_small_line": 18, "type_pane_small_weight": 400,
            "type_rail_title_size": 15, "type_rail_title_line": 22, "type_rail_title_weight": 500,
            "type_rail_title_selected_size": 15, "type_rail_title_selected_line": 22,
            "type_rail_title_selected_weight": 600,
        })
        self.assertEqual({k: flat[f"size_{k}"] for k in ("rail", "col_part", "col_status", "mark", "badge")},
                         {"rail": 320, "col_part": 170, "col_status": 150, "mark": 28, "badge": 8})
        self.assertEqual((flat["type_small_size"], flat["type_small_line"]), (13, 20))  # older small kept
        self.assertEqual(len(PAIRS), 55)  # EK4 added no pair; EK5 adds exactly three

    def test_ek5_exact_values(self):
        flat = as_qml_dict()
        for name, (value, role) in EK5_COLORS.items():
            self.assertEqual((flat[f"color_{name}"], ROLES[name]), (value, role), name)
        self.assertEqual((flat["radius_button"], flat["size_chip"], flat["size_glyph"]), (10, 24, 18))
        # Same value as an existing token: mapped, not added.
        self.assertEqual((flat["color_error"], flat["size_control_min"]), ("#FF999E", 44))
        self.assertNotIn("color_danger_glyph", flat)
        self.assertNotIn("size_control", flat)

    def test_attch_exact_values(self):
        flat = as_qml_dict()
        for name, (value, role) in ATTCH_COLORS.items():
            self.assertEqual((flat[f"color_{name}"], ROLES[name]), (value, role), name)
        self.assertEqual(ROLES["line_menu"], ROLES["line1"])
        self.assertNotIn(flat["color_line_menu"], (flat["color_line1"], flat["color_line2"]))
        self.assertEqual({n: flat[f"size_{n}"] for n in ATTCH_SIZE}, ATTCH_SIZE)
        self.assertNotIn("line_menu", {n for p in PAIRS for n in p})  # a line colour: no text pair

    def test_ek5_pairs(self):
        self.assertEqual(PAIRS[-3:], EK5_PAIRS)
        self.assertEqual(len(PAIRS), len(set(PAIRS)))
        for bg in ("needs_you_surface", "danger_surface"):  # card surfaces carry only their own text
            self.assertEqual({p for p in PAIRS if p[1] == bg}, {p for p in EK5_PAIRS if p[1] == bg}, bg)
        for (fg, bg), want in zip(EK5_PAIRS, (8.68, 8.33, 11.16)):
            self.assertAlmostEqual(contrast(COLORS[fg], COLORS[bg]), want, delta=0.01)


class ContrastTest(unittest.TestCase):
    def test_known_ratios(self):
        self.assertAlmostEqual(contrast("#FFFFFF", "#000000"), 21.0, places=6)
        self.assertAlmostEqual(contrast("#000000", "#FFFFFF"), 21.0, places=6)
        self.assertAlmostEqual(contrast("#5BC8F5", "#5BC8F5"), 1.0, places=6)
        self.assertAlmostEqual(contrast(COLORS["text3"], COLORS["surface2"]), 5.79, delta=0.01)
        self.assertAlmostEqual(contrast(COLORS["link"], COLORS["surface2"]), 8.75, delta=0.01)

    def test_every_pair_passes_aa(self):
        self.assertGreater(len(PAIRS), 30)
        surfaces = [k for k, r in ROLES.items() if r == "surface" and k not in ("needs_you_surface", "danger_surface")
                    and k not in ASTRA]  # ASTRA1AR: Astra surfaces are covered by ASTRA_PAIRS
        for fg in ("link", "link_hover", "text_soft"):  # new text colours: every general surface
            self.assertEqual({bg for f, bg in PAIRS if f == fg}, set(surfaces), fg)
        for fg, bg in PAIRS:
            ratio = contrast(COLORS[fg], COLORS[bg])
            self.assertGreaterEqual(ratio, 4.5, f"{fg} on {bg}: {ratio:.2f}")

    def test_needs_you_ink_pair(self):
        self.assertEqual({p for p in PAIRS if "needs_you_ink" in p}, {("needs_you_ink", "needs_you")})
        self.assertGreaterEqual(contrast(COLORS["needs_you_ink"], COLORS["needs_you"]), 4.5)
        self.assertFalse({p for p in PAIRS if "disabled_glyph" in p})  # faint: no pair

    def test_disabled_glyph_is_non_text_and_exempt(self):
        self.assertEqual(ROLES["disabled_glyph"], "non_text")
        self.assertNotIn("disabled_glyph", {n for p in PAIRS for n in p})
        # ASTRA1AR: Astra disabled #818A9F reads 5.18 on canvas; the role stays exempt, the < 4.5 pin went.

    def test_no_untested_colour(self):
        self.assertEqual(untested(COLORS, ROLES, PAIRS + ASTRA_PAIRS), [])
        self.assertEqual(set(ROLES), set(COLORS))
        doctored = dict(COLORS, text4="#FFFFFF")
        self.assertEqual(untested(doctored, dict(ROLES, text4="text"), PAIRS + ASTRA_PAIRS), ["text4"])
        self.assertEqual(untested(doctored, ROLES, PAIRS + ASTRA_PAIRS), ["text4"])
        dropped = tuple(p for p in PAIRS + ASTRA_PAIRS if "surface3" not in p)
        self.assertEqual(untested(COLORS, ROLES, dropped), ["surface3"])

    def test_bad_colour_is_typed_refusal(self):
        bad = ["#12345", "#0b0e13", "#0B0E13\n", "#0B0E13FF", "0B0E13", "#GGGGGG", "# B0E13",
               "#+B0E13", "#٠١٢٣٤٥", "", None, 0x0B0E13, b"#0B0E13", ("#0B0E13",)]

        def check(value):
            self.assertEqual(contrast(value, "#000000"), Refusal("bad_colour"))
            self.assertEqual(contrast("#000000", value), Refusal("bad_colour"))
        each(self, bad + list(HOSTILE_TEXT), check)


def foreign_imports(source):
    """Imports that are relative, not stdlib, or network/process modules."""
    banned = {"urllib", "http", "socket", "ssl", "ftplib", "subprocess", "asyncio"}
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = ["." * node.level + (node.module or "")]
        else:
            continue
        for name in names:
            top = name.split(".")[0]
            if name.startswith(".") or top not in sys.stdlib_module_names or top in banned:
                out.append(name)
    return out


class FontPlanTest(unittest.TestCase):
    def assert_family(self, entry, chosen, reason=""):
        self.assertEqual((entry["chosen"], entry["reason"]), (chosen, reason))
        if chosen == "bundled":
            self.assertEqual(len(entry["families"]), 1)
            self.assertEqual(len(entry["files"]), 3)
        else:
            self.assertEqual(entry["files"], ())

    def test_all_weights_bundled(self):
        for given in (ALL_FONTS, tuple(ALL_FONTS), set(ALL_FONTS), frozenset(ALL_FONTS),
                      [FONT_DIR / n for n in SANS + MONO], list(reversed(ALL_FONTS)) + ALL_FONTS):
            plan = font_plan(given)
            self.assertEqual(set(plan), {"sans", "mono"})
            self.assert_family(plan["sans"], "bundled")
            self.assert_family(plan["mono"], "bundled")
            self.assertEqual(plan["sans"]["families"], ("Inter",))
            self.assertEqual(plan["mono"]["families"], ("JetBrains Mono",))
            self.assertEqual(plan["sans"]["files"], tuple(ALL_FONTS[:3]))
            self.assertEqual(plan["mono"]["files"], tuple(ALL_FONTS[3:]))

    def test_missing_weight_falls_back_whole_family(self):
        chains = {"sans": ("Segoe UI Variable", "Segoe UI"), "mono": ("Cascadia Mono", "Consolas")}
        for i, name in enumerate(ALL_FONTS):
            hit, other = ("sans", "mono") if i < 3 else ("mono", "sans")
            plan = font_plan([f for f in ALL_FONTS if f != name])
            self.assert_family(plan[hit], "fallback", "incomplete_family")
            self.assertEqual(plan[hit]["families"], chains[hit])
            self.assert_family(plan[other], "bundled")
        plan = font_plan([])
        self.assertEqual({k: v["chosen"] for k, v in plan.items()},
                         {"sans": "fallback", "mono": "fallback"})

    def test_hostile_file_names_never_count(self):
        good = ALL_FONTS[0]
        base = str(FONT_DIR)
        variants = [
            base + "\\INTER-~1.TTF", good + ":x", good + ":$DATA", base + "\\Inter-Regular.otf",
            good + " ", good + ".", base + "\\..\\Inter-Regular.ttf",
            base + "\\sub\\Inter-Regular.ttf",
            "\\\\host\\share\\Inter-Regular.ttf", "\\\\?\\" + good, "\\\\.\\" + good,
            base + "\\CON", base + "\\NUL.ttf", base + "\\COM1.ttf", "Inter-Regular.ttf",
            str(ROOT / "jarvis" / "ui" / "qml" / "fonts" / "Inter-Regular.ttf"),
            good.encode(), None, 7, [good], ("x", good),
        ] + [base + "\\" + part for part in HOSTILE_PATH_PARTS]

        def check(variant):
            plan = font_plan(ALL_FONTS[1:] + [variant])
            self.assert_family(plan["sans"], "fallback", "incomplete_family")
            self.assert_family(plan["mono"], "bundled")
        each(self, variants, check)

    def test_bad_input_is_full_fallback(self):
        bad = [None, 7, ALL_FONTS[0], ALL_FONTS[0].encode(), (f for f in ALL_FONTS),
               iter(ALL_FONTS), dict.fromkeys(ALL_FONTS), FONT_DIR]

        def check(value):
            plan = font_plan(value)
            self.assert_family(plan["sans"], "fallback", "bad_input")
            self.assert_family(plan["mono"], "fallback", "bad_input")
        each(self, bad, check)

    def test_container_subclass_never_raises(self):
        def boom(*_a, **_k):
            raise RuntimeError("boom")

        bad = []
        for base in (list, tuple, set, frozenset):
            bad.append(type("Plain", (base,), {})(ALL_FONTS))  # benign subclass: identity, not isinstance
            for attr in ("__iter__", "__len__", "__contains__", "__getitem__"):
                bad.append(type("Raising", (base,), {attr: boom})(ALL_FONTS))

        def check(value):
            plan = font_plan(value)
            self.assert_family(plan["sans"], "fallback", "bad_input")
            self.assert_family(plan["mono"], "fallback", "bad_input")
        each(self, bad, check)

    def test_raising_item_never_escapes(self):
        def boom(*_a, **_k):
            raise RuntimeError("boom")

        def hostile(attrs):
            return type("Hostile", (type(Path(FONT_DIR)),), attrs)(FONT_DIR / SANS[0])

        class Benign(type(Path(FONT_DIR))):
            pass

        class Text(str):
            pass

        # PureWindowsPath(item) reads _raw_paths: raising there escaped before the fix.
        items = [hostile({"_raw_paths": property(boom, lambda _s, _v: None)}), Benign(ALL_FONTS[0]),
                 Text(ALL_FONTS[0]), PureWindowsPath(ALL_FONTS[0])]
        items += [hostile({a: property(boom)}) for a in ("_str", "parts", "parent", "name", "drive", "root")]
        items += [hostile({a: boom}) for a in ("__fspath__", "__str__", "__eq__", "__hash__")]

        def check(i):  # by index: repr() of a hostile item raises
            item = items[i]
            plan = font_plan(ALL_FONTS[1:] + [item])  # exact types only: a subclass never counts
            want = "bundled" if type(item) is PureWindowsPath else "fallback"
            self.assert_family(plan["sans"], want, "" if want == "bundled" else "incomplete_family")
            self.assert_family(plan["mono"], "bundled")
        each(self, range(len(items)), check)

    def test_error_while_iterating_is_full_fallback(self):
        def boom(_item):
            raise RuntimeError("boom")

        with mock.patch.object(tokens, "_accepted_name", boom):
            plan = font_plan(ALL_FONTS)
        self.assert_family(plan["sans"], "fallback", "bad_input")
        self.assert_family(plan["mono"], "fallback", "bad_input")

        for fatal in (KeyboardInterrupt, SystemExit):  # Ctrl-C / exit still stop the caller
            def interrupt(_item, fatal=fatal):
                raise fatal

            with mock.patch.object(tokens, "_accepted_name", interrupt), self.assertRaises(fatal):
                font_plan(ALL_FONTS)

    def test_non_fatal_base_exception_is_full_fallback(self):
        class Custom(BaseException):
            pass

        def evil_str(exc):
            def boom(*_a, **_k):
                raise exc

            return type("Evil", (str,), {"replace": boom, "split": boom, "__getitem__": boom})

        path_types = (PureWindowsPath, PurePosixPath, Path)
        for exc in (Custom, GeneratorExit, StopIteration):  # StopIteration must not end the loop silently
            for kind in path_types:  # exact path types pass the identity check; the str subclass parses lazily
                for spot in (0, len(ALL_FONTS) - 1):  # hostile item first and last
                    items = list(ALL_FONTS)
                    items[spot] = kind(evil_str(exc)("C:/x/" + Path(ALL_FONTS[spot]).name))
                    with self.subTest(exc=exc.__name__, kind=kind.__name__, spot=spot):
                        try:
                            plan = font_plan(items)
                        except Custom:  # GeneratorExit/Custom are BaseException: catch so a hit fails, not stops
                            self.fail("Custom escaped")
                        except GeneratorExit:
                            self.fail("GeneratorExit escaped")
                        self.assert_family(plan["sans"], "fallback", "bad_input")
                        self.assert_family(plan["mono"], "fallback", "bad_input")
            with mock.patch.object(tokens, "_accepted_name", evil_str(exc)("x").replace):
                plan = font_plan(ALL_FONTS)
            self.assert_family(plan["sans"], "fallback", "bad_input")
            self.assert_family(plan["mono"], "fallback", "bad_input")

    def test_str_subclass_name_never_counts(self):
        class Name(str):
            def __eq__(self, _o):
                raise GeneratorExit

            __hash__ = str.__hash__

        real = PureWindowsPath(FONT_DIR / SANS[0])
        with mock.patch.object(tokens, "PureWindowsPath", lambda _i: SimpleNamespace(parent=real.parent, name=Name(SANS[0]))):
            plan = font_plan(ALL_FONTS)  # every name is a subclass: none counts, none of its code runs later
        self.assert_family(plan["sans"], "fallback", "incomplete_family")
        self.assert_family(plan["mono"], "fallback", "incomplete_family")

    def test_metaclass_eq_does_not_fake_exact_type(self):
        class EqAll(type):  # `type(x) in (...)` would match through this __eq__
            __eq__ = lambda cls, other: True  # noqa: E731
            __hash__ = type.__hash__

        class FakeList(metaclass=EqAll):
            def __iter__(self):
                return iter(ALL_FONTS)

        class FakePath(metaclass=EqAll):
            def __init__(self, path):
                self.path = path

            def __fspath__(self):
                return self.path

        plan = font_plan(FakeList())
        self.assert_family(plan["sans"], "fallback", "bad_input")
        self.assert_family(plan["mono"], "fallback", "bad_input")
        plan = font_plan(ALL_FONTS[1:] + [FakePath(ALL_FONTS[0])])
        self.assert_family(plan["sans"], "fallback", "incomplete_family")
        self.assertEqual(plan["mono"]["chosen"], "bundled")


class StaticTest(unittest.TestCase):
    def test_colours_are_rrggbb(self):
        doctored = {"a": "#12345", "b": "#0b0e13", "c": "#0B0E13\n", "d": "#0B0E13FF",
                    "e": None, "f": "rgb(1,2,3)", "ok": "#0B0E13"}
        self.assertEqual(bad_hex(doctored), ["a", "b", "c", "d", "e", "f"])
        self.assertEqual(bad_hex(TOKENS["color"]), [])
        for value in doctored.values():
            self.assertEqual(tokens.is_hex(value), not bad_hex({"x": value}), repr(value))

    def test_numbers_only_outside_colour_and_family(self):
        self.assertEqual(non_numeric(as_qml_dict()), [])
        doctored = {"color_x": "#000000", "type_family_x": "Inter", "radius_a": True,
                    "space_b": "8", "size_c": None, "type_d_size": (1, 2), "ok": 4, "ok2": 1.5}
        self.assertEqual(non_numeric(doctored), ["radius_a", "size_c", "space_b", "type_d_size"])
        for group in ("radius", "space"):
            for v in TOKENS[group].values():
                self.assertIs(type(v), int, group)
                self.assertGreater(v, 0, group)

    def test_no_translucent_token(self):
        self.assertEqual(translucent(as_qml_dict()), [])
        for doctored in ({"color_veil_alpha": "#000000"}, {"x": "rgba(0,0,0,.5)"},
                         {"x": "#0B0E13FF"}, {"opacity_x": 1}, {"g": "linear-gradient"}):
            self.assertEqual(translucent(doctored), list(doctored))
        text = SOURCE.read_text(encoding="utf-8").lower()
        for word in ("gradient", "rgba", "opacity", "alpha"):
            self.assertNotIn(word, text)

    def test_stdlib_only_and_no_io(self):
        self.assertEqual(foreign_imports("import requests\nfrom . import x\nimport urllib.request"),
                         ["requests", ".", "urllib.request"])
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        self.assertEqual(foreign_imports(SOURCE.read_text(encoding="utf-8")), [])
        io = {"open", "read_text", "read_bytes", "exists", "is_file", "iterdir", "glob",
              "resolve", "stat", "urlopen", "listdir", "scandir"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
                self.assertNotIn(name, io, ast.dump(node)[:80])

    def test_no_heartbeat_definition(self):
        for path in (SOURCE, Path(__file__)):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            defs = {n.name for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            self.assertNotIn("heartbeat", defs, path.name)


THEME_QML = ROOT / "jarvis" / "face" / "qml" / "Theme.qml"


def camel(key):
    if key == "on_action":
        return "actionInk"  # QML reads on + Capital as a signal handler, so onAction cannot be a property
    head, *rest = key.split("_")
    return head + "".join(part.title() for part in rest)


class AstraTest(unittest.TestCase):
    """ASTRA1AR: the Astra dark keys, the old keys as aliases, contrast and the hex-free singleton."""

    def test_astra_keys_hold_spec_values(self):
        self.assertEqual(dict(ASTRA), ASTRA_SPEC)
        for key, value in ASTRA_SPEC.items():
            self.assertEqual(TOKENS["color"][key], value, key)

    def test_old_keys_alias_their_astra_key(self):
        self.assertEqual(dict(ALIAS), ALIAS_SPEC)
        for old, new in ALIAS_SPEC.items():
            self.assertEqual(TOKENS["color"][old], TOKENS["color"][new], old)
        for old, value in KEPT.items():
            self.assertEqual(TOKENS["color"][old], value, old)
        self.assertEqual(dict(TOKENS["color"]), COLORS)

    def test_astra_contrast(self):
        for fg, bg in ASTRA_PAIRS:
            self.assertGreaterEqual(contrast(COLORS[fg], COLORS[bg]), 4.5, (fg, bg))
        self.assertEqual(MIN_CONTROL_CONTRAST, 3)
        for fg, bg in CONTROL_PAIRS:
            self.assertGreaterEqual(contrast(COLORS[fg], COLORS[bg]), MIN_CONTROL_CONTRAST, (fg, bg))
        for fg, bg in PAIRS:
            self.assertGreaterEqual(contrast(COLORS[fg], COLORS[bg]), 4.5, (fg, bg))

    def test_spec_guard_reads_every_token_key(self):
        # ASTRA1ARFIX: a ** unpack or computed key makes the guard's AST reader drop the whole table.
        import importlib.util
        spec = importlib.util.spec_from_file_location("spec_guard_reader", ROOT / "scripts" / "spec_guard.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        groups = guard._token_groups(SOURCE.read_text(encoding="utf-8"))
        self.assertEqual({g: set(keys) for g, keys in groups.items()}, {g: set(v) for g, v in TOKENS.items()})

    def test_theme_qml_reads_face_tokens_and_holds_no_hex(self):
        text = THEME_QML.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9A-Fa-f]{3,8}\b", text))
        found = re.findall(r"readonly property color (\w+): face\.tokens\.color_(\w+)\n", text)
        self.assertEqual(found, [(camel(k), k) for k in ASTRA])
        self.assertEqual(text.count("readonly property color"), len(ASTRA))


class AstraThemeQmlTest(unittest.TestCase):
    """ASTRA1AR: the Theme singleton serves face.tokens and the window still loads (offscreen)."""

    def test_theme_singleton_matches_face_tokens(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QColor
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from jarvis.face import shell

        QApplication.instance() or QApplication([])
        engine = QQmlApplicationEngine()
        warnings = []
        engine.warnings.connect(lambda errs: warnings.extend(e.toString() for e in errs))
        win, face = shell.build(engine, shell.sample_service(), lambda: 0.0, shell.MemoryStore(),
                                [(0, 0, 1920, 1040)], 1.0, sample=True)

        def close():
            win.setProperty("quitting", True)
            win.close()
            engine.deleteLater()
            QTest.qWait(10)
        self.addCleanup(close)
        self.assertIsNotNone(win)
        comp = QQmlComponent(engine)
        comp.setData(b"import QtQuick\nimport JarvisFace 1.0\n"
                     b"QtObject { property var theme: Theme; property color canvas: Theme.canvas }",
                     QUrl("file:///astra1ar/probe.qml"))
        probe = comp.create()
        self.assertIsNotNone(probe, comp.errorString())
        probe.setParent(engine)
        served = face.property("tokens")
        self.assertEqual(QColor(probe.property("canvas")), QColor(served["color_canvas"]))
        theme = probe.property("theme")
        for key in ASTRA:
            self.assertEqual(QColor(theme.property(camel(key))), QColor(served["color_" + key]), key)
        self.assertEqual(warnings, [])


#: ASTRA1B: the Astra scale written out on the test side (size, line, line_max, weight, weight_max).
ASTRA_TYPE_SPEC = {
    "featured_time": (26, 35, None, 600, None), "featured_time_short": (20, 27, None, 600, None),
    "answer_title": (19, 27, None, 600, None), "topics_title": (18, 27, None, 600, None),
    "mark": (17, 17, None, 650, None), "section_title": (17, 26, None, 600, None),
    "answer": (16, 26, None, 400, 600), "user_words": (16, 25, None, 400, None),
    "input": (16, 24, None, 400, None), "topic_name": (15, 22, None, 550, 600),
    "button": (14, 19, 21, 450, 600), "command": (14, 22, None, 400, None),
    "caption": (13, 18, 20, 400, 500), "message_time": (12, 17, 18, 400, None),
}
SPACE_SPEC = (2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 28, 32, 40, 48)
RADIUS_SPEC = (4, 5, 7, 8, 9, 10, 11, 12, 16, 18, 20)
SHADOW_SPEC = {
    "card": (0, 18, 70, 2, 6, 23, 0x66), "card_2": (0, 2, 8, 2, 6, 23, 0x38),
    "ring": (0, 6, 16, 2, 6, 23, 0x59), "ring_2": (0, 1, 4, 2, 6, 23, 0x47),
    "input": (0, 4, 16, 0, 0, 0, 0x1A), "input_inset": (0, 1, 0, 255, 255, 255, 0x04),
    "selected": (0, 1, 3, 0, 0, 0, 0x33),
}
#: ASTRA1B: old flat key -> the Astra flat key it aliases.
SCALE_ALIAS_SPEC = {
    "type_h3": "type_section_title", "type_pane_title": "type_section_title", "type_turn": "type_answer",
    "type_rail_title": "type_topic_name", "type_rail_title_selected": "type_topic_name",
    "type_table": "type_command", "type_pane_title_weight": "type_section_title_weight",
    "type_table_weight": "type_command_weight",
    "type_rail_title_selected_weight": "type_topic_name_weight_max",
    "radius_panel": "radius_12", "radius_control": "radius_12", "radius_composer": "radius_16",
    "radius_code": "radius_5", "radius_button": "radius_10",
}


def astra1b_type() -> dict:
    """ASTRA1B: the type-group keys this slice adds, built from the spec above."""
    out = {"family_sans_fallback": "Segoe UI", "family_mono_fallback": "Cascadia Mono",
           "family_mono_fallback_2": "Consolas", "mark_spacing_em": 0.16}
    for name, (size, line, line_max, weight, weight_max) in ASTRA_TYPE_SPEC.items():
        out[name], out[name + "_weight"] = (size, line), weight
        if line_max is not None:
            out[name + "_line_max"] = line_max
        if weight_max is not None:
            out[name + "_weight_max"] = weight_max
    return out


QML_DIR = ROOT / "jarvis" / "face" / "qml"
THEME_FILE = QML_DIR / "Theme.qml"
#: ASTRA1B: literal radius/pixelSize/spacing lines with no token, per file (the report lists them).
LITERAL_ALLOW = {
    "ApprovalCard.qml": ["radius: 2"],
    "Composer.qml": ["radius: Math.max(0, bar.t.radius_composer + s)", "radius: 1", "radius: 1"],
    "RingDock.qml": [],
    "TopicRail.qml": ["radius: width / 2", "spacing: 2", "radius: 2"],
    "Waveform.qml": ["radius: 1", "radius: wave.bar / 2"],
}
#: ASTRA1BRFIX: font.family values that do not come from Theme (ApprovalCard is outside the slice).
FAMILY_ALLOW = {}                                                  # ASTRAFIX3R: the card's body and time are Theme.sans
_PROP_RE = re.compile(r"(?<![\w.])(?:[A-Za-z_]\w*\s*\.\s*)*(radius|topLeftRadius|topRightRadius|bottomLeftRadius|"
                      r"bottomRightRadius|pixelSize|pointSize|spacing|rowSpacing|columnSpacing|family)\b"
                      r"\s*(?::|[-+*/]?=(?!=))")
_OPEN_END = tuple("+-*/%,?:(&|=<>!")                               # a value ending here goes on next line
_OPEN_START = tuple("+-*/%?:&|.")                                  # a next line starting here continues it
_NOISE_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|/\*.*?\*/|//[^\n]*', re.S)


def _props(text: str) -> list:
    """(key, value) for every sizing/family property, grouped or dotted, after comments are removed."""
    text = _NOISE_RE.sub(lambda m: '""' if m.group(0)[0] in "\"'" else " ", text)   # strings, then comments
    out, pos = [], 0
    while (m := _PROP_RE.search(text, pos)):
        i, depth, value = m.end(), 0, ""
        while i < len(text):
            ch = text[i]
            if depth == 0 and (ch in ";}" or (ch == "\n" and value.strip()
                                                and not value.rstrip().endswith(_OPEN_END)
                                                and not text[i:].lstrip().startswith(_OPEN_START))):
                break
            depth = max(0, depth + (ch in "([{") - (ch in ")]}"))
            value, i = value + ch, i + 1
        out.append((m.group(1), " ".join(value.split())))
        pos = i
    return out


def _literal_hits(text: str) -> list:
    return [f"{k}: {v}" for k, v in _props(text) if k != "family" and re.search(r"(?<![\w.])\.?\d", v)]


def _open_shell(case, engine, build, wait=None):
    """ASTRA1BRFIX F4: the engine is disposed even when build returns no window."""
    def dispose():
        engine.deleteLater()
        if wait is None:
            from PySide6.QtTest import QTest
            QTest.qWait(10)
        else:
            wait()
    case.addCleanup(dispose)
    win, face = build(engine)
    case.assertIsNotNone(win)

    def close():
        win.setProperty("quitting", True)
        win.close()
    case.addCleanup(close)                                           # runs first: cleanups are LIFO
    return win, face


class AstraScaleTest(unittest.TestCase):
    """ASTRA1B: type, spacing, radii and DARK shadow tokens hold the spec; old keys alias them."""

    def test_type_scale_holds_the_spec(self):
        flat = as_qml_dict()
        for name, (size, line, line_max, weight, weight_max) in ASTRA_TYPE_SPEC.items():
            self.assertEqual((flat[f"type_{name}_size"], flat[f"type_{name}_line"]), (size, line), name)
            self.assertEqual(flat[f"type_{name}_weight"], weight, name)
            if line_max is not None:
                self.assertEqual(flat[f"type_{name}_line_max"], line_max, name)
            if weight_max is not None:
                self.assertEqual(flat[f"type_{name}_weight_max"], weight_max, name)
        self.assertEqual(flat["type_mark_spacing_em"], 0.16)

    def test_space_radius_and_shadow_hold_the_spec(self):
        flat = as_qml_dict()
        for n in SPACE_SPEC:
            self.assertEqual(flat[f"space_{n}"], n)
        for n in RADIUS_SPEC:
            self.assertEqual(flat[f"radius_{n}"], n)
        self.assertEqual(flat["radius_round_percent"], 50)
        parts = ("x", "y", "blur", "ink_r", "ink_g", "ink_b", "ink_a")
        for name, spec in SHADOW_SPEC.items():
            self.assertEqual(tuple(flat[f"shadow_{name}_{p}"] for p in parts), spec, name)
        self.assertEqual(set(TOKENS["shadow"]), set(SHADOW_SPEC))

    def test_old_keys_alias_the_astra_keys(self):
        flat = as_qml_dict()
        for old, new in SCALE_ALIAS_SPEC.items():
            suffixes = ("_size", "_line") if new + "_size" in flat else ("",)
            for suffix in suffixes:
                self.assertEqual(flat[old + suffix], flat[new + suffix], old + suffix)
        self.assertEqual(flat["radius_pill"], 999)

    def test_family_fallback_order_with_fake_lists(self):
        sans = tuple(TOKENS["type"][k] for k in tokens.FAMILY_ORDER["sans"])
        mono = tuple(TOKENS["type"][k] for k in tokens.FAMILY_ORDER["mono"])
        self.assertEqual(sans, ("Inter", "Segoe UI"))
        self.assertEqual(mono, ("JetBrains Mono", "Cascadia Mono", "Consolas"))
        pick = tokens.pick_family
        self.assertEqual(pick(sans, ["Segoe UI", "Arial"]), "Segoe UI")
        self.assertEqual(pick(sans, ["Inter", "Segoe UI"]), "Inter")
        self.assertEqual(pick(sans, []), "Segoe UI")
        self.assertEqual(pick(mono, []), "Consolas")
        self.assertEqual(pick(mono, ["Consolas", "Cascadia Mono"]), "Cascadia Mono")
        self.assertEqual(pick(mono, ["JetBrains Mono", "Consolas"]), "JetBrains Mono")

    def test_theme_qml_resolves_families_in_token_order(self):
        text = THEME_FILE.read_text(encoding="utf-8")
        self.assertIn("Qt.fontFamilies()", text)
        for chain in tokens.FAMILY_ORDER.values():
            spots = [re.search(r"face\.tokens\.type_" + k + r"\b", text) for k in chain]
            self.assertTrue(all(spots), chain)
            starts = [m.start() for m in spots]
            self.assertEqual(starts, sorted(starts), chain)

    def test_theme_qml_picks_by_controlled_font_lists(self):
        """ASTRA1BRFIX F2: Theme.qml itself, with Qt.fontFamilies() swapped for fixed lists, matches pick_family."""
        import json
        from PySide6.QtCore import QUrl
        from PySide6.QtQml import QQmlComponent, QQmlEngine
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        text = THEME_FILE.read_text(encoding="utf-8")
        self.assertEqual((text.count("pragma Singleton\n"), text.count("Qt.fontFamilies()")), (1, 1))
        flat = tokens.as_qml_dict()
        engine = QQmlEngine()
        self.addCleanup(engine.deleteLater)
        engine.rootContext().setContextProperty("face", {"tokens": flat})
        chains = {k: tuple(flat["type_" + n] for n in v) for k, v in tokens.FAMILY_ORDER.items()}
        for installed in ([], ["Inter"], ["Segoe UI"], ["JetBrains Mono"], ["Cascadia Mono"], ["Consolas"],
                          ["Consolas", "Cascadia Mono"], ["Inter", "JetBrains Mono", "Consolas"],
                          ["Inter Display", "JetBrains Mono NL", "Segoe UI Variable"]):   # near-miss names
            with self.subTest(installed=installed):
                body = text.replace("pragma Singleton\n", "").replace("Qt.fontFamilies()", json.dumps(installed))
                comp = QQmlComponent(engine)
                comp.setData(body.encode(), QUrl.fromLocalFile(str(QML_DIR / "ThemeProbe.qml")))
                theme = comp.create()
                self.assertIsNotNone(theme, comp.errorString())
                got = {k: theme.property(k) for k in chains}
                theme.deleteLater()
                self.assertEqual(got, {k: tokens.pick_family(c, installed) for k, c in chains.items()})


class AstraQmlLiteralTest(unittest.TestCase):
    """ASTRA1B: the five swapped QML files hold no literal radius, pixelSize or spacing beyond the list."""

    def test_no_unlisted_literal(self):
        for name, allowed in LITERAL_ALLOW.items():
            self.assertEqual(_literal_hits((QML_DIR / name).read_text(encoding="utf-8")), allowed, name)

    def test_scanner_catches_every_form(self):
        """ASTRA1BRFIX F3: grouped font, leading-dot decimals, next-line values, '=' and the other size keys."""
        caught = {
            "font { pixelSize: 14 }": ["pixelSize: 14"],
            "font.pixelSize: .5": ["pixelSize: .5"],
            "radius:\n    4\nx: 1": ["radius: 4"],
            "radius: t.radius_8 +\n    3": ["radius: t.radius_8 + 3"],
            "spacing: /* none */ 6 // six": ["spacing: 6"],
            "onX: { it.radius = 2 }": ["radius: 2"],
            "background.radius: 4; label.font.pixelSize: 14": ["radius: 4", "pixelSize: 14"],
            "row.spacing: 6\nLayout.spacing: 2": ["spacing: 6", "spacing: 2"],
            'text: "http://x"; radius: 4': ["radius: 4"],
            "radius: t.radius_8\n    + 3": ["radius: t.radius_8 + 3"],
            "radius: big\n  ? 4 : 2": ["radius: big ? 4 : 2"],
            "function f() { radius += 2 }": ["radius: 2"],
            'radius: c ? "a;b" : 4': ['radius: c ? "" : 4'],
            "function f() { radius = 2 }": ["radius: 2"],
            "font.pointSize: 9; rowSpacing: 1": ["pointSize: 9", "rowSpacing: 1"],
            "topLeftRadius: 0": ["topLeftRadius: 0"],
            "radius: Math.max(0,\n  t.radius_4)": ["radius: Math.max(0, t.radius_4)"],
        }
        clean = ["radius: t.radius_8", "spacing: t.space_12", "font.pixelSize: t.type_body_size",
                 "visible: radius == 2", "radius_4: 1", "x: t.spacing ? 1 : 0", 'text: "spacing: 4"',
                 "radius: t.radius_8\nwidth: 4"]
        for src, want in caught.items():
            self.assertEqual(_literal_hits(src), want, src)
        for src in clean:
            self.assertEqual(_literal_hits(src), [], src)

    def test_text_family_comes_from_theme(self):
        """ASTRA1BRFIX F1: every font.family in the swapped files is Theme.sans or Theme.mono, bar the list."""
        for name in LITERAL_ALLOW:
            text = (QML_DIR / name).read_text(encoding="utf-8")
            other = [v for k, v in _props(text) if k == "family" and v not in ("Theme.sans", "Theme.mono")]
            self.assertEqual(other, FAMILY_ALLOW.get(name, []), name)
        self.assertEqual(_props("font { family: face.tokens.type_family_sans }"),
                         [("family", "face.tokens.type_family_sans")])


class AstraFontQmlTest(unittest.TestCase):
    """ASTRA1B: a Composer Text reads Theme.sans and Theme resolves a family (offscreen)."""

    def test_composer_text_family_and_theme_families(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QObject, QUrl
        from PySide6.QtGui import QFontDatabase
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent, QQmlEngine
        from PySide6.QtWidgets import QApplication
        from jarvis.face import shell

        QApplication.instance() or QApplication([])
        engine = QQmlApplicationEngine()
        warnings = []
        engine.warnings.connect(lambda errs: warnings.extend(e.toString() for e in errs))
        win, _face = _open_shell(self, engine, lambda e: shell.build(
            e, shell.sample_service(), lambda: 0.0, shell.MemoryStore(), [(0, 0, 1920, 1040)], 1.0, sample=True))
        comp = QQmlComponent(engine)
        comp.setData(b"import QtQuick\nimport JarvisFace 1.0\n"
                     b"QtObject { property string sans: Theme.sans; property string mono: Theme.mono }",
                     QUrl("file:///astra1b/probe.qml"))
        probe = comp.create()
        self.assertIsNotNone(probe, comp.errorString())
        probe.setParent(engine)
        installed = QFontDatabase.families()
        flat = tokens.as_qml_dict()
        for key in ("sans", "mono"):
            chain = tuple(flat["type_" + n] for n in tokens.FAMILY_ORDER[key])
            self.assertEqual(probe.property(key), tokens.pick_family(chain, installed), key)
        families = []
        for obj in win.findChildren(QObject):
            if not class_name(obj).startswith("QQuickText"):
                continue
            ctx = QQmlEngine.contextForObject(obj)
            if ctx is not None and ctx.baseUrl().toString().endswith("Composer.qml"):
                families.append(obj.property("font").family())
        self.assertIn(probe.property("sans"), families)                # ASTRA1BRFIX: Composer reads Theme.sans
        self.assertEqual(warnings, [])

    def test_engine_is_disposed_when_the_window_is_missing(self):
        """ASTRA1BRFIX F4: a None window fails the assert, yet every cleanup runs and the engine is disposed."""
        from unittest import mock
        engine, case = mock.MagicMock(), unittest.TestCase()
        with self.assertRaises(AssertionError):
            _open_shell(case, engine, lambda e: (None, None), wait=lambda: None)
        self.assertTrue(case.doCleanups())
        engine.deleteLater.assert_called_once_with()
