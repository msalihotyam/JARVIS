"""FACEGEO1: window geometry for the face's three fixed states (ring, reader, full).

Pure: screen facts in, one rect out. Work areas come in device pixels as Windows reports them
(primary screen first); the result is whole logical pixels. Ring and full stay inside the work
area; the reader is the FACECILA13 floating card (K43, reading_geometry), sized by the ASTRAFIX5
caps and never wider than the work area. K43 revised 13 Dec gives the card two horizontal slots.
The centre default lives in the shell. The saved ring position is in logical pixels.
ASTRAFIX6: RING is the dock's hit square (a 68 disc centred in 76), MARGIN its corner gap, so the
disc edge sits MARGIN + 4 = 20 px from the work-area edge.
"""

import math
from fractions import Fraction
from typing import NamedTuple

STATES = ("ring", "reader", "full")
SLOTS = ("center", "right")
RING = 76  # ring hit square: tokens size_ring + 2 * space_4
MARGIN = 16  # ring corner gap (hit square edge to work-area edge)
# ASTRAFIX5 (Salih, supersedes K43 for the card size): (min W/H ratio, cap w, cap h, height share), logical px
CARD_CAPS = ((Fraction(17, 10), 768, 848, Fraction(86, 100)),  # 16:9 class and wider
             (Fraction(0), 736, 880, Fraction(84, 100)))  # 16:10 class and taller
CARD_SHORT = 640  # K43: H - 2m below this -> h = H - 16, m = 8
# K43 negative 1: unusable input -> the smallest card of the K43 table at the origin;
# w 736 = the 16:10 cap (1920x1152), h 626 = round(0.86 * 728) (1366x728)
CARD_SAFE = (0, 0, 736, 626)
SCALE_RANGE = (1, 5)  # Windows display scale 100 % .. 500 %
COORD_LIMIT = 2**31  # Windows screen coordinates are 32-bit


class GeometryRefused(ValueError):
    """Unknown state, or a work area / scale that is not a real screen."""


class Rect(NamedTuple):
    x: int
    y: int
    width: int
    height: int


def rect(state: object, work_area: object, scale: object, saved_ring_pos: object = None, *, slot="right") -> Rect:
    """Window rect for state on the screen that holds the ring (primary when none does)."""
    if type(state) is not str or state not in STATES:  # exact str: a subclass may override __eq__
        raise GeometryRefused("unknown state")  # fixed text: formatting the input could raise
    s = _number(scale, "scale")
    if not SCALE_RANGE[0] <= s <= SCALE_RANGE[1]:
        raise GeometryRefused("scale outside 1..5")
    screens = [_logical(area, s) for area in _areas(work_area)]
    screen, ring_x, ring_y = _ring(screens, saved_ring_pos)
    left, top, right, bottom = screen
    width, height = right - left, bottom - top
    if state == "ring":
        return Rect(ring_x, ring_y, RING, RING)
    if state == "full":
        return Rect(left, top, width, height)
    return Rect(*card_slot((left, top, width, height), slot))


def reading_geometry(work_area: object) -> tuple:
    """Original K43 right-edge placement."""
    return card_slot(work_area, "right")


def card_slot(work_area: object, slot: object) -> tuple:
    """K43: logical work area (x, y, width, height), taskbar excluded -> reader card (x, y, width, height).

    W/H >= 1.7: cap 768 x 848, share 0.86; else cap 736 x 880, share 0.84 (full work area).
    h = min(cap h, round(share * H)), or h = H - 16 and m = 8 when H - 2m < 640 (m = round(0.06 H));
    w = min(cap w, W). Centre horizontally unless the right slot is requested (m from the edge).
    Never raises: anything that is not a finite rect with a usable height gives CARD_SAFE.
    """
    if not _is_seq(work_area) or len(work_area) != 4:
        return CARD_SAFE
    try:
        x, y, w, h = (_number(part, "work area") for part in work_area)
    except GeometryRefused:
        return CARD_SAFE
    if any(abs(edge) > COORD_LIMIT for edge in (x, y, x + w, y + h)):
        return CARD_SAFE
    left, top = math.ceil(x), math.ceil(y)  # whole px, rounded inward
    width, height = math.floor(x + w) - left, math.floor(y + h) - top
    if width <= 0 or height <= 0:
        return CARD_SAFE
    m = _half_up(Fraction(6, 100) * height)
    ratio = Fraction(width, height)
    cap_w, cap_h, share = next(caps[1:] for caps in CARD_CAPS if ratio >= caps[0])
    card_h = min(cap_h, _half_up(share * height))
    if height - 2 * m < CARD_SHORT:
        card_h, m = height - 16, 8
    if card_h <= 0:
        return CARD_SAFE  # height <= 16: no card fits
    card_w = min(cap_w, width)
    offset = width - card_w - m if type(slot) is str and slot == "right" else (width - card_w) // 2
    return (left + max(0, offset), top + (height - card_h) // 2, card_w, card_h)


def _half_up(value: Fraction) -> int:
    """round() half up; Python's round() is banker's rounding."""
    return math.floor(value + Fraction(1, 2))


def _number(value: object, what: str) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GeometryRefused(f"{what} is not a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise GeometryRefused(f"{what} is not finite")
    return Fraction(value)


def _areas(work_area: object) -> list:
    if _is_seq(work_area) and len(work_area) == 4 and not any(_is_seq(part) for part in work_area):
        return [work_area]  # one screen given bare
    if not _is_seq(work_area) or not work_area:
        raise GeometryRefused("work area must be a rect or a non-empty list of rects")
    return list(work_area)


def _is_seq(value: object) -> bool:
    return isinstance(value, (list, tuple))


def _logical(area: object, s: Fraction) -> tuple:
    """Device-pixel work area -> logical (left, top, right, bottom), rounded inward so it never overflows."""
    if not _is_seq(area) or len(area) != 4:
        raise GeometryRefused("a work area is (x, y, width, height)")
    x, y, w, h = (_number(part, "work area") for part in area)
    if w <= 0 or h <= 0:
        raise GeometryRefused("work area width and height must be positive")
    if any(abs(edge) > COORD_LIMIT for edge in (x, y, x + w, y + h)):
        raise GeometryRefused("work area outside the 32-bit desktop")
    left, top = math.ceil(x / s), math.ceil(y / s)
    right, bottom = math.floor((x + w) / s), math.floor((y + h) / s)
    if right - left < RING or bottom - top < RING:
        raise GeometryRefused("work area smaller than the ring")
    return left, top, right, bottom


def _ring(screens: list, saved: object) -> tuple:
    """(screen, x, y): the screen holding the saved ring's centre, else the primary's bottom-right corner."""
    pos = _saved(saved)
    if pos is not None:
        cx, cy = pos[0] + RING / 2, pos[1] + RING / 2
        for screen in screens:
            left, top, right, bottom = screen
            if left <= cx < right and top <= cy < bottom:
                return screen, _clamp(pos[0], left, right - RING), _clamp(pos[1], top, bottom - RING)
    screen = screens[0]
    left, top, right, bottom = screen
    return screen, max(left, right - MARGIN - RING), max(top, bottom - MARGIN - RING)


def _saved(saved: object):
    """A stored position that is not two finite in-range numbers counts as absent (default corner)."""
    if not _is_seq(saved) or len(saved) != 2:
        return None
    try:
        x, y = (_number(part, "saved ring position") for part in saved)
    except GeometryRefused:
        return None
    if abs(x) > COORD_LIMIT or abs(y) > COORD_LIMIT:
        return None
    return math.floor(x), math.floor(y)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))
