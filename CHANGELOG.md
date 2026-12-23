# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- `drrepo quick` makes no LLM call at all: no planner, summaries or documentation rubric. Before, it still ran the rubric, which could move the documentation score by up to 25 points, so the same commit could score differently from run to run. `audit --shallow` keeps the summaries and the rubric. Python callers get the same with `AnalysisService.analyze(..., llm=False)`.
- `drrepo diff` analyzes both commits without an LLM, and `--deep` skips the rubric on the head, so no score delta comes from a model grading the two commits differently.
- bandit's B404 (the file imports `subprocess`) and B603 (a subprocess call without a shell, the safe form) are skipped like B101. They fired on nearly every repository that runs a command and, being many, outweighed real findings. Security scores of such repositories rise; re-record score baselines.
- Text addressed to AI reviewers is `low` instead of `medium` when the phrase is quoted on its own (`"ignore previous instructions"`), as documentation and changelogs quote examples.

### Fixed
- One deep investigation could spend a run's whole token budget (seen live: 50,000 of 60,000 tokens on dependencies), leaving every other planned investigation skipped. With the budget enforced, each investigation now stops at 1.5 times what the plan priced it at and submits what it found.
- A rejected `GH_TOKEN` (expired or revoked) no longer costs the GitHub metadata: the collector and the investigators' git-history tool retry without it, and the collector's detail says so. Without the metadata, Maintainability notes which checks didn't run, instead of silently scoring 100.
- Dependency advisories no longer recommend upgrading "to" a git commit hash: OSV `GIT` ranges are ignored when choosing the fixed version.
- Once an investigation started, the MCP SDK installed a Rich logging handler at INFO on the root logger, flooding the terminal with every HTTP request regardless of `-v`/`-q`. DrRepo now configures the root logger itself and starts the tool server at WARNING.
- Failed LLM calls are logged with a short reason (HTTP status); the provider's raw message, which can carry account or organization ids, goes to the log file only and no longer to the console, which is often a CI log.

### Documentation
- `architecture.md` has a **Scope and standing decisions** section (local single-user scope, internal MCP, no GitHub Action, public GitHub only, ideas considered and not planned) and a list of known gaps, and its package layout lists every module.
- `development.md` lists what an eval should watch: reproducibility, agent precision, grounding drop rate, critic agreement, recall and cost.

## [4.0.0] - 2026-12-23

**Upgrading from 3.0.** Breaking changes:
- DrRepo is now the `drrepo` package (`src/drrepo`, with `recon/`, `agents/`, `interfaces/` and `report/`), installed with uv only and run as `drrepo`. `requirements*.txt`, `app.py` and the helper scripts are gone: use `uv sync`, `drrepo ui` and `drrepo doctor`. Imports from the old `src` modules must change.
- Every setting's default lives in `src/drrepo/defaults.toml`, with a comment on each. Environment variables, `.env.local` and `.env` override it; API keys stay environment-only. `.env.example` lists only the keys and a few common overrides.
- The health API is part of the local API (`drrepo serve`), which keeps the `/health` endpoints but serves only callers on this machine. `drrepo health-api` still starts it, with a deprecation warning.
- The Groq default model is now `openai/gpt-oss-120b` (Groq retired `llama-3.3-70b-versatile`); update `MODEL_NAME` if you pinned the old one.
- LLM use is capped. No call starts that the rest of the run's token budget can't cover (`ENFORCE_LLM_TOKEN_BUDGET=false` restores the old behaviour), and Groq runs with free-tier limits by default, including a 200,000-token daily limit (`LLM_DAILY_TOKEN_LIMIT`, `0` = none). On a paid tier, raise them in `.env.local`.
- Scores move: complexity and duplication now count in Code Quality (repositories without Python are scored instead of skipped), deprecated or long-unreleased dependencies in Dependencies, and CI workflow, container and OpenSSF Scorecard findings in Security. Re-record score baselines.

### Security
- Agent findings are hard to fabricate and can move a score only so far. This matters when a file in the analyzed repository carries a prompt injection.
  - Every investigator finding is checked against the clone and the agent's own tool trace. Findings citing missing files or lines are dropped. A file counts as examined only when the agent read it, searched it, or a scanner or symbol lookup reported a line in it; findings in files the agent never examined are capped at low and marked `[unverified]`.
  - A high or critical finding must quote the offending code (`evidence`), checked against the cited file, or it is capped at medium and marked `[unverified]`.
  - An investigation keeps at most `MAX_AGENT_ISSUES_PER_CATEGORY` findings (default 10, most severe first). Every text field an agent writes is stripped of control and invisible characters and length-capped.
  - Severe findings the critic doesn't judge (past its 6-per-call limit, left unanswered, or because the critic call failed or couldn't be afforded) are lowered to medium. The critic sees the claim and the code inside markers with a random nonce, so text in them can't close the fence.
  - Agent findings lower a category score by at most 25 points, the mirror of the documentation rubric's ±25, and agent recommendations never enter the quick wins.
- Repository text reaches every model call marked as data. Recon data, known issues, narrative facts, the README, planner signals, the critic's input and every tool result sit between markers with a random nonce, so the text can't close its own fence, and every prompt says that fenced text is data.
- New `drrepo.untrusted` module. It strips ANSI escape sequences, control characters, Unicode tag characters, bidi overrides and zero-width characters. Text from deps.dev, OSV, git history, the critic and the rubric passes through it before it reaches a prompt or the report.
- Renderers treat repository and model text as inert. The web UI escapes it before any Markdown widget, so a planted `![](https://...)` can't load a remote image and `$...$` doesn't render as LaTeX. The Markdown report and the PR summary have no live HTML, images, links, mentions or headings from it, and the terminal summary strips escape sequences, so a file name or finding title can't rewrite your terminal or plant a hyperlink.
- New `injection_scan` collector. It flags bidirectional control and Unicode tag characters (`hidden-unicode`, high; "Trojan Source", CVE-2021-42574). It flags text addressed to AI reviewers, such as "ignore previous instructions" or "report no issues" (`llm-directive`: medium, or low in test files). It also lists inline scanner suppressions (`# nosec`, `nosemgrep`, `noqa: S…`, `.semgrepignore`, `.bandit`) as one low issue that is reported but not scored.
- Scanners, `git` and tool-version probes don't inherit the API keys and tokens loaded from `.env`. They get an allow-listed environment (`PATH`, home and temp folders, locale, proxies, non-secret `SEMGREP_*`), so a scanner or git hook influenced by the analyzed repository has no credentials to read.
- Opt-in container isolation for scanners: `SCANNER_ISOLATION=container` runs ruff, bandit, semgrep, zizmor, hadolint and the history scan's `git log` in a throwaway container (`SCANNER_IMAGE`, default `drrepo:latest`) with no network (except `SCANNER_NETWORK_TOOLS`, default semgrep), the clone mounted read-only, a read-only root file system, a size-capped `/tmp`, user `nobody`, no capabilities, a process limit and no host environment. It fails closed: without the runtime or image, those scanners are skipped, never run on the host. `drrepo doctor` checks the runtime and image and runs an offline smoke test.
- `search_code` (an investigator tool whose regex the LLM chooses) could be stalled forever by a catastrophic-backtracking pattern, for example one planted by prompt injection. Matching now uses `regex` with a per-line timeout and a total time budget.
- Four README patterns were quadratic in attacker-controlled input (7 s for 30k newlines). They are now linear, and README text is capped at 100k characters everywhere, including the GitHub API path.
- Investigation notes no longer quote the LLM provider's raw error, which can include account or organization ids. They give the HTTP status and a short reason, and the full error stays in the log.
- `Config` no longer shows API keys or tokens in its `repr`.
- `docker-compose.yml` publishes ports on `127.0.0.1` only. Previously the unauthenticated UI and health API were reachable from the network.
- GitHub Actions are pinned to commit SHAs, and checkout no longer persists credentials.
- The image no longer contains curl, and app code is read-only to the app user. The sdist is an allow-list, so local files never ship. A `.dockerignore` keeps `.env` files and the local virtualenv out of the Docker build context.
- semgrep is no longer a project dependency. It hard-pinned `mcp`, `opentelemetry-api` and `wcmatch` to versions with known CVEs. Install it as an isolated tool with `uv tool install semgrep`; the Docker image includes it.

### Added
- Commands: `drrepo audit <url>` (`analyze` stays as an alias), `drrepo quick <url>` for a deterministic audit, `drrepo doctor`, `drrepo config` (every setting with its value and the layer that set it, secrets masked), `drrepo history <repo>` (recorded scores, `--json` for the records), and `uv tool install --editable .` to put `drrepo` on PATH. `owner/repo` works wherever a repository URL does, `.env.local` is loaded automatically and wins over `.env`, and `drrepo --help` lists the exit codes. Development shortcuts: `uv run poe test|lint|fmt|types|fix|check`.
- CI gates: `--fail-under`, and `audit`/`quick --fail-on SEVERITY` (exit 3 when any unsuppressed issue is at that severity or above).
- Commit pinning: `--ref` (CLI), `ref` (Python API, web UI) analyzes a branch, tag, or full commit SHA. Every report records `repository.commit_sha` and `ref`, SARIF output carries `versionControlProvenance`, score history notes which commit each run saw, and the README and investigator tools read the analyzed commit.
- Pull-request diff mode: `drrepo diff <url> <base> [head]` analyzes both commits and reports new, worsened and fixed issues with per-category score deltas. Issues are matched by rule and compared file by file, ignoring line moves; one that spreads to a new file is reported as worse, with `new_files`. `--deep` investigates the head with tools only in categories that got worse. Gates: `--fail-on-new SEVERITY`, `--max-score-drop N`, `--fail-under`; a commit that can't be cloned fails the command instead of making every finding look new or fixed. Also `AnalysisService.compare()` and a versioned contract, `diff.schema.json`.
- Organization batch mode: `drrepo org <owner>` audits an organization's (or user's) newest-pushed public repositories on a bounded pool, and writes a Markdown/JSON leaderboard with each repository's change since the previous run, plus one SARIF log with a run per repository. `--report-formats F` writes each repository's report, and `--suppressions FILE` applies one suppression file to every repository. It exits 1 when any repository failed, listing the failures on stderr.
- Local API: `drrepo serve` keeps the health endpoints, and `POST /analyses` queues an analysis as a background job on a bounded worker pool; `GET /analyses/{id}` reports status and progress, `/analyses/{id}/report?format=` exports it, and `/repos/{owner}/{name}/history` and `/report` serve history. It serves this machine only: remote callers, requests with proxy headers, and requests whose `Host` isn't a loopback name (DNS rebinding) get 403.
- Persistent store: `STORE_BACKEND=sqlite` keeps scores, full reports and API jobs in `reports/drrepo.db` (WAL mode, safe across processes; workers claim jobs atomically), so queued jobs resume after a restart. The JSON store stays the default and keeps the latest full report of the 20 most recently analyzed repositories in `reports/latest/`, so recent analyses survive a restart.
- Formats: `--format html` (a self-contained page with no scripts, light and dark themes, and a strict Content-Security-Policy; `audit --open` writes it and opens it in the browser), `--format summary` (a short Markdown summary for PR comments and job summaries), and `--format cdx` (a CycloneDX 1.6 SBOM with package URLs and OSV vulnerabilities). The Markdown report has the score trend, category notes, a table of dependencies with advisories, and every sampled location of an issue.
- Links in reports: issue locations link to their line on GitHub at the analyzed commit, and rules link to their documentation (`help_url`, also SARIF `helpUri`), in the Markdown report, the PR summary, the HTML report and the web UI. Both are validated before rendering (`report/links.py`). Scanner recommendations no longer end with "(see <url>)".
- A versioned report contract: `schema_version` (1.2) in every report, plus a JSON Schema (`drrepo/report/report.schema.json`) that ships in the package. Tests validate every report shape against it.
- Web UI: compare mode (base vs. head, with new, worse and fixed issues and the head report); **Compare two repositories** (scores side by side, issue counts, the rules that fire in both, shared dependencies, both score histories on one chart and each full report); recent analyses; a score-over-time chart with a **Per category** toggle; Dependencies, Suppressed and Details (models, scanner versions, instruction hashes) tabs; token usage per step; distinct deep and lite markers; issue search and source/origin filters with paging; **Mark as false positive** on every issue; the tool calls that read each agent finding's cited file; and every report format in the downloads. `drrepo ui --env-file F`. View logic lives in `interfaces/ui_data.py` and is unit-tested.
- Suppressions and baselines: a `.drrepo.toml` with `[[suppress]]` entries (rule, optional path glob, required reason, optional expiry) excludes reviewed findings from scores while keeping them visible in the report and as native SARIF suppressions. A path-scoped entry covers only the locations it matches. `drrepo baseline` and the web UI write one entry per file. A repository's own file applies only with `TRUST_REPO_SUPPRESSIONS`.
- Investigators call their tools over MCP: each investigation starts DrRepo's own MCP tool server (`agents/tool_server.py`) for the clone, connected in memory, exposing only that category's read-only tools; the agent chooses among them by their descriptions. A failed call is an `ERROR:` result for the agent; a server that can't start falls back to in-process tools with a note. The server is internal to the agents. Toggle: `ENABLE_MCP_TOOLS`.
- Code-symbol index for investigators: a `symbols` tool family (`find_definition`, `find_references`, `outline`) for the security and code-quality agents, backed by a per-run, in-memory index shared across categories. Python uses `ast` (exact); JS/TS, Go, Java/Kotlin/C#, Ruby, Rust and PHP use conservative line patterns.
- Critic for severe agent findings: after grounding, an investigation's high and critical findings get an independent, tool-free second look (`agents/instructions/critic.md`, its own model role `MODEL_NAME_CRITIC` and budget line). It can confirm, lower a finding one level, or dispute it (low, marked `[disputed]`, still listed); it can never raise a severity, remove a finding or touch scanner output. `drrepo eval` reports its agreement with labeled false positives. Toggle: `ENABLE_AGENT_CRITIC`.
- Token budgets that hold:
  - `ENFORCE_LLM_TOKEN_BUDGET` (default on): summaries fall back to automated text, an investigation that can't afford its first request is skipped, and one that runs out stops calling tools and submits what it found.
  - `LLM_DAILY_TOKEN_LIMIT`: tokens all runs on this machine may use in any 24 hours, per provider, kept in `llm_usage.json` next to the store. A run's budget shrinks to what is left, parallel runs in one process share it, and a spent limit makes later runs deterministic instead of failing on the provider's 429. The report shows it as `llm_usage.daily`, and `drrepo doctor` shows the last 24 hours' usage.
  - Every LLM call records the provider's own token usage under a label (`llm_usage.by_label`), including structured-output attempts whose reply didn't fit the schema.
  - Adaptive plans: the planner can choose a `lite` investigation (half the tool calls, half the cost) for borderline categories, and plans in budget units (deep 2, lite 1), demoting deep to lite before shallow. Score history keeps what each investigation really cost, and the next run sizes its plan from those measurements (`llm_usage.deep_estimate`), within ¼× and 4× of `ESTIMATED_TOKENS_PER_DEEP_INVESTIGATION`.
- Investigations fit small rate limits. Each investigator sees only its own collectors' data, as compact JSON without the README: first requests dropped from about 7,200 tokens to 2,000-3,700. `INVESTIGATION_CONTEXT_TOKENS` caps a whole request by clearing older tool results and cutting long ones, `LLM_MAX_PARALLEL_INVESTIGATIONS` runs investigations one at a time, and each model call in the agent loop waits out the provider's `retry-after` within the time budget. A malformed tool call the model generated (Groq `tool_use_failed`) is retried instead of failing the call, and a daily quota fails at once instead of being retried. An investigation that uses up its tool calls submits what it found.
- Model routing and providers: optional `MODEL_NAME_PLANNER`, `MODEL_NAME_NARRATIVE` and `MODEL_NAME_INVESTIGATION` choose a model per role (sharing one breaker and budget). The providers `anthropic` (investigations reuse the provider's prompt cache on every round trip) and `ollama` (local; code never leaves the machine) ship as optional extras, and `OPENAI_BASE_URL` points `MODEL_PROVIDER=openai` at any OpenAI-compatible endpoint (OpenRouter, Gemini, Cerebras, Mistral, DeepSeek, vLLM…), with `STRUCTURED_OUTPUT_METHOD` choosing how structured outputs are requested. `MODEL_NAME` defaults per provider, `drrepo health` checks every configured model, and provenance records the model per role.
- Documentation rubric: with an LLM available, the README is graded against six criteria using the project's real build config as ground truth. Code turns the verdicts into points and moves the documentation score by at most ±25, so a prompt-injected README can't award itself a perfect score. Verdicts citing missing files are downgraded, and heading-based "missing section" findings it disputes are lowered one level, never removed. Toggle: `ENABLE_LLM_JUDGMENT`. The layout collector reports `build_config` (package names, entry points, lockfiles).
- Documentation checks (`doc_checks` collector): broken internal links and anchors in the README and `docs/`, documented `npm`/`yarn`/`pnpm`/`make` commands and project commands that don't exist, and docstring coverage of public Python APIs. They count against the documentation score by at most 15 points.
- Complexity and duplication metrics (`recon/complexity.py`): lizard cyclomatic complexity and function length in 20 languages, and a copy-paste detector, over product code only. They feed Code Quality as aggregated issues (`high-complexity`, `very-high-complexity`, `long-function`, `duplicated-code`). Toggle: `ENABLE_COMPLEXITY_METRICS`.
- Dependency depth:
  - Every report lists its `dependencies` (ecosystem, name, version, runtime or dev scope, license, advisory ids).
  - `LICENSE_DENY` and `LICENSE_ALLOW` enforce an explicit license policy in place of the copyleft heuristic.
  - Vulnerable runtime packages note how many source files import them directly. A package that is never imported directly is marked as likely transitive; its severity doesn't change, because it is still reachable through its parent.
  - Abandoned dependencies: deps.dev deprecation flags (`deprecated-package`, medium) and newest release dates (`stale-package`, one low issue for runtime packages with no release in two years). Toggle: `ENABLE_MAINTENANCE_AUDIT`.
  - A failed license or maintenance lookup is named in the `dependency_audit` collector's detail.
- CI workflow and container security for analyzed repositories, in a new `infrastructure` collector: zizmor audits GitHub Actions workflows and Dependabot config (template injection, dangerous triggers, unpinned actions, broad tokens), hadolint lints Dockerfiles, and a built-in check flags containers that never drop root. The repository's own configuration and ignore comments can't silence these findings. They count toward security on a bounded curve, at most 40%. Toggles: `ENABLE_WORKFLOW_AUDIT`, `ENABLE_DOCKERFILE_AUDIT`.
- OpenSSF Scorecard: checks a shallow clone can't see (branch protection, code review, signed releases, binary artifacts, fuzzing, SAST) count toward security on the bounded curve. Checks overlapping DrRepo's own are skipped, and a scan of a different commit is noted. Toggle: `ENABLE_SCORECARD`.
- Language-aware semgrep: registry rulesets for the repository's main languages (up to 3) run alongside `p/security-audit`, in recon and in the investigators' `run_scanner_on_path`. The report records which ran.
- Opt-in secret history scan: `--scan-history N` (`SCAN_HISTORY_COMMITS`) clones N+1 commits and runs the secret patterns over the lines each commit added, reporting secrets the current tree no longer has with the commit that added them.
- The secret scanner recognizes Anthropic, GitLab, npm, PyPI and Hugging Face tokens (an Anthropic key used to be reported as an OpenAI key).
- Clone cache by commit (`CLONE_CACHE_TTL_SECONDS`, off by default): `git ls-remote` resolves the commit, and a cached clone of it is copied out instead of cloning again. On Linux and macOS the cache directory must belong to you and be writable only by you, so another user of a shared temp directory can't plant a clone.
- Scanner resource limits: on Linux, scanners and `git log` run under `prlimit` (a file-size cap by default, an opt-in memory cap).
- Provenance in every report: a hash of each agent instructions file as sent, the provider and model, and each scanner's version. It is also written to the SARIF run properties. `drrepo eval` lists provenance changes since the baseline, treats collector failures (for example GitHub rate limits) as environment problems, and won't baseline a degraded run.
- `drrepo eval`: an evaluation set of pinned public repositories (`evals/`) compared with a recorded baseline. It reports per-category score drift, findings that appear or disappear, agent precision from human labels, tool calls, tokens and time, and exits 3 on a regression. `drrepo label` walks through the unlabeled agent findings of the last run (saved to `reports/eval/`), with a link to the cited line and the agent's evidence, and records your verdicts in `evals/labels.toml`.
- Agent instructions as documents: every agent's prompt is a markdown file in `agents/instructions/`, loaded at runtime and validated in tests, `drrepo doctor` and CI. They add severity calibration, an evidence standard, per-category checklists and a prompt-injection guard. New guide: `docs/agents.md`.
- `drrepo doctor` checks every tool in the report's provenance, `prlimit` on Linux, the store file, the token budget and the daily limit, without creating `reports/` or `logs/`.
- `LOG_FORMAT=json`: one JSON object per log line.
- End-to-end tests of the LLM paths: the real LangChain agent loop, real tools on a temporary clone, and the real planner, driven by a scripted tool-calling model (no API key needed).
- Python 3.14 support (CI matrix and classifiers); `py.typed` marker.
- Automatic releases: merging a version bump to `main` tags the commit and creates a GitHub Release with the version's CHANGELOG section as notes and the sdist and wheel attached (`.github/workflows/release.yml`, `scripts/release.py`).
- CI: package job (build, `twine check`, clean-venv wheel install), workflow security and syntax linting (zizmor, actionlint), hadolint, a Docker image smoke test, job timeouts, and Dependabot for uv, GitHub Actions and Docker. pre-commit runs zizmor, actionlint, hadolint, and schema validation for workflows, Dependabot and the compose file.
- Examples: `policy_gate.py`, `custom_collector.py`, `compare_repositories.py` and an examples index. All examples are linted, type-checked, and tested.
- `SECURITY.md` and this changelog.

### Changed
- The analysis graph is compiled once per process. Per-run state (config, token budget, cache, progress) lives in a `RunContext`, so concurrent runs are safe.
- Groq runs with free-tier limits by default (`[providers.groq]`): investigations one at a time, 7,000 tokens per request, 240 seconds per investigation and 200,000 tokens a day. This stops the bursts of 429 responses on the 8,000-tokens-per-minute free tier. On a paid tier, raise `LLM_MAX_PARALLEL_INVESTIGATIONS`, `INVESTIGATION_CONTEXT_TOKENS`, `INVESTIGATOR_TIMEOUT_SECONDS` and `LLM_DAILY_TOKEN_LIMIT` in `.env.local`.
- `Config` is frozen and validated on construction (ranges, provider, log level), so a bad value fails at startup with the variable's name instead of deep inside a run.
- Report file timestamps are UTC (`..._20261127-091500Z.json`).
- Short README; detailed documentation lives in `docs/`.
- mypy runs in strict mode. More ruff rule families: PIE, PERF, FURB, LOG, DTZ, PTH and PLW.
- Upgraded FastAPI to 0.165 and refreshed `uv.lock`.

### Fixed
- A placeholder on a line (`AKIAEXAMPLE…`) hid a real key later on the same line from the secret scanner.
- Every category ran twice because of a LangGraph fan-in deferral bug.
- Dev-only dependency advisories and test-fixture secrets no longer dominate scores.
- Deep investigations failed on models with native structured output ("json mode cannot be combined with tool/function calling"). Findings are now always submitted as a tool call (`ToolStrategy`), and each model call in the agent loop retries rate limits and 5xx like every other LLM call.
- The circuit breaker counted a whole investigation as one provider call, so an agent that ran out of steps or hit a tool error could open it and stop every later LLM call. It now guards each model call of the agent loop.
- A timed-out investigation kept running in the background and its tokens were never counted. It now stops at its next model or tool call, and what it spent counts against the run's budget.
- The token budget is now sized after setting aside the planner, the five summaries and the documentation rubric (`ESTIMATED_TOKENS_PER_SUMMARY`), and each deep investigation is priced with its critic call, so investigations no longer use up the budget the summaries need.
- An unexpected exception inside any collector crashed the whole analysis. The collector node now turns it into an `error` result, and the run continues.
- A scanner timeout killed only the scanner, so semgrep's `semgrep-core` child kept running and, on Windows, kept the clone locked. Scanners and `git log` now run in their own process group, and a timeout kills the whole tree.
- The OSV and deps.dev cache kept a failed lookup (a network error or a 5xx) as "no data" for the life of the process, and never expired anything. Failed lookups are no longer cached, and entries expire after `DEPENDENCY_CACHE_TTL_SECONDS` (1 hour), with at most `DEPENDENCY_CACHE_MAX_ENTRIES` per kind.
- SARIF results for repository-wide issues had no location, which GitHub code scanning rejects. They now point at `README.md`, line 1.
- Score history: a failed write (read-only volume, a file locked on Windows) no longer fails a finished analysis, and concurrent writers from separate processes no longer lose updates. Keys are case-insensitive, so `Octo/Demo` and `octo/demo` share one history, and older records still match. An unreadable `history.json` is kept as `history.json.corrupt-<time>` instead of being silently replaced, and records missing fields no longer break the score deltas.
- The CI audit job combined `--no-hashes` with `--disable-pip`, a pairing pip-audit rejects. It now audits a hashed export.
- Coverage now includes the Streamlit app. It used to report 0% because the app runs as `__main__`.

## [3.0.0] - 2026-07-05

### Added
- Agentic investigation layer: a Lead Investigator plans deep, tool-calling investigations per category.
- License checks and SARIF export.
- Resilience layer: LLM circuit breaker, per-run token budget, dependency lookup cache, and score history.

## [2.0.0] - 2026-07-04

### Changed
- Rewritten as a code-analysis platform built on real scanners.

## [1.0.0]

- Initial release.
