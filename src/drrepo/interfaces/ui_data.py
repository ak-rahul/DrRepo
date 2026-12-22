"""Pure view helpers for the Streamlit UI: escaping, filtering, and table rows.

Kept free of Streamlit so they are unit-tested directly. Everything a report
contains that came from the analyzed repository (titles, descriptions, file
names, agent output) is untrusted: `escape_markdown` makes it inert before it
reaches any widget that renders Markdown (markdown, caption, expander and
metric labels), so a planted `![](https://...)` can't load a remote image and
`$...$` can't render as LaTeX. Tables (`st.dataframe`) show plain text and need
no escaping.
"""

from __future__ import annotations

import json
import re
from typing import Any

from drrepo.report.links import help_url, issue_permalink

SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_ICON = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🔵"}
DEPTH_ICON = {"deep": "🕵️", "lite": "🔎", "shallow": ""}
AGENT_PREFIX = "investigator:"
ORIGINS = ("All", "Scanners and checks", "Agents")
MARKS = ("[unverified]", "[disputed]")

# Characters that open a link, image, emphasis, code span, HTML tag, heading,
# table, strikethrough or math block (Streamlit renders `$...$` as LaTeX) anywhere
# in a line. Escaped with a backslash (valid CommonMark), they render literally.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!|<>~$])")
# Markers that only matter at the start of a line: bullets, rules, setext
# underlines, block quotes (`>` is escaped above) and ordered lists ("1.").
# `[ \t]*`, not `\s*`: under MULTILINE, `\s*` runs across line breaks, which is
# both wrong (it isn't indentation) and quadratic on a run of blank lines.
_LINE_START = re.compile(r"^([ \t]*)([-=])", re.MULTILINE)
_ORDERED = re.compile(r"^([ \t]*\d{1,9})([.)])", re.MULTILINE)


def escape_markdown(text: Any) -> str:
    """`text` rendered literally by any Streamlit Markdown widget."""
    escaped = _MARKDOWN_SPECIAL.sub(r"\\\1", str(text or ""))
    escaped = _LINE_START.sub(r"\1\\\2", escaped)
    return _ORDERED.sub(r"\1\\\2", escaped)


def label(name: str) -> str:
    """`code_quality` -> `Code Quality`."""
    return name.replace("_", " ").title()


def location(issue: dict[str, Any]) -> str:
    if not issue.get("file"):
        return ""
    return f"{issue['file']}:{issue['line']}" if issue.get("line") else str(issue["file"])


def issue_heading(issue: dict[str, Any]) -> str:
    """An escaped one-line heading: icon, title, occurrence count, location."""
    times = issue.get("occurrences", 1)
    count = f" ×{times}" if times > 1 and "occurrence" not in issue["title"] else ""
    where = location(issue)
    return (
        f"{SEVERITY_ICON.get(issue['severity'], '⚪')} {escape_markdown(issue['title'])}{count}"
        + (f" — {escape_markdown(where)}" if where else "")
    )


def filter_issues(
    issues: list[dict[str, Any]],
    *,
    severities: list[str] | None = None,
    categories: list[str] | None = None,
    sources: list[str] | None = None,
    origin: str = "All",
    query: str = "",
    hide_marked: bool = False,
) -> list[dict[str, Any]]:
    """Issues matching every given filter. `query` matches title, file, source or rule,
    case-insensitively; `hide_marked` drops [unverified]/[disputed] agent findings."""
    needle = query.strip().lower()
    out = []
    for issue in issues:
        if severities is not None and issue["severity"] not in severities:
            continue
        if categories is not None and issue["category"] not in categories:
            continue
        if sources is not None and issue.get("source") not in sources:
            continue
        is_agent = str(issue.get("source", "")).startswith(AGENT_PREFIX)
        if origin == "Agents" and not is_agent:
            continue
        if origin == "Scanners and checks" and is_agent:
            continue
        if hide_marked and issue["title"].startswith(MARKS):
            continue
        if needle:
            haystack = " ".join(
                str(issue.get(k) or "") for k in ("title", "file", "source", "rule_id")
            ).lower()
            if needle not in haystack:
                continue
        out.append(issue)
    return out


def page(items: list[Any], number: int, size: int) -> tuple[list[Any], int]:
    """Items on 1-based page `number`, and the page count (at least 1)."""
    pages = max(1, -(-len(items) // size))
    number = min(max(1, number), pages)
    return items[(number - 1) * size : number * size], pages


def dependency_rows(report: dict[str, Any], vulnerable_only: bool = False) -> list[dict[str, Any]]:
    rows = [
        {
            "ecosystem": d["ecosystem"],
            "package": d["name"],
            "version": d["version"],
            "scope": d["scope"],
            "license": d.get("license") or "",
            "advisories": len(d.get("vulnerabilities", [])),
            "advisory ids": ", ".join(d.get("vulnerabilities", [])[:5]),
        }
        for d in report.get("dependencies", [])
    ]
    if vulnerable_only:
        rows = [r for r in rows if r["advisories"]]
    return sorted(rows, key=lambda r: (-r["advisories"], r["ecosystem"], r["package"]))


def license_counts(report: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in report.get("dependencies", []):
        if d.get("scope") == "runtime":
            key = d.get("license") or "unknown"
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def usage_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    usage = report.get("llm_usage") or {}
    by_label = usage.get("by_label") or {}
    total = sum(by_label.values()) or 1
    return [
        {"step": step, "tokens": tokens, "share": f"{tokens / total:.0%}"}
        for step, tokens in sorted(by_label.items(), key=lambda kv: -kv[1])
    ]


def suppressed_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "severity": e["issue"]["severity"],
            "issue": e["issue"]["title"],
            "location": location(e["issue"]),
            "rule": e["suppression"]["rule"],
            "reason": e["suppression"]["reason"],
            "origin": e["suppression"]["origin"],
            "expires": e["suppression"].get("expires") or "",
        }
        for e in report.get("suppressed", [])
    ]


def provenance_rows(report: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Tables for the details tab: model per role, tool versions, instruction hashes."""
    provenance = report.get("provenance") or {}
    llm = provenance.get("llm") or {}
    return {
        "models": [
            {"role": role, "provider": llm.get("provider", ""), "model": model}
            for role, model in (llm.get("roles") or {}).items()
        ],
        "tools": [
            {"tool": tool, "version": version or "not installed"}
            for tool, version in sorted((provenance.get("tools") or {}).items())
        ],
        "instructions": [
            {"instructions": name, "hash": digest}
            for name, digest in sorted((provenance.get("instructions") or {}).items())
        ],
    }


def history_points(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chart rows (one per recorded run) from score-history records, oldest first:
    the overall score and each category's (labelled; None where a run did not
    assess it)."""
    categories = list(dict.fromkeys(c for r in runs for c in r.get("category_scores") or {}))
    return [
        {
            "run": r["timestamp"][:16].replace("T", " "),
            "overall": r["overall_score"],
            **{label(c): (r.get("category_scores") or {}).get(c) for c in categories},
        }
        for r in runs
        if r.get("timestamp") and r.get("overall_score") is not None
    ]


def category_delta_rows(diff: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"category": label(name), "base": c["base"], "head": c["head"], "change": c["delta"]}
        for name, c in diff.get("category_deltas", {}).items()
    ]


def issue_links(issue: dict[str, Any], report: dict[str, Any] | None) -> list[tuple[str, str]]:
    """(label, checked URL) pairs for an issue: its line on GitHub at the analyzed
    commit, and the rule's documentation."""
    links = []
    if report is not None and (url := issue_permalink(report, issue)):
        links.append(("View on GitHub", url))
    if docs := help_url(issue.get("help_url")):
        links.append(("Rule docs", docs))
    return links


def is_agent_finding(issue: dict[str, Any]) -> bool:
    return str(issue.get("source", "")).startswith("investigator:")


def evidence_steps(issue: dict[str, Any], report: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool calls of the issue's investigation that touched the cited file, in order:
    what the agent actually read before it reported the finding."""
    if not is_agent_finding(issue) or not issue.get("file"):
        return []
    trace = (report.get("category_scores", {}).get(issue["category"]) or {}).get(
        "investigation_trace", []
    )
    cited = str(issue["file"])
    return [
        step
        for step in trace
        if cited in json.dumps(step.get("tool_input", {}))
        or cited in str(step.get("observation", ""))
    ]


# ------------------------------------------------------ comparing repositories ---


def repo_names(a: dict[str, Any], b: dict[str, Any]) -> tuple[str, str]:
    """Column names for two reports: their `owner/name`, kept distinct."""
    first, second = (
        str((r.get("repository") or {}).get("full_name") or (r.get("repository") or {}).get("name"))
        for r in (a, b)
    )
    return (f"{first} (A)", f"{second} (B)") if first == second else (first, second)


def _category_score(report: dict[str, Any], name: str) -> float | None:
    cs = (report.get("category_scores") or {}).get(name)
    if not cs or not cs.get("assessed", True):
        return None
    score = cs.get("score")
    return float(score) if isinstance(score, int | float) else None


def _difference(first: float | None, second: float | None) -> float | None:
    return None if first is None or second is None else round(second - first, 1)


def repo_compare_rows(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Overall and per-category scores side by side, with B minus A. A category one
    report could not assess is None there, and so is its difference."""
    name_a, name_b = repo_names(a, b)
    rows = [
        {
            "category": "Overall",
            name_a: a.get("overall_score"),
            name_b: b.get("overall_score"),
            "difference (B − A)": _difference(a.get("overall_score"), b.get("overall_score")),
        }
    ]
    names = list(
        dict.fromkeys([*(a.get("category_scores") or {}), *(b.get("category_scores") or {})])
    )
    for name in names:
        first, second = _category_score(a, name), _category_score(b, name)
        rows.append(
            {
                "category": label(name),
                name_a: first,
                name_b: second,
                "difference (B − A)": _difference(first, second),
            }
        )
    return rows


def issue_count_rows(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    name_a, name_b = repo_names(a, b)
    counts_a, counts_b = a.get("issue_counts") or {}, b.get("issue_counts") or {}
    return [
        {"severity": s, name_a: counts_a.get(s, 0), name_b: counts_b.get(s, 0)} for s in SEVERITIES
    ]


def _packages(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(d["ecosystem"], d["name"]): d for d in report.get("dependencies", [])}


def dependency_overlap(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Packages both repositories depend on (with each side's version and advisory
    count), and how many each has alone."""
    name_a, name_b = repo_names(a, b)
    packages_a, packages_b = _packages(a), _packages(b)
    shared = sorted(packages_a.keys() & packages_b.keys())
    rows = [
        {
            "ecosystem": ecosystem,
            "package": name,
            f"{name_a} version": packages_a[(ecosystem, name)]["version"],
            f"{name_b} version": packages_b[(ecosystem, name)]["version"],
            "advisories": max(
                len(packages_a[(ecosystem, name)].get("vulnerabilities", [])),
                len(packages_b[(ecosystem, name)].get("vulnerabilities", [])),
            ),
        }
        for ecosystem, name in shared
    ]
    rows.sort(key=lambda r: (-r["advisories"], r["ecosystem"], r["package"]))
    return {
        "shared": rows,
        "only_a": len(packages_a.keys() - packages_b.keys()),
        "only_b": len(packages_b.keys() - packages_a.keys()),
    }


def _rules(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Issues by `source/rule_id` (the SARIF rule id): count and worst severity."""
    found: dict[str, dict[str, Any]] = {}
    for issue in report.get("issues", []):
        if not issue.get("rule_id"):
            continue
        rule = f"{issue.get('source', '')}/{issue['rule_id']}"
        entry = found.setdefault(rule, {"occurrences": 0, "severity": issue["severity"]})
        entry["occurrences"] += issue.get("occurrences", 1)
        if SEVERITIES.index(issue["severity"]) < SEVERITIES.index(entry["severity"]):
            entry["severity"] = issue["severity"]
    return found


def rule_overlap(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Rules that fire in both repositories, worst first: shared weaknesses."""
    name_a, name_b = repo_names(a, b)
    rules_a, rules_b = _rules(a), _rules(b)
    rows = [
        {
            "rule": rule,
            "severity": min(
                rules_a[rule]["severity"], rules_b[rule]["severity"], key=SEVERITIES.index
            ),
            name_a: rules_a[rule]["occurrences"],
            name_b: rules_b[rule]["occurrences"],
        }
        for rule in rules_a.keys() & rules_b.keys()
    ]
    return sorted(rows, key=lambda r: (SEVERITIES.index(r["severity"]), r["rule"]))


def history_overlay(
    runs_a: list[dict[str, Any]], runs_b: list[dict[str, Any]], names: tuple[str, str]
) -> list[dict[str, Any]]:
    """Both repositories' overall scores on one time axis (None where a repository
    has no run at that time), oldest first."""
    rows: dict[str, dict[str, Any]] = {}
    for runs, name in ((runs_a, names[0]), (runs_b, names[1])):
        for point in history_points(runs):
            rows.setdefault(point["run"], {"run": point["run"], names[0]: None, names[1]: None})
            rows[point["run"]][name] = point["overall"]
    return [rows[run] for run in sorted(rows)]
