"""FACETOKENS1: the locked design values of the new face as plain data, plus a font plan.

One source of truth: QML reads ``as_qml_dict()``; nothing here renders, reads
files or touches the network. Stdlib only. Bad input gets a typed ``Refusal``
or the safe fallback, never an exception.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PosixPath, PurePath, PurePosixPath, PureWindowsPath, WindowsPath
from types import MappingProxyType

_HEX = re.compile(r"#[0-9A-F]{6}")

#: ASTRA1AR: the Astra dark palette (JARVIS-Tasarim, dark only), the single colour source.
ASTRA = MappingProxyType({
    "canvas": "#15171D", "side": "#111319", "panel": "#191C24", "field": "#1E212A",
    "float": "#252935", "inset": "#12151C", "bubble": "#252D40", "selected": "#242D42",
    "hover": "#242834", "pressed": "#303747",
    "line": "#292C36", "border": "#353A47", "rim": "#656F84",
    "ink": "#F0F2F8", "body": "#DCE0EB", "secondary": "#B9C0D1", "muted": "#9AA4B8",
    "accent": "#A6BDFF", "focus": "#ADC9FF", "violet": "#8293FF", "ice": "#80DFFF", "spark": "#F1FCFF",
    "action": "#AFC3FF", "over_action": "#C4D3FF", "down_action": "#91ADF8", "on_action": "#121C37",
    "success": "#69D6AE", "warning": "#F3C887", "danger": "#FF999E",
    "warn_bg": "#342D24", "danger_bg": "#382429",
    "grid": "#363B48", "data": "#91ACFF", "point": "#BCD0FF", "chart_fill": "#749AFF",
    "disabled": "#818A9F", "dim_surface": "#303541", "scroll": "#525A6D",
    # sRGB mixes: done node 13% success on side, diff label 10% and approved 12% success on panel.
    "done_node": "#1C2C2C", "diff_plus": "#212F32", "approved": "#233235",
})
#: Old face names -> Astra name (ASTRAMAP1 section 1); every QML file keeps reading the old names.
ALIAS = MappingProxyType({
    "base": "canvas", "surface1": "panel", "surface2": "float", "surface3": "inset",
    "line1": "line", "line2": "border", "line_menu": "rim",
    "text1": "ink", "text2": "secondary", "text3": "muted", "text_soft": "body",
    "accent": "accent", "accent_ink": "on_action", "accent_surface": "selected",
    "needs_you": "warning", "error": "danger", "ok": "success", "disabled_glyph": "disabled",
    "needs_you_surface": "warn_bg", "danger_surface": "danger_bg",
})

#: ASTRA1B: the Astra type scale (Tasarim 05), (pixel size, line height) plus weights; a range is
#: written as its low end with a ``_max`` key. Old type keys that match a row alias it below.
ASTRA_TYPE = MappingProxyType({
    "featured_time": (26, 35), "featured_time_weight": 600,
    "featured_time_short": (20, 27), "featured_time_short_weight": 600,
    "answer_title": (19, 27), "answer_title_weight": 600,
    "topics_title": (18, 27), "topics_title_weight": 600,
    "mark": (17, 17), "mark_weight": 650, "mark_spacing_em": 0.16,
    "section_title": (17, 26), "section_title_weight": 600,
    "answer": (16, 26), "answer_weight": 400, "answer_weight_max": 600,
    "user_words": (16, 25), "user_words_weight": 400,
    "input": (16, 24), "input_weight": 400,
    "topic_name": (15, 22), "topic_name_weight": 550, "topic_name_weight_max": 600,
    "button": (14, 19), "button_line_max": 21, "button_weight": 450, "button_weight_max": 600,
    "command": (14, 22), "command_weight": 400,
    "caption": (13, 18), "caption_line_max": 20, "caption_weight": 400, "caption_weight_max": 500,
    "message_time": (12, 17), "message_time_line_max": 18, "message_time_weight": 400,
})
#: ASTRA1B: the Astra radii; ``round_percent`` is the spec's 50% (a circle: half the side).
ASTRA_RADIUS = MappingProxyType({"4": 4, "5": 5, "7": 7, "8": 8, "9": 9, "10": 10, "11": 11, "12": 12,
                                 "16": 16, "18": 18, "20": 20, "round_percent": 50})
#: ASTRA1B: family fallback order; QML resolves it in Theme.qml with Qt.fontFamilies().
FAMILY_ORDER = MappingProxyType({
    "sans": ("family_sans", "family_sans_fallback"),
    "mono": ("family_mono", "family_mono_fallback", "family_mono_fallback_2"),
})

TOKENS = MappingProxyType({
    "color": MappingProxyType({
        # Literal keys so scripts/spec_guard.py can read the group; old name -> its Astra value.
        "base": ASTRA["canvas"], "surface1": ASTRA["panel"], "surface2": ASTRA["float"],
        "surface3": ASTRA["inset"], "line1": ASTRA["line"], "line2": ASTRA["border"],
        "line_menu": ASTRA["rim"], "text1": ASTRA["ink"], "text2": ASTRA["secondary"],
        "text3": ASTRA["muted"], "text_soft": ASTRA["body"], "accent": ASTRA["accent"],
        "accent_ink": ASTRA["on_action"], "accent_surface": ASTRA["selected"], "needs_you": ASTRA["warning"],
        "error": ASTRA["danger"], "ok": ASTRA["success"], "disabled_glyph": ASTRA["disabled"],
        "needs_you_surface": ASTRA["warn_bg"], "danger_surface": ASTRA["danger_bg"],
        # No Astra match (ASTRAMAP1 "none" / unsure): the old value stays.
        "needs_you_ink": "#2A1C03",
        "accent_line": "#1D3A4A",
        "link": "#7FD4F7",
        "link_hover": "#B5E6FB",
        "needs_you_line": "#3A2F18",
        "danger_line": "#4A262B",
        "danger_text": "#F2B5BA",
        "danger_strong": "#FFD9DC",
        # Every Astra key under its own name (accent is already above).
        "canvas": ASTRA["canvas"], "side": ASTRA["side"], "panel": ASTRA["panel"], "field": ASTRA["field"],
        "float": ASTRA["float"], "inset": ASTRA["inset"], "bubble": ASTRA["bubble"],
        "selected": ASTRA["selected"], "hover": ASTRA["hover"], "pressed": ASTRA["pressed"],
        "line": ASTRA["line"], "border": ASTRA["border"], "rim": ASTRA["rim"], "ink": ASTRA["ink"],
        "body": ASTRA["body"], "secondary": ASTRA["secondary"], "muted": ASTRA["muted"],
        "focus": ASTRA["focus"], "violet": ASTRA["violet"], "ice": ASTRA["ice"], "spark": ASTRA["spark"],
        "action": ASTRA["action"], "over_action": ASTRA["over_action"], "down_action": ASTRA["down_action"],
        "on_action": ASTRA["on_action"], "success": ASTRA["success"], "warning": ASTRA["warning"],
        "danger": ASTRA["danger"], "warn_bg": ASTRA["warn_bg"], "danger_bg": ASTRA["danger_bg"],
        "grid": ASTRA["grid"], "data": ASTRA["data"], "point": ASTRA["point"],
        "chart_fill": ASTRA["chart_fill"], "disabled": ASTRA["disabled"], "dim_surface": ASTRA["dim_surface"],
        "scroll": ASTRA["scroll"], "done_node": ASTRA["done_node"], "diff_plus": ASTRA["diff_plus"],
        "approved": ASTRA["approved"],
    }),
    "type": MappingProxyType({
        # (pixel size, line height)
        "body": (16, 26),
        "h2": (22, 30),
        "h3": ASTRA_TYPE["section_title"],
        "code": (14.5, 22),
        "small": (13, 20),
        "label": (12.5, 16),
        "turn": ASTRA_TYPE["answer"],
        "cell": (15, 24),
        "meta": (13, 20),
        "control": (14, 20),
        "num": (28, 34),
        "num_unit": (17, 26),
        "mono": (13, 20),
        "label_weight": 600,
        "label_caps": 1,  # Qt Font.AllUppercase
        "label_spacing_em": 0.04,
        "num_weight": 600,
        "num_unit_weight": 500,
        "mono_weight": 500,
        "pane_title": ASTRA_TYPE["section_title"],
        "table": ASTRA_TYPE["command"],
        "pane_small": (12.5, 18),  # the spec's "small"; type.small (13, 20) is older and kept
        "rail_title": ASTRA_TYPE["topic_name"],
        "rail_title_selected": ASTRA_TYPE["topic_name"],
        "pane_title_weight": ASTRA_TYPE["section_title_weight"],
        "table_weight": ASTRA_TYPE["command_weight"],
        "pane_small_weight": 400,
        "rail_title_weight": 500,
        "rail_title_selected_weight": ASTRA_TYPE["topic_name_weight_max"],
        "family_sans": "Inter",
        "family_mono": "JetBrains Mono",
        "family_sans_fallback": "Segoe UI",
        "family_mono_fallback": "Cascadia Mono",
        "family_mono_fallback_2": "Consolas",
        # ASTRA1B: the Astra rows, one literal key each so spec_guard can read them
        "featured_time": ASTRA_TYPE["featured_time"],
        "featured_time_weight": ASTRA_TYPE["featured_time_weight"],
        "featured_time_short": ASTRA_TYPE["featured_time_short"],
        "featured_time_short_weight": ASTRA_TYPE["featured_time_short_weight"],
        "answer_title": ASTRA_TYPE["answer_title"],
        "answer_title_weight": ASTRA_TYPE["answer_title_weight"],
        "topics_title": ASTRA_TYPE["topics_title"],
        "topics_title_weight": ASTRA_TYPE["topics_title_weight"],
        "mark": ASTRA_TYPE["mark"],
        "mark_weight": ASTRA_TYPE["mark_weight"],
        "mark_spacing_em": ASTRA_TYPE["mark_spacing_em"],
        "section_title": ASTRA_TYPE["section_title"],
        "section_title_weight": ASTRA_TYPE["section_title_weight"],
        "answer": ASTRA_TYPE["answer"],
        "answer_weight": ASTRA_TYPE["answer_weight"],
        "answer_weight_max": ASTRA_TYPE["answer_weight_max"],
        "user_words": ASTRA_TYPE["user_words"],
        "user_words_weight": ASTRA_TYPE["user_words_weight"],
        "input": ASTRA_TYPE["input"],
        "input_weight": ASTRA_TYPE["input_weight"],
        "topic_name": ASTRA_TYPE["topic_name"],
        "topic_name_weight": ASTRA_TYPE["topic_name_weight"],
        "topic_name_weight_max": ASTRA_TYPE["topic_name_weight_max"],
        "button": ASTRA_TYPE["button"],
        "button_line_max": ASTRA_TYPE["button_line_max"],
        "button_weight": ASTRA_TYPE["button_weight"],
        "button_weight_max": ASTRA_TYPE["button_weight_max"],
        "command": ASTRA_TYPE["command"],
        "command_weight": ASTRA_TYPE["command_weight"],
        "caption": ASTRA_TYPE["caption"],
        "caption_line_max": ASTRA_TYPE["caption_line_max"],
        "caption_weight": ASTRA_TYPE["caption_weight"],
        "caption_weight_max": ASTRA_TYPE["caption_weight_max"],
        "message_time": ASTRA_TYPE["message_time"],
        "message_time_line_max": ASTRA_TYPE["message_time_line_max"],
        "message_time_weight": ASTRA_TYPE["message_time_weight"],
    }),
    "size": MappingProxyType({
        "ring": 68,
        "control_min": 44,
        "reading_col": (736, 736),  # (min, max); ASTRAFIX5: one 736 column (Astra)
        "reader_width": 880,
        "rail": 320,
        "pane": 600,
        "composer_radius": 16,
        "mini_box": 460,
        "pane_header": 56,
        "tab": 36,
        "bar": 8,
        "tick_w": 2,
        "tick_h": 16,
        "col_part": 170,
        "col_status": 150,
        "mark": 28,
        "badge": 8,
        "chip": 24,
        "attach_name_max": 240,
        "attach_menu_w": 252,
        "glyph": 18,
        "salih_clamp_lines": 8,  # FACECILA4B EK1: a Salih turn clamps at this many lines
        "ghost_h": 28,  # FACECILA4B EK6: the ghost button's visual height (Tam.dc.html .gb)
    }),
    "font": MappingProxyType({
        "size_pill": 13,  # FACECILA4B EK4: the source pill text (QML ``font_size_pill``)
    }),
    "motion": MappingProxyType({
        "fast": 120,
        "medium": 180,
        "window": 240,  # MOTIONBASE1: ring, window, full screen
        "out": 110,     # MOTIONBASE1: everything that leaves
        "curve": (0.2, 0.0, 0.0, 1.0),  # cubic-bezier x1, y1, x2, y2
        "out_curve": (0.4, 0.0, 1.0, 1.0),  # QML reads it as motion_out_x1 .. motion_out_y2
        "breathe": 4000,
        "swell": 700,
        "arc": 1200,
        "arc2": 2400,
        "arc3": 3200,
        "ripple": 1600,
        "ask": 1600,
    }),
    # Astra 09. The drawing box is the disc, independent of the host window.
    "ring": MappingProxyType({
        "box": 68,
        "rim_w": 1, "press_ms": 70, "bar_still": 7,
        "outer_w": 1.5,  # shared icon stroke
        "main_r": 26, "main_w": 2.5,
        "outer_r": 29.5, "orbit_outer_w": 0.9,
        "inner_r": 21.5, "orbit_inner_w": 1,
        "ready_r": 15.5, "ready_w": 1.5, "core_r": 7.5,
        "listen_r": 17, "listen_w": 1.5,
        "bar_count": 36, "bar_step": 10, "bar_r": 20,
        "bar_min": 2, "bar_max": 10, "bar_w": 2,
        "busy_count": 3, "busy_sweep": 100, "busy_gap": 20,
        "ask_count": 2, "ask_sweep": 154, "ask_gap": 26,
        "dot_r": 2.65, "dot_step": 9, "shield_w": 2.2,
        "badge_size": 22, "badge_w": 1.5,
        "count_size": 26, "count_w": 3,
    }),
    "radius": MappingProxyType({
        "panel": ASTRA_RADIUS["12"],
        "composer": ASTRA_RADIUS["16"],
        "control": ASTRA_RADIUS["12"],
        "code": ASTRA_RADIUS["5"],
        "pill": 999,
        "button": ASTRA_RADIUS["10"],
        "4": ASTRA_RADIUS["4"], "5": ASTRA_RADIUS["5"], "7": ASTRA_RADIUS["7"], "8": ASTRA_RADIUS["8"],
        "9": ASTRA_RADIUS["9"], "10": ASTRA_RADIUS["10"], "11": ASTRA_RADIUS["11"], "12": ASTRA_RADIUS["12"],
        "16": ASTRA_RADIUS["16"], "18": ASTRA_RADIUS["18"], "20": ASTRA_RADIUS["20"],
        "round_percent": ASTRA_RADIUS["round_percent"],
    }),
    # The spacing scale, keyed by its own value: QML reads ``space_8``.
    "space": MappingProxyType({str(n): n for n in (2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 28, 32, 40, 48)}),
    # ASTRA1B: DARK shadow layers (x, y, blur, ink r, g, b, a 0-255); a second layer has a suffix.
    "shadow": MappingProxyType({
        "card": (0, 18, 70, 2, 6, 23, 102),           # #020617 66
        "card_2": (0, 2, 8, 2, 6, 23, 56),            # #020617 38
        "ring": (0, 6, 16, 2, 6, 23, 89),             # #020617 59
        "ring_2": (0, 1, 4, 2, 6, 23, 71),            # #020617 47
        "input": (0, 4, 16, 0, 0, 0, 26),             # #000000 1A
        "input_inset": (0, 1, 0, 255, 255, 255, 4),   # inset, #FFFFFF 04
        "selected": (0, 1, 3, 0, 0, 0, 51),           # #000000 33
    }),
})

#: What each colour is for. Lines are borders (never under text); disabled_glyph
#: is a non-text glyph and is exempt from the 4.5 text contrast rule.
ROLES = MappingProxyType({
    "base": "surface", "surface1": "surface", "surface2": "surface", "surface3": "surface",
    "accent_surface": "surface", "needs_you_surface": "surface", "danger_surface": "surface",
    "line1": "line", "line2": "line", "line_menu": "line", "accent_line": "line",
    "needs_you_line": "line", "danger_line": "line",
    "text1": "text", "text2": "text", "text3": "text", "accent": "text", "accent_ink": "text",
    "needs_you": "text", "needs_you_ink": "text", "error": "text", "ok": "text",
    "link": "text", "link_hover": "text", "text_soft": "text",
    "danger_text": "text", "danger_strong": "text",
    "disabled_glyph": "non_text",
    **dict.fromkeys(("canvas", "side", "panel", "field", "float", "inset", "bubble", "selected",
                     "hover", "pressed", "warn_bg", "danger_bg", "dim_surface", "done_node",
                     "diff_plus", "approved"), "surface"),
    **dict.fromkeys(("line", "border", "rim", "grid"), "line"),
    **dict.fromkeys(("ink", "body", "secondary", "muted", "success", "warning", "danger",
                     "on_action"), "text"),
    **dict.fromkeys(("focus", "violet", "ice", "spark", "action", "over_action", "down_action",
                     "data", "point", "chart_fill", "disabled", "scroll"), "non_text"),
})

_SURFACES = ("base", "surface1", "surface2", "surface3", "accent_surface")
_ON_SURFACES = ("text1", "text2", "text3", "accent", "needs_you", "error", "ok",
                "link", "link_hover", "text_soft")
#: Every (foreground, background) colour-name pair the design puts text on. The EK5 card
#: surfaces (needs_you_surface, danger_surface) carry only their own text, so not in _SURFACES.
PAIRS = tuple((fg, bg) for fg in _ON_SURFACES for bg in _SURFACES) + (
    ("accent_ink", "accent"), ("needs_you_ink", "needs_you"),
    ("needs_you", "needs_you_surface"), ("danger_text", "danger_surface"), ("danger_strong", "danger_surface"))
MIN_TEXT_CONTRAST = 4.5
#: ASTRA1AR: Astra text on every Astra surface, ink on the action fills, and controls (>= 3).
ASTRA_PAIRS = tuple((fg, bg) for fg in ("ink", "body", "secondary", "muted", "accent", "success",
                                         "warning", "danger")
                    for bg, role in ROLES.items() if role == "surface" and bg in ASTRA) + tuple(
    ("on_action", bg) for bg in ("action", "over_action", "down_action"))
CONTROL_PAIRS = tuple((fg, bg) for fg in ("action", "focus", "rim") for bg in ("canvas", "panel", "field"))
MIN_CONTROL_CONTRAST = 3


@dataclass(frozen=True)
class Refusal:
    reason: str


def is_hex(value: object) -> bool:
    return type(value) is str and _HEX.fullmatch(value) is not None


def _luminance(colour: str) -> float:
    channels = []
    for i in (1, 3, 5):
        c = int(colour[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(fg: object, bg: object) -> float | Refusal:
    """WCAG 2 contrast ratio of two ``#RRGGBB`` colours (1.0 .. 21.0)."""
    if not (is_hex(fg) and is_hex(bg)):
        return Refusal("bad_colour")
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def motion(reduced: object = False) -> dict:
    """Durations in ms and the easing curves; anything but ``reduced is False`` means zero motion."""
    still = reduced is not False  # fail-closed: an unclear value gets the reduced-motion answer
    return {k: v if isinstance(v, tuple) else 0 if still else v for k, v in TOKENS["motion"].items()}


_TUPLE_KEYS = {
    "type": ("size", "line"),
    "size": ("min", "max"),
    "motion": ("x1", "y1", "x2", "y2"),
    "shadow": ("x", "y", "blur", "ink_r", "ink_g", "ink_b", "ink_a"),
}


def pick_family(chain: tuple, installed) -> str:
    """The first family of ``chain`` in ``installed``, else the last one (Theme.qml mirrors this)."""
    return next((name for name in chain if name in installed), chain[-1])


def as_qml_dict() -> dict:
    """A fresh flat ``{group_name[_part]: str | int | float}`` for QML (e.g. ``type_body_size``)."""
    out: dict = {}
    for group, values in TOKENS.items():
        for name, value in values.items():
            if isinstance(value, tuple):
                stem = "out" if (group, name) == ("motion", "out_curve") else name
                for part, item in zip(_TUPLE_KEYS[group], value):
                    out[f"{group}_{stem}_{part}"] = item
            else:
                out[f"{group}_{name}"] = value
    return out


# -- font plan ---------------------------------------------------------------

#: Where bundled fonts live. Path arithmetic only: nothing is read, resolved or listed.
FONT_DIR = Path(__file__).parent / "fonts"
_FONT_DIR_W = PureWindowsPath(FONT_DIR)
_WEIGHTS = ("Regular", "Medium", "SemiBold")  # 400, 500, 600
FONT_FAMILIES = MappingProxyType({
    "sans": MappingProxyType({
        "family": TOKENS["type"]["family_sans"],
        "files": tuple(f"Inter-{w}.ttf" for w in _WEIGHTS),
        "fallback": ("Segoe UI Variable", "Segoe UI"),
    }),
    "mono": MappingProxyType({
        "family": TOKENS["type"]["family_mono"],
        "files": tuple(f"JetBrainsMono-{w}.ttf" for w in _WEIGHTS),
        "fallback": ("Cascadia Mono", "Consolas"),
    }),
})


def _is_exact(value: object, types: tuple) -> bool:
    return any(type(value) is t for t in types)  # `is`, not `in`: `in` falls back to ==


def _accepted_name(item: object) -> str | None:
    """The file name if ``item`` is a path directly in FONT_DIR, else None (exact match only)."""
    # Exact types by identity: a subclass, or a metaclass __eq__, can fake what PureWindowsPath reads.
    if not _is_exact(item, (str, PurePath, PureWindowsPath, PurePosixPath, Path, WindowsPath, PosixPath)):
        return None
    path = PureWindowsPath(item)
    if path.parent != _FONT_DIR_W:
        return None
    name = path.name
    return name if type(name) is str else None  # a str subclass's __eq__/__hash__ would run outside the try


def font_plan(available_files: object) -> dict:
    """Per family: the bundled files when all three weights are present, else the fallback chain.

    Pure: the caller lists what it found; this never reads, downloads or raises.
    A family is all bundled or all fallback, never partial.
    """
    names: set = set()
    # Exact type: a subclass can override __iter__ and raise.
    bad_input = not _is_exact(available_files, (list, tuple, set, frozenset))
    if not bad_input:
        try:
            # Called in the body, not via map(): a StopIteration from map() would end the loop silently.
            names = {_accepted_name(item) for item in available_files}
            names.discard(None)
        except (KeyboardInterrupt, SystemExit):  # Ctrl-C / exit still stop the caller
            raise
        except BaseException:  # noqa: BLE001 - any other hostile raise (GeneratorExit, custom) -> full fallback
            names, bad_input = set(), True
    plan = {}
    for key, spec in FONT_FAMILIES.items():
        if not bad_input and all(f in names for f in spec["files"]):
            plan[key] = {
                "chosen": "bundled",
                "families": (spec["family"],),
                "files": tuple(str(FONT_DIR / f) for f in spec["files"]),
                "reason": "",
            }
        else:
            plan[key] = {
                "chosen": "fallback",
                "families": spec["fallback"],
                "files": (),
                "reason": "bad_input" if bad_input else "incomplete_family",
            }
    return plan
