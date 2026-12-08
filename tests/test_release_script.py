"""scripts/release.py: the release workflow's version check and release notes."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "release.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = _load()

CHANGELOG = """# Changelog

## [Unreleased]

## [4.1.0] - 2026-12-09

### Added
- Thing one.

## [4.0.0] - 2026-11-28

### Fixed
- Thing zero.

## [1.0.0]

- Initial release.
"""


class TestReleaseDecision:
    def test_existing_tag_means_no_release(self) -> None:
        assert release.release_decision("4.1.0", ["v1.0.0", "v4.1.0"]) == (False, "4.1.0")

    def test_new_higher_version_releases(self) -> None:
        assert release.release_decision("4.1.0", ["v1.0.0"]) == (True, "1.0.0")

    def test_first_release(self) -> None:
        assert release.release_decision("1.0.0", []) == (True, None)

    def test_lower_version_fails(self) -> None:
        with pytest.raises(SystemExit, match="not higher"):
            release.release_decision("4.0.1", ["v4.1.0"])

    def test_pep440_order(self) -> None:
        assert release.release_decision("4.1.0", ["v4.1.0rc1"]) == (True, "4.1.0rc1")
        with pytest.raises(SystemExit):
            release.release_decision("4.1.0rc1", ["v4.1.0"])

    def test_ignores_other_tags(self) -> None:
        assert release.release_decision("4.1.0", ["v1.0.0", "vnext", "latest"]) == (True, "1.0.0")


class TestChangelog:
    def test_section(self) -> None:
        date, body = release.changelog_section(CHANGELOG, "4.1.0")
        assert date == "2026-12-09"
        assert body == "### Added\n- Thing one."

    def test_missing_section(self) -> None:
        with pytest.raises(SystemExit, match=re.escape("no '## [9.9.9]'")):
            release.changelog_section(CHANGELOG, "9.9.9")

    def test_undated_section(self) -> None:
        with pytest.raises(SystemExit, match="no release date"):
            release.changelog_section(CHANGELOG, "1.0.0")

    def test_empty_section(self) -> None:
        text = "## [2.0.0] - 2026-01-01\n\n## [1.0.0] - 2025-01-01\n- x\n"
        with pytest.raises(SystemExit, match="empty"):
            release.changelog_section(text, "2.0.0")

    def test_dots_are_literal(self) -> None:
        with pytest.raises(SystemExit):
            release.changelog_section("## [4x1x0] - 2026-01-01\n- x\n", "4.1.0")

    def test_notes_link_the_tagged_changelog(self) -> None:
        notes = release.release_notes(CHANGELOG, "4.1.0", "https://github.com/o/r")
        assert notes.startswith("### Added\n- Thing one.")
        assert notes.endswith(
            "**Full changelog:** https://github.com/o/r/blob/v4.1.0/CHANGELOG.md\n"
        )


class TestRepository:
    def test_current_version_has_a_dated_section(self) -> None:
        """The release gate holds for the version on this branch."""
        version = release.project_version()
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        date, body = release.changelog_section(changelog, version)
        assert date
        assert body

    def test_repository_url(self) -> None:
        assert release.repository_url().startswith("https://github.com/")

    def test_check_writes_github_output(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        monkeypatch.setattr(release, "project_version", lambda: "99.0.0")

        class Done:
            stdout = "v1.0.0\nv4.0.0\n"

        monkeypatch.setattr(release.subprocess, "run", lambda *a, **k: Done())
        assert release.cmd_check() == 0
        assert out.read_text(encoding="utf-8") == "version=99.0.0\nrelease=true\n"
        assert "releasing" in capsys.readouterr().out

    def test_notes_to_file(self, tmp_path: Path) -> None:
        target = tmp_path / "notes.md"
        assert release.main(["notes", "-o", str(target)]) == 0
        assert "**Full changelog:**" in target.read_text(encoding="utf-8")
