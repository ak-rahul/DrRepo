"""The terminal UI's frame generators: pure, so each frame is checked directly."""

import pytest

from drrepo.interfaces import tui_fx as fx


def test_canvas_clips_and_merges_runs():
    canvas = fx.Canvas(5, 2)
    assert canvas.write(3, 0, "abcd", "red") == 7  # the overflow is dropped
    canvas.put(-1, 0, "x", "red")
    canvas.put(0, 9, "x", "red")
    assert canvas.char_at(4, 0) == "b" and canvas.char_at(9, 9) == ""
    assert canvas.runs()[0] == [("   ", ""), ("ab", "red")]
    canvas.blit(0, 1, [[("q", "blue"), None, ("r", "blue")]])
    assert canvas.runs()[1] == [("q", "blue"), (" ", ""), ("r", "blue"), ("  ", "")]


def test_ekg_has_its_spike_after_the_p_wave():
    samples = [fx.ekg(i / 200) for i in range(200)]
    peak = max(range(200), key=samples.__getitem__)
    assert 0.2 < peak / 200 < 0.26 and samples[peak] > 0.9
    assert samples[150] == pytest.approx(fx.BASELINE, abs=0.01)
    assert all(0 <= v <= 1 for v in samples)


def test_braille_draws_a_connected_line():
    rows = fx.braille([0.0, 1.0, None, 0.5], 2)
    assert len(rows) == 2 and all(len(r) == 2 for r in rows)
    assert rows[0][0] != " " and rows[1][0] != " "  # the jump is filled in
    assert all(" " <= ch <= "⣿" for row in rows for ch in row)


def test_sweep_moves_leaves_a_gap_and_flatlines():
    a, b = fx.sweep(30, 4, 5), fx.sweep(30, 4, 6)
    assert len(a.rows) == 4 and all(len(r) == 30 for r in a.rows)
    assert a.head != b.head or a.rows != b.rows
    assert len(a.ages) == 30 and min(a.ages) == 0.0
    gap_columns = sum(all(r[c] == " " for r in a.rows) for c in range(30))
    assert gap_columns >= 3
    flat = fx.sweep(30, 4, 50, flat=True)
    assert {ch for r in flat.rows[:2] for ch in r} == {" "}  # nothing above the baseline


def test_beat_and_progress():
    assert fx.is_beat(0.25) and not fx.is_beat(0.6)
    assert fx.progress(0) == 0
    values = [fx.progress(n) for n in range(100)]
    assert values == sorted(values) and values[-1] < 1  # never claims done


def test_shimmer_is_a_moving_band():
    assert fx.shimmer(0, 0, 0) == 0
    lit = [max(fx.shimmer(x, f, 20) for f in range(30)) for x in range(20)]
    assert all(v > 0.5 for v in lit)  # the band passes every column
    assert fx.shimmer(5, 0, 20) == 0 and fx.shimmer(5, 5, 20) == 1
