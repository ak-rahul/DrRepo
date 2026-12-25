"""Pure views of a report for the terminal UI and the CLI: issue filters, the
dependency, usage, provenance and trace tables, an agent finding's evidence, and
two repositories side by side.

Values come back as found in the report. Everything that came from the analyzed
repository (titles, file names, agent output) is untrusted: the terminal UI
sanitizes every cell (`untrusted.one_line`) and renders it as `rich.text.Text`.
"""

from __future__ import annotations

import json
from typing import Any

from drrepo.report.links import help_url, issue_permalink

SEVERITIES = ("critical", "high", "medium", "low")
AGENT_PREFIX = "investigator:"


def label(name: str) -> str:
    """`code_quality` -> `Code Quality`."""
    return name.replace("_", " ").title()


def location(issue: dict[str, Any]) -> str:
    if not issue.get("file"):
        return ""
    return f"{issue['file']}:{issue['line']}" if issue.get("line") else str(issue["file"])


def matches(issue: dict[str, Any], query: str) -> bool:
    """True if `query` (case-insensitive) is in the issue's title, category, source,
    rule or any of its files (a grouped issue has several); an empty query matches
    everything."""
    needle = query.strip().lower()
    if not needle:
        return True
    files = [
        str(loc.get("file") or "") for loc in issue.get("locations") or [] if isinstance(loc, dict)
    ]
    haystack = " ".join(
        [
            *(str(issue.get(k) or "") for k in ("title", "file", "category", "source", "rule_id")),
            *files,
        ]
    )
    return needle in haystack.lower()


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
    return str(issue.get("source", "")).startswith(AGENT_PREFIX)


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


def trace_rows(report: dict[str, Any], category: str | None = None) -> list[dict[str, Any]]:
    """Every tool call of the investigations (or one category's), in order."""
    return [
        {
            "category": name,
            "tool": step.get("tool", ""),
            "input": json.dumps(step.get("tool_input", {}), sort_keys=True),
            "observation": str(step.get("observation", "")),
        }
        for name, cs in (report.get("category_scores") or {}).items()
        if category is None or name == category
        for step in cs.get("investigation_trace") or []
    ]
