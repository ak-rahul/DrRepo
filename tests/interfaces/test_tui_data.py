"""Pure view logic behind the terminal UI: frames, themes, commands, report rows."""

import pytest

from drrepo.interfaces import tui_data as td

# ------------------------------------------------------------- animation ---


def test_dissolve_reveals_nothing_then_everything():
    blank = td.dissolve(td.LOGO, 0.0)
    assert all(set(line) <= {" ", *td.NOISE} for line in blank)
    assert td.dissolve(td.LOGO, 1.0) == list(td.LOGO)
    assert all(len(a) == len(b) for a, b in zip(td.dissolve(td.LOGO, 0.5), td.LOGO, strict=True))


def test_dissolve_is_monotonic():
    """A cell that has appeared stays: later frames show a superset of earlier ones."""
    earlier, later = td.dissolve(td.LOGO, 0.3), td.dissolve(td.LOGO, 0.6)
    for row_a, row_b, real in zip(earlier, later, td.LOGO, strict=True):
        for a, b, ch in zip(row_a, row_b, real, strict=True):
            if a == ch:
                assert b == ch


def test_typewriter():
    assert td.typewriter("abcdef", 0) == "█"
    assert td.typewriter("abcdef", 1) == "ab█"
    assert td.typewriter("abcdef", 10) == "abcdef"


def test_heartbeat_scrolls_and_has_a_spike():
    rows = td.heartbeat(40, 0, 4)
    assert len(rows) == 4 and all(len(r) == 40 for r in rows)
    assert "█" in rows[0]  # the R wave reaches the top row
    assert td.heartbeat(40, 1, 4)[0] != rows[0]
    flat = td.heartbeat(40, 7, 4, flat=True)
    assert flat[:3] == [" " * 40] * 3 and set(flat[3]) == {td.SPARK[1]}


def test_pixel_text_and_bar():
    rows = td.pixel_text("87")
    assert len(rows) == 5 and len({len(r) for r in rows}) == 1
    assert td.pixel_text("?") == ["", "", "", "", ""]
    assert td.bar(0, 10) == ("", "░" * 10)
    assert td.bar(100, 10) == ("█" * 10, "")
    filled, empty = td.bar(55, 10)
    assert filled == "█████▌" and len(filled + empty) == 10
    assert td.bar(150, 4) == ("████", "")


def test_ease_out_and_score_style():
    assert td.ease_out(0, 10) == 0 and td.ease_out(10, 10) == 1 and td.ease_out(3, 0) == 1
    assert 0.5 < td.ease_out(5, 10) < 1
    assert [td.score_style(s) for s in (90, 65, 10, None)] == [
        "success",
        "warning",
        "error",
        "foreground-muted",
    ]


def test_gradient_endpoints_and_theme_cycle():
    assert td.gradient(("#000000", "#ffffff"), 3) == ["#000000", "#808080", "#ffffff"]
    assert td.gradient(("#123456",), 2) == ["#123456", "#123456"]
    assert td.gradient(("#000000", "#ffffff"), 0) == []
    names = list(td.THEMES)
    assert td.next_theme(names[-1]) == names[0]
    assert td.next_theme("textual-dark") == names[0]
    assert td.DEFAULT_THEME in td.THEMES


# -------------------------------------------------------------- commands ---


@pytest.mark.parametrize(
    ("text", "name", "args"),
    [
        ("psf/requests", "audit", {"repo": "psf/requests"}),
        ("https://github.com/psf/requests", "audit", {"repo": "psf/requests"}),
        ("/quick psf/requests --ref v2.0", "quick", {"repo": "psf/requests", "ref": "v2.0"}),
        ("/audit psf/requests --shallow", "audit", {"repo": "psf/requests", "shallow": True}),
        ("/analyze psf/requests", "audit", {"repo": "psf/requests"}),
        ("/diff psf/requests v1 v2", "diff", {"repo": "psf/requests", "base": "v1", "head": "v2"}),
        ("/diff psf/requests v1", "diff", {"base": "v1", "head": None}),
        ("/history psf/requests", "history", {"repo": "psf/requests"}),
        ("/export", "export", {"formats": ("html",)}),
        ("/export md,sarif", "export", {"formats": ("md", "sarif")}),
        ("/theme amber", "theme", {"theme": "amber"}),
        ("/theme", "theme", {"theme": None}),
        ("/q", "quit", {}),
        ("/", "help", {}),
        ("   ", "noop", {}),
    ],
)
def test_parse_command(text, name, args):
    command = td.parse_command(text)
    assert command.name == name, command.error
    for key, value in args.items():
        assert command.args[key] == value


@pytest.mark.parametrize(
    "text",
    [
        "not a repo at all",
        "https://gitlab.com/a/b",
        "/nope",
        "/audit",
        "/audit a/b c/d",
        "/audit a/b --bogus",
        "/quick a/b --shallow",
        "/diff a/b",
        "/export pdf",
        "/theme nope",
        "/help extra",
        '/audit "unterminated',
    ],
)
def test_parse_command_errors_never_raise(text):
    command = td.parse_command(text)
    assert command.name == "error" and command.error


def test_suggest():
    recent = ["psf/requests", "pallets/flask"]
    assert td.suggest("/qu", recent) == "/quick "
    assert td.suggest("/quick ps", recent) == "/quick psf/requests"
    assert td.suggest("/theme sy", recent) == "/theme synthwave"
    assert td.suggest("pal", recent) == "pallets/flask"
    assert td.suggest("/quick psf/requests --", recent) is None
    assert td.suggest("/zzz", recent) is None


# ---------------------------------------------------------------- report ---

HOSTILE = "[bold red]boom[/] [link=https://evil.example]x[/link]\x1b[31m\u202e"


def _report():
    return {
        "repository": {"full_name": "o/r", "url": "https://github.com/o/r", "commit_sha": "a" * 40},
        "overall_score": 72.4,
        "issue_counts": {"critical": 1, "high": 0, "medium": 2, "low": 0},
        "score_history": {"overall_score_delta": -3.0, "previous_timestamp": "2026-12-01T00:00"},
        "category_scores": {
            "security": {"score": 40.0, "assessed": True, "investigation_depth": "deep"},
            "dependencies": {"score": 0, "assessed": False, "notes": [HOSTILE]},
        },
        "issues": [
            {
                "severity": "critical",
                "category": "security",
                "title": HOSTILE,
                "file": "src/a.py",
                "line": 3,
                "source": "bandit",
                "rule_id": "B1",
                "recommendation": "fix it",
                "occurrences": 3,
                "locations": [{"file": "src/a.py", "line": 3}, {"file": "b.py", "line": None}],
            },
            {"severity": "medium", "category": "code_quality", "title": "t2"},
            {"severity": "weird", "category": "x", "title": "t3"},
        ],
    }


def test_headline_and_categories():
    head = td.headline(_report())
    assert (head.name, head.commit, head.grade) == ("o/r", "a" * 12, "C")
    assert head.counts == {"critical": 1, "high": 0, "medium": 2, "low": 0}
    assert head.trend.startswith("-3.0 since 2026-12-01")
    rows = td.category_rows(_report())
    assert [r.score for r in rows] == [40.0, None]
    assert rows[0].depth == "deep"
    assert "\x1b" not in rows[1].notes[0] and "\u202e" not in rows[1].notes[0]


def test_issue_rows_sanitize_and_filter():
    rows = td.issue_rows(_report())
    assert [r.index for r in rows] == [0, 1, 2]
    assert rows[2].severity == "low"  # an unknown severity never breaks styling
    assert rows[0].where == "src/a.py:3"
    assert "\x1b" not in rows[0].title and "\u202e" not in rows[0].title
    assert "[bold red]" in rows[0].title  # kept literally: the app renders it as Text
    assert [r.index for r in td.issue_rows(_report(), "medium")] == [1]


def test_issue_detail():
    detail = dict(td.issue_detail(_report()["issues"][0]))
    assert detail["Where"] == "src/a.py:3"
    assert detail["Rule"] == "bandit/B1"
    assert detail["Also at"] == "b.py"
    assert "What" not in detail  # empty fields are left out


def test_history_rows_and_sparkline():
    runs = [{"timestamp": "2026-12-01T10:00:00", "commit_sha": "b" * 40, "overall_score": 50}]
    runs.append({"timestamp": "2026-12-02T10:00:00", "overall_score": None})
    assert td.history_rows(runs) == [
        ("2026-12-01 10:00", "b" * 12, 50.0),
        ("2026-12-02 10:00", "", None),
    ]
    assert td.sparkline([0, 100, None, 50]) == "▁█ ▄"


def test_clip():
    assert td.clip("abc", 3) == "abc"
    assert td.clip("abcdef", 4) == "abc…"
