"""A small pixel renderer for the terminal UI, and the scenes drawn with it.

Two pixels per terminal cell: each cell is an upper half block whose foreground
is the top pixel and whose background is the bottom one, so pixels are square.
The look follows pixel-art effects practice:
- colours come from indexed ramps (a pixel picks a step, it never fades),
- sprites are lit from the top left (a bright rim, a dark rim, an ink outline,
  a drop shadow),
- glow is an additive light buffer composited over the colour buffer,
- transparency is a 4x4 Bayer dither,
- particles are closed-form functions of time, so any frame draws on its own,
- motion is fast attack and slow release, with a white "hero" frame on impact.

Pure: colours are 0xRRGGBB ints, and `tui.py` turns cells into Rich styles.
Nothing here reads report data. A scene draws only what it is handed (a
number, a grade letter, a time in seconds).
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple

Ramp = tuple[int, ...]  # dark to bright
Pixel = tuple[int, int, int]  # x, y, colour

TAU = math.tau
BAYER = tuple((v + 0.5) / 16 for v in (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5))
WHITE = 0xFFFFFF


def hexes(*values: str) -> Ramp:
    return tuple(int(v.lstrip("#"), 16) for v in values)


# Ramps from dark to bright. Indexed, not blended: see `at`.
HEAL = hexes("#08201a", "#0f3f2c", "#17663e", "#24924e", "#3ec466", "#7ee88a", "#c8ffc4", "#ffffff")
GOLD = hexes("#1e1206", "#4a2c08", "#86520c", "#c48412", "#f0b424", "#ffe066", "#fff6c4", "#ffffff")
BLOOD = hexes(
    "#14040a", "#3a0a14", "#6a101c", "#a01824", "#d42a30", "#ff5a50", "#ff9a8a", "#ffe0da"
)
STONE = hexes(
    "#0e0e12", "#1c1c24", "#2c2c38", "#42424f", "#5c5c6b", "#7d7d8c", "#a4a4b2", "#d0d0da"
)
SMOKE = hexes("#1a171e", "#2b2630", "#433d48", "#5d5660", "#7b6f72")
# Hot first: white-hot core, cooling to red.
HOT = hexes(
    "#ffffff", "#fff3a6", "#ffe26b", "#ffc23d", "#ff8a2a", "#f2561d", "#c9281f", "#8a1f17", "#4a1712"
)  # fmt: skip


def int_hex(c: int) -> str:
    return f"#{c:06x}"


def rgb(c: int) -> tuple[int, int, int]:
    return (c >> 16) & 255, (c >> 8) & 255, c & 255


def pack(r: float, g: float, b: float) -> int:
    return (
        (min(255, max(0, int(r))) << 16)
        | (min(255, max(0, int(g))) << 8)
        | min(255, max(0, int(b)))
    )


def mix(a: int, b: int, f: float) -> int:
    """`a` to `b` by `f` (0-1). Used for light and translucency only, never for ramps."""
    (ar, ag, ab), (br, bg, bb) = rgb(a), rgb(b)
    return pack(ar + (br - ar) * f, ag + (bg - ag) * f, ab + (bb - ab) * f)


def at(ramp: Sequence[int], t: float) -> int:
    """The ramp step for `t` (0-1): pixel art picks a colour, it doesn't fade."""
    return ramp[min(len(ramp) - 1, max(0, int(t * len(ramp))))]


def clamp01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def out_expo(x: float) -> float:
    x = clamp01(x)
    return 1.0 if x >= 1 else 1 - 2 ** (-10 * x)


def smooth(x: float) -> float:
    x = clamp01(x)
    return x * x * (3 - 2 * x)


def _hash(*values: int) -> int:
    h = 2166136261
    for v in values:
        h = ((h ^ (v & 0xFFFFFFFF)) * 16777619) & 0xFFFFFFFF
    return h ^ (h >> 15)


def noise(x: float, seed: int = 0) -> float:
    """Smooth value noise in [0, 1)."""
    i = math.floor(x)
    f = x - i
    a = (_hash(i, seed) & 0xFFFF) / 0x10000
    b = (_hash(i + 1, seed) & 0xFFFF) / 0x10000
    return a + (b - a) * f * f * (3 - 2 * f)


def drift(p0: float, v0: float, accel: float, drag: float, t: float) -> float:
    """Position at `t` under constant acceleration and linear drag (closed form)."""
    if drag <= 0:
        return p0 + v0 * t + 0.5 * accel * t * t
    terminal = accel / drag
    return p0 + terminal * t + (v0 - terminal) * (1 - math.exp(-drag * t)) / drag


# ----------------------------------------------------------------- frame ---

# Glow weight by squared normalised distance: (1 - sqrt(d))^2 with d = sqrt(d2).
_FALLOFF = tuple((1 - (i / 1023) ** 0.25) ** 2 for i in range(1024))


LIGHT_STEP = 8  # a power of two: the light added to a channel is rounded down to it
LIGHT_MASK = -LIGHT_STEP


class Frame:
    """A width x height pixel buffer: opaque colour plus additive light."""

    def __init__(self, width: int, height: int, bg: int, *, light: float = 1.0) -> None:
        self.w, self.h, self.bg = max(0, width), max(0, height), bg
        n = self.w * self.h
        self.color = [bg] * n
        self.lr = [0.0] * n
        self.lg = [0.0] * n
        self.lb = [0.0] * n
        self.lit = False
        self.light = light  # light themes take less glow, or it washes out

    def px(self, x: float, y: float, c: int) -> None:
        xi, yi = math.floor(x), math.floor(y)
        if 0 <= xi < self.w and 0 <= yi < self.h:
            self.color[yi * self.w + xi] = c

    def get(self, x: int, y: int) -> int:
        return self.color[y * self.w + x] if 0 <= x < self.w and 0 <= y < self.h else self.bg

    def dot(self, x: float, y: float, c: int, alpha: float) -> None:
        """A pixel at `alpha`, by ordered dither."""
        xi, yi = math.floor(x), math.floor(y)
        if alpha >= 1 or alpha > BAYER[(yi & 3) * 4 + (xi & 3)]:
            self.px(xi, yi, c)

    def blend(self, x: float, y: float, c: int, alpha: float) -> None:
        """A translucent pixel (smoke, reflections)."""
        xi, yi = math.floor(x), math.floor(y)
        if 0 <= xi < self.w and 0 <= yi < self.h and alpha > 0:
            i = yi * self.w + xi
            self.color[i] = mix(self.color[i], c, clamp01(alpha))

    def line(self, x0: float, y0: float, x1: float, y1: float, c: int) -> None:
        steps = max(abs(round(x1) - round(x0)), abs(round(y1) - round(y0)), 1)
        for s in range(steps + 1):
            f = s / steps
            self.px(round(x0 + (x1 - x0) * f), round(y0 + (y1 - y0) * f), c)

    def add(self, x: int, y: int, c: int, k: float) -> None:
        if 0 <= x < self.w and 0 <= y < self.h and k > 0.004:
            r, g, b = rgb(c)
            i = y * self.w + x
            k *= self.light
            self.lr[i] += r * k
            self.lg[i] += g * k
            self.lb[i] += b * k
            self.lit = True

    def glow(
        self, cx: float, cy: float, radius: float, c: int, k: float, squash: float = 1.0
    ) -> None:
        """A soft radial light: weight (1 - sqrt(d))^2 * k, d the normalised
        distance (looked up by squared distance: no square roots per pixel)."""
        if k <= 0.004 or radius <= 0:
            return
        k *= self.light
        r, g, b = (v * k for v in rgb(c))
        ry = radius * squash
        y0, y1 = max(0, math.floor(cy - ry)), min(self.h - 1, math.ceil(cy + ry))
        x0, x1 = max(0, math.floor(cx - radius)), min(self.w - 1, math.ceil(cx + radius))
        lr, lg, lb, falloff, w = self.lr, self.lg, self.lb, _FALLOFF, self.w
        inv = 1 / (radius * radius)
        for y in range(y0, y1 + 1):
            dy = (y + 0.5 - cy) / ry
            dy2 = dy * dy
            if dy2 >= 1:
                continue
            row = y * w
            for x in range(x0, x1 + 1):
                dx = x + 0.5 - cx
                d2 = dx * dx * inv + dy2
                if d2 < 1:
                    f = falloff[int(d2 * 1023)]
                    lr[row + x] += r * f
                    lg[row + x] += g * f
                    lb[row + x] += b * f
                    self.lit = True

    def ring(
        self,
        cx: float,
        cy: float,
        radius: float,
        width: float,
        c: int,
        k: float,
        squash: float = 1.0,
    ) -> None:
        """A ring of light (a shockwave; squash < 1 lays it flat on the floor)."""
        if k <= 0.004 or radius <= 0 or width <= 0:
            return
        r, g, b = rgb(c)
        k *= self.light
        reach = radius + width
        y0, y1 = (
            max(0, math.floor(cy - reach * squash)),
            min(self.h - 1, math.ceil(cy + reach * squash)),
        )
        x0, x1 = max(0, math.floor(cx - reach)), min(self.w - 1, math.ceil(cx + reach))
        for y in range(y0, y1 + 1):
            dy = (y + 0.5 - cy) / squash
            row = y * self.w
            for x in range(x0, x1 + 1):
                dx = x + 0.5 - cx
                e = abs(math.sqrt(dx * dx + dy * dy) - radius) / width
                if e < 1:
                    f = 1 - math.sqrt(e)
                    w = f * f * k
                    self.lr[row + x] += r * w
                    self.lg[row + x] += g * w
                    self.lb[row + x] += b * w
                    self.lit = True

    def composite(self) -> list[int]:
        if not self.lit:
            return self.color
        out: list[int] = []
        append = out.append
        for c, lr, lg, lb in zip(self.color, self.lr, self.lg, self.lb, strict=True):
            if lr or lg or lb:  # inlined `pack`: this loop runs for every lit pixel
                # Light comes in steps of LIGHT_STEP: a glow's faint tail or a
                # flicker below one step leaves the cell as it was, so the
                # terminal is sent fewer changed cells (and the banding is
                # what indexed pixel art looks like anyway).
                r = ((c >> 16) & 255) + (int(lr) & LIGHT_MASK)
                g = ((c >> 8) & 255) + (int(lg) & LIGHT_MASK)
                b = (c & 255) + (int(lb) & LIGHT_MASK)
                if r > 255:  # comparisons, not min(): a call per channel costs a third more
                    r = 255
                if g > 255:
                    g = 255
                if b > 255:
                    b = 255
                append((r << 16) | (g << 8) | b)
            else:
                append(c)
        return out

    def cells(self) -> list[list[tuple[int, int]]]:
        """Rows of (top pixel, bottom pixel), one per terminal cell."""
        pixels = self.composite()
        w = self.w
        rows = []
        for y in range(0, self.h, 2):
            top = pixels[y * w : y * w + w]
            bottom = pixels[(y + 1) * w : (y + 1) * w + w] if y + 1 < self.h else [self.bg] * w
            rows.append(list(zip(top, bottom, strict=True)))
        return rows


# ----------------------------------------------------------------- sprites ---

Mask = tuple[str, ...]  # "#" is a pixel

FONT: dict[str, Mask] = {
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("####.", "....#", "....#", ".###.", "....#", "....#", "####."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
}

HEART: Mask = (
    "..###...###..",
    ".#####.#####.",
    "#############",
    "#############",
    "#############",
    ".###########.",
    "..#########..",
    "...#######...",
    "....#####....",
    ".....###.....",
    "......#......",
)
HEART_BIG: Mask = (
    "..####...####..",
    ".######.######.",
    "###############",
    "###############",
    "###############",
    "###############",
    ".#############.",
    "..###########..",
    "...#########...",
    "....#######....",
    ".....#####.....",
    "......###......",
    ".......#.......",
)


def text_mask(text: str, gap: int = 1) -> Mask:
    """`text` in the 5x7 font, unknown characters left out."""
    glyphs = [FONT[ch] for ch in text.upper() if ch in FONT]
    if not glyphs:
        return ("",) * 7
    spacer = "." * gap
    return tuple(spacer.join(g[r] for g in glyphs) for r in range(7))


def embolden(mask: Mask) -> Mask:
    """Thicken vertical strokes by one pixel to the right."""
    return tuple(
        "".join(
            "#" if ch == "#" or (x > 0 and row[x - 1] == "#") else "."
            for x, ch in enumerate(row + ".")
        )
        for row in mask
    )


# The wordmark: "DrRepo" written with a broad-nib pen, so strokes swell and thin
# with their direction like calligraphy, in italic, with ball terminals. Glyphs
# are pen paths in units where the cap height is 10 (y down: caps from 0, the
# x-height at 4.2, the baseline at 10, the descender to 12.2). A stroke of two
# points is a line, of four a cubic Bezier.
Point = tuple[float, float]
Glyph = tuple[float, tuple[tuple[Point, ...], ...], tuple[tuple[float, float, float], ...]]

WORDMARK_GLYPHS: dict[str, Glyph] = {
    "D": (8.2, (
        ((0.6, 0.2), (0.4, 10.0)),
        ((-1.6, 0.9), (0.5, -0.2), (4.0, 0.0), (5.4, 0.5)),
        ((5.4, 0.5), (8.0, 1.6), (8.0, 8.0), (3.6, 9.9)),
        ((3.6, 9.9), (2.2, 10.3), (0.6, 10.0), (-0.8, 9.6)),
    ), ((-0.8, 9.6, 0.4),)),
    "r": (4.6, (
        ((0.4, 4.3), (0.3, 10.0)),
        ((0.4, 6.4), (0.9, 4.6), (2.2, 4.1), (3.6, 4.5)),
    ), ((3.6, 4.6, 0.55),)),
    "R": (7.6, (
        ((0.6, 0.2), (0.4, 10.0)),
        ((-1.4, 0.9), (0.5, -0.2), (3.8, 0.0), (5.2, 0.6)),
        ((5.2, 0.6), (6.8, 1.6), (6.4, 4.6), (0.6, 5.1)),
        ((2.6, 5.1), (4.4, 6.0), (4.2, 9.6), (7.4, 9.9)),
    ), ((7.4, 9.9, 0.4),)),
    "e": (5.0, (
        ((0.4, 7.0), (4.2, 6.6)),
        ((4.2, 6.6), (4.4, 4.6), (3.0, 4.1), (2.2, 4.1)),
        ((2.2, 4.1), (0.6, 4.1), (0.0, 5.8), (0.1, 7.4)),
        ((0.1, 7.4), (0.2, 9.4), (1.4, 10.1), (2.6, 10.0)),
        ((2.6, 10.0), (3.4, 9.9), (4.0, 9.5), (4.5, 8.9)),
    ), ()),
    "p": (5.6, (
        ((0.5, 4.3), (0.25, 12.2)),
        ((0.5, 5.4), (1.4, 4.3), (2.6, 4.1), (3.4, 4.2)),
        ((3.4, 4.2), (5.2, 4.6), (5.1, 9.2), (2.8, 9.9)),
        ((2.8, 9.9), (1.6, 10.2), (0.9, 9.8), (0.4, 9.2)),
    ), ()),
    "o": (5.2, (
        ((2.5, 4.1), (0.4, 4.1), (-0.1, 9.6), (2.4, 10.0)),
        ((2.4, 10.0), (5.0, 10.2), (5.1, 4.1), (2.5, 4.1)),
    ), ()),
}  # fmt: skip
NIB_LENGTH, NIB_ANGLE = 1.3, math.radians(30)  # the pen's broad edge
PEN = 0.24  # the nib's own thickness, so hairlines still show
SLANT = 0.2  # italic: x shift per unit of height
LETTER_GAP = 1.1
SUPERSAMPLE = 3


def _pen_path(stroke: tuple[Point, ...], steps: int = 80) -> Iterable[Point]:
    if len(stroke) == 2:
        (ax, ay), (bx, by) = stroke
        for i in range(steps // 2 + 1):
            t = i / (steps // 2)
            yield ax + (bx - ax) * t, ay + (by - ay) * t
        return
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = stroke
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        a, b, c, d = u * u * u, 3 * u * u * t, 3 * u * t * t, t * t * t
        yield a * x0 + b * x1 + c * x2 + d * x3, a * y0 + b * y1 + c * y2 + d * y3


@lru_cache(maxsize=4)
def wordmark(cap: int, text: str = "DrRepo") -> Mask:
    """`text` in the calligraphic wordmark with a cap height of `cap` pixels:
    every pen point is stamped along the nib's edge on a supersampled grid, and
    a pixel is ink when enough of its subpixels are."""
    unit = cap / 10 * SUPERSAMPLE
    nx, ny = math.cos(NIB_ANGLE), -math.sin(NIB_ANGLE)
    filled: set[tuple[int, int]] = set()

    def disc(radius: float) -> list[tuple[int, int]]:
        r = max(1, round(radius * unit))
        return [
            (dx, dy)
            for dy in range(-r, r + 1)
            for dx in range(-r, r + 1)
            if dx * dx + dy * dy <= r * r
        ]

    def stamp(x: float, y: float, shape: list[tuple[int, int]]) -> None:
        sx, sy = round((x + (10 - y) * SLANT) * unit), round(y * unit)
        filled.update((sx + dx, sy + dy) for dx, dy in shape)

    pen, left = disc(PEN), 0.0
    for ch in text:
        advance, strokes, balls = WORDMARK_GLYPHS[ch]
        for stroke in strokes:
            for x, y in _pen_path(stroke):
                for k in range(-6, 7):
                    t = k / 12 * NIB_LENGTH
                    stamp(left + x + nx * t, y + ny * t, pen)
        for x, y, radius in balls:
            stamp(left + x, y, disc(radius))
        left += advance + LETTER_GAP
    if not filled:
        return ("",)
    x0, y0 = min(x for x, _ in filled), min(y for _, y in filled)
    width = (max(x for x, _ in filled) - x0) // SUPERSAMPLE + 1
    height = (max(y for _, y in filled) - y0) // SUPERSAMPLE + 1
    counts: dict[tuple[int, int], int] = {}
    for x, y in filled:
        cell = ((x - x0) // SUPERSAMPLE, (y - y0) // SUPERSAMPLE)
        counts[cell] = counts.get(cell, 0) + 1
    need = SUPERSAMPLE * SUPERSAMPLE * 4 // 9  # 4 of 9 subpixels
    rows = [
        "".join("#" if counts.get((x, y), 0) >= need else "." for x in range(width))
        for y in range(height)
    ]
    while rows and "#" not in rows[-1]:
        rows.pop()
    return tuple(rows)


LOGO_CAPS = {2: 14, 1: 11}  # the wordmark's cap height at each logo size


@lru_cache(maxsize=4)
def logo_mask(scale: int) -> Mask:
    """The logo: the calligraphic wordmark, or the plain 5x7 font where even
    the small wordmark would not fit (`scale` 0)."""
    return wordmark(LOGO_CAPS[scale]) if scale in LOGO_CAPS else text_mask("DRREPO")


def scale_mask(mask: Mask, s: int) -> Mask:
    if s <= 1:
        return mask
    return tuple("".join(ch * s for ch in row) for row in mask for _ in range(s))


@lru_cache(maxsize=64)
def shade(
    mask: Mask, ramp: Ramp, lo: int = 2, hi: int = 5, shadow: bool = True
) -> tuple[Pixel, ...]:
    """A lit sprite from a mask: a vertical ramp from `hi` (top) to `lo`, a
    bright rim where the light (top left) meets an edge, a dark rim on the far
    edges, a one-pixel ink outline and a drop shadow. Offsets include the
    outline, so the sprite's box is one pixel larger on every side."""
    height, width = len(mask), max((len(r) for r in mask), default=0)

    def filled(x: int, y: int) -> bool:
        return 0 <= y < height and 0 <= x < len(mask[y]) and mask[y][x] == "#"

    ink = ramp[0]
    out: list[Pixel] = []
    outline = {
        (x + dx, y + dy)
        for y in range(height)
        for x in range(width)
        if filled(x, y)
        for dx in (-1, 0, 1)
        for dy in (-1, 0, 1)
        if not filled(x + dx, y + dy)
    }
    if shadow:
        body = {(x, y) for y in range(height) for x in range(width) if filled(x, y)}
        for x, y in sorted(outline):
            spot = (x + 1, y + 1)
            if spot not in outline and spot not in body:
                out.append((x + 2, y + 2, mix(ink, 0x000000, 0.5)))
    out.extend((x + 1, y + 1, ink) for x, y in sorted(outline))
    span = max(1, height - 1)
    for y in range(height):
        for x in range(width):
            if not filled(x, y):
                continue
            # Lit from above, a little from the left: top faces catch the light,
            # bottom faces fall into shade, side faces only lean either way.
            step = hi - (hi - lo) * y / span
            if not filled(x, y - 1):
                step += 1.2
            if not filled(x, y + 1):
                step -= 1.2
            if not filled(x - 1, y):
                step += 0.4
            if not filled(x + 1, y):
                step -= 0.4
            out.append((x + 1, y + 1, ramp[max(1, min(len(ramp) - 1, round(step)))]))
    return tuple(out)


def draw(frame: Frame, sprite: Iterable[Pixel], x: int, y: int) -> None:
    for dx, dy, c in sprite:
        frame.px(x + dx, y + dy, c)


def sparkle(frame: Frame, x: float, y: float, arm: float, c: int, tip: int) -> None:
    """A four-armed star: white centre, arms tipped in `tip`, diagonals when big."""
    if arm < 0.5:
        return
    n = round(arm)
    for i in range(1, n + 1):
        colour = tip if i > n * 0.6 else c
        for dx, dy in ((i, 0), (-i, 0), (0, i), (0, -i)):
            frame.px(x + dx, y + dy, colour)
    if n >= 3:
        for dx, dy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
            frame.px(x + dx, y + dy, c)
    frame.px(x, y, WHITE)
    frame.glow(x + 0.5, y + 0.5, arm + 2, c, 0.35)


def flare(frame: Frame, x: float, y: float, length: float, ramp: Ramp) -> None:
    """Eight rays: long on the axes, shorter on the diagonals, white to `ramp`."""
    for ux, uy, reach in (
        (1, 0, 1.0), (-1, 0, 1.0), (0, 1, 0.6), (0, -1, 0.6),
        (1, 1, 0.45), (-1, 1, 0.45), (1, -1, 0.45), (-1, -1, 0.45),
    ):  # fmt: skip
        n = round(length * reach)
        for i in range(n):
            frame.px(x + ux * i, y + uy * i, WHITE if i < n * 0.35 else at(ramp[::-1], i / n))
    frame.glow(x + 0.5, y + 0.5, length * 1.3, ramp[-2], 0.5)


# --------------------------------------------------------------- particles ---


def sparks(
    frame: Frame,
    x: float,
    y: float,
    t: float,
    seed: int,
    *,
    count: int = 12,
    speed: tuple[float, float] = (25.0, 70.0),
    angle: tuple[float, float] = (-math.pi, 0.0),
    life: tuple[float, float] = (0.35, 0.8),
    gravity: float = 110.0,
    ramp: Ramp = HOT,
) -> None:
    """A burst at time `t` after it began: streaks stretched by speed, cooling
    from white-hot along `ramp` (hot first), each with a small light."""
    if t < 0:
        return
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    for _ in range(count):
        a, v, span = rnd.uniform(*angle), rnd.uniform(*speed), rnd.uniform(*life)
        if t > span:
            continue
        vx, vy = math.cos(a) * v, math.sin(a) * v
        px, py = drift(x, vx, 0, 2.2, t), drift(y, vy, gravity, 2.2, t)
        back = max(0.0, t - 0.035)
        qx, qy = drift(x, vx, 0, 2.2, back), drift(y, vy, gravity, 2.2, back)
        age = t / span
        colour = at(ramp, age)
        frame.line(qx, qy, px, py, colour)
        frame.glow(px + 0.5, py + 0.5, 2.5, colour, 0.4 * (1 - age))


def motes(
    frame: Frame,
    t: float,
    seed: int,
    count: int,
    ramp: Ramp,
    top: int = 0,
    behind: bytes | None = None,
) -> None:
    """Fireflies: slow motes drifting up, swaying, pulsing with a soft light.
    `behind` marks pixels they pass behind (one byte per pixel, non-zero)."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    span = frame.h - top + 6
    for _ in range(count):
        x0 = rnd.uniform(0, frame.w)
        rise, phase = rnd.uniform(1.2, 3.5), rnd.random()
        sway, rate = rnd.uniform(0.6, 2.2), rnd.uniform(0.4, 1.1)
        y = frame.h + 2 - (t * rise + phase * span) % span
        x = x0 + math.sin(t * rate + phase * TAU) * sway
        # Four brightness steps, not a smooth pulse: a mote between steps sends nothing.
        pulse = round(2 + 2 * math.sin(t * rate * 3 + phase * 9)) / 4
        colour = ramp[-3] if pulse < 0.5 else ramp[-2]
        xi, yi = math.floor(x), math.floor(y)
        if (
            behind is not None
            and 0 <= xi < frame.w
            and 0 <= yi < frame.h
            and behind[yi * frame.w + xi]
        ):
            continue
        frame.dot(x, y, colour, 0.45 + 0.55 * pulse)
        frame.glow(x + 0.5, y + 0.5, 3.0, ramp[-3], 0.16 * pulse)


def confetti(
    frame: Frame, x: float, y: float, t: float, seed: int, colours: Ramp, count: int = 40
) -> None:
    """Paper flakes thrown up, fluttering down with heavy drag, flipping between
    a light and a dark face as they tumble."""
    if t < 0:
        return
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    for i in range(count):
        a, v = rnd.uniform(-math.pi * 0.95, -math.pi * 0.05), rnd.uniform(30, 75)
        life, spin = rnd.uniform(1.6, 2.8), rnd.uniform(6, 14)
        if t > life:
            continue
        px = drift(x, math.cos(a) * v, 0, 1.6, t) + math.sin(t * 3 + i) * 1.5
        py = drift(y, math.sin(a) * v, 60, 2.6, t)
        base = colours[i % len(colours)]
        face = base if math.sin(t * spin + i) > 0 else mix(base, 0x000000, 0.45)
        frame.px(px, py, face)
        if math.cos(t * spin + i) > 0.3:
            frame.px(px + 1, py, face)


def heal_motes(
    frame: Frame, t: float, seed: int, x0: int, x1: int, base: int, ramp: Ramp, count: int = 7
) -> None:
    """Little plus signs rising from `base` between x0 and x1, fading as they go."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    for _ in range(count):
        x, phase, rise = rnd.uniform(x0, x1), rnd.random(), rnd.uniform(5, 9)
        age = (t * 0.6 + phase) % 1.0
        y = base - age * rise * 2.2
        k = math.sin(age * math.pi)
        colour = ramp[-2] if k > 0.5 else ramp[-4]
        for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
            frame.dot(x + dx, y + dy, colour, k * 1.4)
        frame.glow(x + 0.5, y + 0.5, 3.5, ramp[-3], 0.25 * k)


FLAME_LAYERS = ((1.0, 1.0, 6), (0.76, 0.86, 4), (0.54, 0.68, 2), (0.3, 0.42, 0))


def flame(
    frame: Frame,
    cx: float,
    base: float,
    width: float,
    height: float,
    t: float,
    seed: int,
    *,
    light: bool = True,
) -> None:
    """One tongue of fire: nested layers from a red rim to a white heart, each
    row narrowing towards the tip and swaying more the higher it is."""
    if height < 1 or width < 1:
        return
    flick = 0.74 + 0.16 * noise(t * 7.3, seed) + 0.1 * noise(t * 19, seed + 7)
    for lw, lh, step in FLAME_LAYERS:
        h = height * lh * flick
        rows = max(1, math.ceil(h))
        for r in range(rows):
            u = r / h
            if u > 1:
                break
            half = (
                width * lw * 0.5 * (1 - u) ** 0.85
                + (noise(t * 9 + r * 0.7, seed + step) - 0.5) * 0.8
            )
            sway = (math.sin(t * 5.3 + seed + u * 3) * 1.6 + (noise(t * 3, seed) - 0.5) * 2) * u * u
            colour = HOT[min(len(HOT) - 1, step + (1 if u > 0.75 else 0))]
            left, right = cx + sway - half, cx + sway + half
            for x in range(math.floor(left), math.ceil(right)):
                frame.px(x, base - r, colour)
    if light:  # off when the caller lights a whole row of flames at once
        frame.glow(cx, base - height * 0.4, height * 1.1, HOT[4], 0.3 * flick)


def embers(
    frame: Frame, x0: float, x1: float, base: float, t: float, seed: int, count: int = 10
) -> None:
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    for _ in range(count):
        x, phase, rise = rnd.uniform(x0, x1), rnd.random(), rnd.uniform(9, 16)
        age = (t * 0.8 + phase) % 1.0
        px = x + math.sin(t * 2.3 + phase * 9) * 2.5
        py = base - age * rise
        if age < 0.8 or (int(t * 20) + int(phase * 9)) % 2:
            frame.px(px, py, HOT[2] if age < 0.4 else HOT[5])
            frame.glow(px + 0.5, py + 0.5, 2.0, HOT[4], 0.3 * (1 - age))


def smoke(
    frame: Frame, x: float, base: float, t: float, seed: int, count: int = 4, strength: float = 1.0
) -> None:
    """Translucent puffs rising and swelling, darkening as they cool."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    for _ in range(count):
        phase, drift_x = rnd.random(), rnd.uniform(-3, 3)
        age = (t * 0.45 + phase) % 1.0
        cx = x + drift_x * age + math.sin(t * 1.3 + phase * 9) * 1.5
        cy = base - age * 12
        radius = 1.2 + age * 3.2
        alpha = min(1.0, age * 8) * (1 - age) * 0.55 * strength
        colour = at(SMOKE[::-1], age)
        r = math.ceil(radius)
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if dx * dx + dy * dy <= radius * radius:
                    frame.blend(cx + dx, cy + dy, colour, alpha)


# ------------------------------------------------------------------ scenes ---


@dataclass(frozen=True)
class Look:
    """What a scene needs from the theme: background, its ramp, and how much
    light it takes (a light background washes out under full glow)."""

    bg: int
    ramp: Ramp
    light: float = 1.0


HEART_GAP = (2, 4)  # the fewest and most empty pixels between the heart and the first letter


def ink_lead(mask: Mask, rows: int) -> int:
    """How far in the first letter's ink starts over the top `rows` rows (the
    italic wordmark leans, so its box starts left of the letter)."""
    return min((row.index("#") for row in mask[:rows] if "#" in row), default=0)


class LogoLayout(NamedTuple):
    """Where the splash draws its logo: `x`, `y` and `w` are the wordmark's box
    (outline and shadow included); `heart_x` is one pixel left of the heart,
    since `heartbeat` draws one pixel in; `centre` is the middle of everything
    drawn, the heart included, which the floor and its glow centre on."""

    scale: int
    x: int
    y: int
    w: int
    heart_x: int
    heart: bool
    centre: float


def _logo_layout(w: int, h: int) -> LogoLayout:
    """The heart and the wordmark are centred together as one group, the gap
    between them measured to the first letter's ink beside the heart (the
    italic wordmark leans, so its box starts left of the letter). The gap
    shrinks from `HEART_GAP[1]` to `HEART_GAP[0]` before the heart is dropped,
    and the wordmark is then centred on its own."""
    scale = 2 if w >= 92 and h >= 28 else 1 if w >= 64 and h >= 24 else 0
    mask = logo_mask(scale)
    logo_w = len(mask[0]) + 3
    y = 2
    if scale == 2:
        lead = ink_lead(mask, len(HEART_BIG) + 1)
        heart_w = len(HEART_BIG[0]) + 1
        for gap in range(HEART_GAP[1], HEART_GAP[0] - 1, -1):
            span = heart_w + gap - lead + logo_w - 1  # first heart pixel to the logo's right edge
            left = (w - span) // 2
            if left >= 1 and left + span <= w - 1:
                logo_x = left - 1 + heart_w + gap - lead
                return LogoLayout(scale, logo_x, y, logo_w, left - 1, True, left + span / 2)
    logo_x = max(1, (w - logo_w) // 2)
    return LogoLayout(scale, logo_x, y, logo_w, logo_x, False, logo_x + logo_w / 2)


SPLASH_BOOT, SPLASH_SLASH, SPLASH_HERO = 0.35, 0.85, 0.93


SPLASH_IDLE = SPLASH_SLASH + 1.6  # from here on the scene's still part is baked


def _bend(y: float, mid: float, half: float) -> float:
    """The blade's leading edge, curving back at both ends."""
    return ((y - mid) / half) ** 2 * 6


def _stage(frame: Frame, look: Look, head: float, hero: bool) -> None:
    """The floor, the logo up to the blade's edge at `head`, and its reflection."""
    w, h, ramp = frame.w, frame.h, look.ramp
    scale, lx, ly, logo_w, _, _, centre = _logo_layout(w, h)
    mask = logo_mask(scale)
    floor, mid, half = ly + len(mask) + 4, ly + len(mask) // 2 + 1, len(mask) / 2 + 3
    reach = max(10, logo_w * 0.75)
    for x in range(w):  # solid, stepping down the ramp as it reaches out
        out = abs(x - centre) / reach
        if out < 1:
            frame.px(x, floor, ramp[3] if out < 0.45 else ramp[2] if out < 0.8 else ramp[1])
    for dx, dy, c in shade(mask, ramp, 2, 6):
        x, y = lx + dx, ly + dy
        if x >= head - _bend(y, mid, half):
            continue
        frame.px(x, y, WHITE if hero and c != ramp[0] else c)
        ry = 2 * floor - y  # the reflection, fading with depth
        if floor < ry < h:
            frame.blend(x, ry, c, 0.5 * (1 - (ry - floor) / (h - floor)))


@lru_cache(maxsize=8)
def _still(w: int, h: int, look: Look) -> tuple[tuple[int, ...], bytes]:
    """The idle scene's unchanging part with its light baked in, and which
    pixels it covers (fireflies pass behind those)."""
    frame = Frame(w, h, look.bg, light=look.light)
    _stage(frame, look, math.inf, hero=False)
    covered = bytes(c != look.bg for c in frame.color)
    scale, _, ly, logo_w, _, _, centre = _logo_layout(w, h)
    floor = ly + len(logo_mask(scale)) + 4
    frame.glow(centre, floor, logo_w * 0.55, look.ramp[-4], 0.08, squash=0.18)
    return tuple(frame.composite()), covered


def splash(frame: Frame, t: float, look: Look) -> None:
    """The start screen: a CRT powers on, a blade of light sweeps across and
    leaves the logo behind it in sparks, a white hero frame, then the logo
    settles into the theme's ramp. Idle: a beating heart with a floor
    shockwave, a specular glint across the letters, sparkles, fireflies, and
    the logo's reflection on the floor. Once settled, the still part is drawn
    once and reused, so an idle frame costs little more than its moving parts."""
    w, h = frame.w, frame.h
    if w < 8 or h < 8:
        return
    ramp = look.ramp
    scale, lx, ly, logo_w, x0, show_heart, centre = _logo_layout(w, h)
    mask = logo_mask(scale)
    sprite = shade(mask, ramp, 2, 6)
    floor = ly + len(mask) + 4
    mid, half = ly + len(mask) // 2 + 1, len(mask) / 2 + 3

    if t < SPLASH_BOOT * 0.55:  # a dot widening into a line
        span = max(1, round(w * out_expo(t / (SPLASH_BOOT * 0.55))))
        frame.line((w - span) // 2, mid, (w + span) // 2, mid, WHITE)
        frame.glow(w / 2, mid + 0.5, span / 2, ramp[-2], 0.4, squash=0.12)
        return

    settle = t - SPLASH_SLASH
    if t >= SPLASH_IDLE:
        colours, covered = _still(w, h, look)
        frame.color[:] = colours
        motes(frame, t, 3, max(4, w // 9), ramp, behind=covered)
    else:
        motes(frame, t, 3, max(4, w // 9), ramp)
        slash = clamp01((t - SPLASH_BOOT) / (SPLASH_SLASH - SPLASH_BOOT))
        head = lx - 6 + out_expo(slash) * (logo_w + 14)
        _stage(frame, look, head, hero=SPLASH_SLASH <= t < SPLASH_HERO)
        if SPLASH_BOOT <= t < SPLASH_SLASH + 0.1:  # the blade itself
            fade = 1 - clamp01((t - SPLASH_SLASH) / 0.1)
            for y in range(ly - 2, ly + len(mask) + 3):
                edge = head - _bend(y, mid, half)
                for depth in range(7):
                    colour = WHITE if depth < 2 else ramp[max(2, 7 - depth)]
                    frame.dot(edge - depth, y, colour, fade * (1 - depth / 7) * 1.4)
            frame.glow(head - 2, mid, 9, ramp[-2], 0.55 * fade, squash=1.6)
        for i in range(16):  # sparks thrown off the blade's edge
            born = SPLASH_BOOT + (SPLASH_SLASH - SPLASH_BOOT) * i / 16
            sx = (
                lx
                - 6
                + out_expo((born - SPLASH_BOOT) / (SPLASH_SLASH - SPLASH_BOOT)) * (logo_w + 14)
            )
            sy = ly + (i * 7 % len(mask))
            sparks(frame, sx, sy, t - born, 100 + i, count=2, angle=(-2.6, -0.3), speed=(30, 80),
                   ramp=(WHITE, *ramp[::-1][:6]))  # fmt: skip
        if settle >= 0:
            frame.glow(
                lx + logo_w / 2,
                mid,
                logo_w * 0.7,
                ramp[-3],
                0.38 * math.exp(-settle * 2.5),
                squash=0.5,
            )
            if settle < 0.6:
                flare(frame, lx + logo_w - 3, ly + 1, 12 * (1 - settle / 0.6), ramp)
            frame.glow(centre, floor, logo_w * 0.55, ramp[-4], 0.08, squash=0.18)

    if settle >= 0:
        # A glint sweeping across the letters every 4 s.
        g = ((settle - 1.2) % 4.0) / 0.7 if settle > 1.2 else -1
        if 0 <= g < 1:
            band = -8 + g * (logo_w + 20)
            for dx, dy, c in sprite:
                if c != ramp[0] and abs(dx - dy * 0.7 - band) < 2.2:
                    frame.add(lx + dx, ly + dy, WHITE, 0.75)
        # A sparkle pops at a letter corner every 2.7 s.
        cycle = math.floor((settle - 0.5) / 2.7) if settle > 0.5 else -1
        p = ((settle - 0.5) % 2.7) / 0.5 if settle > 0.5 else 2
        if cycle >= 0 and p < 1:
            rnd = random.Random(cycle)  # noqa: S311  # nosec B311: visual effect only
            dx, dy, _ = sprite[rnd.randrange(len(sprite))]
            sparkle(frame, lx + dx, ly + dy, 4 * math.sin(math.pi * p), ramp[-2], ramp[-4])
        if show_heart:
            heartbeat(frame, x0 + 1, ly, floor, settle, alive=True, pop=settle)

    if t < SPLASH_BOOT:  # the line opening into the full picture
        keep = max(1, round(h * out_expo((t - SPLASH_BOOT * 0.55) / (SPLASH_BOOT * 0.45))))
        top = mid - keep // 2
        for y in range(h):
            if not top <= y < top + keep:
                frame.color[y * w : (y + 1) * w] = [look.bg] * w
                frame.lr[y * w : (y + 1) * w] = [0.0] * w
                frame.lg[y * w : (y + 1) * w] = [0.0] * w
                frame.lb[y * w : (y + 1) * w] = [0.0] * w


BEAT = 0.88  # seconds per heartbeat: about 68 BPM


def beat_phase(t: float) -> float:
    return (t % BEAT) / BEAT


def heartbeat(
    frame: Frame,
    x: int,
    y: int,
    floor: int | None,
    t: float,
    *,
    alive: bool = True,
    pop: float = 9.0,
) -> None:
    """A lit pixel heart at (x, y): it swells on the beat, throws a red light and
    a shockwave across the floor. Not `alive`: grey and still."""
    if not alive:
        draw(frame, shade(HEART, STONE, 2, 5), x + 1, y + 1)
        return
    phase = beat_phase(t)
    big = phase < 0.14 or pop < 0.12
    mask = HEART_BIG if big else HEART
    offset = 0 if big else 1
    draw(frame, shade(mask, BLOOD, 3, 6), x + offset, y + offset)
    hx, hy = x + 1 + len(HEART_BIG[0]) / 2, y + 1 + len(HEART_BIG) / 2
    for sx, sy in ((3, 2), (3, 3), (4, 2)):  # a specular highlight on the left lobe
        frame.px(x + offset + 1 + sx, y + offset + 1 + sy, BLOOD[-1])
    frame.glow(hx, hy, 13, BLOOD[5], 0.2 + 0.4 * math.exp(-phase * 7))
    if floor is not None:
        frame.ring(hx, floor, 2 + phase * 26, 1.6, BLOOD[5], 0.55 * (1 - phase) ** 2, squash=0.22)


def beam(frame: Frame, t: float, fraction: float, state: str, look: Look) -> None:
    """The progress bar as a one-pixel beam of light over a dim track, a glint
    running along it and its white-hot head shedding sparks that fall away.
    `state`: running, done (a flash that settles) or failed (cold and red)."""
    w, h = frame.w, frame.h
    if w < 2 or h < 2:
        return
    ramp = BLOOD if state == "failed" else look.ramp
    y = 1 if h > 2 else 0
    filled = w if state == "done" else round(clamp01(fraction) * w)
    for x in range(w):
        frame.px(x, y, ramp[1])
    for x in range(filled):
        frame.px(x, y, at(ramp[2:7], x / max(1, filled)) if state != "failed" else ramp[3])
    if state == "running" and filled:
        band = (t * 45) % (filled + 16) - 8  # a glint running up the beam
        for x in range(max(0, math.floor(band) - 2), min(filled, math.floor(band) + 3)):
            frame.add(x, y, WHITE, 0.7 * (1 - abs(x - band) / 3))
        head = filled - 1
        frame.px(head, y, WHITE)
        frame.glow(head + 0.5, y + 0.5, 4.5, ramp[-2], 0.5 + 0.2 * math.sin(t * 18), squash=0.7)
        for i in range(5):  # a spark shower off the head, a new pair every 0.08 s
            born = math.floor(t / 0.08) * 0.08 - i * 0.08
            sparks(frame, head, y, t - born, int(born * 1000) & 0xFFFF, count=2,
                   angle=(-2.6, -1.2), speed=(12, 35), life=(0.2, 0.4), gravity=160,
                   ramp=(WHITE, *ramp[::-1][:5]))  # fmt: skip
    if state == "done":
        frame.glow(w / 2, y + 0.5, w / 2, ramp[-2], 0.45 * math.exp(-t * 3), squash=0.12)


def score_palette(score: float) -> Ramp:
    return HEAL if score >= 80 else GOLD if score >= 60 else BLOOD


COUNT, SLAM, MOOD = 1.0, 0.25, 3.2  # seconds: count-up, grade stamp, celebration or alarm


def score_art(frame: Frame, t: float, score: float, grade: str, look: Look) -> int:
    """The score as big lit digits counting up, the grade stamped in with a white
    hero frame, a flare and a burst of sparks; then a healthy score (80+) gets
    confetti and rising heal motes, a stable one a glint, and a critical one
    (under 60) catches fire and burns down to smoke. Returns the x offset of the
    shake, so the text below can shake with it."""
    w, h = frame.w, frame.h
    ramp = score_palette(score)
    k = 1 - (1 - clamp01(t / COUNT)) ** 3
    shown = round(score * k)
    slam = t - COUNT
    shake = round(math.sin(slam * 70) * 2 * (1 - slam / SLAM)) if 0 <= slam < SLAM else 0
    digits = scale_mask(text_mask(str(shown)), 2)
    letter = scale_mask(text_mask(grade), 2)
    base_y = h - len(digits) - 3
    dx = 2 + shake
    gx = dx + len(digits[0]) + 6
    hero = 0 <= slam < 0.08
    mood = slam - SLAM
    burn = (
        smooth(mood / 0.5) * (1 - smooth((mood - MOOD + 1) / 1)) if score < 60 and mood >= 0 else 0
    )  # grows, burns, dies down
    span = len(digits[0]) + 2
    if score >= 80 and mood >= 0:  # behind the digits, so they stay readable
        confetti(frame, w / 2, base_y, mood, 5, (ramp[-2], GOLD[5], look.ramp[-2], 0x7FDBFF))
        if mood < MOOD:
            heal_motes(frame, mood, 9, dx - 4, gx + len(letter[0]) + 4, base_y + len(digits), ramp)
    if burn > 0.02:  # tall tongues behind the digits, licking up past their tops
        for i, fx in enumerate(range(dx + 1, dx + span, 6)):
            tall = (17 + (i * 7 % 5) * 1.5) * burn
            flame(frame, fx + 2, base_y + len(digits) + 1, 6, tall, mood, 31 + i, light=False)

    frame.glow(
        dx + len(digits[0]) / 2,
        base_y + 7,
        20,
        ramp[4],
        0.12 + (0.3 * math.exp(-slam * 3) if slam >= 0 else 0),
    )
    for dxp, dyp, c in shade(digits, ramp, 2, 6):
        frame.px(dx + dxp, base_y + dyp, WHITE if hero and c != ramp[0] else c)
    if slam >= 0:
        for dxp, dyp, c in shade(letter, GOLD if score >= 60 else BLOOD, 3, 7):
            frame.px(
                gx + dxp, base_y + dyp, WHITE if hero and c != GOLD[0] and c != BLOOD[0] else c
            )
        gcx, gcy = gx + len(letter[0]) / 2 + 1, base_y + len(letter) / 2 + 1
        if slam < 0.5:
            flare(frame, gcx, gcy, 14 * (1 - slam / 0.5), ramp)
        sparks(frame, gcx, gcy, slam, 77, count=16, angle=(-math.pi, 0), speed=(35, 95))
        frame.ring(
            gcx,
            base_y + len(letter) + 1,
            2 + slam * 40,
            1.5,
            ramp[-2],
            0.5 * max(0.0, 1 - slam / 0.6) ** 2,
            squash=0.3,
        )

    if mood < 0:
        return shake
    if score >= 60:
        g = (mood % 1.6) / 0.6
        if g < 1 and mood < MOOD:
            band = -6 + g * (len(digits[0]) + 14)
            for dxp, dyp, c in shade(digits, ramp, 2, 6):
                if c != ramp[0] and abs(dxp - dyp * 0.7 - band) < 2:
                    frame.add(dx + dxp, base_y + dyp, WHITE, 0.7)
    else:
        if burn > 0.02:  # short flames in front, at the foot of the digits
            for i, fx in enumerate(range(dx + 4, dx + span, 7)):
                flame(
                    frame,
                    fx,
                    base_y + len(digits) + 1,
                    4,
                    (4 + i % 3) * burn,
                    mood,
                    61 + i,
                    light=False,
                )
            embers(frame, dx, dx + span, base_y + len(digits) - 2, mood, 41, count=round(12 * burn))
            frame.glow(
                dx + span / 2, base_y + len(digits), span * 0.7, HOT[5], 0.3 * burn, squash=0.5
            )
        smoke(
            frame,
            dx + span / 2,
            base_y + 4,
            mood,
            51,
            count=5,
            strength=1 - smooth((mood - MOOD - 1) / 1.5),
        )
    return shake


def score_still(t: float, score: float) -> bool:
    """True once the score's animation has nothing more to draw."""
    if score >= 60:
        return t > COUNT + SLAM + MOOD + 2.8
    return t > COUNT + SLAM + MOOD + 2.5
