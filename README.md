<h1 align="center">🩺 DrRepo</h1>

<p align="center">
  <strong>Agentic health check for GitHub repositories.</strong><br>
  Real scanners first, an LLM investigator second, one scored report.
</p>

<p align="center">
  <a href="https://github.com/ak-rahul/DrRepo/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/ak-rahul/DrRepo/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <img alt="Python 3.11–3.14" src="https://img.shields.io/badge/python-3.11%E2%80%933.14-blue">
  <img alt="mypy: strict" src="https://img.shields.io/badge/mypy-strict-blue">
  <a href="LICENSE.md"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center">
  <img alt="The DrRepo terminal UI showing a report for pallets/click: a score of 65, issue counts, a bar per category and the issue table." src="docs/images/tui-report.svg" width="100%">
</p>

DrRepo clones a repository and runs real scanners over it: ruff, bandit, semgrep, a secret scanner, OSV.dev and more. A *Lead Investigator* LLM then decides which categories deserve a closer, tool-calling look. You get one report scored 0–100, with every finding tied to a file and line. The analyzed code is never executed.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and `git`.

```bash
git clone https://github.com/ak-rahul/DrRepo && cd DrRepo
uv run poe install     # puts `drrepo` on your PATH
drrepo                 # opens the terminal UI: paste owner/repo
```

DrRepo works without an API key. The report is then fully deterministic. To add the LLM, run `drrepo keys set groq` (or `openai`, `anthropic`, `openrouter`; Ollama runs locally). GitLab, Bitbucket and local git folders work too.

| Command | Does |
|---|---|
| `drrepo` | terminal UI: audit, browse the report, export it |
| `drrepo audit <url>` | full audit (`--format json,md,sarif,cdx,html`, `--fail-under 70` for CI) |
| `drrepo quick <url>` | deterministic audit, no LLM |
| `drrepo diff <url> <base> [head]` | what a change made better or worse |
| `drrepo org <owner>` | audit an organization, with a leaderboard |
| `drrepo doctor` | check the setup |

Add `--provider` and `--model` to any command to use another LLM for that run. In the terminal UI, `/provider` and `/key` do the same, and `--session` keeps the change out of your saved settings.

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/pipeline-dark.svg">
  <img alt="Animated pipeline: clone, 13 recon collectors in parallel, the Lead Investigator plans a depth per category, five categories run in parallel, and a report with one score is written." src="docs/images/pipeline-light.svg" width="100%">
</picture>

Findings and scores come from code. The LLM plans, writes summaries, and adds findings only after a code check and a second model's review. It can never remove a scanner finding. If a scanner or the LLM fails, that part of the report degrades and the rest of the run finishes. The [architecture](docs/architecture.md) and [agents](docs/agents.md) docs show each step in detail.

| Category | Signals |
|---|---|
| Security | bandit, semgrep, secret scanner (and git history), zizmor, hadolint, OpenSSF Scorecard |
| Code quality | ruff bug-class rules, complexity, function length, duplication |
| Dependencies | OSV.dev advisories, licenses, deprecated or abandoned packages, pinning, SBOM |
| Documentation | README structure, broken links, docstrings, the commands it tells you to run |
| Maintainability | tests, CI, license, policies, activity |

## Documentation

| | |
|---|---|
| [Usage](docs/usage.md) | CLI, terminal UI, Python, Docker, CI and SARIF, troubleshooting |
| [Configuration](docs/configuration.md) | every setting and environment variable |
| [Architecture](docs/architecture.md) | pipeline, resilience, security model |
| [Agents](docs/agents.md) | what each agent does, its tools and its bounds |
| [Report format](docs/report-format.md) | JSON schema, scoring, SARIF and CycloneDX |
| [Development](docs/development.md) | setup, tests, extending DrRepo |

[Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · MIT [license](LICENSE.md)
