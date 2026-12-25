"""Filesystem access to the clone, and the repository-layout collector.

Every walk over a clone goes through `iter_repo_files`, so the skip rules
(vendored/build directories, symlinks, oversized files) live in one place. Skip
checks use path parts *relative to the clone root* -- checking the absolute path
would skip everything if the temp directory sat under a folder named `build`.

`collect_repo_layout` reads the whole tree (the GitHub API only shows the root),
so it finds nested test suites (`src/pkg/tests/`, `*_test.go`, `*.spec.ts`), CI
workflows, lockfiles, policies, and per-language line counts used to normalize
code-quality findings.

`collect_repo_layout` data schema (status OK):
    file_structure: {has_tests, has_ci, has_docs, has_license, has_contributing,
                     has_changelog, has_security_policy, has_code_of_conduct,
                     has_lockfile, has_type_config}
    test_file_count, source_file_count, total_files,
    lines_by_language: {"Python": 1234, ...}, python_lines,
    readme_path: str | None, readme_content: str (capped)
    build_config: {python?: {name, requires_python, scripts}, node?: {name, bin, scripts,
                   engines}, rust?: {name, bins}, go?: {module}, lockfiles: [str]}
                  (facts the documentation rubric checks the README against)
"""

from __future__ import annotations

import bisect
import json
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from drrepo import cancellation
from drrepo.models import CollectorResult, CollectorStatus
from drrepo.recon.limits import CONTAINER_ROOT
from drrepo.recon.readme import MAX_README_CHARS

# ------------------------------------------------------------ helpers ---

SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "venv",
        ".venv",
        "env",
        "__pycache__",
        "dist",
        "build",
        "target",
        "vendor",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        "coverage",
    }
)
DEFAULT_MAX_FILE_BYTES = 512_000


def repo_relative(path: Path, root: str | Path) -> str:
    """`relative_posix` for a path `iter_repo_files` yielded: it is lexically under
    `root` (no symlink is followed), so no filesystem call is needed. That
    matters on Windows, where resolving a path costs a system call per file."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return relative_posix(path, root)


# Where str.splitlines() breaks lines, so offsets map to its line numbers.
_LINE_BREAK = re.compile("\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def candidate_lines(pattern: re.Pattern[str], text: str) -> list[int]:
    """Indexes (0-based, as in `text.splitlines()`) of the lines that any match of
    `pattern` in the whole of `text` touches, in order.

    A prefilter for per-line scanners: one pass of the regex engine over the text
    instead of one call per line. Every line on which `pattern` matches by itself
    is included (a match spanning lines adds each of them), so scanning only these
    lines finds what scanning every line would."""
    spans = [(m.start(), m.end()) for m in pattern.finditer(text)]
    if not spans:
        return []
    starts = [0, *(m.end() for m in _LINE_BREAK.finditer(text))]
    lines: set[int] = set()
    for start, end in spans:
        first = bisect.bisect_right(starts, start) - 1
        last = bisect.bisect_right(starts, max(start, end - 1)) - 1
        lines.update(range(first, last + 1))
    return sorted(lines)


def relative_posix(path: str | Path, root: str | Path) -> str:
    """`path` relative to `root`, with forward slashes; unchanged if not under root.

    Scanners emit absolute paths (ruff) or `./`-prefixed ones (bandit). Reports,
    SARIF, and the LLM must all see stable repo-relative paths instead of a
    temp directory that no longer exists after the run. A path under the
    container mount (`limits.CONTAINER_ROOT`, scanner container mode) is
    relative to that mount.
    """
    text = Path(path).as_posix()
    p = Path(path)
    root_path = Path(root).resolve()
    if not p.is_absolute():
        p = root_path / p
    try:
        return p.resolve().relative_to(root_path).as_posix()
    except (ValueError, OSError):
        if text.startswith(f"{CONTAINER_ROOT}/"):
            return text.removeprefix(f"{CONTAINER_ROOT}/")
        return text


def remove_tree(path: Path) -> None:
    """Delete a directory tree, including the read-only files git leaves (Windows)."""

    def _on_error(func: Callable[[str], object], p: str, _exc: object) -> None:
        # Git marks pack files read-only; Windows refuses to delete those.
        try:
            Path(p).chmod(0o700)
            func(p)
        except OSError:
            pass

    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_error)
    else:  # pragma: no cover - 3.11 only
        shutil.rmtree(path, onerror=_on_error)


def dir_size_mb(path: Path) -> float:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                continue
    return total / (1024 * 1024)


def iter_repo_files(
    root: str | Path, max_bytes: int | None = DEFAULT_MAX_FILE_BYTES
) -> Iterator[Path]:
    """Yield regular files under `root`, pruning skipped dirs and never following symlinks.
    Raises `RunCancelled` at the next directory once the run is cancelled."""
    root_path = Path(root)
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        cancellation.check()
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if max_bytes is not None and path.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            yield path


# The largest file any collector reads whole (lockfiles of big monorepos run to
# tens of megabytes). A repository can't make DrRepo load a multi-gigabyte file.
MAX_TEXT_FILE_BYTES = 64 * 1024 * 1024


def read_text_file(path: Path, max_bytes: int = MAX_TEXT_FILE_BYTES) -> str | None:
    """Read a file as UTF-8 text, or return None if it looks binary/unreadable, is
    larger than `max_bytes`, or is a symlink (never followed out of the clone)."""
    try:
        if path.is_symlink() or path.stat().st_size > max_bytes:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="ignore")


# ------------------------------------------------------ layout collector ---

NAME = "repo_layout"

_LANGUAGES = {
    ".py": "Python",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".c": "C",
    ".h": "C",
    ".cpp": "C++",
    ".cc": "C++",
    ".hpp": "C++",
    ".swift": "Swift",
    ".scala": "Scala",
    ".sh": "Shell",
}
_TEST_DIRS = {"tests", "test", "__tests__", "spec", "specs", "testing"}
_TEST_FILE_RE = re.compile(
    r"(^test_.+\.py$|.+_test\.py$|.+_test\.go$|.+\.(test|spec)\.[cm]?[jt]sx?$|.+Tests?\.(java|kt|cs)$|.+_spec\.rb$)"
)


def is_test_path(rel: str) -> bool:
    """True for a repo-relative POSIX path inside a test directory or named like a test."""
    parts = rel.split("/")
    return bool({p.lower() for p in parts[:-1]} & _TEST_DIRS) or bool(
        _TEST_FILE_RE.match(parts[-1])
    )


_CI_PATHS = (
    ".github/workflows/",
    ".gitlab-ci.yml",
    ".travis.yml",
    ".circleci/",
    "azure-pipelines.yml",
    "Jenkinsfile",
    "bitbucket-pipelines.yml",
    ".drone.yml",
    ".buildkite/",
)
_LOCKFILES = {
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
}
_TYPE_CONFIGS = {"mypy.ini", "tsconfig.json", "pyrightconfig.json", ".mypy.ini"}
_README_NAMES = ("readme.md", "readme.rst", "readme.txt", "readme")
_CHANGELOG_NAMES = ("changelog", "changes", "history", "news", "release-notes", "release_notes")


_MAX_LISTED = 20


def as_table(value: Any) -> dict[str, Any]:
    """`value` if it is a table (dict), else empty: a malformed manifest is data, not a crash."""
    return value if isinstance(value, dict) else {}


def _names(value: Any) -> list[str]:
    """The string keys of a table, or the strings of a list, sorted (else none)."""
    items = value if isinstance(value, dict | list) else []
    return sorted(str(item) for item in items if isinstance(item, str))


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(read_text_file(path) or "")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def build_config(root: Path) -> dict[str, Any]:
    """Package names, entry points, and toolchain facts from the root build files.

    Parsed as data (TOML/JSON); nothing is executed. Missing or malformed files
    are simply absent from the result.
    """
    config: dict[str, Any] = {
        "lockfiles": sorted(n for n in _LOCKFILES if (root / n).is_file()),
    }
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        data = _load_toml(pyproject)
        project = as_table(data.get("project"))
        poetry = as_table(as_table(data.get("tool")).get("poetry"))
        scripts = {*_names(poetry.get("scripts")), *_names(project.get("scripts"))}
        config["python"] = {
            "name": project.get("name") or poetry.get("name"),
            "requires_python": project.get("requires-python"),
            "scripts": sorted(scripts)[:_MAX_LISTED],
        }
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            pkg = json.loads(read_text_file(package_json) or "{}")
        except json.JSONDecodeError:
            pkg = {}
        if isinstance(pkg, dict):
            bin_field = pkg.get("bin")
            name = pkg.get("name") if isinstance(pkg.get("name"), str) else None
            bins = (
                _names(bin_field)
                if isinstance(bin_field, dict)
                else ([name] if isinstance(bin_field, str) and name else [])
            )
            config["node"] = {
                "name": name,
                "bin": bins[:_MAX_LISTED],
                "scripts": _names(as_table(pkg.get("scripts")))[:_MAX_LISTED],
                "engines": pkg.get("engines") if isinstance(pkg.get("engines"), dict) else None,
            }
    cargo = root / "Cargo.toml"
    if cargo.is_file():
        data = _load_toml(cargo)
        cargo_bins = data.get("bin")
        config["rust"] = {
            "name": as_table(data.get("package")).get("name"),
            "bins": [b.get("name") for b in cargo_bins if isinstance(b, dict)][:_MAX_LISTED]
            if isinstance(cargo_bins, list)
            else [],
        }
    go_mod = root / "go.mod"
    if go_mod.is_file():
        first = next(
            (
                line.split(None, 1)[1].strip()
                for line in (read_text_file(go_mod) or "").splitlines()
                if line.startswith("module ") and " " in line.strip()
            ),
            None,
        )
        config["go"] = {"module": first}
    return config


def language_of(path: Path) -> str | None:
    """The source language of a file by extension, or None."""
    return _LANGUAGES.get(path.suffix.lower())


def language_file_counts(root: str | Path) -> dict[str, int]:
    """Number of (non-skipped) source files per language, most common first. Cheap:
    no file is read."""
    counts: dict[str, int] = {}
    for path in iter_repo_files(root):
        language = language_of(path)
        if language:
            counts[language] = counts.get(language, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def _count_lines(path: Path) -> int:
    text = read_text_file(path)
    if text is None:
        return 0
    return sum(1 for line in text.splitlines() if line.strip())


def collect_repo_layout(clone_path: str) -> CollectorResult:
    root = Path(clone_path)
    if not root.is_dir():
        return CollectorResult(
            name=NAME, status=CollectorStatus.SKIPPED, detail="No local clone available"
        )

    fs = {
        "has_tests": False,
        "has_ci": False,
        "has_docs": False,
        "has_license": False,
        "has_contributing": False,
        "has_changelog": False,
        "has_security_policy": False,
        "has_code_of_conduct": False,
        "has_lockfile": False,
        "has_type_config": False,
    }
    lines_by_language: dict[str, int] = {}
    test_files = source_files = total_files = 0
    readme_path: str | None = None

    for path in iter_repo_files(root, max_bytes=2_000_000):
        total_files += 1
        rel = repo_relative(path, root)
        parts = rel.split("/")
        name = parts[-1]
        lower = name.lower()

        is_test = is_test_path(rel)
        if is_test:
            fs["has_tests"] = True
            test_files += 1
        if any(rel.startswith(ci) or rel == ci.rstrip("/") for ci in _CI_PATHS):
            fs["has_ci"] = True
        if parts[0].lower() in ("docs", "doc", "documentation") and len(parts) > 1:
            fs["has_docs"] = True
            if lower.startswith(_CHANGELOG_NAMES):  # docs/changelog.md, docs/release-notes.md
                fs["has_changelog"] = True
        if len(parts) == 1 or parts[0] == ".github":
            if lower.startswith(("license", "licence", "copying")):
                fs["has_license"] = True
            if lower.startswith("contributing"):
                fs["has_contributing"] = True
            if lower.startswith(_CHANGELOG_NAMES):
                fs["has_changelog"] = True
            if lower.startswith("security"):
                fs["has_security_policy"] = True
            if lower.startswith("code_of_conduct"):
                fs["has_code_of_conduct"] = True
        if (
            len(parts) == 1
            and lower in _README_NAMES
            and (
                readme_path is None
                or _README_NAMES.index(lower) < _README_NAMES.index(readme_path.lower())
            )
        ):
            readme_path = rel  # README.md before README.rst, .txt, then a bare README
        if name in _LOCKFILES:
            fs["has_lockfile"] = True
        if name in _TYPE_CONFIGS:
            fs["has_type_config"] = True

        language = _LANGUAGES.get(path.suffix.lower())
        if language and not is_test:
            source_files += 1
            lines_by_language[language] = lines_by_language.get(language, 0) + _count_lines(path)

    # pyproject.toml with a [tool.mypy]/[tool.pyright] table also counts.
    pyproject = root / "pyproject.toml"
    if not fs["has_type_config"] and pyproject.is_file():
        text = read_text_file(pyproject) or ""
        fs["has_type_config"] = "[tool.mypy]" in text or "[tool.pyright]" in text

    readme_content = ""
    if readme_path:
        readme_content = (read_text_file(root / readme_path) or "")[:MAX_README_CHARS]

    return CollectorResult(
        name=NAME,
        status=CollectorStatus.OK,
        data={
            "file_structure": fs,
            "test_file_count": test_files,
            "source_file_count": source_files,
            "total_files": total_files,
            "lines_by_language": dict(sorted(lines_by_language.items(), key=lambda kv: -kv[1])),
            "python_lines": lines_by_language.get("Python", 0),
            "readme_path": readme_path,
            "readme_content": readme_content,
            "build_config": build_config(root),
        },
    )
