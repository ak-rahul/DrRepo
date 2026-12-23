"""Character-cell effects for the terminal UI (`interfaces/tui.py`).

`Canvas` is a grid of (character, Rich style) cells that the app turns into
`rich.text.Text`; pixel scenes (`tui_px.py`) are drawn into it as half blocks.
Here: the EKG sweep in braille, the progress curve and a shine band. Every
effect is a function of a frame number, so a frame can be rebuilt and tested
without a terminal. Nothing here touches report data.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

Cell = tuple[str, Any]  # (one character, a Rich style or style string)


class Canvas:
    """A width x height grid of cells; writes outside it are dropped."""

    def __init__(self, width: int, height: int, style: Any = "") -> None:
        self.width, self.height = max(0, width), max(0, height)
        self.cells: list[list[Cell]] = [
            [(" ", style) for _ in range(self.width)] for _ in range(self.height)
        ]

    def put(self, x: int, y: int, char: str, style: Any) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.cells[y][x] = (char, style)

    def write(self, x: int, y: int, text: str, style: Any) -> int:
        """Write `text` from (x, y); returns the column after it."""
        for i, char in enumerate(text):
            self.put(x + i, y, char, style)
        return x + len(text)

    def blit(self, x: int, y: int, cells: list[list[Cell | None]]) -> None:
        """Draw a sprite; None cells are transparent."""
        for dy, row in enumerate(cells):
            for dx, cell in enumerate(row):
                if cell is not None:
                    self.put(x + dx, y + dy, *cell)

    def char_at(self, x: int, y: int) -> str:
        return self.cells[y][x][0] if 0 <= x < self.width and 0 <= y < self.height else ""

    def runs(self) -> list[list[tuple[str, Any]]]:
        """Each row as runs of (text, style), neighbouring cells of one style merged."""
        return [runs(row) for row in self.cells]


def runs(row: list[Cell]) -> list[tuple[str, Any]]:
    """A row as runs of (text, style), neighbouring cells of one style merged."""
    merged: list[tuple[str, Any]] = []
    for char, style in row:
        if merged and merged[-1][1] == style:
            merged[-1] = (merged[-1][0] + char, style)
        else:
            merged.append((char, style))
    return merged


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


# ---------------------------------------------------------------- shine ---


def shimmer(x: int, frame: int, span: int, speed: float = 1.5, band: float = 2.5) -> float:
    """0-1 brightness of a highlight band sweeping across `span` columns."""
    if span <= 0:
        return 0.0
    centre = (frame * speed) % (span + 3 * band) - band
    return max(0.0, 1.0 - abs(x - centre) / band)
