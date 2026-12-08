"""Release helper for the release workflow (.github/workflows/release.yml).

Usage::

    uv run python scripts/release.py check            # is pyproject.toml's version a new release?
    uv run python scripts/release.py notes [-o FILE]  # its CHANGELOG.md section (and the release gate)

The logic lives here rather than as inline shell in the workflow, so it is linted,
type-checked and unit-tested (tests/test_release_script.py). Both commands print their
result; ``check`` also appends ``key=value`` lines to ``$GITHUB_OUTPUT`` when it is set.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parent.parent


def project_version(root: Path = ROOT) -> str:
    """``[project] version`` from pyproject.toml."""
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def repository_url(root: Path = ROOT) -> str:
    """``[project.urls] Repository`` from pyproject.toml, without a trailing slash."""
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["urls"]["Repository"]).rstrip("/")


def release_decision(version: str, tags: list[str]) -> tuple[bool, str | None]:
    """Decide whether ``version`` is a new release, given the repository's tags.

    Returns ``(release, latest)``. ``release`` is False when tag ``v<version>`` already
    exists. Raises SystemExit when the version is not higher than the latest released
    one (PEP 440 order, so 4.1.0 ranks above 4.1.0rc1). Tags that are not ``v`` plus a
    PEP 440 version are ignored.
    """
    if f"v{version}" in tags:
        return False, version
    released = []
    for tag in tags:
        if not tag.startswith("v"):
            continue
        try:
            released.append(Version(tag[1:]))
        except InvalidVersion:
            continue
    latest = max(released) if released else None
    if latest is not None and Version(version) <= latest:
        raise SystemExit(f"error: version {version} is not higher than the latest release {latest}")
    return True, str(latest) if latest is not None else None


def changelog_section(changelog: str, version: str) -> tuple[str, str]:
    """Return ``(date, body)`` of the ``## [version] - YYYY-MM-DD`` section.

    Raises SystemExit when the section is missing, undated or empty: an undated
    section means the CHANGELOG was not prepared for the release.
    """
    header = re.search(rf"^## \[{re.escape(version)}\][^\n]*$", changelog, re.MULTILINE)
    if not header:
        raise SystemExit(f"error: CHANGELOG.md has no '## [{version}]' section")
    date = re.search(r"- (\d{4}-\d{2}-\d{2})\s*$", header.group(0))
    if not date:
        raise SystemExit(f"error: CHANGELOG.md's [{version}] header has no release date")
    rest = changelog[header.end() :]
    next_header = re.search(r"^## ", rest, re.MULTILINE)
    body = (rest[: next_header.start()] if next_header else rest).strip()
    if not body:
        raise SystemExit(f"error: CHANGELOG.md's [{version}] section is empty")
    return date.group(1), body


def release_notes(changelog: str, version: str, repository: str) -> str:
    """GitHub Release notes: the version's CHANGELOG section plus a link to the whole file."""
    _, body = changelog_section(changelog, version)
    return f"{body}\n\n**Full changelog:** {repository}/blob/v{version}/CHANGELOG.md\n"


def _write_outputs(outputs: dict[str, str]) -> None:
    """Print ``key=value`` lines, and append them to ``$GITHUB_OUTPUT`` when it is set."""
    lines = "".join(f"{key}={value}\n" for key, value in outputs.items())
    sys.stdout.write(lines)
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with Path(path).open("a", encoding="utf-8") as fh:
            fh.write(lines)


def cmd_check() -> int:
    version = project_version()
    tags = subprocess.run(
        ["git", "tag", "--list", "v*"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    release, latest = release_decision(version, tags)
    if release:
        print(f"New version v{version} (previous: v{latest or 'none'}): releasing.")
    else:
        print(f"v{version} already exists: nothing to release.")
    _write_outputs({"version": version, "release": str(release).lower()})
    return 0


def cmd_notes(output: str | None) -> int:
    version = project_version()
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    notes = release_notes(changelog, version, repository_url())
    if output:
        Path(output).write_bytes(notes.encode("utf-8"))
        print(f"Wrote release notes for v{version} to {output}")
    else:
        sys.stdout.buffer.write(notes.encode("utf-8"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/release.py", description="DrRepo release helper."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="is pyproject.toml's version a new release?")
    notes = sub.add_parser("notes", help="the version's CHANGELOG.md section as release notes")
    notes.add_argument("-o", "--output", help="write to this file instead of stdout")
    args = parser.parse_args(argv)
    if args.command == "check":
        return cmd_check()
    return cmd_notes(args.output)


if __name__ == "__main__":
    raise SystemExit(main())
