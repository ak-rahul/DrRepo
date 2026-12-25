"""Dependency manifest and lockfile parsing. Pure text-in, packages-out.

Exact versions only. An `==` pin or a lockfile entry is auditable; a range like
`requests>=2.6` says nothing about what actually gets installed, so querying
OSV for its lower bound would report vulnerabilities the project may not have.
Ranges are recorded as `unpinned` so the analyst can flag the missing lockfile.

Lockfiles win: in a directory with `uv.lock`/`poetry.lock`/`package-lock.json`,
the resolved versions replace that ecosystem's manifests. A `Cargo.lock` covers
its whole workspace (every `Cargo.toml` below it). `go.mod` lists exact module
versions, so it is its own lockfile.

Ecosystems: PyPI (requirements, pyproject, uv, Poetry, PDM, Pipfile.lock), npm
(package.json, package-lock.json), Go (go.mod), crates.io (Cargo.lock,
Cargo.toml), RubyGems (Gemfile.lock) and Packagist (composer.lock). Dependency
files of other formats (yarn.lock, pnpm-lock.yaml, Maven, Gradle, ...) are
reported as `unsupported`, so a report never reads "no vulnerable dependencies"
for dependencies it never read.

Dev vs. runtime: each package is also classified as development-only or not
(dependency groups, `devDependencies`, `requirements-dev.txt`, package-lock's
`dev` flag, and for `uv.lock` the transitive closure of the project's runtime
dependencies). A vulnerable test runner matters far less than a vulnerable
runtime dependency, and the analyst weighs them accordingly.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from drrepo.log import logger
from drrepo.recon.files import is_test_path, iter_repo_files, read_text_file
from drrepo.recon.secrets import is_fixture_path

Package = tuple[str, str, str]  # (ecosystem, name, version)

# `name[extra1,extra2] == 1.2.3 ; marker`
_PEP508_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?P<spec>[^;#]*)"
)
_EXACT_RE = re.compile(r"^\s*===?\s*(?P<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)\s*$")
_NPM_EXACT_RE = re.compile(r"^=?v?(?P<version>\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$")
_POETRY_EXACT_RE = re.compile(r"^=?=?\s*(?P<version>\d[\w.+-]*)$")
# Four spaces exactly: six are the gem's own dependencies, with ranges.
_GEM_SPEC_RE = re.compile(r"^ {4}(?P<name>[A-Za-z0-9][\w.-]*) \((?P<version>[^)\s,]+)\)$")

MAX_MANIFESTS_PER_TYPE = 5


@dataclass
class ParsedDeps:
    packages: list[Package] = field(default_factory=list)
    dev: set[Package] = field(default_factory=set)
    unpinned: list[str] = field(default_factory=list)

    def add(self, pkg: Package, *, dev: bool = False) -> None:
        self.packages.append(pkg)
        if dev:
            self.dev.add(pkg)

    def extend(self, other: ParsedDeps) -> None:
        self.packages.extend(other.packages)
        self.dev |= other.dev
        self.unpinned.extend(other.unpinned)


def normalize_pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_pep508(requirement: str) -> tuple[str, str | None] | None:
    """(normalized_name, exact_version_or_None), or None if not a registry requirement."""
    req = requirement.strip()
    if not req or req.startswith(("-", "git+", "http://", "https://", "file:")) or " @ " in req:
        return None
    m = _PEP508_RE.match(req)
    if not m:
        return None
    exact = _EXACT_RE.match(m.group("spec"))
    return normalize_pypi_name(m.group("name")), exact.group("version") if exact else None


def _collect_pep508(deps: ParsedDeps, requirements: list[str], *, dev: bool) -> None:
    for req in requirements:
        parsed = _parse_pep508(req)
        if parsed is None:
            continue
        name, version = parsed
        if version:
            deps.add(("PyPI", name, version), dev=dev)
        else:
            deps.unpinned.append(name)


def parse_requirements_txt(text: str, *, dev: bool = False) -> ParsedDeps:
    deps = ParsedDeps()
    lines = [raw.split(" #", 1)[0].strip() for raw in text.splitlines()]
    _collect_pep508(deps, [line for line in lines if line and not line.startswith("#")], dev=dev)
    return deps


def parse_requirements_dev_txt(text: str) -> ParsedDeps:
    return parse_requirements_txt(text, dev=True)


def parse_pyproject_toml(text: str) -> ParsedDeps:
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps

    project = data.get("project", {}) or {}
    _collect_pep508(deps, list(project.get("dependencies") or []), dev=False)
    for extra in (project.get("optional-dependencies") or {}).values():
        _collect_pep508(deps, list(extra), dev=False)  # extras ship to users
    for group in (data.get("dependency-groups") or {}).values():
        _collect_pep508(deps, [r for r in group if isinstance(r, str)], dev=True)

    # Poetry `[tool.poetry.*dependencies]`: only bare "1.2.3" strings are exact pins.
    poetry = data.get("tool", {}).get("poetry", {}) or {}
    tables: list[tuple[dict[str, Any], bool]] = [
        (poetry.get("dependencies") or {}, False),
        (poetry.get("dev-dependencies") or {}, True),
    ]
    tables += [
        ((g or {}).get("dependencies") or {}, True) for g in (poetry.get("group") or {}).values()
    ]
    for table, is_dev in tables:
        for name, spec in table.items():
            if name.lower() == "python":
                continue
            version = spec if isinstance(spec, str) else (spec or {}).get("version")
            m = _POETRY_EXACT_RE.match(version.strip()) if isinstance(version, str) else None
            if m:
                deps.add(("PyPI", normalize_pypi_name(name), m.group("version")), dev=is_dev)
            else:
                deps.unpinned.append(normalize_pypi_name(name))
    return deps


def parse_package_json(text: str) -> ParsedDeps:
    deps = ParsedDeps()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return deps
    for section, is_dev in (
        ("dependencies", False),
        ("optionalDependencies", False),
        ("devDependencies", True),
    ):
        for name, spec in (data.get(section) or {}).items():
            m = _NPM_EXACT_RE.match(str(spec).strip())
            if m:
                deps.add(("npm", name, m.group("version")), dev=is_dev)
            else:
                deps.unpinned.append(name)
    return deps


def _dep_names(entries: Any) -> list[str]:
    return [
        normalize_pypi_name(e["name"])
        for e in entries or []
        if isinstance(e, dict) and e.get("name")
    ]


def parse_uv_lock(text: str) -> ParsedDeps:
    """`uv.lock`: runtime = transitive closure of the workspace packages' runtime deps."""
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps

    packages = [p for p in data.get("package", []) or [] if p.get("name")]
    graph: dict[str, list[str]] = {}
    roots: list[str] = []
    for pkg in packages:
        name = normalize_pypi_name(pkg["name"])
        children = _dep_names(pkg.get("dependencies"))
        for extra in (pkg.get("optional-dependencies") or {}).values():
            children += _dep_names(extra)
        graph.setdefault(name, []).extend(children)
        source = pkg.get("source") or {}
        if source.get("editable") or source.get("virtual"):
            roots.append(name)

    runtime: set[str] = set()
    queue = deque(child for root in roots for child in graph.get(root, []))
    while queue:
        name = queue.popleft()
        if name not in runtime:
            runtime.add(name)
            queue.extend(graph.get(name, []))

    for pkg in packages:
        source = pkg.get("source") or {}
        if source.get("editable") or source.get("virtual") or not pkg.get("version"):
            continue  # the project itself / workspace members
        name = normalize_pypi_name(pkg["name"])
        deps.add(("PyPI", name, str(pkg["version"])), dev=bool(roots) and name not in runtime)
    return deps


def parse_poetry_lock(text: str) -> ParsedDeps:
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps
    for pkg in data.get("package", []) or []:
        if pkg.get("name") and pkg.get("version"):
            # `category` exists in Poetry < 1.2 lockfiles only; newer ones can't be classified.
            deps.add(
                ("PyPI", normalize_pypi_name(pkg["name"]), str(pkg["version"])),
                dev=pkg.get("category") == "dev",
            )
    return deps


def parse_pdm_lock(text: str) -> ParsedDeps:
    """`pdm.lock`: a package is dev-only unless one of its groups is `default`."""
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps
    for pkg in data.get("package", []) or []:
        if pkg.get("name") and pkg.get("version"):
            groups = pkg.get("groups") or ["default"]
            deps.add(
                ("PyPI", normalize_pypi_name(pkg["name"]), str(pkg["version"])),
                dev="default" not in groups,
            )
    return deps


def parse_pipfile_lock(text: str) -> ParsedDeps:
    """`Pipfile.lock`: `default` is runtime, `develop` is dev."""
    deps = ParsedDeps()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return deps
    for section, is_dev in (("default", False), ("develop", True)):
        for name, meta in (data.get(section) or {}).items():
            exact = _EXACT_RE.match(str((meta or {}).get("version") or ""))
            if exact:
                deps.add(("PyPI", normalize_pypi_name(name), exact.group("version")), dev=is_dev)
    return deps


def parse_go_mod(text: str) -> ParsedDeps:
    """`go.mod`: every `require`d module at its exact version, after `replace`.

    Go has no dev dependencies (test-only modules can't be told apart), so all
    are runtime. A module replaced by a local path is not a registry package.
    """
    deps = ParsedDeps()
    requires: dict[str, str] = {}
    replaces: dict[str, tuple[str, str] | None] = {}
    block: str | None = None
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if block is not None:
            if line == ")":
                block = None
                continue
            directive, rest = block, line
        else:
            directive, _, rest = line.partition(" ")
            rest = rest.strip()
            if rest == "(":
                block = directive
                continue
        if directive == "require":
            fields = rest.split()
            if len(fields) >= 2 and fields[1].startswith("v"):
                requires[fields[0]] = fields[1]
        elif directive == "replace":
            old, arrow, new = rest.partition("=>")
            target = new.split()
            if arrow and old.split():
                replaces[old.split()[0]] = (target[0], target[1]) if len(target) == 2 else None
    for required in requires.items():
        target_module: tuple[str, str] | None = replaces.get(required[0], required)
        if target_module is not None:  # None: replaced by a local directory
            deps.add(("Go", *target_module))
    return deps


_CARGO_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


def _cargo_tables(data: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
    """Every dependency table of a `Cargo.toml` with whether it is dev-only
    (dev- and build-dependencies never ship in the built crate)."""
    sources = [data, *((data.get("target") or {}).values())]
    return [
        (table, kind != "dependencies")
        for source in sources
        if isinstance(source, dict)
        for kind in _CARGO_TABLES
        if isinstance(table := source.get(kind), dict)
    ]


def _cargo_dependency(key: str, spec: Any) -> tuple[str, str | None] | None:
    """(crate name, version requirement), or None for a path, git or workspace dependency."""
    if isinstance(spec, str):
        return key, spec
    if not isinstance(spec, dict) or spec.keys() & {"path", "git", "workspace"}:
        return None
    version = spec.get("version")
    return str(spec.get("package") or key), str(version) if version else None


def cargo_runtime_names(text: str) -> set[str]:
    """The crates a `Cargo.toml` needs at run time (not dev- or build-dependencies)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return set()
    runtime: set[str] = set()
    for table, is_dev in _cargo_tables(data):
        if is_dev:
            continue
        for key, spec in table.items():
            if isinstance(spec, dict) and spec.get("workspace"):
                name = str(spec.get("package") or key)  # version lives in the workspace table
            elif parsed := _cargo_dependency(key, spec):
                name = parsed[0]
            else:
                continue
            runtime.add(name)
    return runtime


def parse_cargo_toml(text: str) -> ParsedDeps:
    """A `Cargo.toml` without a `Cargo.lock`: only `=1.2.3` requirements are exact
    (a bare "1.2" means ^1.2)."""
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps
    for table, is_dev in _cargo_tables(data):
        for key, spec in table.items():
            parsed = _cargo_dependency(key, spec)
            if parsed is None:
                continue
            name, requirement = parsed
            m = _NPM_EXACT_RE.match(requirement.strip()) if requirement else None
            if m and requirement and requirement.strip().startswith("="):
                deps.add(("crates.io", name, m.group("version")), dev=is_dev)
            else:
                deps.unpinned.append(name)
    return deps


def parse_cargo_lock(text: str, runtime_roots: set[str] | None = None) -> ParsedDeps:
    """`Cargo.lock`: registry crates; runtime = the transitive closure of
    `runtime_roots` (the workspace's normal dependencies, from its `Cargo.toml`
    files), or of every workspace member's dependencies when they are unknown."""
    deps = ParsedDeps()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return deps
    packages = [p for p in data.get("package", []) or [] if p.get("name") and p.get("version")]
    graph: dict[str, list[str]] = {}
    members: list[str] = []
    for pkg in packages:
        children = [str(d).split()[0] for d in pkg.get("dependencies") or []]
        graph.setdefault(pkg["name"], []).extend(children)
        if not pkg.get("source"):
            members.append(pkg["name"])
    roots = (
        list(runtime_roots)
        if runtime_roots is not None
        else [child for member in members for child in graph.get(member, [])]
    )
    runtime: set[str] = set()
    queue = deque(roots)
    while queue:
        name = queue.popleft()
        if name not in runtime:
            runtime.add(name)
            queue.extend(graph.get(name, []))
    for pkg in packages:
        if str(pkg.get("source") or "").startswith("registry+"):  # not git, not a member
            deps.add(
                ("crates.io", pkg["name"], str(pkg["version"])), dev=pkg["name"] not in runtime
            )
    return deps


def parse_gemfile_lock(text: str) -> ParsedDeps:
    """`Gemfile.lock`: the gems under `GEM` / `specs:`. Bundler groups live in the
    Gemfile, so every gem counts as runtime."""
    deps = ParsedDeps()
    in_gem = in_specs = False
    for line in text.splitlines():
        if line and not line[0].isspace():
            in_gem, in_specs = line.strip() == "GEM", False
            continue
        if in_gem and line.strip() == "specs:":
            in_specs = True
            continue
        m = _GEM_SPEC_RE.match(line) if in_specs else None
        if m:
            # `nokogiri (1.16.0-x86_64-linux)`: the platform is not part of the version.
            deps.add(("RubyGems", m.group("name"), m.group("version").split("-", 1)[0]))
    return deps


def parse_composer_lock(text: str) -> ParsedDeps:
    """`composer.lock`: `packages` are runtime, `packages-dev` dev."""
    deps = ParsedDeps()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return deps
    for section, is_dev in (("packages", False), ("packages-dev", True)):
        for pkg in data.get(section) or []:
            if isinstance(pkg, dict) and pkg.get("name") and pkg.get("version"):
                version = str(pkg["version"]).removeprefix("v")
                if not version.startswith("dev-"):  # a branch, not a release
                    deps.add(("Packagist", pkg["name"], version), dev=is_dev)
    return deps


def parse_package_lock_json(text: str) -> ParsedDeps:
    deps = ParsedDeps()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return deps
    packages = data.get("packages")
    if isinstance(packages, dict):  # lockfileVersion 2/3
        for path, meta in packages.items():
            if (
                not path
                or not isinstance(meta, dict)
                or meta.get("link")
                or not meta.get("version")
            ):
                continue
            name = meta.get("name") or path.rsplit("node_modules/", 1)[-1]
            deps.add(("npm", str(name), str(meta["version"])), dev=bool(meta.get("dev")))
    else:  # lockfileVersion 1
        for name, meta in (data.get("dependencies") or {}).items():
            if isinstance(meta, dict) and meta.get("version"):
                deps.add(("npm", name, str(meta["version"])), dev=bool(meta.get("dev")))
    return deps


MANIFEST_PARSERS = {
    "requirements.txt": parse_requirements_txt,
    "requirements-dev.txt": parse_requirements_dev_txt,
    "pyproject.toml": parse_pyproject_toml,
    "package.json": parse_package_json,
    "Cargo.toml": parse_cargo_toml,
}
LOCKFILE_PARSERS = {
    "uv.lock": parse_uv_lock,
    "poetry.lock": parse_poetry_lock,
    "pdm.lock": parse_pdm_lock,
    "Pipfile.lock": parse_pipfile_lock,
    "package-lock.json": parse_package_lock_json,
    "go.mod": parse_go_mod,
    "Gemfile.lock": parse_gemfile_lock,
    "composer.lock": parse_composer_lock,
}
_PY_LOCKS = {"uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock"}
_PY_MANIFESTS = {"requirements.txt", "requirements-dev.txt", "pyproject.toml"}
# Dependency files DrRepo can't read. The value, if any, is the lockfile that
# makes the file unnecessary when it sits in the same directory.
_UNSUPPORTED: dict[str, str | None] = {
    "yarn.lock": None,
    "pnpm-lock.yaml": None,
    "bun.lock": None,
    "bun.lockb": None,
    "pom.xml": None,
    "build.gradle": None,
    "build.gradle.kts": None,
    "gradle.lockfile": None,
    "packages.lock.json": None,
    "Package.resolved": None,
    "mix.lock": None,
    "pubspec.lock": None,
    "Podfile.lock": None,
    "Gemfile": "Gemfile.lock",
    "composer.json": "composer.lock",
    "Pipfile": "Pipfile.lock",
}
_UNSUPPORTED_SUFFIXES = (".csproj", ".fsproj")
MAX_UNSUPPORTED_LISTED = 20
# A workspace can have many crates; their Cargo.toml files only say which are dev-only.
_MAX_CARGO_TOMLS = 200


_DOC_DIRS = {"doc", "docs"}


def _sample_path(rel: str) -> bool:
    """A test fixture, example or docs file: not the project's own dependencies."""
    return (
        is_test_path(rel)
        or is_fixture_path(rel)
        or any(part.lower() in _DOC_DIRS for part in rel.split("/")[:-1])
    )


@dataclass
class Discovery:
    deps: ParsedDeps
    manifests: list[str]  # repo-relative files the packages came from
    unsupported: list[str]  # repo-relative dependency files DrRepo can't read


def discover(root: Path) -> Discovery:
    """Parse every supported manifest/lockfile under `root`.

    A package is dev-only if every occurrence of it was classified dev.
    """
    by_dir: dict[Path, dict[str, Path]] = {}
    counts: dict[str, int] = {}
    unsupported: list[Path] = []
    wanted = set(MANIFEST_PARSERS) | set(LOCKFILE_PARSERS) | {"Cargo.lock"}
    for path in iter_repo_files(root, max_bytes=20_000_000):
        name = path.name
        if (name in _UNSUPPORTED or name.endswith(_UNSUPPORTED_SUFFIXES)) and not _sample_path(
            path.relative_to(root).as_posix()
        ):
            unsupported.append(path)
        if name not in wanted:
            continue
        cap = _MAX_CARGO_TOMLS if name == "Cargo.toml" else MAX_MANIFESTS_PER_TYPE
        if counts.get(name, 0) >= cap:
            continue
        counts[name] = counts.get(name, 0) + 1
        by_dir.setdefault(path.parent, {})[name] = path

    cargo_locks = [d for d, files in by_dir.items() if "Cargo.lock" in files]

    def covered_by_cargo_lock(directory: Path) -> bool:
        return any(directory == lock or lock in directory.parents for lock in cargo_locks)

    combined = ParsedDeps()
    runtime_seen: set[Package] = set()
    used: list[str] = []
    unreadable: list[Path] = []

    def take(path: Path, parse: Callable[[], ParsedDeps]) -> None:
        nonlocal runtime_seen
        try:
            parsed = parse()
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            # Valid JSON/TOML of the wrong shape (`"dependencies": 5`): this file is
            # skipped as unreadable, the rest of the audit goes on.
            logger.info(f"Dependency file {path.name} not parsed ({type(e).__name__}: {e})")
            unreadable.append(path)
            return
        runtime_seen |= set(parsed.packages) - parsed.dev
        combined.extend(parsed)
        used.append(path.relative_to(root).as_posix())

    for directory, files in by_dir.items():
        has_py_lock = bool(_PY_LOCKS & files.keys())
        has_npm_lock = "package-lock.json" in files
        for filename, path in sorted(files.items()):
            if (
                (has_py_lock and filename in _PY_MANIFESTS)
                or (has_npm_lock and filename == "package.json")
                or (filename == "Cargo.toml" and covered_by_cargo_lock(directory))
            ):
                continue
            text = read_text_file(path)
            if text is None:
                continue
            if filename == "Cargo.lock":
                take(path, partial(parse_cargo_lock, text, _cargo_roots(by_dir, directory)))
                continue
            parser = LOCKFILE_PARSERS.get(filename) or MANIFEST_PARSERS[filename]
            take(path, partial(parser, text))

    unique = list(dict.fromkeys(combined.packages))
    pinned_names = {name for _, name, _ in unique}
    not_read = [
        path.relative_to(root).as_posix()
        for path in unsupported
        if not ((lock := _UNSUPPORTED.get(path.name)) and (path.parent / lock).is_file())
    ] + [path.relative_to(root).as_posix() for path in unreadable]
    return Discovery(
        deps=ParsedDeps(
            packages=unique,
            dev={p for p in combined.dev if p not in runtime_seen},
            unpinned=sorted({n for n in combined.unpinned if n not in pinned_names}),
        ),
        manifests=used,
        unsupported=not_read[:MAX_UNSUPPORTED_LISTED],
    )


def _cargo_roots(by_dir: dict[Path, dict[str, Path]], lock_dir: Path) -> set[str] | None:
    """The normal dependencies of every crate in the workspace of the `Cargo.lock`
    in `lock_dir`, or None if none of its `Cargo.toml` files could be read."""
    roots: set[str] = set()
    read_any = False
    for directory, files in by_dir.items():
        path = files.get("Cargo.toml")
        if path is None or not (directory == lock_dir or lock_dir in directory.parents):
            continue
        text = read_text_file(path)
        if text is None:
            continue
        read_any = True
        roots |= cargo_runtime_names(text)
    return roots if read_any else None
