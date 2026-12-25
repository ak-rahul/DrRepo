"""Static-analysis scanners and the two collectors built on them.

- `collect_static_analysis`: ruff (bug-class rules) -> code quality.
- `collect_security`: bandit + semgrep `p/security-audit` + the secret scanner.

The same `run_*` wrappers back the investigator's `run_scanner_on_path` tool,
so a deep dive sees exactly what the recon pass saw. Every wrapper:
- runs with `cwd` set to the clone root and never executes repository code
  (all three tools only parse source);
- returns a `ScanResult` whose findings use repo-relative POSIX paths;
- reports `available=False` with a reason instead of raising, so a missing
  binary or a timeout degrades one signal rather than the run.

Finding shape: {"tool", "rule", "message", "severity", "file", "line", "url"?}
Both collectors' data schema (status OK): findings: [finding], tool_status: {tool: str}
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import CollectorResult, CollectorStatus
from drrepo.recon.files import SKIP_DIRS, language_file_counts, relative_posix
from drrepo.recon.limits import SandboxUnavailable, run_capped, sandboxed
from drrepo.recon.secrets import scan_secrets

# Ruff runs `--isolated` (ignoring the analyzed repo's own config, which could
# simply disable every rule) with a fixed, bug-focused rule set so scores are
# comparable across repositories.
RUFF_RULES = "E4,E7,E9,F,B,PLE"
SEMGREP_CONFIG = "p/security-audit"
# Language rulesets added on top of p/security-audit for the languages a repository
# actually contains, most common first, capped so a polyglot repo stays bounded.
SEMGREP_LANGUAGE_RULESETS = {
    "Python": "p/python",
    "JavaScript": "p/javascript",
    "TypeScript": "p/typescript",
    "Go": "p/golang",
    "Java": "p/java",
    "Kotlin": "p/kotlin",
    "Ruby": "p/ruby",
    "PHP": "p/php",
    "C#": "p/csharp",
    "Rust": "p/rust",
}
MAX_LANGUAGE_RULESETS = 3
MIN_FILES_FOR_RULESET = 3  # a stray script shouldn't pull in a whole ruleset
TEST_DIRS = frozenset({"tests", "test", "testing"})
_BANDIT_EXCLUDES = ",".join(f"*/{d}/*" for d in sorted(SKIP_DIRS | TEST_DIRS))


@dataclass
class ScanResult:
    tool: str
    available: bool
    findings: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None


def find_executable(name: str) -> str | None:
    """Prefer the tool installed next to the running interpreter (the project's
    venv), falling back to PATH."""
    scripts_dir = Path(sys.executable).parent
    for candidate in (scripts_dir / name, scripts_dir / f"{name}.exe"):
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


def tool_command(name: str, config: Config) -> str | None:
    """What to launch for scanner `name`: its host path, or, in container mode,
    just the name (the image has it on PATH; the host needn't)."""
    return name if config.scanner_isolation == "container" else find_executable(name)


def _devnull(config: Config) -> str:
    """An always-empty file: the host's, or the scanner image's in container mode."""
    return "/dev/null" if config.scanner_isolation == "container" else os.devnull


def _run(
    tool: str, args: list[str], cwd: Path, timeout: int, config: Config | None = None
) -> tuple[str | None, str | None]:
    """Run a scanner under the configured isolation (`recon/limits.py`) with `cwd` as
    the clone root; return (stdout, error_reason)."""
    config = config or Config()
    exe = tool_command(tool, config)
    if exe is None:
        return None, f"{tool} not installed"
    try:
        command = sandboxed([exe, *args], config, root=cwd, cwd=cwd)
        # Scanners exit non-zero when they find something; that is not an error.
        proc = run_capped(
            command.argv,
            cwd=command.cwd,
            timeout=timeout,
            env=command.env,
            cleanup=command.cleanup,
        )
    except subprocess.TimeoutExpired:
        return None, f"{tool} timed out after {timeout}s"
    except SandboxUnavailable as e:
        return None, str(e)
    except OSError as e:
        return None, f"{tool} could not run: {e}"
    return proc.stdout, None


def _target_arg(root: Path, target: Path) -> str:
    rel = relative_posix(target, root)
    return "." if rel in ("", ".") else rel


def run_ruff(
    root: Path, target: Path | None = None, timeout: int = 120, config: Config | None = None
) -> ScanResult:
    target_arg = _target_arg(root, target or root)
    stdout, err = _run(
        "ruff",
        [
            "check",
            target_arg,
            "--isolated",
            f"--select={RUFF_RULES}",
            "--output-format=json",
            "--exit-zero",
            "--no-cache",
            "--force-exclude",
            # Tests are excluded so findings match the source-only line count the
            # code-quality score is normalized by (see recon/files.py).
            f"--extend-exclude={','.join(sorted(SKIP_DIRS | TEST_DIRS))}",
        ],
        root,
        timeout,
        config,
    )
    if err:
        return ScanResult("ruff", False, reason=err)
    try:
        items = json.loads(stdout or "[]")
    except json.JSONDecodeError as e:
        return ScanResult("ruff", False, reason=f"unparseable ruff output: {e}")
    findings = [
        {
            "tool": "ruff",
            "rule": item.get("code") or "syntax-error",
            "message": item.get("message") or "",
            "severity": None,
            "file": relative_posix(item.get("filename", ""), root),
            "line": (item.get("location") or {}).get("row"),
            "url": item.get("url"),
        }
        for item in items
    ]
    return ScanResult("ruff", True, findings)


# Bandit tests that say nothing about the code's safety: B101 (assert, the norm in
# tests), B404 (the file imports subprocess) and B603 (a subprocess call without a
# shell, which is the safe form). They fired on nearly every repository that runs a
# command and, being many, outweighed real findings.
BANDIT_SKIPS = "B101,B404,B603"


def run_bandit(
    root: Path, target: Path | None = None, timeout: int = 120, config: Config | None = None
) -> ScanResult:
    target_arg = _target_arg(root, target or root)
    config = config or Config()
    # `--ini` with an empty file: bandit would otherwise load any `.bandit` file in
    # the tree, and one setting `tests: B105` (or two of them, an error) blinds it.
    args = ["-f", "json", "-q", "--ini", _devnull(config), "--skip", BANDIT_SKIPS]
    args += ["-x", _BANDIT_EXCLUDES]
    if not config.trust_repo_suppressions:
        args.append("--ignore-nosec")  # inline `# nosec` is the repository's own suppression
    args += ["-r", target_arg] if (target or root).is_dir() else [target_arg]
    stdout, err = _run("bandit", args, root, timeout, config)
    if err:
        return ScanResult("bandit", False, reason=err)
    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError as e:
        return ScanResult("bandit", False, reason=f"unparseable bandit output: {e}")
    findings = [
        {
            "tool": "bandit",
            "rule": item.get("test_id"),
            "message": item.get("issue_text") or "",
            "severity": item.get("issue_severity"),
            "confidence": item.get("issue_confidence"),
            "file": relative_posix(item.get("filename", ""), root),
            "line": item.get("line_number"),
            "url": item.get("more_info"),
        }
        for item in payload.get("results", [])
    ]
    return ScanResult("bandit", True, findings)


def semgrep_rulesets(root: Path) -> list[str]:
    """Registry rulesets for the repository's main languages (see SEMGREP_LANGUAGE_RULESETS)."""
    rulesets = [
        SEMGREP_LANGUAGE_RULESETS[language]
        for language, count in language_file_counts(root).items()
        if language in SEMGREP_LANGUAGE_RULESETS and count >= MIN_FILES_FOR_RULESET
    ]
    return list(dict.fromkeys(rulesets))[:MAX_LANGUAGE_RULESETS]


def run_semgrep(
    root: Path,
    target: Path | None = None,
    timeout: int = 120,
    rulesets: tuple[str, ...] | list[str] = (),
    config: Config | None = None,
) -> ScanResult:
    target_arg = _target_arg(root, target or root)
    configs = [f"--config={c}" for c in dict.fromkeys([SEMGREP_CONFIG, *rulesets])]
    stdout, err = _run(
        "semgrep",
        [
            "scan",
            *configs,
            "--json",
            "--quiet",
            "--metrics=off",
            "--disable-version-check",
            # The repository's .gitignore files don't choose the targets either:
            # semgrep then neither calls git nor reads them (its docs: tracked
            # files are scanned anyway, but nothing here should depend on that).
            "--no-git-ignore",
            # Inline `# nosemgrep` comments are the repository's own suppressions.
            *([] if config is not None and config.trust_repo_suppressions else ["--disable-nosem"]),
            f"--timeout={max(5, timeout // 4)}",
            target_arg,
        ],
        root,
        timeout,
        config,
    )
    if err:
        return ScanResult("semgrep", False, reason=err)
    try:
        payload = json.loads(stdout or "{}")
    except json.JSONDecodeError as e:
        return ScanResult("semgrep", False, reason=f"unparseable semgrep output: {e}")
    findings = [
        {
            "tool": "semgrep",
            "rule": item.get("check_id"),
            "message": (item.get("extra") or {}).get("message") or "",
            "severity": (item.get("extra") or {}).get("severity"),
            "file": relative_posix(item.get("path", ""), root),
            "line": (item.get("start") or {}).get("line"),
        }
        for item in payload.get("results", [])
    ]
    return ScanResult("semgrep", True, findings)


SCANNERS: dict[str, Callable[..., ScanResult]] = {
    "ruff": run_ruff,
    "bandit": run_bandit,
    "semgrep": run_semgrep,
}

# ---------------------------------------------------------- collectors ---


def collect_static_analysis(clone_path: str, config: Config) -> CollectorResult:
    """ruff over the clone (tests excluded, matching the code-size denominator)."""
    root = Path(clone_path)
    if not root.is_dir():
        return CollectorResult.skipped("static_analysis", "No local clone available")
    ruff = run_ruff(root, timeout=config.collector_timeout_seconds, config=config)
    if not ruff.available:
        logger.info(f"ruff skipped: {ruff.reason}")
        return CollectorResult(
            name="static_analysis",
            status=CollectorStatus.SKIPPED,
            data={"tool_status": {"ruff": f"skipped: {ruff.reason}"}},
            detail=f"ruff unavailable: {ruff.reason}",
        )
    return CollectorResult(
        name="static_analysis",
        status=CollectorStatus.OK,
        data={"findings": ruff.findings, "tool_status": {"ruff": "ok"}},
    )


def collect_security(clone_path: str, config: Config) -> CollectorResult:
    root = Path(clone_path)
    if not root.is_dir():
        return CollectorResult(
            name="security", status=CollectorStatus.SKIPPED, detail="No local clone available"
        )

    timeout = config.collector_timeout_seconds
    tool_status: dict[str, str] = {}
    findings: list[dict[str, Any]] = []
    rulesets = semgrep_rulesets(root) if config.enable_semgrep else []

    for enabled, tool, runner in (
        (config.enable_bandit, "bandit", run_bandit),
        (config.enable_semgrep, "semgrep", functools.partial(run_semgrep, rulesets=rulesets)),
    ):
        if not enabled:
            tool_status[tool] = "disabled by config"
            continue
        result = runner(root, timeout=timeout, config=config)
        if result.available:
            tool_status[tool] = "ok"
            findings.extend(result.findings)
        else:
            tool_status[tool] = f"skipped: {result.reason}"
            logger.info(f"{tool} skipped: {result.reason}")

    try:
        findings.extend(scan_secrets(root))
        tool_status["secret_scan"] = "ok"
    except Exception as e:  # the scanner must never take the collector down
        tool_status["secret_scan"] = f"error: {e}"
        logger.error(f"Secret scan failed: {e}")

    if not any(v == "ok" for v in tool_status.values()):
        return CollectorResult(
            name="security",
            status=CollectorStatus.SKIPPED,
            data={"tool_status": tool_status},
            detail="No security scanners were available",
        )
    return CollectorResult(
        name="security",
        status=CollectorStatus.OK,
        data={
            "findings": findings,
            "tool_status": tool_status,
            "semgrep_rulesets": [SEMGREP_CONFIG, *rulesets] if config.enable_semgrep else [],
        },
    )
