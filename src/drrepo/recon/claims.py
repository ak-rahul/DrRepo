"""Claims the repository makes about itself, checked against what it contains.

A README badge or sentence, or a package manifest, can state things the
repository can be checked for without judgment. Each check reports a claim only
when both sides are known and disagree; a claim DrRepo can't read, or a fact it
can't establish, is never reported.

- **license**: the license a README badge, the README's License section, or a
  manifest's `license` field names (`pyproject.toml`, `package.json`,
  `Cargo.toml`), against the LICENSE files' text. Dual licenses count: a claim
  holds if any license it names is one of the files' licenses, and a family
  ("GPL", "BSD") matches any version of it.
- **python-version**: the oldest Python a README badge or sentence promises
  ("Python 3.8+"), against `requires-python` (or Poetry's `python` dependency).
- **ci-badge**: a GitHub Actions badge of this repository whose workflow file
  isn't in `.github/workflows/`.
- **zero-dependencies**: "zero dependencies" or "dependency-free" in the README,
  against a root manifest's runtime dependencies.
- **coverage-badge**: a coverage badge (static, Codecov or Coveralls) in a
  repository with no test files.
- **maintained**: "actively maintained" (or a "maintained: yes" badge) for a
  repository that is archived, or had no push for `STALE_DAYS`.

Names and license texts come from `rules.toml` [claims]. Text inside fenced code
blocks is never read as a claim. Nothing here is executed or fetched.

`data` schema (status OK):
    claims_checked: int,
    mismatches: [{check, file, line, claim, actual, severity}]   (severity: medium | low)
"""

from __future__ import annotations

import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from drrepo import rules
from drrepo.models import CollectorResult, CollectorStatus, RepoRef
from drrepo.recon.files import as_table, read_text_file

NAME = "claims"
STALE_DAYS = 365
MAX_MISMATCHES = 20
_LICENSE_TEXT_CHARS = 4000
_MAX_LINE_CHARS = 2000

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
# Badge image URLs, in Markdown (`![alt](url)`) or HTML (`<img src="url">`). Each
# character class excludes its delimiters, so a failed match never rescans.
_MD_IMAGE = re.compile(r"!\[([^\[\]\n]{0,200})\]\(\s*<?([^()\s<>]{1,1000})>?")
_HTML_IMAGE = re.compile(
    r"""<img\s[^<>]{0,500}?src\s*=\s*["']([^"'<>\s]{1,1000})["']""", re.IGNORECASE
)
_STATIC_BADGE = re.compile(r"img\.shields\.io/badge/([^/?#\s]{1,300})", re.IGNORECASE)
_ACTIONS_BADGE = re.compile(
    r"github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/actions/workflows/"
    r"([A-Za-z0-9_.-]{1,200}\.ya?ml)/badge\.svg",
    re.IGNORECASE,
)
_COVERAGE_SERVICE = re.compile(r"(?:codecov\.io|coveralls\.io)/", re.IGNORECASE)
_MINOR = re.compile(r"\b3\.(\d{1,2})\b")
# "Python 3.8+", "Python >= 3.8", "Python 3.8 or later", "requires Python 3.8 and above".
_PYTHON_TEXT = re.compile(
    r"\bpython\s{0,3}(?:version\s{0,3})?(?:(?:>=|≥)\s{0,3}3\.(\d{1,2})"
    r"|3\.(\d{1,2})(?:\.\d+)?\s{0,3}(?:\+|or\s+(?:later|newer|higher|above|greater)"
    r"|and\s+(?:later|newer|higher|above)))",
    re.IGNORECASE,
)
_NO_DEPENDENCIES = re.compile(
    r"\b(?:zero|no)[\s-]{1,3}(?:runtime\s+|external\s+|third[\s-]party\s+)?dependenc(?:y|ies)\b"
    r"(?!\s+(?:on|of|between|to)\b)|\bdependency[\s-]free\b",
    re.IGNORECASE,
)
_ACTIVELY_MAINTAINED = re.compile(r"\bactively\s+(?:maintained|developed)\b", re.IGNORECASE)
_LICENSE_HEADING = re.compile(r"^licen[sc]e\b", re.IGNORECASE)
_LICENSE_FILE = re.compile(r"^(?:licen[sc]e|copying)", re.IGNORECASE)
_SPDX_SPLIT = re.compile(r"\s+(?:OR|AND|WITH)\s+|[()/]", re.IGNORECASE)


def _mismatch(
    check: str, file: str, line: int, claim: str, actual: str, severity: str = "medium"
) -> dict[str, Any]:
    return {
        "check": check,
        "file": file,
        "line": line,
        "claim": claim,
        "actual": actual,
        "severity": severity,
    }


# ------------------------------------------------------------ README text ---


def prose_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) for every README line outside fenced code blocks.

    As CommonMark: a fence closes only on a line of the same character, at least
    as long as the opening and with nothing after it, so a shorter ``` or a ~~~
    inside a ```` block stays code."""
    out: list[tuple[int, str]] = []
    fence = ""  # the open fence's run of backticks or tildes; "" outside one
    for number, line in enumerate(text.splitlines(), start=1):
        match = _FENCE.match(line)
        if fence:
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
                and not line[match.end() :].strip()
            ):
                fence = ""
            continue
        if match and not (match.group(1)[0] == "`" and "`" in line[match.end() :]):
            fence = match.group(1)  # (a backtick fence's info string has no backtick)
            continue
        out.append((number, line[:_MAX_LINE_CHARS]))
    return out


def badges(lines: list[tuple[int, str]]) -> list[tuple[int, str, str]]:
    """(line, alt text, URL) of every image on the given lines."""
    found: list[tuple[int, str, str]] = []
    for number, line in lines:
        found += [(number, m.group(1), m.group(2)) for m in _MD_IMAGE.finditer(line)]
        found += [(number, "", m.group(1)) for m in _HTML_IMAGE.finditer(line)]
    return found


def static_badge(url: str) -> tuple[str, str] | None:
    """(label, message) of a shields.io static badge, unescaped, or None.

    Its path is `label-message-color` (or `message-color`), where `--` is a
    literal dash and `_` a space."""
    match = _STATIC_BADGE.search(url)
    if not match:
        return None
    raw = unquote(match.group(1)).replace("--", "\x00")
    parts = [
        p.replace("\x00", "-").replace("__", "\x01").replace("_", " ").replace("\x01", "_")
        for p in raw.split("-")
    ]
    if len(parts) >= 3:
        return parts[0].strip().lower(), "-".join(parts[1:-1]).strip()
    if len(parts) == 2:
        return "", parts[0].strip()
    return None


def sections(lines: list[tuple[int, str]]) -> dict[str, list[tuple[int, str]]]:
    """Lines under each heading (lower-case heading text), headings excluded."""
    out: dict[str, list[tuple[int, str]]] = {}
    current: list[tuple[int, str]] | None = None
    for number, line in lines:
        heading = _HEADING.match(line)
        if heading:
            current = out.setdefault(heading.group(1).strip().strip("*_`").lower(), [])
            continue
        if current is not None:
            current.append((number, line))
    return out


# --------------------------------------------------------------- licenses ---


def _name_text(text: str) -> str:
    text = re.sub(r"[,;:()\[\]*_`\"']", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def license_names(text: str) -> set[str]:
    """The licenses a piece of text names, as SPDX ids or families (`rules.toml`).

    A shorter name inside a longer one found at the same place is dropped, so
    "Apache License 2.0" is Apache-2.0, not also the family "Apache"."""
    normalized = _name_text(text)
    spans: list[tuple[int, int, str]] = []
    for name, spdx in rules.load().license_names.items():
        pattern = r"(?<![\w-])" + re.escape(name) + r"(?![\w-]|\.\d)"
        spans += [(m.start(), m.end(), spdx) for m in re.finditer(pattern, normalized)]
    kept = [
        s
        for s in spans
        if not any(o[0] <= s[0] and s[1] <= o[1] and (o[1] - o[0]) > (s[1] - s[0]) for o in spans)
    ]
    return {spdx for _, _, spdx in kept}


def spdx_ids(expression: str) -> set[str]:
    """The license ids an SPDX expression names (`MIT OR Apache-2.0`), as written."""
    return {part.strip() for part in _SPDX_SPLIT.split(expression) if part.strip()}


def license_from_text(text: str) -> str | None:
    """The SPDX id of a LICENSE file's text, or None if no `rules.toml` text matches."""
    head = re.sub(r"[^a-z0-9.]+", " ", text[: _LICENSE_TEXT_CHARS * 2].lower())[
        :_LICENSE_TEXT_CHARS
    ]
    for spdx, phrases in rules.load().license_texts:
        if all(phrase in head for phrase in phrases):
            return spdx
    return None


def _base(license_id: str) -> str:
    upper = license_id.upper().removesuffix("+")
    for suffix in ("-ONLY", "-OR-LATER"):
        upper = upper.removesuffix(suffix)
    return upper


def license_matches(claimed: str, actual: str) -> bool:
    """True if two licenses are the same, or one is the other's family: "GPL"
    matches GPL-3.0, and MIT matches MIT-0 (whose text reads as MIT)."""
    claim, real = _base(claimed), _base(actual)
    return claim == real or real.startswith(claim + "-") or claim.startswith(real + "-")


def _known(license_id: str) -> bool:
    """True for ids the claims check can compare (others, like LicenseRef-x, are skipped)."""
    names = rules.load().license_names.values()
    return any(license_matches(name, license_id) for name in names)


def repository_licenses(root: Path) -> tuple[list[str], set[str]]:
    """(LICENSE files at the root, the licenses recognized in them)."""
    files = sorted(p.name for p in root.iterdir() if p.is_file() and _LICENSE_FILE.match(p.name))
    found = {
        spdx for name in files if (spdx := license_from_text(read_text_file(root / name) or ""))
    }
    return files, found


def _first_line(text: str, pattern: str) -> int:
    """The number of the first line matching `pattern` (1 if none does)."""
    compiled = re.compile(pattern)
    for number, line in enumerate(text.splitlines(), start=1):
        if compiled.search(line):
            return number
    return 1


def _manifest_licenses(root: Path) -> list[tuple[str, int, set[str]]]:
    """(file, line, ids) for each root manifest that declares a license."""
    out: list[tuple[str, int, set[str]]] = []
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = read_text_file(pyproject) or ""
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
        project = as_table(data.get("project"))
        poetry = as_table(as_table(data.get("tool")).get("poetry"))
        for declared in (project.get("license"), poetry.get("license")):
            # PEP 621's {text = "..."}; {file = "..."} names no license.
            value = declared.get("text") if isinstance(declared, dict) else declared
            if isinstance(value, str) and value.strip():
                ids = spdx_ids(value) if len(value) < 100 else license_names(value)
                out.append(("pyproject.toml", _first_line(text, r"^\s*license\s*="), ids))
                break
    package = root / "package.json"
    if package.is_file():
        text = read_text_file(package) or ""
        try:
            pkg = json.loads(text)
        except json.JSONDecodeError:
            pkg = {}
        value = pkg.get("license") if isinstance(pkg, dict) else None
        if (
            isinstance(value, str)
            and value.strip()
            and not value.upper().startswith(("SEE LICENSE", "UNLICENSED"))
        ):
            out.append(("package.json", _first_line(text, r'"license"\s*:'), spdx_ids(value)))
    cargo = root / "Cargo.toml"
    if cargo.is_file():
        text = read_text_file(cargo) or ""
        try:
            value = as_table(tomllib.loads(text).get("package")).get("license")
        except tomllib.TOMLDecodeError:
            value = None
        if isinstance(value, str) and value.strip():
            out.append(("Cargo.toml", _first_line(text, r"^\s*license\s*="), spdx_ids(value)))
    return out


def _readme_license_claims(
    lines: list[tuple[int, str]], readme_file: str
) -> list[tuple[str, int, set[str], str]]:
    """(file, line, licenses, how) the README states: badges and its License section."""
    claims: list[tuple[str, int, set[str], str]] = []
    for number, alt, url in badges(lines):
        badge = static_badge(url)
        if badge and badge[0] in ("license", "licence"):
            names = license_names(badge[1])
        elif re.match(r"\s*licen[sc]e\s*[:-]", alt, re.IGNORECASE):
            names = license_names(alt.split(":", 1)[-1] if ":" in alt else alt.split("-", 1)[-1])
        else:
            continue
        if names:
            claims.append((readme_file, number, names, "a README badge"))
    for heading, body in sections(lines).items():
        if not _LICENSE_HEADING.match(heading):
            continue
        paragraph: list[tuple[int, str]] = []
        for number, line in body:  # the section's first paragraph
            if line.strip():
                paragraph.append((number, line))
            elif paragraph:
                break
        names = license_names(" ".join(line for _, line in paragraph))
        if names and paragraph:
            claims.append((readme_file, paragraph[0][0], names, "the README's License section"))
    return claims


def check_license(
    root: Path, lines: list[tuple[int, str]], readme_file: str
) -> tuple[int, list[dict[str, Any]]]:
    files, actual = repository_licenses(root)
    if not actual:
        return 0, []  # no LICENSE file, or one DrRepo can't read: nothing to compare
    claims = _readme_license_claims(lines, readme_file)
    claims += [(f, n, ids, f"{f}'s license field") for f, n, ids in _manifest_licenses(root)]
    mismatches: list[dict[str, Any]] = []
    checked = 0
    shown = ", ".join(sorted(actual))
    for file, line, names, how in claims:
        comparable = {n for n in names if _known(n)}
        if not comparable:
            continue
        checked += 1
        if not any(license_matches(c, a) for c in comparable for a in actual):
            mismatches.append(
                _mismatch(
                    "license",
                    file,
                    line,
                    f"{how} says {' or '.join(sorted(comparable))}",
                    f"the license file{'s' if len(files) > 1 else ''} "
                    f"({', '.join(files)}) {'are' if len(files) > 1 else 'is'} {shown}",
                )
            )
    return checked, mismatches


# --------------------------------------------------------- python version ---


def requires_python_minor(spec: str) -> int | None:
    """The oldest Python 3 minor version a version specifier allows, or None.

    `>=3.10,<4` is 10, `^3.9` and `~=3.9` are 9, and of `||` alternatives
    (Poetry) the oldest counts. A strict `>3.8` is still 8: PEP 440 lets 3.8.1
    satisfy it, so it never says 3.8 is unsupported."""
    oldest: int | None = None
    for alternative in spec.split("||"):
        bound: int | None = None
        for match in re.finditer(r"(>=|~=|==|\^|~|>)\s*3\.(\d{1,2})", alternative):
            minor = int(match.group(2))
            bound = minor if bound is None else max(bound, minor)
        if bound is not None:
            oldest = bound if oldest is None else min(oldest, bound)
    return oldest


def _requires_python(root: Path) -> str | None:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        data = tomllib.loads(read_text_file(pyproject) or "")
    except tomllib.TOMLDecodeError:
        return None
    value = as_table(data.get("project")).get("requires-python")
    if value is None:
        deps = as_table(as_table(as_table(data.get("tool")).get("poetry")).get("dependencies"))
        value = deps.get("python") if isinstance(deps, dict) else None
    return value if isinstance(value, str) else None


def _python_claims(lines: list[tuple[int, str]]) -> list[tuple[int, int, str, bool]]:
    """(line, oldest minor, as written, is a badge) for each README badge or sentence
    naming the oldest Python 3.x it supports; one per line and version."""
    claims: dict[tuple[int, int], tuple[int, int, str, bool]] = {}
    for number, _alt, url in badges(lines):
        badge = static_badge(url)
        if badge and badge[0] in ("python", "python version", "python versions"):
            minors = [int(m) for m in _MINOR.findall(badge[1])]
            if minors:
                key = (number, min(minors))
                claims[key] = (*key, f"a README badge says Python {badge[1][:40]}", True)
    for number, line in lines:
        for match in _PYTHON_TEXT.finditer(line):
            key = (number, int(match.group(1) or match.group(2)))
            claims.setdefault(key, (*key, f"the README says {match.group(0).strip()!r}", False))
    return list(claims.values())


def check_python_version(
    root: Path, lines: list[tuple[int, str]], readme_file: str
) -> tuple[int, list[dict[str, Any]]]:
    spec = _requires_python(root)
    required = requires_python_minor(spec) if spec else None
    if required is None:
        return 0, []
    claims = _python_claims(lines)
    # A sentence naming a newer Python than required often describes one feature
    # ("on Python 3.12+ you can..."), so only a badge is held to the newer bound.
    mismatches = [
        _mismatch(
            "python-version",
            readme_file,
            line,
            how,
            f"pyproject.toml requires Python {spec}, so installers refuse 3.{minor}"
            if minor < required
            else f"pyproject.toml allows Python 3.{required} ({spec})",
            "medium" if minor < required else "low",
        )
        for line, minor, how, is_badge in claims
        if minor < required or (minor > required and is_badge)
    ]
    return len(claims), mismatches


# ------------------------------------------------------------- CI and tests ---


def check_ci_badges(
    root: Path, lines: list[tuple[int, str]], readme_file: str, repo: RepoRef | None
) -> tuple[int, list[dict[str, Any]]]:
    if repo is None or not repo.is_github:
        return 0, []
    workflows = root / ".github" / "workflows"
    present = {p.name for p in workflows.iterdir()} if workflows.is_dir() else set()
    checked, mismatches = 0, []
    for number, _alt, url in badges(lines):
        match = _ACTIONS_BADGE.search(url)
        if not match or f"{match.group(1)}/{match.group(2)}".lower() != repo.path.lower():
            continue  # another repository's badge (an upstream, a dependency)
        checked += 1
        workflow = match.group(3)
        if workflow not in present:
            mismatches.append(
                _mismatch(
                    "ci-badge",
                    readme_file,
                    number,
                    f"a README badge shows the status of the {workflow} workflow",
                    f".github/workflows/{workflow} doesn't exist"
                    + ("" if present else ", and the repository has no workflows at all"),
                    "low" if present else "medium",
                )
            )
    return checked, mismatches


def check_coverage_badge(
    lines: list[tuple[int, str]], readme_file: str, test_files: int | None
) -> tuple[int, list[dict[str, Any]]]:
    if test_files is None:
        return 0, []
    checked, mismatches = 0, []
    for number, _alt, url in badges(lines):
        badge = static_badge(url)
        if not (_COVERAGE_SERVICE.search(url) or (badge and badge[0] in ("coverage", "codecov"))):
            continue
        checked += 1
        if test_files == 0:
            mismatches.append(
                _mismatch(
                    "coverage-badge",
                    readme_file,
                    number,
                    "a README badge reports test coverage",
                    "the repository has no test files",
                )
            )
    return checked, mismatches


# ------------------------------------------------------------- dependencies ---


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def runtime_dependencies(root: Path) -> dict[str, list[str]]:
    """Manifest -> runtime dependency names, for root manifests that declare any."""
    found: dict[str, list[str]] = {}
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(read_text_file(pyproject) or "")
        except tomllib.TOMLDecodeError:
            data = {}
        names = [
            re.split(r"[\s\[<>=!~;(]", d, maxsplit=1)[0]
            for d in _list(as_table(data.get("project")).get("dependencies"))
            if isinstance(d, str) and d.strip()
        ]
        poetry = as_table(as_table(as_table(data.get("tool")).get("poetry")).get("dependencies"))
        if poetry:
            names += [n for n in poetry if str(n).lower() != "python"]
        if names:
            found["pyproject.toml"] = names
    package = root / "package.json"
    if package.is_file():
        try:
            pkg = json.loads(read_text_file(package) or "{}")
        except json.JSONDecodeError:
            pkg = {}
        deps = pkg.get("dependencies") if isinstance(pkg, dict) else None
        if isinstance(deps, dict) and deps:
            found["package.json"] = list(deps)
    cargo = root / "Cargo.toml"
    if cargo.is_file():
        try:
            deps = tomllib.loads(read_text_file(cargo) or "").get("dependencies")
        except tomllib.TOMLDecodeError:
            deps = None
        if isinstance(deps, dict) and deps:
            found["Cargo.toml"] = list(deps)
    return found


def check_zero_dependencies(
    root: Path, lines: list[tuple[int, str]], readme_file: str
) -> tuple[int, list[dict[str, Any]]]:
    claim = next(
        ((n, m.group(0)) for n, line in lines if (m := _NO_DEPENDENCIES.search(line))), None
    )
    if claim is None:
        return 0, []
    deps = runtime_dependencies(root)
    if not deps:
        return 1, []
    listed = "; ".join(
        f"{manifest} declares {len(names)} ({', '.join(names[:5])}{', ...' if len(names) > 5 else ''})"
        for manifest, names in deps.items()
    )
    return 1, [
        _mismatch(
            "zero-dependencies",
            readme_file,
            claim[0],
            f"the README says {claim[1]!r}",
            f"runtime dependencies exist: {listed}",
        )
    ]


# -------------------------------------------------------------- maintenance ---


def _days_since(iso: str | None, now: datetime) -> int | None:
    if not iso:
        return None
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (now - (then if then.tzinfo else then.replace(tzinfo=UTC))).days


def check_maintained(
    lines: list[tuple[int, str]],
    readme_file: str,
    github: dict[str, Any] | None,
    now: datetime | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    if not github:
        return 0, []
    claim: tuple[int, str] | None = None
    for number, _alt, url in badges(lines):
        badge = static_badge(url)
        if (
            badge
            and badge[0].rstrip("?") in ("maintained", "maintenance")
            and badge[1].lower()
            in (
                "yes",
                "active",
                "actively",
                "actively maintained",
            )
        ):
            claim = (number, "a README badge says the project is maintained")
            break
    if claim is None:
        claim = next(
            (
                (n, f"the README says {m.group(0)!r}")
                for n, line in lines
                if (m := _ACTIVELY_MAINTAINED.search(line))
            ),
            None,
        )
    if claim is None:
        return 0, []
    if github.get("archived"):
        actual, severity = "the repository is archived (read-only)", "medium"
    else:
        idle = _days_since(github.get("pushed_at"), now or datetime.now(UTC))
        if idle is None or idle <= STALE_DAYS:
            return 1, []
        actual, severity = f"the last push was {idle} days ago", "low"
    return 1, [_mismatch("maintained", readme_file, claim[0], claim[1], actual, severity)]


# ---------------------------------------------------------------- collector ---


def collect_claims(
    clone_root: str,
    layout: dict[str, Any] | None,
    github: dict[str, Any] | None = None,
    repo: RepoRef | None = None,
) -> CollectorResult:
    """Check the repository's own claims (see the module docstring)."""
    root = Path(clone_root)
    if not clone_root or not root.is_dir():
        return CollectorResult.skipped(NAME, "no clone available")
    if layout is None:
        return CollectorResult.skipped(NAME, "the repository layout is unavailable")
    readme_file = layout.get("readme_path") or "README.md"
    lines = prose_lines(layout.get("readme_content") or "")
    results = [
        check_license(root, lines, readme_file),
        check_python_version(root, lines, readme_file),
        check_ci_badges(root, lines, readme_file, repo),
        check_coverage_badge(lines, readme_file, layout.get("test_file_count")),
        check_zero_dependencies(root, lines, readme_file),
        check_maintained(lines, readme_file, github),
    ]
    mismatches = [m for _, found in results for m in found]
    return CollectorResult(
        name=NAME,
        status=CollectorStatus.OK,
        data={
            "claims_checked": sum(checked for checked, _ in results),
            "mismatches": mismatches[:MAX_MISMATCHES],
        },
    )
