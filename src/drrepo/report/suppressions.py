"""Suppressions: accept a known, reviewed finding without disabling the check.

A CI gate that can't accept a finding someone has reviewed ends up disabled.
Suppressions let a team record that decision in a file, with a reason and,
ideally, an expiry date:

    # .drrepo.toml
    [[suppress]]
    rule = "bandit/B605"                      # the SARIF rule id: "<source>/<rule_id>"
    path = "src/click/_termui_impl.py"        # optional fnmatch glob on each location's file
    reason = "Launches $PAGER by design; input is the user's own environment"
    expires = 2027-06-30                      # optional; the finding returns after this date

`rule` may also be `"<source>/*"` (every rule from one tool) or a bare source
for rule-less checks (e.g. `"readme_analyzer"`). A `path` covers only the
matching locations of a grouped issue; occurrences in other files still count.

Trust model. A suppression file *you* pass (`--suppressions`, `SUPPRESSIONS_FILE`)
always applies. A `.drrepo.toml` inside the analyzed repository applies only
with `TRUST_REPO_SUPPRESSIONS=true`: when auditing third-party code, the
repository must not be able to hide its own findings. Either way, suppressed
issues stay in the report (with reason and origin) and in SARIF as native
`suppressions`; they are only excluded from scores and quick wins.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import glob
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from drrepo.errors import DrRepoError
from drrepo.models import OCCURRENCE_SUFFIX_RE, Issue, Location, occurrence_suffix, rule_key

REPOSITORY_FILE = ".drrepo.toml"


class SuppressionError(DrRepoError):
    """A suppression file is malformed. The message names the file and entry."""


@dataclass(frozen=True)
class Suppression:
    rule: str
    reason: str
    path: str | None = None
    expires: date | None = None
    origin: str = "local"  # "local" (a file you passed) or "repository" (the repo's .drrepo.toml)

    def matches_rule(self, issue: Issue) -> bool:
        key = rule_key(issue.source, issue.rule_id)
        if self.rule.endswith("/*"):
            return key.split("/", 1)[0] == self.rule[:-2]
        return key == self.rule

    def matches_path(self, file: str | None) -> bool:
        return self.path is None or (file is not None and fnmatch.fnmatch(file, self.path))

    def matches(self, issue: Issue) -> bool:
        """True when this suppression covers at least one of the issue's locations."""
        if not self.matches_rule(issue):
            return False
        if self.path is None:
            return True
        return any(self.matches_path(loc.file) for loc in issue.locations)

    def expired(self, today: date) -> bool:
        return self.expires is not None and today > self.expires

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "path": self.path,
            "reason": self.reason,
            "expires": self.expires.isoformat() if self.expires else None,
            "origin": self.origin,
        }


def parse(text: str, *, origin: str, source_name: str) -> list[Suppression]:
    """Parse `[[suppress]]` entries. Raises SuppressionError naming the bad entry."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SuppressionError(f"{source_name}: not valid TOML ({e})") from e
    entries = data.get("suppress", [])
    if not isinstance(entries, list):
        raise SuppressionError(f"{source_name}: 'suppress' must be an array of tables")
    result = []
    for n, raw in enumerate(entries, start=1):
        where = f"{source_name}: suppress #{n}"
        if not isinstance(raw, dict):
            raise SuppressionError(f"{where} is not a table")
        rule, reason = raw.get("rule"), raw.get("reason")
        if not isinstance(rule, str) or not rule.strip():
            raise SuppressionError(f"{where} needs a 'rule' such as \"bandit/B602\"")
        if not isinstance(reason, str) or not reason.strip():
            raise SuppressionError(f"{where} ({rule}) needs a non-empty 'reason'")
        path = raw.get("path")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise SuppressionError(f"{where} ({rule}): 'path' must be a non-empty glob")
        expires = raw.get("expires")
        if isinstance(expires, str):
            try:
                expires = date.fromisoformat(expires)
            except ValueError as e:
                raise SuppressionError(f"{where} ({rule}): 'expires' must be YYYY-MM-DD") from e
        if expires is not None and not isinstance(expires, date):
            raise SuppressionError(f"{where} ({rule}): 'expires' must be a date")
        unknown = set(raw) - {"rule", "reason", "path", "expires"}
        if unknown:
            raise SuppressionError(f"{where} ({rule}): unknown keys {sorted(unknown)}")
        result.append(
            Suppression(
                rule=rule.strip(),
                reason=reason.strip(),
                path=path.strip() if path else None,
                expires=expires,
                origin=origin,
            )
        )
    return result


def load_file(path: Path, *, origin: str = "local") -> list[Suppression]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise SuppressionError(f"{path}: cannot read suppression file ({e})") from e
    return parse(text, origin=origin, source_name=str(path))


@dataclass
class SuppressionResult:
    kept: list[Issue] = field(default_factory=list)
    suppressed: list[tuple[Issue, Suppression]] = field(default_factory=list)
    expired: list[Suppression] = field(default_factory=list)  # matched, but past `expires`

    def notes(self) -> list[str]:
        notes = []
        if self.suppressed:
            notes.append(
                f"{len(self.suppressed)} issue(s) suppressed and excluded from the score "
                "(listed under suppressed, with reasons)."
            )
        notes.extend(
            f"Suppression for {s.rule}{f' ({s.path})' if s.path else ''} expired on "
            f"{s.expires}; the finding counts again."
            for s in self.expired
        )
        return notes


def apply(issues: list[Issue], suppressions: list[Suppression], today: date) -> SuppressionResult:
    """Split `issues` into kept and suppressed. The first matching active suppression wins.

    A path-scoped suppression covers only the locations it matches. When a grouped
    issue has locations elsewhere too, it is split: the matching locations are
    suppressed and the rest stay, with the occurrence count reduced to match.
    """
    result = SuppressionResult()
    if not suppressions:
        result.kept = list(issues)
        return result
    expired_seen: dict[int, Suppression] = {}
    for issue in issues:
        remaining: Issue | None = issue
        for index, suppression in enumerate(suppressions):
            if remaining is None:
                break
            if not suppression.matches(remaining):
                continue
            if suppression.expired(today):
                expired_seen.setdefault(index, suppression)
                continue
            covered, remaining = _split(remaining, suppression)
            result.suppressed.append((covered, suppression))
        if remaining is not None:
            result.kept.append(remaining)
    result.expired = list(expired_seen.values())
    return result


def _split(issue: Issue, suppression: Suppression) -> tuple[Issue, Issue | None]:
    """(the part `suppression` covers, the part it doesn't, or None if it covers all).

    Locations past the stored sample are unknown, so an issue whose sample matches
    entirely but which has more occurrences keeps those as a location-less rest.
    """
    if suppression.path is None:
        return issue, None
    inside = [loc for loc in issue.locations if suppression.matches_path(loc.file)]
    outside = [loc for loc in issue.locations if not suppression.matches_path(loc.file)]
    rest_count = issue.occurrences - len(inside)
    if rest_count <= 0:
        return issue, None
    return _with_locations(issue, inside, len(inside)), _with_locations(issue, outside, rest_count)


def _with_locations(issue: Issue, locations: list[Location], occurrences: int) -> Issue:
    files = len({loc.file for loc in locations}) or 1
    description = OCCURRENCE_SUFFIX_RE.sub("", issue.description)
    return dataclasses.replace(
        issue,
        locations=locations,
        occurrences=occurrences,
        description=description + occurrence_suffix(occurrences, files),
    )


def baseline_toml(issues: list[dict[str, Any]], *, reason: str, expires: date | None) -> str:
    """A suppression file accepting every given issue (one entry per rule and file)."""
    seen: set[tuple[str, str | None]] = set()
    lines = [
        "# DrRepo suppressions: accepted, reviewed findings (see `drrepo baseline --help`).",
        "# Replace each generic reason with the actual justification before committing.",
        "",
    ]
    for issue in issues:
        title = str(issue["title"])[:100]
        for key in _scopes(issue):
            if key in seen:
                continue
            seen.add(key)
            lines += [*_entry(*key, reason=f"{reason}: {title}", expires=expires), ""]
    return "\n".join(lines)


def suppression_entry(issue: dict[str, Any], *, reason: str, expires: date | None) -> str:
    """`[[suppress]]` entries for `issue` (its rule, in each of its files), with your reason."""
    if not reason.strip():
        raise SuppressionError("a suppression needs a reason")
    blocks = [
        "\n".join(_entry(rule, path, reason=reason.strip()[:300], expires=expires))
        for rule, path in _scopes(issue)
    ]
    return "\n\n".join(blocks) + "\n"


def _scopes(issue: dict[str, Any]) -> list[tuple[str, str | None]]:
    """(rule, literal path glob) pairs covering every occurrence of an issue dict.

    One entry per file when every location is known; a rule-wide entry when the
    issue has no file or more occurrences than stored locations.
    """
    rule = rule_key(issue.get("source") or issue["category"], issue.get("rule_id"))
    locations = issue.get("locations") or ([{"file": issue["file"]}] if issue.get("file") else [])
    files = list(dict.fromkeys(str(loc["file"]) for loc in locations if loc.get("file")))
    if not files or int(issue.get("occurrences") or 1) > len(locations):
        return [(rule, None)]
    return [(rule, glob.escape(file)) for file in files]


def _entry(rule: str, path: str | None, *, reason: str, expires: date | None) -> list[str]:
    lines = ["[[suppress]]", f"rule = {_toml_str(rule)}"]
    if path:
        lines.append(f"path = {_toml_str(path)}")
    lines.append(f"reason = {_toml_str(reason)}")
    if expires:
        lines.append(f"expires = {expires.isoformat()}")
    return lines


def append_suppression(
    path: Path, issue: dict[str, Any], *, reason: str, expires: date | None
) -> None:
    """Add an entry to a suppression file, creating it if needed; the result must still parse."""
    entry = suppression_entry(issue, reason=reason, expires=expires)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    updated = (existing.rstrip() + "\n\n" if existing.strip() else "") + entry
    parse(updated, origin="local", source_name=str(path))  # never write a file that won't load
    path.write_text(updated, encoding="utf-8")


def _toml_str(value: str) -> str:
    """A TOML basic string. Control characters, which TOML forbids there and a
    hostile file path could carry, are escaped instead of breaking the file."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    escaped = "".join(
        f"\\u{ord(c):04x}" if (ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F else c
        for c in escaped
    )
    return f'"{escaped}"'
