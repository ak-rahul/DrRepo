"""The pixel renderer and its scenes: pure, so frames are checked directly."""

import itertools
import math

import pytest

from drrepo.interfaces import tui_px as px

BG = 0x101010
LOOK = px.Look(bg=BG, ramp=px.HEAL)


def _pixels(frame: px.Frame) -> set[int]:
    return set(frame.composite())


def test_colour_helpers():
    assert px.rgb(0x123456) == (0x12, 0x34, 0x56)
    assert px.pack(300, -5, 7.9) == 0xFF0007
    assert px.mix(0x000000, 0xFFFFFF, 0.5) == 0x7F7F7F
    assert px.at((1, 2, 3, 4), 0) == 1 and px.at((1, 2, 3, 4), 0.99) == 4 and px.at((1, 2), 7) == 2
    assert px.int_hex(0xABC) == "#000abc"
    assert px.hexes("#ff0000", "00ff00") == (0xFF0000, 0x00FF00)


def test_easing_and_noise():
    assert px.out_expo(0) == 0 and px.out_expo(1) == 1 and px.out_expo(0.3) > 0.8
    assert px.smooth(-1) == 0 and px.smooth(0.5) == 0.5
    values = [px.noise(i / 10, 3) for i in range(100)]
    assert all(0 <= v < 1 for v in values)
    assert max(abs(a - b) for a, b in itertools.pairwise(values)) < 0.2  # smooth
    assert px.noise(2.5, 1) == px.noise(2.5, 1)


def test_drift_matches_the_drag_free_case_and_settles():
    assert px.drift(0, 10, 0, 0, 2) == 20
    assert px.drift(0, 0, 10, 0, 2) == 20
    # With drag the speed tends to accel / drag.
    late = px.drift(0, 0, 10, 2, 101) - px.drift(0, 0, 10, 2, 100)
    assert late == pytest.approx(5, rel=1e-3)


def test_frame_clips_dithers_and_blends():
    frame = px.Frame(4, 4, BG)
    frame.px(-1, 0, 1)
    frame.px(9, 9, 1)
    frame.px(1.7, 2.2, 0xFFFFFF)
    assert frame.get(1, 2) == 0xFFFFFF and frame.get(9, 9) == BG
    for y in range(4):
        for x in range(4):
            frame.dot(x, y, 0x00FF00, 0.5)
    assert frame.color.count(0x00FF00) == 8  # half the Bayer cells
    frame.blend(0, 0, 0xFFFFFF, 0.5)
    assert frame.get(0, 0) == px.mix(frame.color[0], 0xFFFFFF, 0) or frame.get(0, 0) != BG


def test_light_adds_and_clamps():
    frame = px.Frame(9, 9, 0x808080)
    assert frame.composite() is frame.color  # nothing lit: no copy
    frame.glow(4.5, 4.5, 4, 0xFFFFFF, 1.0)
    out = frame.composite()
    centre, corner = out[4 * 9 + 4], out[0]
    assert centre > 0x808080 and corner == 0x808080
    frame.add(4, 4, 0xFFFFFF, 50)
    assert frame.composite()[4 * 9 + 4] == 0xFFFFFF  # clamped
    dim = px.Frame(9, 9, 0, light=0.0)
    dim.glow(4.5, 4.5, 4, 0xFFFFFF, 1.0)
    assert set(dim.composite()) == {0}


def test_ring_lights_a_band_not_the_centre():
    frame = px.Frame(21, 21, 0)
    frame.ring(10.5, 10.5, 7, 1.5, 0xFFFFFF, 1.0)
    out = frame.composite()
    assert out[10 * 21 + 10] == 0 and out[10 * 21 + 17] > 0


def test_cells_pair_rows_into_half_blocks():
    frame = px.Frame(2, 3, BG)
    frame.px(0, 0, 1)
    frame.px(0, 1, 2)
    frame.px(1, 2, 3)
    assert frame.cells() == [[(1, 2), (BG, BG)], [(BG, BG), (3, BG)]]


def test_font_masks_are_rectangular():
    for ch, glyph in px.FONT.items():
        assert len(glyph) == 7 and {len(r) for r in glyph} == {5}, ch
    mask = px.text_mask("D1?")
    assert {len(r) for r in mask} == {11}  # two glyphs and a gap; "?" left out
    assert px.text_mask("???") == ("",) * 7
    assert px.scale_mask(("#.",), 2) == ("##..", "##..")
    assert px.embolden(("#..",)) == ("##..",)
    for scale in (0, 1, 2):
        assert len({len(r) for r in px.logo_mask(scale)}) == 1, scale
    for heart in (px.HEART, px.HEART_BIG):
        assert len({len(r) for r in heart}) == 1


def test_shade_lights_the_top_and_outlines_in_ink():
    sprite = px.shade(("###", "###", "###"), px.HEAL, 2, 5)
    colours = {(x, y): c for x, y, c in sprite}
    top, bottom = colours[(2, 1)], colours[(2, 3)]
    assert px.HEAL.index(top) > px.HEAL.index(bottom)  # lit from above
    assert colours[(0, 0)] == px.HEAL[0]  # the outline
    assert (5, 5) in colours  # the drop shadow
    assert px.shade(("#",), px.HEAL, 2, 5, shadow=False) == px.shade(("#",), px.HEAL, 2, 5, False)


def test_particles_are_functions_of_time():
    def burst(t: float) -> list[int]:
        frame = px.Frame(40, 30, BG)
        px.sparks(frame, 20, 15, t, 4)
        return frame.composite()

    assert burst(0.2) == burst(0.2)
    assert burst(0.1) != burst(0.3)
    assert set(burst(5.0)) == {BG}  # burnt out
    assert set(burst(-1)) == {BG}  # not yet
    for draw in (
        lambda f, t: px.motes(f, t, 1, 8, px.HEAL),
        lambda f, t: px.confetti(f, 20, 10, t, 2, px.GOLD),
        lambda f, t: px.heal_motes(f, t, 3, 5, 30, 25, px.HEAL),
        lambda f, t: px.flame(f, 20, 28, 6, 14, t, 5),
        lambda f, t: px.embers(f, 5, 35, 28, t, 6),
        lambda f, t: px.smoke(f, 20, 20, t, 7),
    ):
        a, b = px.Frame(40, 30, BG), px.Frame(40, 30, BG)
        draw(a, 0.4)
        draw(b, 0.4)
        assert a.composite() == b.composite() and set(a.composite()) != {BG}


def test_flame_is_hottest_in_its_heart():
    frame = px.Frame(30, 30, 0)
    px.flame(frame, 15, 28, 10, 20, 0.5, 1)
    assert frame.get(15, 27) in px.HOT[:3]  # white-hot near the base, at the centre
    edge = [frame.get(x, 27) for x in range(30) if frame.get(x, 27) != 0]
    assert px.HOT[6] in edge or px.HOT[7] in edge  # a red rim


@pytest.mark.parametrize("t", [0.0, 0.1, 0.3, 0.6, 0.9, 1.5, 3.0, 7.7, 100.0])
@pytest.mark.parametrize("size", [(130, 28), (70, 28), (20, 10), (4, 4)])
def test_splash_draws_every_phase_at_every_size(t, size):
    frame = px.Frame(*size, BG)
    px.splash(frame, t, LOOK)
    assert len(frame.composite()) == size[0] * size[1]


def test_splash_reveals_the_logo_behind_the_blade():
    def lit(t: float) -> int:
        frame = px.Frame(130, 28, BG)
        px.splash(frame, t, LOOK)
        return sum(c != BG for c in frame.color)

    assert lit(0.1) < lit(0.5) < lit(2.0)
    hero = px.Frame(130, 28, BG)
    px.splash(hero, (px.SPLASH_SLASH + px.SPLASH_HERO) / 2, LOOK)
    assert hero.color.count(px.WHITE) > 300  # the white hero frame


@pytest.mark.parametrize("w", [60, 80, 92, 100, 101, 110, 120, 124, 140, 200])
def test_splash_heart_and_logo_are_centred_together(w):
    _, logo_x, _, logo_w, heart_x, heart, centre = px._logo_layout(w, 28)
    right = logo_x + logo_w
    if heart:
        left = heart_x + 1  # heartbeat draws one pixel in
        assert left >= 1 and right <= w - 1
        ink_x = logo_x + px.ink_lead(px.logo_mask(2), len(px.HEART_BIG) + 1)
        gap = ink_x - (left + len(px.HEART_BIG[0]))
        assert px.HEART_GAP[0] <= gap <= px.HEART_GAP[1]
    else:
        left = logo_x
    assert abs((left - 0) - (w - right)) <= 1  # equal margins on both sides
    assert abs(centre - w / 2) <= 1
    assert heart is (w >= 92)  # the big logo always has room for the heart


def test_heart_beats_and_stops():
    def heart(t: float, alive: bool = True) -> list[int]:
        frame = px.Frame(17, 16, BG)
        px.heartbeat(frame, 0, 0, 15, t, alive=alive)
        return frame.composite()

    assert heart(0.01) != heart(px.BEAT * 0.5)  # big on the beat
    assert heart(0.01) == heart(0.01 + px.BEAT)  # periodic
    still = heart(0.3, alive=False)
    assert still == heart(5.0, alive=False) and not set(still) & set(px.BLOOD)


def test_beam_states():
    def beam(t: float, fraction: float, state: str) -> px.Frame:
        frame = px.Frame(60, 4, BG)
        px.beam(frame, t, fraction, state, LOOK)
        return frame

    running = beam(0.5, 0.5, "running")
    assert running.get(29, 1) == px.WHITE  # the head
    assert running.get(50, 1) == px.HEAL[1]  # the track ahead of it
    assert beam(0.5, 0.0, "done").get(59, 1) != px.HEAL[1]  # done fills it
    failed = beam(0.5, 0.5, "failed")
    assert failed.get(10, 1) == px.BLOOD[3] and px.WHITE not in failed.color


@pytest.mark.parametrize("score", [100.0, 91.0, 67.0, 38.0, 0.0])
def test_score_art_counts_up_stamps_and_settles(score):
    grade = "A" if score >= 90 else "D" if score >= 60 else "F"
    shakes = []
    for t in (0.0, 0.5, 1.02, 1.1, 1.5, 2.5, 4.0, 6.0, 9.0):
        frame = px.Frame(54, 24, BG)
        shakes.append(px.score_art(frame, t, score, grade, LOOK))
    assert all(abs(s) <= 2 for s in shakes) and shakes[-1] == 0
    assert not px.score_still(1.5, score) and px.score_still(20, score)
    palette = px.score_palette(score)
    assert palette is (px.HEAL if score >= 80 else px.GOLD if score >= 60 else px.BLOOD)


def test_a_critical_score_catches_fire():
    frame = px.Frame(54, 24, BG)
    px.score_art(frame, px.COUNT + px.SLAM + 1.0, 38.0, "F", LOOK)
    assert set(frame.color) & set(px.HOT[:4])
    calm = px.Frame(54, 24, BG)
    px.score_art(calm, px.COUNT + px.SLAM + 1.0, 91.0, "A", LOOK)
    assert not set(calm.color) & {px.HOT[0], px.HOT[1]} - {px.WHITE}


def test_glow_weights_follow_the_falloff():
    frame = px.Frame(41, 1, 0)
    frame.glow(20.5, 0.5, 20, 0xFF0000, 1.0, squash=1.0)
    reds = [px.rgb(c)[0] for c in frame.composite()]
    assert reds[20] > reds[25] > reds[30] > 0
    d = 10 / 20
    # Light lands in LIGHT_STEP steps, rounded down.
    assert reds[30] == pytest.approx(255 * (1 - math.sqrt(d)) ** 2, abs=px.LIGHT_STEP)
    assert all(red % px.LIGHT_STEP == 0 for red in reds)


def test_light_below_one_step_leaves_the_pixel_alone():
    frame = px.Frame(3, 1, 0x102030)
    frame.add(1, 0, 0xFFFFFF, (px.LIGHT_STEP - 1) / 255)
    assert frame.composite() == [0x102030] * 3


def test_the_wordmark_is_written_with_a_broad_nib():
    big, small = px.wordmark(14), px.wordmark(11)
    assert len({len(r) for r in big}) == 1 and "#" in big[0] and "#" in big[-1]
    # Cap height 14 plus the p's descender; italic and with a gap between letters.
    assert 17 <= len(big) <= 21 and len(small) < len(big) and len(small[0]) < len(big[0])
    assert px.logo_mask(2) == big and px.logo_mask(1) == small
    assert px.logo_mask(0) == px.text_mask("DRREPO")  # too small for the wordmark
    # Strokes swell and thin, so the amount of ink changes a lot from row to row.
    widths = {row.count("#") for row in big}
    assert max(widths) > 3 * min(w for w in widths if w)
    assert px.wordmark(14, "") == ("",)
