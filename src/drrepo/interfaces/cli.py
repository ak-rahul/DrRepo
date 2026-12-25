"""`drrepo` command-line interface.

    drrepo audit <url> [--ref R] [--format json,md,sarif] [--fail-under N] [--fail-on S] ...
    drrepo quick <url>                        fast deterministic audit (no LLM)
    drrepo diff  <url> <base> [head]          new, worse and fixed issues between commits
    drrepo             (no arguments, in a terminal)   the terminal UI; also `drrepo tui`
    drrepo org   <owner> [--limit 20]         audit an organization's repositories, write a leaderboard
    drrepo health      [--json]               connectivity of LLM provider, GitHub, OSV.dev
    drrepo doctor                             full local diagnostics
    drrepo open        [reports|data|logs]    show a DrRepo folder in the file manager
    drrepo eval        [--deep] [--update-baseline]   run the evaluation set vs. its baseline
    drrepo label       [reports/eval]          label agent findings for eval precision
    drrepo baseline    <url> [-o .drrepo.toml]         accept current findings as suppressions
    drrepo history     <repo>                 recorded scores of a repository
    drrepo config                             every setting, its value and where it came from
    drrepo keys set <key ...|all> [--default] save API keys to .env.local (hidden input)
    drrepo keys list | unset <key ...|all>    which keys are set and where; remove them
    drrepo keys import <file> [--move]        copy keys from another env file
    drrepo watch add|remove|list <repo>       repositories to re-audit
    drrepo watch run [--max-drop 5]           re-audit them; exit 3 when a score dropped

`drrepo <url>` is shorthand for `drrepo audit <url>`; `analyze` is an alias of `audit`.
A repository is a URL or `owner/repo`.

Exit codes: see EXIT_CODES (also printed by `drrepo --help`).
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from drrepo import paths
from drrepo.config import SUPPORTED_PROVIDERS, Config, resolve_env_file
from drrepo.errors import CloneFailedError, ConfigurationError
from drrepo.log import configure_logging, logger, register_secrets
from drrepo.report.exporters import FORMATS
from drrepo.report.suppressions import SuppressionError
from drrepo.report.synthesis import count_suffix, llm_notice
from drrepo.untrusted import one_line, sanitize
from drrepo.version import __version__

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_FAIL_UNDER = 0, 1, 2, 3
EXIT_CODES = """exit codes:
  0  success
  1  runtime error (also: nothing could be assessed, as for a private or
     misspelled repository; the repository could not be cloned for a gate;
     `org`: some repositories failed)
  2  usage or configuration error
  3  a gate failed: --fail-under or --fail-on (audit, quick), --fail-on-new,
     --max-score-drop or --fail-under (diff), a regression (eval)"""
SEVERITY_LEVELS = ("critical", "high", "medium", "low")
SUBCOMMANDS = {
    "audit",
    "analyze",
    "quick",
    "diff",
    "tui",
    "health",
    "doctor",
    "eval",
    "baseline",
    "org",
    "label",
    "history",
    "config",
    "keys",
    "watch",
    "open",
}


def _load_config(args: argparse.Namespace) -> Config:
    """The configuration for this command: env files and variables, then
    `--provider`/`--model`, which pick the LLM for this command only (nothing is saved)."""
    return _load_config_and_sources(args)[0]


def _load_config_and_sources(args: argparse.Namespace) -> tuple[Config, dict[str, str]]:
    """`_load_config`, plus which layer set each setting. Read once: loading the env
    files copies them into `os.environ`, so a second read would call them all
    "environment"."""
    config, sources = Config.from_env_with_sources(args.env_file or None)
    provider = getattr(args, "provider", None)
    model = getattr(args, "model", None)
    if provider:
        config = config.with_provider(provider, model or "")
    elif model:
        config = config.with_provider(config.model_provider, model)
    # Before any log line: key checks (`doctor`, `keys`) log without a service.
    register_secrets(config.secret_values())
    return config, sources


# ---------------------------------------------------------------- output ---


def _timing_line(timings: dict[str, Any]) -> str:
    """Total time, then the slowest collector and category (they run in parallel)."""
    parts = [f"{timings.get('total_seconds', 0):.0f}s"]
    for label, group in (("slowest collector", "collectors"), ("slowest category", "categories")):
        if stages := timings.get(group):
            name, seconds = max(stages.items(), key=lambda kv: kv[1])
            parts.append(f"{label} {one_line(name)} {seconds:.0f}s")
    return ", ".join(parts)


def print_summary(report: dict[str, Any], top: int = 10) -> None:
    from drrepo.report.synthesis import grade

    repo = report.get("repository", {})
    score = float(report.get("overall_score", 0))
    width = 78
    print("\n" + "=" * width)
    print(f" DrRepo report: {one_line(repo.get('full_name') or repo.get('name', 'Unknown'))}")
    print("=" * width)
    print(f" URL:      {one_line(repo.get('url', 'n/a'))}")
    if repo.get("commit_sha"):
        at = f" ({one_line(repo['ref'])})" if repo.get("ref") else ""
        print(f" Commit:   {repo['commit_sha'][:12]}{at}")
    print(f" Score:    {score:.1f}/100  (grade {grade(score)})")
    history = report.get("score_history")
    if history:
        delta = history["overall_score_delta"]
        since = history["previous_timestamp"][:10]
        if history.get("previous_commit_sha"):
            since += f" ({history['previous_commit_sha'][:12]})"
        print(f" Trend:    {delta:+.1f} since {since}")
    counts = report.get("issue_counts", {})
    print(" Issues:   " + ", ".join(f"{n} {sev}" for sev, n in counts.items()))
    if timings := report.get("timings"):
        print(f" Took:     {_timing_line(timings)}")
    if fixes := report.get("suggested_fixes"):
        print(f" Fixes:    {len(fixes)} suggested patch(es): see the Markdown or HTML report")
    if (usage := report.get("llm_usage")) and usage.get("used_tokens"):
        line = f"{usage['used_tokens']:,} of {usage.get('max_tokens', 0):,} tokens"
        if (cost := usage.get("estimated_cost_usd")) is not None:
            line += f" (~${cost:.4f})"
        if fallback := sum(
            n for label, n in (usage.get("by_label") or {}).items() if label.startswith("fallback:")
        ):
            line += f", {fallback:,} by the fallback provider"
        print(f" LLM:      {line}")
    if notice := llm_notice(report):
        print(f" {'Warning' if notice[1] else 'Note'}:  {one_line(notice[0], 300)}")

    print("\n Categories")
    for name, cs in report.get("category_scores", {}).items():
        shown = f"{cs['score']:5.1f}" if cs.get("assessed", True) else "  n/a"
        level = cs.get("investigation_depth", "shallow")
        depth = f" [{level}]" if level != "shallow" else ""
        print(f"   {name.replace('_', ' ').title():<18}{shown}{depth}")
        for note in cs.get("notes", []):
            print(f"      note: {one_line(note)}")

    deep = {
        n: cs
        for n, cs in report.get("category_scores", {}).items()
        if cs.get("investigation_trace")
    }
    if deep:
        print("\n How it investigated")
        for name, cs in deep.items():
            print(f"   {name.replace('_', ' ').title()}:")
            for call in cs["investigation_trace"]:
                print(f"     -> {one_line(call['tool'])}({json.dumps(call['tool_input'])[:90]})")

    issues = report.get("issues", [])
    print(f"\n Top issues ({min(top, len(issues))} of {len(issues)})")
    for i, issue in enumerate(issues[:top], 1):
        where = (
            f" ({one_line(issue['file'])}"
            + (f":{issue['line']}" if issue.get("line") else "")
            + ")"
            if issue.get("file")
            else ""
        )
        times = count_suffix(issue, mark="x")
        print(
            f"  {i:>2}. [{issue['severity'].upper():<8}] {one_line(issue['title'])}{times}{where}"
        )
        print(f"      -> {one_line(issue['recommendation'], 300)}")
    if not issues:
        print("   No issues found.")
    print("=" * width + "\n")


# -------------------------------------------------------------- commands ---


def _run_config(args: argparse.Namespace) -> Config:
    """Config for `audit`, `quick` and `diff`: the environment plus per-run flags; also
    configures logging and warns when there is no LLM."""
    config = _load_config(args)
    if getattr(args, "shallow", False):
        config = dataclasses.replace(config, enable_deep_investigation=False)
    if getattr(args, "scan_history", None) is not None:
        config = dataclasses.replace(config, scan_history_commits=args.scan_history)
    if getattr(args, "no_history", False):
        config = dataclasses.replace(config, enable_score_history=False)
    if args.suppressions:
        config = dataclasses.replace(config, suppressions_file=args.suppressions)
    if args.trust_repo_suppressions:
        config = dataclasses.replace(config, trust_repo_suppressions=True)
    if getattr(args, "fixes", False):
        config = dataclasses.replace(config, enable_suggested_fixes=True)
    configure_logging(
        config.log_level,
        log_file=_log_path(args, config),
        console_level="DEBUG" if args.verbose else "WARNING" if not args.quiet else "ERROR",
        fmt=config.log_format,
    )
    wants_llm = not getattr(args, "no_llm", False) and getattr(args, "deep", True)
    missing = config.validate_for_llm() if wants_llm else []
    if missing:
        print(
            f"warning: {', '.join(missing)} not set -- running without an LLM "
            "(deterministic findings only; no narratives or deep investigation).",
            file=sys.stderr,
        )
    return config


def _warn_llm(report: dict[str, Any], args: argparse.Namespace) -> None:
    """On stderr, when the summary isn't shown (--json, --quiet): the LLM failed or was
    off for a reason other than your asking. A missing key was warned of before the run."""
    notice = llm_notice(report)
    status = report.get("llm_status") or {}
    shown = not args.json and not args.quiet
    if notice and notice[1] and not shown and status.get("mode") != "off":
        print(f"warning: {one_line(notice[0], 300)}", file=sys.stderr)


def _parse_formats(raw: str, allowed: tuple[str, ...]) -> tuple[str, ...] | None:
    """Comma-separated formats, or None (after printing an error) if any is unknown."""
    formats = tuple(f.strip() for f in raw.split(",") if f.strip())
    unknown = set(formats) - set(allowed)
    if unknown:
        print(
            f"error: unknown format(s) {sorted(unknown)}; choose from {', '.join(allowed)}",
            file=sys.stderr,
        )
        return None
    return formats


def _log_path(args: argparse.Namespace, config: Config) -> Path | None:
    """`--log-file`, '' for none; unset, the folder's logs/ or the per-user log folder."""
    chosen = getattr(args, "log_file", None)
    if chosen is None:
        return paths.log_file(config.data_dir)
    return Path(chosen) if chosen else None


def _output_dir(args: argparse.Namespace, config: Config) -> Path:
    """`--output-dir`; unset, the reports folder (`reports/` here, or the per-user one)."""
    chosen = getattr(args, "output_dir", None)
    return Path(chosen) if chosen else paths.reports_dir(config.data_dir)


def _progress(args: argparse.Namespace) -> Any:
    def progress(message: str) -> None:
        if not args.quiet:
            print(f"  · {message}", file=sys.stderr)

    return progress


def cmd_analyze(args: argparse.Namespace) -> int:
    from drrepo.service import AnalysisService, clone_failure, save_report

    config = _run_config(args)
    formats = _parse_formats(args.format, FORMATS)
    if formats is None:
        return EXIT_USAGE
    progress = _progress(args)

    try:
        report = AnalysisService(config).analyze(
            args.repo_url,
            args.description,
            progress=progress,
            ref=args.ref,
            llm=not getattr(args, "no_llm", False),
        )
    except (ValueError, SuppressionError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except CloneFailedError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    if args.json:
        print(json.dumps(report, indent=2))
    elif not args.quiet:
        print_summary(report, top=args.top)
    _warn_llm(report, args)

    if args.open and "html" not in formats:
        formats = (*formats, "html")
    if formats:
        paths = save_report(report, _output_dir(args, config), formats)
        print("Reports written: " + ", ".join(str(p) for p in paths), file=sys.stderr)
        if args.open:
            _open_in_browser(next(p for p in paths if p.suffix == ".html"))

    gated = args.fail_under is not None or args.fail_on is not None
    if gated and (reason := clone_failure(report)):
        print(
            f"error: the repository could not be cloned ({reason}); nothing to gate on",
            file=sys.stderr,
        )
        return EXIT_ERROR
    reasons = []
    if args.fail_under is not None and report.get("overall_score", 0) < args.fail_under:
        reasons.append(
            f"Score {report.get('overall_score')} is below --fail-under {args.fail_under}"
        )
    if args.fail_on is not None and (count := issues_at_or_above(report, args.fail_on)):
        reasons.append(f"{count} issue(s) at {args.fail_on} or above (--fail-on {args.fail_on})")
    for reason in reasons:
        print(reason, file=sys.stderr)
    return EXIT_FAIL_UNDER if reasons else EXIT_OK


def issues_at_or_above(report: dict[str, Any], severity: str) -> int:
    """Unsuppressed issues at `severity` or worse (`report["issue_counts"]`)."""
    worst_first = SEVERITY_LEVELS[: SEVERITY_LEVELS.index(severity) + 1]
    counts = report.get("issue_counts") or {}
    return sum(int(counts.get(level, 0)) for level in worst_first)


def _open_in_browser(path: Path) -> None:
    import webbrowser

    if not webbrowser.open(path.resolve().as_uri()):
        print(f"Could not open a browser; the report is at {path}", file=sys.stderr)


def print_diff(diff: dict[str, Any], top: int = 10) -> None:
    base, head = diff["base"], diff["head"]

    def sha(side: dict[str, Any]) -> str:
        return (side.get("commit_sha") or "?")[:12]

    delta = diff.get("overall_delta")
    print(
        f"\n DrRepo diff: {one_line(diff['repository'].get('full_name'))}"
        f"  {sha(base)} -> {sha(head)}"
        f"  overall {base.get('overall_score')} -> {head.get('overall_score')}"
        + (f" ({delta:+.1f})" if delta else "")
    )
    for name, c in diff["category_deltas"].items():
        if c["delta"]:
            print(
                f"   {name.replace('_', ' ').title():<18}{c['base']} -> {c['head']} ({c['delta']:+.1f})"
            )
    for label, issues in (
        ("new", diff["new_issues"]),
        ("worse", [w["issue"] for w in diff["worsened_issues"]]),
        ("fixed", diff["fixed_issues"]),
    ):
        print(f"\n {label.capitalize()}: {len(issues)}")
        for issue in issues[:top]:
            where = f" ({one_line(issue['file'])})" if issue.get("file") else ""
            print(f"   [{issue['severity']}] {one_line(issue['title'])}{where}")


def cmd_diff(args: argparse.Namespace) -> int:
    from drrepo.report.diff import gate
    from drrepo.service import DIFF_FORMATS, AnalysisService, save_diff, save_report

    config = _run_config(args)
    formats = _parse_formats(args.format, DIFF_FORMATS)
    report_formats = _parse_formats(args.report_formats, FORMATS)
    if formats is None or report_formats is None:
        return EXIT_USAGE
    try:
        diff = AnalysisService(config).compare(
            args.repo_url,
            args.base,
            args.head,
            args.description,
            deep=args.deep,
            progress=_progress(args),
        )
    except (ValueError, SuppressionError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except CloneFailedError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    head_report = diff["head_report"]
    diff = {k: v for k, v in diff.items() if k != "head_report"}
    if args.json:
        print(json.dumps(diff, indent=2))
    elif not args.quiet:
        print_diff(diff, top=args.top)
    paths = save_diff(diff, _output_dir(args, config), formats) if formats else []
    if report_formats:
        paths += save_report(head_report, _output_dir(args, config), report_formats)
    if paths:
        print("Written: " + ", ".join(str(p) for p in paths), file=sys.stderr)

    reasons = gate(diff, args.fail_on_new, args.max_score_drop)
    if args.fail_under is not None and head_report.get("overall_score", 0) < args.fail_under:
        reasons.append(f"head score {head_report.get('overall_score')} is below {args.fail_under}")
    for reason in reasons:
        print(f"Gate: {reason}", file=sys.stderr)
    return EXIT_FAIL_UNDER if reasons else EXIT_OK


TUI_STARTING = "Starting DrRepo..."


def cmd_tui(args: argparse.Namespace) -> int:
    """The terminal UI. Logs go to the log file only: stderr lines would tear the screen."""
    # Loading Textual takes a second or two on a cold start: show a line meanwhile,
    # then blank it (plain text and \r, no escape codes) before the UI takes over.
    hint = sys.stdout.isatty()
    if hint:
        sys.stdout.write(TUI_STARTING)
        sys.stdout.flush()
    from drrepo.interfaces.tui import run

    # Which layer set each setting, so the UI can warn when a value it saves will
    # lose to a real environment variable at the next start.
    config, sources = _load_config_and_sources(args)
    configure_logging(
        config.log_level, log_file=_log_path(args, config), console=False, fmt=config.log_format
    )
    if hint:
        sys.stdout.write("\r" + " " * len(TUI_STARTING) + "\r")
        sys.stdout.flush()
    return run(config, theme=args.theme, env_file=args.env_file, sources=sources)


def cmd_health(args: argparse.Namespace) -> int:
    from drrepo.interfaces.health import check_all

    status = check_all(_load_config(args))
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(f"DrRepo {status['version']} — overall: {status['status'].upper()}")
        for name, c in status["components"].items():
            latency = f" {c['latency_ms']}ms" if c.get("latency_ms") is not None else ""
            detail = f" — {c['detail']}" if c.get("detail") else ""
            print(f"  {name:<16} {c['status']:<15}{latency}{detail}")
    return EXIT_OK if status["status"] != "unhealthy" else EXIT_ERROR


# Providers whose LangChain package is an optional extra: (module, extra name).
_PROVIDER_EXTRAS = {
    "anthropic": ("langchain_anthropic", "anthropic"),
    "ollama": ("langchain_ollama", "ollama"),
}


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True

    def line(passed: bool | None, label: str, detail: str = "") -> None:
        nonlocal ok
        tag = {True: " OK ", False: "FAIL", None: "WARN"}[passed]
        ok = ok and passed is not False
        print(f"[{tag}] {label}" + (f": {detail}" if detail else ""))

    print(f"DrRepo {__version__} doctor\n")
    line(sys.version_info >= (3, 11), "Python", sys.version.split()[0])
    line(
        shutil.which("git") is not None,
        "git",
        shutil.which("git") or "not on PATH (required for cloning)",
    )
    from drrepo.agents.prompts import InstructionsError, validate_all

    try:
        validate_all()
        line(True, "agent instructions")
    except InstructionsError as e:
        line(False, "agent instructions", str(e))

    for module in (
        "langchain",
        "langchain_groq",
        "langchain_openai",
        "github",
        "httpx",
        "lizard",
    ):
        try:
            importlib.import_module(module)
            line(True, f"import {module}")
        except ImportError as e:
            line(False, f"import {module}", str(e))

    try:
        config = _load_config(args)
        missing = config.validate_for_llm()
        line(
            None if missing else True,
            "configuration",
            f"missing {missing}"
            if missing
            else f"{config.model_provider}: "
            + ", ".join(f"{role}={model}" for role, model in config.models_by_role().items()),
        )
        line(
            True if config.github_token else None,
            "GH_TOKEN",
            "set" if config.github_token else "not set (60 GitHub API requests/hour)",
        )
        if config.openai_base_url and config.model_provider == "openai":
            line(True, "OpenAI-compatible endpoint", config.openai_base_url)
        if extra := _PROVIDER_EXTRAS.get(config.model_provider):
            module, name = extra
            try:
                importlib.import_module(module)
                line(True, f"import {module}")
            except ImportError:
                line(False, f"import {module}", f"uv sync --extra {name} (the {name} provider)")
        _doctor_token_budget(line, config)
    except ConfigurationError as e:
        line(False, "configuration", str(e))
        config = None

    _doctor_scanners(line, config)

    # Checked without creating anything: a run creates these when it needs them.
    data_dir = config.data_dir if config is not None else ""
    for label, dir_path in (
        ("reports folder", paths.reports_dir(data_dir)),
        ("data folder", paths.state_dir(data_dir)),
        ("log folder", paths.log_file(data_dir).parent),
    ):
        if dir_path.is_dir():
            line(os.access(dir_path, os.W_OK), f"{label} writable", str(dir_path.absolute()))
        else:
            parent = next((p for p in dir_path.absolute().parents if p.is_dir()), Path.cwd())
            line(
                os.access(parent, os.W_OK),
                f"{label} writable",
                f"{dir_path.absolute()} (created on first use)",
            )
    if config is not None:
        _doctor_store(line, config)

    if config is not None and not args.offline:
        from drrepo.interfaces.health import check_all

        for name, c in check_all(config)["components"].items():
            passed = {"up": True, "degraded": None, "not_configured": None}.get(c["status"], False)
            line(passed, f"connectivity: {name}", c.get("detail") or c["status"])

    print(
        "\nAll checks passed."
        if ok
        else "\nSome checks failed -- see docs/usage.md (Troubleshooting)."
    )
    return EXIT_OK if ok else EXIT_ERROR


def cmd_open(args: argparse.Namespace) -> int:
    """Print a DrRepo folder and show it in the file manager."""
    config = _load_config(args)
    path = paths.folder(args.folder, config.data_dir)
    print(path.absolute())
    if args.print_only:
        return EXIT_OK
    if not paths.open_folder(path):
        print("Could not start a file manager; the folder is above.", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


def cmd_history(args: argparse.Namespace) -> int:
    """A repository's recorded runs, oldest first."""
    from drrepo.models import RepoRef
    from drrepo.report.store import open_store

    try:
        repo = RepoRef.parse(args.repo)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    runs = open_store(_load_config(args)).runs(repo.html_url)[-args.limit :]
    if args.json:
        print(json.dumps(runs, indent=2))
        return EXIT_OK
    if not runs:
        print(f"No recorded runs for {repo.full_name}.")
        return EXIT_OK
    categories = list(dict.fromkeys(c for r in runs for c in r.get("category_scores") or {}))
    heads = [c.replace("_", " ").title()[:13] for c in categories]
    print(
        f"{'When (UTC)':<17} {'Commit':<12} {'Overall':>7}  " + "  ".join(f"{h:>13}" for h in heads)
    )
    for run in runs:
        scores = run.get("category_scores") or {}
        cells = [
            f"{scores[c]:>13.1f}" if isinstance(scores.get(c), int | float) else f"{'n/a':>13}"
            for c in categories
        ]
        overall = run.get("overall_score")
        print(
            f"{str(run.get('timestamp', ''))[:16].replace('T', ' '):<17} "
            f"{(run.get('commit_sha') or '?')[:12]:<12} "
            f"{overall if overall is not None else 'n/a':>7}  " + "  ".join(cells)
        )
    return EXIT_OK


def cmd_config(args: argparse.Namespace) -> int:
    """Every setting with its value and the layer that set it; secrets are masked."""
    from drrepo.config import SECRET_VARIABLES

    config, sources = Config.from_env_with_sources(args.env_file or None)
    rows = []
    for field in dataclasses.fields(config):
        value = getattr(config, field.name)
        setting = field.name.upper()
        if field.name in SECRET_VARIABLES:
            setting = "/".join(SECRET_VARIABLES[field.name])
            value = "***" if value else ""
        elif isinstance(value, tuple):
            value = ",".join(value)
        rows.append({"setting": setting, "value": value, "source": sources[field.name]})
    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    width = max(len(r["setting"]) for r in rows)
    for row in rows:
        print(f"{row['setting']:<{width}}  {row['value']!s:<30}  {row['source']}")
    return EXIT_OK


def _read_secret(prompt: str) -> str:
    """A key typed with hidden input, or one line piped in (from a password manager)."""
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass(prompt)
    return sys.stdin.readline()


def _git_would_commit(path: Path) -> bool:
    """True if `path` is in a git work tree and not ignored. A safe answer (False)
    when git is missing, slow or the folder isn't a repository."""
    git = shutil.which("git")
    if git is None:
        return False
    try:
        result = subprocess.run(
            [git, "-c", "core.fsmonitor=false", "check-ignore", "-q", path.name],
            cwd=path.parent,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 1  # 0 ignored, 128 not a repository


def _import_keys(args: argparse.Namespace) -> int:
    """`drrepo keys import SOURCE`: copy SOURCE's API keys to the per-user file, read
    in every folder (or to the OS keyring), and with --move remove them from SOURCE."""
    from drrepo.config import local_env_file, user_env_file
    from drrepo.interfaces import keys

    source = Path(args.source)
    dest = local_env_file(user_env_file())
    if not source.is_file():
        print(f"error: no such file: {source}", file=sys.stderr)
        return EXIT_USAGE
    if source.absolute() in {dest.absolute(), user_env_file().absolute()}:
        print(f"error: {source} is the per-user file already", file=sys.stderr)
        return EXIT_USAGE
    found, skipped = keys.read_keys(source)
    for name in skipped:
        print(f"warning: {name} in {source} isn't a valid key; skipped", file=sys.stderr)
    if not found:
        print(f"no API keys in {source}")
        return EXIT_OK
    if args.keyring:
        # Every key goes to the keyring and USE_KEYRING is on before any file copy is
        # removed: a refusal part way through must not leave keys in neither place.
        saved: list[tuple[str, str, str]] = []
        for target, key in found.items():
            try:
                saved.append((target, keys.write_keyring(target, key), key))
            except ConfigurationError:
                raise
            except Exception as e:
                print(
                    f"error: the OS keyring refused {keys.variable(target)} ({type(e).__name__});"
                    f" {dest} is unchanged",
                    file=sys.stderr,
                )
                return EXIT_ERROR
        keys.set_value(dest, "USE_KEYRING", "true")
        for target, name, key in saved:
            keys.remove_key(dest, target)  # a copy in the file would win over the keyring
            print(f"{name} ({keys.mask(key)}) saved to the OS keyring")
        print(f"USE_KEYRING=true in {dest}")
    else:
        for target, key in found.items():
            name = keys.write_key(dest, target, key)
            print(f"{name} ({keys.mask(key)}) saved to {dest}")
    if args.move:
        for target in found:
            keys.remove_key(source, target)
        print(f"removed them from {source}")
    else:
        print(
            f"note: the copies in {source} still win in its folder; "
            "`--move` removes them so there is one copy"
        )
    return EXIT_OK


def cmd_keys(args: argparse.Namespace) -> int:
    """`drrepo keys set|list|unset|import`: API keys in the `.env.local` beside --env-file."""
    from drrepo.config import local_env_file
    from drrepo.interfaces import keys

    if not args.env_file:
        print("error: drrepo keys needs an --env-file (keys go to its .env.local)", file=sys.stderr)
        return EXIT_USAGE
    local = local_env_file(args.env_file)
    config, sources = Config.from_env_with_sources(args.env_file)

    if args.keys_command == "import":
        return _import_keys(args)
    if args.keys_command == "list":
        print(f"provider: {config.model_provider}  (keys file: {local})")
        for target, field_name in keys.KEY_TARGETS.items():
            value = getattr(config, field_name)
            shown = keys.mask(value) if value else "not set"
            name = "/".join(keys.variables(target))
            print(f"  {target:<11} {name:<22} {shown:<16} {sources[field_name]}")
        return EXIT_OK

    try:
        targets = keys.expand_targets(args.targets)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    if args.keys_command == "unset":
        for target in targets:
            _unset_key(args, config, sources, local, target)
        return EXIT_OK
    if args.default and (len(targets) > 1 or targets[0] == "github"):
        print("error: --default takes one LLM provider", file=sys.stderr)
        return EXIT_USAGE
    many = len(targets) > 1
    if many and sys.stdin.isatty():
        print(f"{len(targets)} keys: paste each at its prompt (hidden), or press Enter to skip it")
    code, wrote = EXIT_OK, False
    for target in targets:
        raw = _read_secret(f"{keys.variable(target)}{' (Enter skips)' if many else ''}: ")
        if many and not raw.strip():
            print(f"{keys.variable(target)}: skipped")
            continue
        result = _set_key(args, config, sources, local, target, raw)
        wrote = wrote or result != EXIT_USAGE
        if code == EXIT_OK:
            code = result
    if wrote and not args.keyring and _git_would_commit(local):
        print(f"warning: git does not ignore {local}: add it to .gitignore", file=sys.stderr)
    return code


def _unset_key(
    args: argparse.Namespace, config: Config, sources: dict[str, str], local: Path, target: str
) -> None:
    """`drrepo keys unset`, for one target: from `local` (and the OS keyring), with a
    warning for each place that still sets it."""
    from drrepo.config import local_env_file, user_env_file
    from drrepo.interfaces import keys

    field_name = keys.KEY_TARGETS[target]
    removed = keys.remove_key(local, target)
    print(f"removed {', '.join(removed)} from {local}" if removed else f"{target}: not in {local}")
    if config.use_keyring or args.keyring:
        try:
            gone = keys.remove_keyring(target)
        except Exception as e:  # no backend: say so, the file part is done
            print(f"warning: OS keyring not changed ({type(e).__name__})", file=sys.stderr)
        else:
            print(
                f"removed {', '.join(gone)} from the OS keyring"
                if gone
                else f"{target}: not in the OS keyring"
            )
    user = user_env_file()
    others = [Path(args.env_file), local_env_file(user), user]
    for path, names in keys.still_set(
        target, [p for p in others if p.absolute() != local.absolute()]
    ):
        every = ", read in every folder" if path.parent.absolute() == user.parent.absolute() else ""
        print(f"warning: still set in {path}{every}: {', '.join(names)}", file=sys.stderr)
    if sources[field_name] == "environment":
        print(
            f"warning: {target} is still set as an environment variable, which wins",
            file=sys.stderr,
        )


def _set_key(
    args: argparse.Namespace,
    config: Config,
    sources: dict[str, str],
    local: Path,
    target: str,
    raw: str,
) -> int:
    """`drrepo keys set`, for one target and the text typed for it: saved, then checked."""
    from drrepo.interfaces import keys

    field_name = keys.KEY_TARGETS[target]
    try:
        key, warning = keys.validate_key(target, raw)
    except keys.InvalidKeyError as e:
        print(f"error: {keys.variable(target)}: {e}", file=sys.stderr)
        return EXIT_USAGE
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    if args.keyring:
        try:
            name = keys.write_keyring(target, key)
        except ConfigurationError:
            raise
        except Exception as e:
            print(
                f"error: the OS keyring refused the key ({type(e).__name__}: {e})", file=sys.stderr
            )
            return EXIT_ERROR
        keys.remove_key(local, target)  # a copy in the file would win over the keyring
        keys.set_value(local, "USE_KEYRING", "true")
        print(f"{name} saved to the OS keyring ({keys.mask(key)}); USE_KEYRING=true in {local}")
        if set(keys.variables(target)) & keys.file_keys(Path(args.env_file)):
            print(
                f"warning: {args.env_file} also sets it, which wins over the keyring",
                file=sys.stderr,
            )
    else:
        name = keys.write_key(local, target, key)
        print(f"{name} saved to {local} ({keys.mask(key)})")
    if args.default:
        keys.set_value(local, "MODEL_PROVIDER", target)
        print(f"MODEL_PROVIDER={target} saved to {local}")
        if target != config.model_provider and (
            blanked := keys.clear_provider_models(local, Path(args.env_file))
        ):
            print(f"cleared {', '.join(blanked)} (they named {config.model_provider} models)")
        if sources["model_provider"] == "environment":
            print(
                "warning: MODEL_PROVIDER is also an environment variable, which wins",
                file=sys.stderr,
            )
    if sources[field_name] == "environment":
        print(
            f"warning: {name} is also set as an environment variable, which wins over the file",
            file=sys.stderr,
        )
    if args.no_check:
        return EXIT_OK
    saved: dict[str, Any] = {field_name: key}
    from drrepo.interfaces.health import check_key

    usable, status = check_key(dataclasses.replace(config, **saved), target)
    print(f"check {target}: {status}")
    return EXIT_OK if usable else EXIT_ERROR


_INSTALL_HINT = {"semgrep": "; install with `uv tool install semgrep` (Linux/macOS)"}


def _doctor_scanners(line: Callable[..., None], config: Config | None) -> None:
    """Every tool in the report's provenance, where the run will use it."""
    from drrepo.recon import limits
    from drrepo.report.provenance import TOOLS, tool_version

    scanners = [tool for tool in TOOLS if tool != "git"]
    if config is None or config.scanner_isolation != "container":
        from drrepo.recon.scanners import find_executable

        for tool in scanners:
            path = find_executable(tool)
            not_found = "not found (that signal will be skipped)" + _INSTALL_HINT.get(tool, "")
            line(True if path else None, tool, path or not_found)
        if sys.platform.startswith("linux"):
            prlimit = limits._prlimit()
            line(
                True if prlimit else None,
                "prlimit",
                prlimit or "not found (scanners run without resource caps)",
            )
        return
    runtime, image = config.scanner_container_runtime, config.scanner_image
    try:
        path = limits.container_runtime(runtime, image)
    except limits.SandboxUnavailable as e:
        line(False, "scanner container", str(e))
        return
    line(True, "scanner container", f"{path}, image {image}")
    smoke = limits.sandboxed(["ruff", "--version"], config, root=None, cwd=None)
    try:
        ran = subprocess.run(
            smoke.argv,
            capture_output=True,
            text=True,
            timeout=120,
            env=smoke.env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        passed, detail = ran.returncode == 0, (ran.stdout or ran.stderr).strip()[:200]
    except (OSError, subprocess.TimeoutExpired) as e:
        passed, detail = False, str(e)
    line(passed, "scanner container: offline smoke run", detail)
    for tool in scanners:
        version = tool_version(tool, config)
        line(True if version else None, f"{tool} (in image)", version or "not found in the image")


def _doctor_token_budget(line: Callable[..., None], config: Config) -> None:
    """The per-run budget and, with LLM_DAILY_TOKEN_LIMIT, the last 24 hours' usage."""
    from drrepo.usage import DailyLedger, ledger_path

    if not config.enable_llm_budget_tracking:
        line(None, "token budget", "tracking off: runs have no token cap")
        return
    mode = "enforced" if config.enforce_llm_token_budget else "plan sizing only"
    line(True, "token budget", f"{config.llm_token_budget_per_run:,} per run ({mode})")
    limit = config.llm_daily_token_limit
    if limit:
        used = DailyLedger(ledger_path(config)).used(config.model_provider)
        line(
            True if used < limit else None,
            "daily token limit",
            f"{used:,} of {limit:,} used in the last 24 hours ({config.model_provider})",
        )


def _doctor_store(line: Callable[..., None], config: Config) -> None:
    from drrepo.report.store import store_path

    path = store_path(config)
    label = f"store ({config.store_backend})"
    if not path.exists():
        line(True, label, f"{path} (created on the first run)")
    else:
        line(os.access(path, os.R_OK | os.W_OK), label, str(path))


def cmd_org(args: argparse.Namespace) -> int:
    """Audit an organization's (or user's) public repositories and write a leaderboard."""
    from drrepo.batch import (
        GITHUB_OWNER_RE,
        RepositoryListError,
        aggregate_sarif,
        leaderboard,
        leaderboard_markdown,
        list_repositories,
        run_batch,
    )
    from drrepo.report.suppressions import load_file as load_suppression_file
    from drrepo.service import AnalysisService, save_report

    if not GITHUB_OWNER_RE.match(args.owner):  # it names the output files too
        print(
            f"error: not a GitHub user or organization name: {one_line(args.owner, 80)!r}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    config = _load_config(args)
    if args.no_history:
        config = dataclasses.replace(config, enable_score_history=False)
    report_formats = _parse_formats(args.report_formats, FORMATS)
    if report_formats is None:
        return EXIT_USAGE
    if args.suppressions:
        try:  # checked once here, not failing every repository later
            load_suppression_file(Path(args.suppressions))
        except SuppressionError as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_USAGE
        config = dataclasses.replace(config, suppressions_file=args.suppressions)
    configure_logging(
        config.log_level,
        log_file=_log_path(args, config),
        console_level="WARNING",
        fmt=config.log_format,
    )
    try:
        urls = list_repositories(
            args.owner,
            config,
            limit=args.limit,
            include_forks=args.include_forks,
            include_archived=args.include_archived,
        )
    except RepositoryListError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    if not urls:
        print(f"{args.owner} has no public repositories to audit", file=sys.stderr)
        return EXIT_OK
    print(f"Auditing {len(urls)} repositories of {args.owner}", file=sys.stderr)
    results = run_batch(
        AnalysisService(config),
        urls,
        workers=args.workers,
        deep=args.deep,
        progress=_progress(args),
    )
    rows = leaderboard(results)
    output = _output_dir(args, config)
    output.mkdir(parents=True, exist_ok=True)
    stem = output / f"{args.owner}_leaderboard"
    markdown = leaderboard_markdown(args.owner, rows)
    stem.with_suffix(".md").write_text(markdown, encoding="utf-8")
    stem.with_suffix(".json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    reports = [r.report for r in results if r.report]
    if reports:
        (output / f"{args.owner}.sarif").write_text(aggregate_sarif(reports), encoding="utf-8")
    if report_formats:
        for report in reports:
            save_report(report, output / args.owner, report_formats)
        print(f"Reports written to {output / args.owner}", file=sys.stderr)
    if not args.quiet:
        print(markdown)
    print(f"Leaderboard written: {stem.with_suffix('.md')}", file=sys.stderr)
    failed = [r for r in results if r.report is None]
    for result in failed:
        print(f"failed: {result.url}: {one_line(result.error)}", file=sys.stderr)
    return EXIT_ERROR if failed else EXIT_OK


def cmd_watch(args: argparse.Namespace) -> int:
    """`drrepo watch add|remove|list|run`: re-audit saved repositories, flag score drops."""
    from drrepo import watch

    config = _load_config(args)
    path = watch.watch_path(config)
    if args.watch_command == "add":
        try:
            added = watch.add(path, args.repos)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_USAGE
        for name in added:
            print(f"watching {one_line(name)}")
        if not added:
            print("already watched")
        return EXIT_OK
    if args.watch_command == "remove":
        removed = watch.remove(path, args.repos)
        print("\n".join(f"removed {one_line(n)}" for n in removed) or "not watched")
        return EXIT_OK
    names = watch.load(path)
    if args.watch_command == "list":
        print("\n".join(one_line(n) for n in names) or f"nothing watched ({path})")
        return EXIT_OK

    if not names:
        print("nothing watched: add one with `drrepo watch add <repo>`", file=sys.stderr)
        return EXIT_OK
    if not config.enable_score_history:
        print(
            "warning: ENABLE_SCORE_HISTORY is off, so no run has a previous score to compare",
            file=sys.stderr,
        )
    configure_logging(
        config.log_level,
        log_file=_log_path(args, config),
        console_level="WARNING",
        fmt=config.log_format,
    )
    from drrepo.batch import run_batch
    from drrepo.service import AnalysisService

    print(f"Auditing {len(names)} watched repositories", file=sys.stderr)
    results = run_batch(
        AnalysisService(config),
        names,
        workers=args.workers,
        deep=args.deep,
        llm=args.llm or args.deep,
        progress=_progress(args),
    )
    rows = watch.check(names, results, args.max_drop)
    if args.json:
        print(json.dumps([row.to_dict() for row in rows], indent=2))
    else:
        for row in rows:
            if row.error:
                print(f"  FAILED  {one_line(row.repo, 60)}: {one_line(row.error, 120)}")
                continue
            change = f"{row.delta:+.1f}" if row.delta is not None else "first run"
            worst = f", {row.worst_category} {row.worst_delta:+.1f}" if row.worst_category else ""
            flag = "  DROP  " if row.dropped else "        "
            print(f"{flag}{one_line(row.repo, 60):<60} {row.score:5.1f} ({change}{worst})")
    if any(row.dropped for row in rows):
        print(f"score dropped by {args.max_drop:g} or more", file=sys.stderr)
        return EXIT_FAIL_UNDER
    return EXIT_ERROR if any(row.error for row in rows) else EXIT_OK


def cmd_baseline(args: argparse.Namespace) -> int:
    """Analyze (deterministically) and write every current finding as a suppression."""
    from datetime import UTC, datetime, timedelta

    from drrepo.report.suppressions import baseline_toml
    from drrepo.service import AnalysisService

    config = dataclasses.replace(
        _load_config(args), enable_deep_investigation=False, enable_score_history=False
    )
    configure_logging(
        config.log_level,
        log_file=_log_path(args, config),
        console_level="WARNING",
        fmt=config.log_format,
    )
    output = Path(args.output)
    if output.exists() and not args.force:
        print(f"error: {output} exists; pass --force to overwrite it", file=sys.stderr)
        return EXIT_USAGE
    try:
        report = AnalysisService(config).analyze(
            args.repo_url, ref=args.ref, record_history=False, suppressions=[]
        )
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except CloneFailedError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    today = datetime.now(UTC).date()
    expires = today + timedelta(days=args.expires_days) if args.expires_days else None
    issues = report.get("issues", [])
    output.write_text(
        baseline_toml(issues, reason=f"baseline {today.isoformat()}", expires=expires),
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"Wrote {output} accepting {len(issues)} current finding(s). Replace the generic "
        "reasons with real justifications, then pass it with --suppressions (or commit it "
        "and set TRUST_REPO_SUPPRESSIONS=true for your own repository).",
        file=sys.stderr,
    )
    return EXIT_OK


def cmd_eval(args: argparse.Namespace) -> int:
    from drrepo.evaluation import (
        compare,
        load_cases,
        load_labels,
        read_baseline,
        render_markdown,
        run_cases,
        save_reports,
        write_baseline,
    )
    from drrepo.service import AnalysisService

    config = dataclasses.replace(
        _load_config(args),
        enable_deep_investigation=args.deep,
        enable_score_history=False,
    )
    configure_logging(
        config.log_level,
        log_file=_log_path(args, config),
        console_level="WARNING",
        fmt=config.log_format,
    )
    try:
        cases = load_cases(Path(args.manifest))
        labels = load_labels(Path(args.labels))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    if args.case:
        unknown = set(args.case) - {c.name for c in cases}
        if unknown:
            print(f"error: unknown case(s): {sorted(unknown)}", file=sys.stderr)
            return EXIT_USAGE
        cases = [c for c in cases if c.name in args.case]
    baseline_path = Path(args.baseline or f"evals/baseline{'-deep' if args.deep else ''}.json")

    service = AnalysisService(config)
    reports: dict[str, dict[str, Any]] = {}

    def analyze(case: Any) -> dict[str, Any]:
        report = service.analyze(case.url, ref=case.ref, deep=args.deep, record_history=False)
        reports[case.name] = report
        return report

    results = run_cases(
        analyze, cases, progress=lambda message: print(f"  · {message}", file=sys.stderr)
    )
    if args.reports_dir:
        save_reports(Path(args.reports_dir), reports)
    if args.update_baseline:
        try:
            write_baseline(baseline_path, results)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_ERROR
        print(f"Baseline written: {baseline_path} ({len(results)} cases)", file=sys.stderr)
        return EXIT_OK

    comparison = compare(results, read_baseline(baseline_path), labels, args.tolerance)
    markdown = render_markdown(comparison, results, args.tolerance)
    print(markdown)
    if args.output:
        Path(args.output).write_text(markdown, encoding="utf-8")
    return EXIT_FAIL_UNDER if comparison.regressed else EXIT_OK


def cmd_label(args: argparse.Namespace) -> int:
    """Walk through unlabeled agent findings and record your verdicts in labels.toml."""
    from drrepo.evaluation import (
        load_labels,
        load_reports,
        permalink,
        unlabeled_agent_findings,
        write_labels,
    )
    from drrepo.interfaces.ui_data import evidence_steps

    labels_path = Path(args.labels)
    try:
        labels = load_labels(labels_path) if labels_path.exists() else {}
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE
    reports = load_reports(Path(args.reports))
    if not reports:
        print(
            f"No reports in {args.reports}. Run `drrepo eval --deep` first: it saves them there.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    tasks = unlabeled_agent_findings(reports, labels)
    if not tasks:
        print("Every agent finding in these reports is labeled.")
        return EXIT_OK
    print(f"{len(tasks)} unlabeled agent finding(s). Check the cited code, then answer:")
    print("  t = true positive   f = false positive   s = skip   q = quit\n")
    done = 0
    for number, task in enumerate(tasks, 1):
        issue = task.issue
        # Report text is untrusted: one_line strips terminal escapes and control characters.
        print(
            f"[{number}/{len(tasks)}] {one_line(task.case)}: "
            f"[{one_line(issue.get('severity'))}] {one_line(issue['title'])}"
        )
        if link := permalink(task.report, issue):
            print(f"  {link}")
        print(f"  {one_line(issue.get('description', ''), 2000)}")
        for step in evidence_steps(issue, task.report)[:2]:
            print(f"  -- {step['tool']} {json.dumps(step['tool_input'])[:120]}")
            for line in str(step["observation"]).splitlines()[:12]:
                print(f"     {sanitize(line, 300)}")  # keeps the code's indentation
        while True:
            try:
                answer = input("  verdict [t/f/s/q]: ").strip().lower()
            except EOFError:
                answer = "q"
            if answer in ("t", "f", "s", "q"):
                break
        if answer == "q":
            break
        if answer in ("t", "f"):
            labels[task.key] = "true_positive" if answer == "t" else "false_positive"
            write_labels(labels_path, labels)  # saved after every answer
            done += 1
        print()
    print(f"{done} label(s) written to {labels_path}.")
    return EXIT_OK


# ---------------------------------------------------------------- parser ---


def _count(minimum: int) -> Callable[[str], int]:
    """An argparse type: a whole number of at least `minimum`."""

    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be {minimum} or more, not {value}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drrepo",
        description="Agentic health check for public GitHub repositories.",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"drrepo {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--env-file",
        default=".env",
        help=(
            "dotenv file to load (default: .env, or the per-user one when the current"
            " folder has no .env or .env.local); a sibling .env.local is loaded first and wins"
        ),
    )
    common.add_argument(
        "--log-file",
        default=None,
        help="log file path ('' to disable; default: logs/app.log here, or the per-user log folder)",
    )
    common.add_argument(
        "--provider",
        choices=SUPPORTED_PROVIDERS,
        help="LLM provider for this command only (overrides MODEL_PROVIDER; nothing is saved)",
    )
    common.add_argument(
        "--model", help="model for this command only (overrides MODEL_NAME; nothing is saved)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def audit_arguments(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "repo_url",
            help="a GitHub, GitLab or Bitbucket URL, owner/repo (GitHub), or a local git folder",
        )
        p.add_argument(
            "-d", "--description", default="", help="context/focus for the investigators"
        )
        p.add_argument(
            "--ref", help="branch, tag, or full commit SHA to analyze (default: the default branch)"
        )
        p.add_argument("--suppressions", help="suppression file (.drrepo.toml format) to apply")
        p.add_argument(
            "--trust-repo-suppressions",
            action="store_true",
            help="also honor the analyzed repository's own .drrepo.toml (use for your own repo)",
        )
        p.add_argument(
            "--format",
            default="json,md,sarif",
            help=f"comma-separated report formats ({', '.join(FORMATS)}); '' for none",
        )
        p.add_argument(
            "-o",
            "--output-dir",
            default=None,
            help="where to write reports (default: reports/ here, or the per-user reports"
            " folder: `drrepo open`)",
        )
        p.add_argument("--json", action="store_true", help="print the full JSON report to stdout")
        p.add_argument("--top", type=_count(0), default=10, help="issues to list in the summary")
        p.add_argument(
            "--fail-under", type=float, help="exit 3 if the overall score is below this (for CI)"
        )
        p.add_argument(
            "--fail-on",
            choices=SEVERITY_LEVELS,
            help="exit 3 if any unsuppressed issue is at this severity or above (for CI)",
        )
        p.add_argument(
            "--open", action="store_true", help="write the HTML report and open it in a browser"
        )
        p.add_argument(
            "--no-history", action="store_true", help="don't record or compare score history"
        )
        p.add_argument(
            "--scan-history",
            type=_count(0),
            metavar="N",
            help="also scan the lines the last N commits added for secrets (clones N+1 commits)",
        )
        p.add_argument("-q", "--quiet", action="store_true", help="no progress or summary output")
        p.add_argument("-v", "--verbose", action="store_true", help="print debug logs to stderr")

    p = sub.add_parser("audit", aliases=["analyze"], parents=[common], help="audit a repository")
    audit_arguments(p)
    p.add_argument(
        "--shallow",
        action="store_true",
        help="skip deep investigations (LLM summaries and the rubric still run)",
    )
    p.add_argument(
        "--fixes",
        action="store_true",
        help="also propose a patch for the top findings (checked, never applied; costs tokens)",
    )
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser(
        "quick", parents=[common], help="fast deterministic audit: no LLM calls at all"
    )
    audit_arguments(p)
    p.set_defaults(func=cmd_analyze, shallow=True, no_llm=True)

    p = sub.add_parser(
        "diff", parents=[common], help="what changed between two commits (new, worse, fixed)"
    )
    p.add_argument(
        "repo_url",
        help="a GitHub, GitLab or Bitbucket URL, owner/repo (GitHub), or a local git folder",
    )
    p.add_argument("base", help="branch, tag, or full SHA to compare against, e.g. main")
    p.add_argument(
        "head", nargs="?", help="branch, tag, or full SHA with the change (default: default branch)"
    )
    p.add_argument("-d", "--description", default="", help="context/focus for the investigators")
    p.add_argument(
        "--deep",
        action="store_true",
        help="re-analyze the head with tool-calling investigations, only in categories that got worse",
    )
    p.add_argument("--suppressions", help="suppression file (.drrepo.toml format) to apply")
    p.add_argument(
        "--trust-repo-suppressions",
        action="store_true",
        help="also honor each commit's own .drrepo.toml (use for your own repo)",
    )
    p.add_argument("--format", default="json,md", help="diff formats (json, md); '' for none")
    p.add_argument(
        "--report-formats",
        default="",
        help=f"also write the head commit's report ({', '.join(FORMATS)})",
    )
    p.add_argument("-o", "--output-dir", help="where to write files (default: the reports folder)")
    p.add_argument("--json", action="store_true", help="print the diff JSON to stdout")
    p.add_argument("--top", type=_count(0), default=10, help="issues to list per section")
    p.add_argument(
        "--fail-on-new",
        choices=SEVERITY_LEVELS,
        help="exit 3 if a new or worsened issue is at this severity or above",
    )
    p.add_argument(
        "--max-score-drop", type=float, help="exit 3 if the overall score falls by more than this"
    )
    p.add_argument("--fail-under", type=float, help="exit 3 if the head score is below this")
    p.add_argument("-q", "--quiet", action="store_true", help="no progress or summary output")
    p.add_argument("-v", "--verbose", action="store_true", help="print debug logs to stderr")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser(
        "tui", parents=[common], help="the terminal UI (also: `drrepo` with no arguments)"
    )
    p.add_argument("--theme", help="colour theme (default: TUI_THEME, phosphor)")
    p.set_defaults(func=cmd_tui)

    p = sub.add_parser("health", parents=[common], help="check external connectivity")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser(
        "open", parents=[common], help="show the reports, data or log folder in the file manager"
    )
    p.add_argument(
        "folder",
        nargs="?",
        default="reports",
        choices=paths.FOLDERS,
        help="reports (default): report files; data: score history and ledgers; logs",
    )
    p.add_argument(
        "--print", dest="print_only", action="store_true", help="only print the folder's path"
    )
    p.set_defaults(func=cmd_open)

    p = sub.add_parser("doctor", parents=[common], help="diagnose the local installation")
    p.add_argument("--offline", action="store_true", help="skip network checks")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "org", parents=[common], help="audit an organization's public repositories (leaderboard)"
    )
    p.add_argument("owner", help="GitHub organization or user")
    p.add_argument(
        "--limit", type=_count(1), default=20, help="repositories to audit, newest push first"
    )
    p.add_argument("--workers", type=_count(1), default=2, help="analyses at once")
    p.add_argument("--deep", action="store_true", help="allow LLM investigations (costs tokens)")
    p.add_argument("--include-forks", action="store_true")
    p.add_argument("--include-archived", action="store_true")
    p.add_argument(
        "-o", "--output-dir", help="where to write the leaderboard (default: the reports folder)"
    )
    p.add_argument(
        "--report-formats",
        default="",
        help=f"also write each repository's report under <output-dir>/<owner>/ ({', '.join(FORMATS)})",
    )
    p.add_argument("--suppressions", help="suppression file (.drrepo.toml format) for every repo")
    p.add_argument("--no-history", action="store_true", help="don't record or compare history")
    p.add_argument("-q", "--quiet", action="store_true", help="no progress or leaderboard output")
    p.set_defaults(func=cmd_org)

    p = sub.add_parser("watch", help="re-audit saved repositories and flag score drops")
    watch_sub = p.add_subparsers(dest="watch_command", required=True)
    w = watch_sub.add_parser("add", parents=[common], help="watch repositories")
    w.add_argument("repos", nargs="+", help="URLs, owner/repo or local git folders")
    w = watch_sub.add_parser("remove", parents=[common], help="stop watching repositories")
    w.add_argument("repos", nargs="+")
    watch_sub.add_parser("list", parents=[common], help="the watched repositories")
    w = watch_sub.add_parser(
        "run", parents=[common], help="audit every watched repository; exit 3 on a drop"
    )
    w.add_argument(
        "--max-drop",
        type=float,
        default=5.0,
        help="flag a repository whose overall or category score fell this much (default 5)",
    )
    w.add_argument("--llm", action="store_true", help="LLM summaries too (default: deterministic)")
    w.add_argument("--deep", action="store_true", help="allow LLM investigations (implies --llm)")
    w.add_argument("--workers", type=_count(1), default=2, help="analyses at once")
    w.add_argument("--json", action="store_true", help="print the rows as JSON")
    w.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser(
        "baseline", parents=[common], help="write current findings as a suppression file"
    )
    p.add_argument(
        "repo_url",
        help="a GitHub, GitLab or Bitbucket URL, owner/repo (GitHub), or a local git folder",
    )
    p.add_argument("--ref", help="branch, tag, or full commit SHA (default: the default branch)")
    p.add_argument("-o", "--output", default=".drrepo.toml", help="file to write")
    p.add_argument(
        "--expires-days",
        type=_count(0),
        default=90,
        help="expire each suppression after N days (0 = never; default 90)",
    )
    p.add_argument("--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser(
        "eval", parents=[common], help="run the evaluation set and compare with the baseline"
    )
    p.add_argument("--manifest", default="evals/repos.toml", help="cases to run")
    p.add_argument(
        "--baseline", help="baseline JSON (default: evals/baseline.json, or baseline-deep.json)"
    )
    p.add_argument("--labels", default="evals/labels.toml", help="human verdicts for precision")
    p.add_argument("--case", action="append", help="run only this case (repeatable)")
    p.add_argument("--deep", action="store_true", help="allow deep investigations (needs an LLM)")
    p.add_argument(
        "--tolerance", type=float, default=5.0, help="allowed score drop before a regression"
    )
    p.add_argument("--update-baseline", action="store_true", help="record this run as the baseline")
    p.add_argument(
        "--reports-dir",
        default="reports/eval",
        help="keep each case's full report here, for `drrepo label` ('' to skip)",
    )
    p.add_argument("-o", "--output", help="also write the Markdown table to this file")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser(
        "label", parents=[common], help="label agent findings of the last eval for precision"
    )
    p.add_argument(
        "reports", nargs="?", default="reports/eval", help="reports saved by `drrepo eval`"
    )
    p.add_argument("--labels", default="evals/labels.toml", help="labels file to update")
    p.set_defaults(func=cmd_label)

    p = sub.add_parser("history", parents=[common], help="recorded scores of a repository")
    p.add_argument(
        "repo", help="a GitHub, GitLab or Bitbucket URL, owner/repo (GitHub), or a local git folder"
    )
    p.add_argument("--limit", type=_count(1), default=20, help="newest runs to show")
    p.add_argument("--json", action="store_true", help="print the run records as JSON")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser(
        "config", parents=[common], help="every setting, its value and where it came from"
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_config)

    from drrepo.interfaces.keys import KEY_TARGETS

    keys_help = f"{', '.join(KEY_TARGETS)} or all; several at once, by spaces or commas"
    p = sub.add_parser("keys", help="save, list or remove API keys in .env.local")
    keys_sub = p.add_subparsers(dest="keys_command", required=True)
    k = keys_sub.add_parser(
        "set",
        parents=[common],
        help="save keys (typed hidden, or piped on stdin one per line) and check them",
    )
    k.add_argument("targets", nargs="+", metavar="KEY", help=keys_help)
    k.add_argument(
        "--default", action="store_true", help="also make it MODEL_PROVIDER (one provider only)"
    )
    k.add_argument("--no-check", action="store_true", help="don't test the key with the provider")
    k.add_argument(
        "--keyring",
        action="store_true",
        help="store it in the OS keyring instead of .env.local (needs the keyring extra)",
    )
    k = keys_sub.add_parser("unset", parents=[common], help="remove keys from .env.local")
    k.add_argument("targets", nargs="+", metavar="KEY", help=keys_help)
    k.add_argument("--keyring", action="store_true", help="also remove it from the OS keyring")
    keys_sub.add_parser("list", parents=[common], help="which keys are set, and where")
    k = keys_sub.add_parser(
        "import",
        parents=[common],
        help="copy the API keys in a dotenv file to the per-user .env.local, read in every folder",
    )
    k.add_argument("source", help="the dotenv file to read, such as a checkout's .env.local")
    k.add_argument("--move", action="store_true", help="then remove them from SOURCE")
    k.add_argument(
        "--keyring",
        action="store_true",
        help="store them in the OS keyring instead (needs the keyring extra)",
    )
    p.set_defaults(func=cmd_keys)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["tui"]  # bare `drrepo` in a terminal; piped or in CI it stays a usage error
    if argv and argv[0] not in SUBCOMMANDS and not argv[0].startswith("-"):
        argv.insert(0, "audit")  # `drrepo <url>` shorthand
    args = build_parser().parse_args(argv)
    if getattr(args, "env_file", None):
        args.env_file = resolve_env_file(args.env_file)
    try:
        return int(args.func(args))
    except ConfigurationError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 130
    except Exception as e:
        logger.exception("Unexpected error")
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
