"""Pure frame generators for the terminal UI's effects (`interfaces/tui.py`).

Every effect is a function of a frame number (and a seed), so a frame can be
rebuilt, tested and compared without a terminal. `Canvas` is a grid of
(character, Rich style) cells that the app turns into `rich.text.Text`.
Nothing here touches report data: effects draw only what the app hands them.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterator
from dataclasses import dataclass

Cell = tuple[str, str]  # (one character, Rich style string)


class Canvas:
    """A width x height grid of cells; writes outside it are dropped."""

    def __init__(self, width: int, height: int, style: str = "") -> None:
        self.width, self.height = max(0, width), max(0, height)
        self.cells: list[list[Cell]] = [
            [(" ", style) for _ in range(self.width)] for _ in range(self.height)
        ]

    def put(self, x: int, y: int, char: str, style: str) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.cells[y][x] = (char, style)

    def write(self, x: int, y: int, text: str, style: str) -> int:
        """Write `text` from (x, y); returns the column after it."""
        for i, char in enumerate(text):
            self.put(x + i, y, char, style)
        return x + len(text)

    def fill(self, x: int, y: int, width: int, height: int, style: str) -> None:
        for row in range(y, y + height):
            for col in range(x, x + width):
                self.put(col, row, " ", style)

    def blit(self, x: int, y: int, cells: list[list[Cell | None]]) -> None:
        """Draw a sprite; None cells are transparent."""
        for dy, row in enumerate(cells):
            for dx, cell in enumerate(row):
                if cell is not None:
                    self.put(x + dx, y + dy, *cell)

    def char_at(self, x: int, y: int) -> str:
        return self.cells[y][x][0] if 0 <= x < self.width and 0 <= y < self.height else ""

    def runs(self) -> list[list[tuple[str, str]]]:
        """Each row as runs of (text, style), neighbouring cells of one style merged."""
        out = []
        for row in self.cells:
            merged: list[tuple[str, str]] = []
            for char, style in row:
                if merged and merged[-1][1] == style:
                    merged[-1] = (merged[-1][0] + char, style)
                else:
                    merged.append((char, style))
            out.append(merged)
        return out


def _hash(*values: int) -> int:
    h = 2166136261
    for v in values:
        h = ((h ^ (v & 0xFFFFFFFF)) * 16777619) & 0xFFFFFFFF
    return h ^ (h >> 15)


# ----------------------------------------------------------- pixel art ---

TRANSPARENT = "."


def pixels(art: tuple[str, ...], colours: dict[str, str]) -> list[list[Cell | None]]:
    """Pixel art at two pixels per cell (half blocks): each key of `colours` is a
    pixel colour, `.` (or any key not in `colours`) is transparent."""
    rows = list(art)
    if len(rows) % 2:
        rows.append(TRANSPARENT * len(rows[0]))
    out: list[list[Cell | None]] = []
    for top, bottom in zip(rows[0::2], rows[1::2], strict=True):
        line: list[Cell | None] = []
        for a, b in zip(top, bottom, strict=True):
            ca, cb = colours.get(a), colours.get(b)
            if ca is None and cb is None:
                line.append(None)
            elif cb is None:
                line.append(("▀", ca or ""))
            elif ca is None:
                line.append(("▄", cb))
            elif ca == cb:
                line.append(("█", ca))
            else:
                line.append(("▀", f"{ca} on {cb}"))
        out.append(line)
    return out


HEART = (
    "..RRR...RRR..",
    ".RRRRR.RRRRR.",
    "RRWWRRRRRRRRR",
    "RRWRRRRRRRRRR",
    "RRRRRRRRRRRRR",
    ".RRRRRRRRRRR.",
    "..RRRRRRRRR..",
    "...RRRRRRR...",
    "....RRRRR....",
    ".....RRR.....",
    "......R......",
    ".............",
)
HEART_SMALL = (
    ".............",
    ".............",
    "...RR...RR...",
    "..RRRR.RRRR..",
    "..RWRRRRRRR..",
    "..RRRRRRRRR..",
    "...RRRRRRR...",
    "....RRRRR....",
    ".....RRR.....",
    "......R......",
    ".............",
    ".............",
)


def bot(frame: int) -> tuple[str, ...]:
    """The doctor bot: antenna light, eyes that look around and blink, a heart on
    its chest. K outline, P body, S screen, E eyes, M mouth, A antenna, R heart."""
    look = (0, 0, 0, -1, -1, 0, 0, 1, 1, 0)[(frame // 12) % 10]
    blink = frame % 70 in (0, 1, 2)
    eye_row = ["S"] * 6
    if not blink:
        eye_row[1 + look] = "E"
        eye_row[4 + look] = "E"
    eyes = "".join(eye_row)
    mouth = "SSMMSS" if (frame // 30) % 4 else "SMMMMS"
    return (
        "......AA......",
        "......KK......",
        "...KKKKKKKK...",
        "..KPPPPPPPPK..",
        "..KPSSSSSSPK..",
        f"..KP{eyes}PK..",
        "..KPSSSSSSPK..",
        f"..KP{mouth}PK..",
        "..KPPPPPPPPK..",
        "...KKKKKKKK...",
        ".KKPPPPPPPPKK.",
        "KPKPPRPRPPKPK.",
        "KPKPPRRRPPKPK.",
        "KPKPPPRPPPKPK.",
        ".K.KPPPPPPK.K.",
        "...KKK..KKK...",
    )


# --------------------------------------------------------------- rain ---

RAIN_GLYPHS = "01{}[]<>/\\|=+-*#;:$%&λΣΔΩ∂≡"


@dataclass(frozen=True)
class Drop:
    x: int
    speed: float
    offset: int
    length: int


def rain_drops(width: int, height: int, seed: int = 7, density: float = 0.4) -> list[Drop]:
    """Falling columns for `rain`: about `density` of the columns carry one."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    return [
        Drop(
            x=x,
            speed=rnd.uniform(0.25, 0.9),
            offset=rnd.randrange(0, max(1, height * 3)),
            length=rnd.randint(4, max(5, height // 2)),
        )
        for x in range(width)
        if rnd.random() < density
    ]


def rain(height: int, frame: int, drops: list[Drop]) -> Iterator[tuple[int, int, str, float]]:
    """(x, y, glyph, brightness 0-1) for every visible rain cell; the head is 1.0."""
    for drop in drops:
        span = height + drop.length
        head = int(frame * drop.speed + drop.offset) % span
        for k in range(drop.length):
            y = head - k
            if 0 <= y < height:
                glyph = RAIN_GLYPHS[_hash(drop.x, y, (frame + k) // 5) % len(RAIN_GLYPHS)]
                yield drop.x, y, glyph, 1.0 - k / drop.length


# -------------------------------------------------------------- glitch ---


def glitch(rows: int, frame: int, period: int = 160, length: int = 5) -> dict[int, int]:
    """Row -> horizontal shift during a short glitch burst once per `period` frames."""
    phase = frame % period
    if phase >= length:
        return {}
    rnd = random.Random(_hash(frame // period, phase))  # noqa: S311  # nosec B311: visual effect only
    return {r: rnd.choice((-3, -2, -1, 1, 2, 3)) for r in range(rows) if rnd.random() < 0.45}


# ---------------------------------------------------------------- boot ---


def crt(frame: int, frames: int = 12) -> tuple[float, float]:
    """A CRT powering on: (width, height) of the lit area as fractions. First a
    dot widens into a line, then the line opens into the full screen."""
    if frame >= frames:
        return 1.0, 1.0
    half = frames / 2
    if frame < half:
        return max(0.02, frame / half), 0.0
    return 1.0, (frame - half) / half


def typed(lines: list[str], frame: int, chars_per_frame: int = 5) -> list[str]:
    """`lines` typed out one after another, `chars_per_frame` characters a frame."""
    budget = max(0, frame) * chars_per_frame
    out = []
    for line in lines:
        if budget <= 0:
            break
        out.append(line[:budget])
        budget -= len(line) + 3  # a short pause at each line end
    return out


def typed_frames(lines: list[str], chars_per_frame: int = 5) -> int:
    """Frames `typed` needs to show every line in full."""
    return sum(len(line) + 3 for line in lines) // chars_per_frame + 1


# ------------------------------------------------------------- monitor ---

BRAILLE_BITS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))  # [row][col]
BASELINE = 0.32


def ekg(phase: float) -> float:
    """One heartbeat as a smooth curve over phase 0-1: P wave, QRS spike, T wave."""

    def wave(centre: float, width: float, amplitude: float) -> float:
        return amplitude * math.exp(-(((phase - centre) / width) ** 2))

    value = (
        BASELINE
        + wave(0.12, 0.035, 0.10)
        - wave(0.20, 0.012, 0.08)
        + wave(0.23, 0.012, 0.62)
        - wave(0.26, 0.012, 0.16)
        + wave(0.45, 0.05, 0.16)
    )
    return min(1.0, max(0.0, value))


def braille(values: list[float | None], height: int) -> list[str]:
    """A line through `values` (0-1, one per sub-column, None = gap) drawn with
    braille dots: two sub-columns and four sub-rows per cell, `height` cells high."""
    width = (len(values) + 1) // 2
    sub_rows = height * 4
    bits = [[0] * width for _ in range(height)]
    previous: int | None = None
    for x, value in enumerate(values):
        if value is None:
            previous = None
            continue
        y = round((1.0 - min(1.0, max(0.0, value))) * (sub_rows - 1))
        low, high = (y, y) if previous is None else (min(previous, y), max(previous, y))
        for sy in range(low, high + 1):
            bits[sy // 4][x // 2] |= BRAILLE_BITS[sy % 4][x % 2]
        previous = y
    return ["".join(chr(0x2800 + b) if b else " " for b in row) for row in bits]


@dataclass(frozen=True)
class Sweep:
    rows: list[str]
    head: int  # the cell column being drawn
    ages: list[float]  # per cell column: 0 just drawn, 1 oldest
    phase: float  # where in the beat the head is (0-1)


def sweep(
    width: int,
    height: int,
    frame: int,
    *,
    speed: int = 2,
    period: int = 64,
    gap: int = 8,
    flat: bool = False,
) -> Sweep:
    """A hospital monitor sweep: the trace is drawn left to right at `speed`
    sub-columns a frame, leaving the older trace in place and erasing a `gap`
    ahead of the head. `flat` draws a flat line (asystole: the run failed)."""
    columns = max(2, width * 2)
    t = frame * speed
    head = t % columns
    values: list[float | None] = []
    for x in range(columns):
        age = (head - x) % columns
        if columns - age <= gap:
            values.append(None)
            continue
        values.append(BASELINE if flat else ekg(((t - age) / period) % 1.0))
    ages = [((head - 2 * c) % columns) / columns for c in range(width)]
    return Sweep(braille(values, height), head // 2, ages, (t / period) % 1.0)


def is_beat(phase: float) -> bool:
    """True just after the QRS spike: when the heart sprite should be big."""
    return 0.22 <= phase < 0.34


def progress(steps: int, scale: float = 12.0) -> float:
    """An honest indeterminate bar: it moves with every step but never claims done."""
    return 1.0 - math.exp(-max(0, steps) / scale)


# ------------------------------------------------------------- particles ---

CONFETTI = "▪•◆✦+*▴"


@dataclass(frozen=True)
class Particle:
    x: int
    y: int
    glyph: str
    colour: int  # index into the caller's palette


def confetti(
    width: int, height: int, frame: int, seed: int = 11, count: int = 70
) -> list[Particle]:
    """A burst of confetti from the upper middle, falling under gravity."""
    rnd = random.Random(seed)  # noqa: S311  # nosec B311: visual effect only
    out = []
    for i in range(count):
        x0, y0 = width / 2 + rnd.uniform(-3, 3), height * 0.3
        vx, vy = rnd.uniform(-1.7, 1.7), rnd.uniform(-1.3, -0.2)
        delay, life = rnd.randint(0, 6), rnd.randint(28, 55)
        glyph = CONFETTI[rnd.randrange(len(CONFETTI))]
        t = frame - delay
        if t < 0 or t > life:
            continue
        x, y = int(x0 + vx * t), int(y0 + vy * t + 0.05 * t * t)
        if 0 <= x < width and 0 <= y < height:
            out.append(Particle(x, y, glyph, i % 4))
    return out


def shimmer(x: int, frame: int, span: int, speed: float = 1.5, band: float = 2.5) -> float:
    """0-1 brightness of a highlight band sweeping across `span` columns."""
    if span <= 0:
        return 0.0
    centre = (frame * speed) % (span + 3 * band) - band
    return max(0.0, 1.0 - abs(x - centre) / band)


def static(width: int, height: int, frame: int, density: float = 0.55) -> list[str]:
    """TV static: random blocks, different every frame."""
    rnd = random.Random(_hash(frame, width, height))  # noqa: S311  # nosec B311: visual effect only
    glyphs = " ░▒▓█"
    return [
        "".join(
            glyphs[rnd.randrange(1, len(glyphs))] if rnd.random() < density else " "
            for _ in range(width)
        )
        for _ in range(height)
    ]
