"""Pure view logic behind the terminal UI: frames, themes, commands, report rows."""

import pytest

from drrepo.interfaces import tui_data as td

# ------------------------------------------------------------- animation ---


def test_typewriter():
    assert td.typewriter("abcdef", 0) == "█"
    assert td.typewriter("abcdef", 1) == "ab█"
    assert td.typewriter("abcdef", 10) == "abcdef"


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
        (
            "/compare psf/requests pallets/flask",
            "compare",
            {"a": "psf/requests", "b": "pallets/flask", "fresh": False},
        ),
        (
            "/compare psf/requests --fresh pallets/flask",
            "compare",
            {"b": "pallets/flask", "fresh": True},
        ),
        ("/find shell injection", "find", {"query": "shell injection"}),
        ("/find", "find", {"query": ""}),
        ("/deps", "deps", {"vulnerable": False}),
        ("/deps vulnerable", "deps", {"vulnerable": True}),
        ("/trace", "trace", {"category": None}),
        ("/trace Code-Quality", "trace", {"category": "code_quality"}),
        ("/details", "details", {}),
        ("/suppress test fixture only", "suppress", {"reason": "test fixture only"}),
        ("/export", "export", {"formats": ("html",)}),
        ("/export md,sarif", "export", {"formats": ("md", "sarif")}),
        ("/open", "open", {"folder": "reports"}),
        ("/open Logs", "open", {"folder": "logs"}),
        ("/open data", "open", {"folder": "data"}),
        ("/theme amber", "theme", {"theme": "amber"}),
        ("/theme Amber", "theme", {"theme": "amber"}),
        ("/export HTML,Md", "export", {"formats": ("html", "md")}),
        ("/export summary", "export", {"formats": ("summary",)}),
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


def test_slash_commands_keep_backslashes_in_windows_paths(monkeypatch):
    seen = []
    monkeypatch.setattr(td, "_repo", lambda raw: seen.append(raw) or "local")
    td.parse_command(r"/audit C:\Users\me\proj")
    td.parse_command(r'/diff "C:\my dir\proj" HEAD~1')
    assert seen == [r"C:\Users\me\proj", r"C:\my dir\proj"]


@pytest.mark.parametrize(
    "text",
    [
        "not a repo at all",
        "https://example.com/a/b",
        "/nope",
        "/audit",
        "/audit a/b c/d",
        "/audit a/b --bogus",
        "/quick a/b --shallow",
        "/diff a/b",
        "/export pdf",
        "/open keys",
        "/open logs data",
        "/theme nope",
        "/help extra",
        "/compare a/b",
        "/compare a/b c/d e/f",
        "/compare a/b --newest c/d",
        "/deps all",
        "/trace a b",
        "/details now",
        "/suppress",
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
    assert td.suggest("/open l", recent) == "/open logs"
    assert td.suggest("pal", recent) == "pallets/flask"
    assert td.suggest("/compare ps", recent) == "/compare psf/requests"
    assert td.suggest("/compare psf/requests pa", recent) == "/compare psf/requests pallets/flask"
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
    assert [r.index for r in td.issue_rows(_report(), query="SRC/A.PY")] == [0]  # any case
    assert td.issue_rows(_report(), "medium", query="src/a.py") == []  # both filters apply


def test_issue_detail():
    detail = dict(td.issue_detail(_report()["issues"][0]))
    assert detail["Where"] == "src/a.py:3"
    assert detail["Rule"] == "bandit/B1"
    assert detail["Also at"] == "b.py"
    assert "What" not in detail  # empty fields are left out


def test_issue_detail_says_how_many_more_locations_there_are():
    locations = [{"file": f"f{i}.py", "line": i} for i in range(1, 10)]
    detail = dict(td.issue_detail({"file": "f1.py", "line": 1, "locations": locations}))
    assert detail["Also at"].endswith("f6.py:6, and 3 more")


def test_ref_without_a_value_says_so():
    command = td.parse_command("/audit psf/requests --ref")
    assert command.name == "error" and "--ref needs a value" in command.error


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


def test_labels_and_depths_from_a_report_are_sanitized():
    rows = td.category_rows(
        {
            "category_scores": {
                "a\x1b[31m_b": {"score": 1, "investigation_depth": "deep\x1b]8;;x\x07"}
            }
        }
    )
    assert (
        "\x1b" not in rows[0].label and "\x1b" not in rows[0].depth and "\x07" not in rows[0].depth
    )


def test_key_and_provider_commands_parse_and_complete():
    from drrepo.config import Config
    from drrepo.interfaces import tui_data as td

    assert td.parse_command("/key OpenRouter") == td.Command(
        "set-keys", {"targets": ("openrouter",), "session": False}
    )
    assert td.parse_command("/key nope").name == "error"
    # No key named: the terminal UI shows a list to pick from.
    assert td.parse_command("/set-keys") == td.Command(
        "set-keys", {"targets": (), "session": False}
    )
    assert td.parse_command("/unset-keys --session").args == {"targets": (), "session": True}
    assert td.parse_command("/set-keys groq,github openai groq").args["targets"] == (
        "groq",
        "github",
        "openai",
    )
    assert td.parse_command("/set-keys all").args["targets"] == tuple(td.KEY_TARGETS)
    assert td.parse_command("/unset-keys groq github --session") == td.Command(
        "unset-keys", {"targets": ("groq", "github"), "session": True}
    )
    assert td.parse_command("/unkey all").name == "unset-keys"
    assert td.parse_command("/provider groq") == td.Command(
        "provider", {"provider": "groq", "model": "", "session": False}
    )
    assert td.parse_command("/provider openrouter x/y").args["model"] == "x/y"
    assert td.parse_command("/provider nope").name == "error"
    assert td.parse_command("/keys").name == "keys"
    assert td.suggest("/key openr", []) == "/key openrouter"
    assert td.suggest("/set-keys groq git", []) == "/set-keys groq github"
    assert td.suggest("/unset-keys a", []) == "/unset-keys anthropic"
    assert td.suggest("/unset-keys al", []) == "/unset-keys all"
    assert td.suggest("/provider anth", []) == "/provider anthropic"
    rows = {
        r.target: r
        for r in td.key_rows(
            Config(groq_api_key="gsk_" + "a" * 40, fallback_provider="openrouter", github_token="")
        )
    }
    assert rows["groq"].role == "provider" and rows["groq"].shown == "gsk_...aaaa"
    assert rows["openrouter"].role == "fallback" and rows["openrouter"].shown == "not set"
    assert rows["github"].variable == "GH_TOKEN/GITHUB_TOKEN"


def test_session_flags_fallback_and_session_commands_parse():
    from drrepo.interfaces import tui_data as td

    assert td.parse_command("/key groq --session").args == {"targets": ("groq",), "session": True}
    assert td.parse_command("/provider anthropic --session claude-x").args == {
        "provider": "anthropic",
        "model": "claude-x",
        "session": True,
    }
    assert td.parse_command("/provider groq --save").name == "error"  # unknown flag
    assert td.parse_command("/fallback openrouter a/b").args == {
        "provider": "openrouter",
        "model": "a/b",
        "session": False,
    }
    assert td.parse_command("/fallback OFF --session").args == {
        "provider": "",
        "model": "",
        "session": True,
    }
    assert td.parse_command("/fallback off model").name == "error"
    assert td.parse_command("/fallback").name == "error"
    assert td.parse_command("/session").args == {"reset": False}
    assert td.parse_command("/session reset").args == {"reset": True}
    assert td.parse_command("/session nope").name == "error"
    assert td.suggest("/fallback of", []) == "/fallback off"
    assert td.session_lines({"MODEL_PROVIDER": "anthropic", "MODEL_NAME": ""}) == [
        "MODEL_NAME=(none)",
        "MODEL_PROVIDER=anthropic",
    ]


def test_key_rows_mark_session_only_keys():
    from drrepo.config import Config
    from drrepo.interfaces import tui_data as td

    rows = {r.target: r for r in td.key_rows(Config(groq_api_key="gsk_" + "a" * 40), ["groq"])}
    assert rows["groq"].shown == "gsk_...aaaa (this session)"
    assert rows["openai"].shown == "not set"
