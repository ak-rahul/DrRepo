# Architecture

DrRepo runs one pipeline per analysis (`pipeline.Workflow`): recon collectors gather facts on a thread pool, a planner agent decides where to look harder, the five categories each run shallow or deep in parallel, and a synthesizer builds the report. Every interface (CLI, terminal UI, Python) goes through one `AnalysisService`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/pipeline-dark.svg">
  <img alt="Animated pipeline: clone, 13 recon collectors in parallel, the Lead Investigator plans a depth per category, five categories run in parallel, and a report with one score is written." src="images/pipeline-light.svg" width="100%">
</picture>

```
AnalysisService (one per process)
 ├─ Workflow            built once, stateless, shared by all runs
 ├─ chat model client   ┐
 ├─ CircuitBreaker      ├─ shared across runs
 ├─ DependencyLookupCache┘
 └─ analyze(url) ─► RunContext(config, LLMRuntime with fresh TokenBudget, cache, progress)
                     │
                     ▼  Workflow.run: clone (try/finally cleanup) ─► the stages below

  clone ─┬─ repo_layout ─────┐
         ├─ github_metadata ─┴─► readme, claims ─┐
         ├─ security ──────────► secret_history ─┤
         ├─ static_analysis ─────────────────────┤
         ├─ dependency_audit ────────────────────┤
         ├─ infrastructure ──────────────────────┼─► planner ─┬─► documentation_review ──┐
         ├─ scorecard ───────────────────────────┤            ├─► code_quality_review ───┤
         ├─ doc_checks ──────────────────────────┤            ├─► security_review ───────┼─► synthesizer ─► report
         ├─ injection_scan ──────────────────────┤            ├─► dependencies_review ───┤
         └─ complexity ──────────────────────────┘            └─► maintainability_review ┘
```

## Package layout

```
src/drrepo/
  config.py         Config (frozen, validated); from_env() is the only os.environ reader
  defaults.toml     every setting's default, plus per-provider tables (env overrides)
  rules.toml        reference tables, not settings: license families, README sections, rubric
                    criteria, ruff severity prefixes, injection titles, license names and texts
  rules.py          loads and validates rules.toml once (a bad key fails the first load)
  errors.py         DrRepoError, ConfigurationError, CircuitOpenError, InvestigationError, ...
  log.py            logger + configure_logging (no import-time side effects)
  models.py         RepoRef, Issue, CategoryFinding, InvestigationPlan, Report, ...
  resilience.py     CircuitBreaker, retry_with_backoff, is_retryable_llm_error
  untrusted.py      sanitize, fence and one_line: the one place repository text is made safe
  usage.py          DailyLedger (LLM_DAILY_TOKEN_LIMIT across runs and processes)
  pipeline.py       RunContext, COLLECTORS registry, Workflow (the stages and their scheduling)
  service.py        AnalysisService, save_report, save_diff
  batch.py          drrepo org: list an owner's repositories, audit them on a pool
  evaluation.py     drrepo eval / label: the pinned eval set and its baseline
  recon/            deterministic evidence: clone (+ clone_cache), files (fs helpers + layout),
                    github, readme, scanners (ruff/bandit/semgrep), secrets, secret_history,
                    manifests, dependencies (OSV/deps.dev + lookup cache), infrastructure
                    (zizmor/hadolint), scorecard, doc_checks, claims, injection, complexity,
                    limits (prlimit, process groups, scanner env, container mode)
  agents/           llm (chat model, TokenBudget, LLMRuntime), planner, investigator,
                    tools, symbols, grounding,
                    critic, rubric, analysts/ (one per category),
                    prompts (loader) + instructions/*.md (every agent's job, as documents)
  report/           synthesis (pure scoring), store + history (score history, full
                    reports), suppressions, diff, exporters (JSON/MD/SARIF/CycloneDX/summary),
                    html (+ templates/), links (validated permalinks), provenance, schema
                    (+ report.schema.json, diff.schema.json)
  interfaces/       cli, tui (Textual terminal UI) + tui_data (view logic) + tui_px (pixel renderer and scenes) + tui_fx (cell canvas, EKG), ui_data (pure report views shared with the CLI), health (connectivity checks)
```

Package `__init__.py` files contain only a docstring (`agents/analysts/__init__.py` also has `default_analysts()`). Import from the submodule you need, so importing `drrepo.models` doesn't load LangChain or Textual.

## Key design decisions

1. **Built once, run many times.** `Workflow` holds no per-run state. Everything run-specific travels in a `RunContext` passed to every stage: the config (with per-run overrides), an `LLMRuntime` with a fresh `TokenBudget`, the dependency cache, and the progress callback. One `Workflow` therefore serves concurrent runs on threads (`drrepo org`, the terminal UI) (see `test_one_workflow_serves_concurrent_runs`). The stages are plain method calls on thread pools, not a graph framework: the flow is fixed (recon, plan, categories, synthesis), and an earlier LangGraph version needed `defer` flags whose misuse once ran every category twice.
2. **Declarative recon.** `pipeline.COLLECTORS` is a tuple of `CollectorSpec(name, run, progress, needs_clone, after)`. Each collector starts on the recon thread pool as soon as the collectors named in its `after` have finished, and gets a snapshot of the results so far. `needs_clone` specs are skipped uniformly when there is no clone. `Workflow()` checks the order when it is built: an unknown name in `after`, a duplicate or a cycle raises `ValueError` instead of hanging a run.
3. **Typed state.** Stages exchange `CollectorResult` and `CategoryFinding` objects. Only the final `Report` is converted with `to_dict()`, for exporters and interfaces.
4. **Deterministic first, bounded judgment second.** Analysts compute issues and scores in code. The LLM narrates, or adds evidence it verified with tools (the analyst contract below). Where a heuristic is weak, an analyst's optional `judge()` may add bounded LLM judgment: today that is only the documentation rubric, at most ±25 points. Judgment adds issues or downgrades a heuristic's false positive; it never removes a deterministic finding.
5. **Degrade, don't crash.** Every external dependency (git, GitHub, scanners, OSV, deps.dev, the LLM) can fail. When one does, only the signals that need it degrade, with a recorded reason.

## Scope and standing decisions

These decisions shape the trade-offs everywhere else. Each says when it is worth revisiting.

- **A local, single-user tool** (decided 2026-11-28). DrRepo runs on one machine for its owner and is not deployed. The terminal UI is the interactive interface, and every report is also a self-contained HTML file. The Streamlit web UI was removed (2026-12-23): the terminal UI covers its features, and it carried about 260 MB of dependencies (pandas, pyarrow, numpy, pillow), a local web server with no authentication, and the last open dependency advisory. The deployment pieces built earlier were removed: API keys, per-key isolation and rate limits, the shields.io badge, the Compose API service, Prometheus metrics and OpenTelemetry tracing. The local API (`drrepo serve`) and its job queue went too (scripts use the CLI or `AnalysisService`); the SQLite store and `LOG_FORMAT=json` stay.
- **No MCP.** DrRepo is not an MCP server, and its investigators call their tools as plain functions (an earlier in-memory MCP server added a dependency, a fallback path and a thread per investigation, and gave nothing a local tool needs). Assistants that want DrRepo can run the CLI.
- **No GitHub Action.** CI use is the CLI and its exit codes (`--fail-under`, `--fail-on`, `diff --fail-on-new`, `--max-score-drop`).
- **Public GitHub repositories only.** Private repositories would send their code to the LLM provider, and other forges touch `RepoRef`, cloning, the metadata collector, Scorecard, the git-history tool, the API routes and the batch listing. Revisit for a concrete need: a private repository of your own (an opt-in flag, with the token passed through the environment, never the URL), or a GitLab project.
- **The essential core** is the scanners and advisory lookups, scores computed from findings, grounding, and pinning to a commit. Where a deterministic heuristic is weak, LLM judgment comes in bounded and under the same rules (today only the documentation rubric).

**Considered and not planned:**

| Idea | Why not | Revisit when |
|---|---|---|
| A vector database with RAG over repositories | Audits need exact, citable evidence, and the symbol index answers navigation questions better. Indexes of single-use clones cost time and go stale. | A "chat with this repository" feature across sessions is wanted, or evals show the symbol and grep tools failing on very large monorepos. Even then: per commit, in memory. |
| Running the analyzed project's tests or build | Breaks "never execute analyzed code", and setup varies wildly between projects. | Only as an opt-in mode inside container isolation, with no network and no secrets. |
| Auto-fix pull requests from agents | Turns an auditor into an author, and validating a patch needs execution. | After grounding and the critic have a measured track record. Suggested patches in the report (`agents/fixer.py`, opt-in) are the first step: checked against the code, never applied or pushed. |
| LLM-assigned scores | Violates deterministic-first, and makes evals noisy. | Never for scores. LLM judgment is welcome as notes, ranking or critique. |
| tree-sitter for the symbol index | Native grammar wheels to audit and pin; Python uses `ast` (exact) and other languages conservative line patterns. | Evals show the line patterns missing definitions that matter. |

**Known gaps** (deliberately left, each small on its own):
- Duplicate detection finds exact copies and copies with renamed identifiers or literals, not reordered ones.
- Archived upstream packages are detected only with a GitHub token (one batched GraphQL query); without one, `archived` stays unknown.
- A cancelled run stops a network lookup that is already in flight (PyGithub, OSV, deps.dev) only when it returns, usually within two seconds.
- There is no Postgres store. The OSV/deps.dev lookup cache is shared in memory within a process and kept in `reports/dependency_cache.json` between processes (last writer wins: two processes saving at once can drop each other's new answers, which only costs a lookup).
- Clones go to the ordinary temporary directory, not a size-limited filesystem; `prlimit`'s file-size cap bounds single files only.
- Collectors run on threads, so the pure-Python scans (injection, secrets, layout, docs, complexity) share one core; on fastapi recon takes about 40 s, against about 20 s for the same scans run one at a time. Processes would need picklable collectors and a second start-up per run.
- Container isolation (`SCANNER_ISOLATION=container`) is tested against mocks and the offline `doctor` smoke test, not yet against a live Docker daemon in CI.

## Stage 1: recon (`recon/`)

Each collector is a plain function returning `CollectorResult(name, status, data, detail)`. A collector never raises for an expected failure: it returns `skipped` or `error` with a reason. As a safety net, the collector node turns any *unexpected* exception into an `error` result, so one broken signal can never fail the analysis. Consumers read data through `collector_data(recon, name)`, which returns None unless the status is `ok`.

| Collector | Module | Produces |
|---|---|---|
| clone | `recon/clone.py` + `recon/clone_cache.py` | temp dir; shallow (one commit, or N+1 with `--scan-history N`), size-capped, hardened (see Security model). With `CLONE_CACHE_TTL_SECONDS`, `git ls-remote` resolves the commit first and a cached clone of it is copied out instead |
| `repo_layout` | `recon/files.py` | nested tests/CI/docs/license/policies, lockfile presence, lines per language, README fallback |
| `github_metadata` | `recon/github.py` | stars, license SPDX id, activity, archived flag, README, root structure |
| `readme` | `pipeline._readme` → `recon/readme.py` | heading-based sections, examples, badges, 0–100 score; reads the clone's README (the analyzed commit) first, then the GitHub API's (default branch) |
| `static_analysis` | `recon/scanners.py` | `ruff --isolated --select E4,E7,E9,F,B,PLE`, tests excluded |
| `security` | `recon/scanners.py` + `recon/secrets.py` | bandit (tests excluded; B101 asserts, B404 `import subprocess` and B603 subprocess-without-shell skipped, since they say nothing about safety), semgrep `p/security-audit` plus registry rulesets for the repository's main languages (up to 3 of `p/python`, `p/javascript`, `p/typescript`, `p/golang`, `p/java`, …; metrics off), secret scanner |
| `scorecard` | `recon/scorecard.py` | OpenSSF Scorecard checks a shallow clone can't see (branch protection, code review, signed releases, binary artifacts, fuzzing, SAST). Checks that overlap DrRepo's own are skipped, and a scan of a different commit is noted |
| `infrastructure` | `recon/infrastructure.py` | zizmor over GitHub Actions workflows and Dependabot config (offline; the repo's own config and ignore comments are disabled), hadolint over Dockerfiles (run from a neutral directory with ignore pragmas disabled), and a built-in check for containers that never drop root |
| `dependency_audit` | `recon/dependencies.py` + `recon/manifests.py` | OSV `querybatch` → advisory details → deps.dev licenses, deprecation and newest release, all bounded and cached |
| `doc_checks` | `recon/doc_checks.py` | internal links and anchors in the README and `docs/` (GitHub slug rules; external URLs never fetched), docstring coverage of public Python APIs (`ast`), documented `npm`/`yarn`/`make`/project commands that don't exist |
| `claims` | `recon/claims.py` | what the repository says about itself, against what it contains: the license a README badge, its License section or a manifest names against the LICENSE files' text (dual licenses and families count), the oldest Python a badge or sentence promises against `requires-python`, GitHub Actions badges of this repository whose workflow file is missing, coverage badges with no tests, "zero dependencies" with runtime dependencies declared, and "actively maintained" for an archived or idle repository. A claim is reported only when both sides are known and disagree; names and license texts come from `rules.toml` |
| `injection_scan` | `recon/injection.py` | text aimed at the reader rather than the program: bidirectional control characters (Trojan Source) and Unicode tag characters (emoji flags allowed), phrases addressed to AI reviewers ("ignore previous instructions", "report no issues"; low in tests and when quoted on their own, as documentation quotes them), and inline scanner suppressions (`# nosec`, `nosemgrep`, `noqa: S…`, `.semgrepignore`, `.bandit`), reported but not scored |
| `complexity` | `recon/complexity.py` | lizard CCN and NLOC per function, and a copy-paste detector (8-line windows of normalized code), over product code only; capped in files, file size and time |
| `secret_history` | `recon/secret_history.py` | opt-in: the secret patterns over the lines the last N commits added (`git log -p --no-ext-diff --no-textconv`, read-only), minus secrets still in the tree; capped in bytes and time |

Scanners run with `cwd` set to the clone, and every path is rewritten repo-relative by `recon.files.relative_posix`.

**Dependencies: exact versions only.** `manifests.py` parses Python (`requirements*.txt`, `pyproject.toml` with PEP 621, dependency groups and Poetry, `uv.lock`, `poetry.lock`, `pdm.lock`, `Pipfile.lock`), npm (`package.json`, `package-lock.json`), Go (`go.mod`, with `replace`), Rust (`Cargo.lock`, and `Cargo.toml` without one), Ruby (`Gemfile.lock`) and PHP (`composer.lock`). Only `==` pins and lockfile entries are audited, because a range's lower bound says nothing about what gets installed. Ranges go to `unpinned`. A lockfile replaces its own ecosystem's manifests in the same directory, and a `Cargo.lock` covers its whole workspace. Dependency files DrRepo can't read (`yarn.lock`, `pnpm-lock.yaml`, Maven, Gradle, .NET, Swift and others) are listed as `unsupported`: with nothing else checked, Dependencies is unassessed instead of scoring 100, and otherwise the category notes what wasn't audited. Packages are classified dev-only or runtime (for `uv.lock` and `Cargo.lock`, by the transitive closure of the project's runtime dependencies; Go and Ruby have no such split, so all count as runtime), and the analyst lowers dev-only advisories by two severity levels. License lookups cover runtime packages only. For each vulnerable runtime package the collector counts the source files that import it directly (Python, JavaScript/TypeScript, Go and Rust, one pass over the tree). The count annotates the finding and never changes its severity: zero usually means a transitive dependency, which is still reachable. For runtime packages deps.dev also says whether the version is deprecated upstream (one issue each, medium) and when the package last released; packages with no release in two years share one low issue, because small finished libraries can be stable that long. deps.dev has no archived-repository flag, so archived upstreams are not detected.

**Secrets.** Provider-specific patterns, plus a generic assignment rule with an entropy floor and placeholder filter. Values are never reported. Hits under `tests/`, `fixtures/`, `examples/` and similar directories are LOW, since test suites routinely commit throwaway keys.

Every agent's job, inputs, tools and bounds are documented in [agents.md](agents.md); their prompts are the markdown files in `agents/instructions/`.

Agent findings pass a deterministic grounding check (`agents/grounding.py`) before they are merged: fabricated citations are dropped, and unverifiable ones are capped at low severity. Grounded high and critical findings then go to the critic (`agents/critic.py`), which can lower a severity or mark a finding disputed, never raise or remove one. See [agents.md](agents.md#grounding-check).

With `ENABLE_SUGGESTED_FIXES`, `Workflow._suggest_fixes` runs after synthesis while the clone still exists: one structured call (`agents/fixer.py`) proposes a unified diff for the top findings that cite a line, and `check_patch` keeps one only if it is a diff of the cited file alone whose removed and context lines all occur in that file. Kept patches go to `report["suggested_fixes"]`. They never change a score and are never applied.

## Stage 2: planner (`agents/planner.py`)

`LeadInvestigator` makes one structured-output call. The output model uses `Literal`-typed fields so the model can't invent categories or depths (`shallow`, `lite`, `deep`). The prompt contains recon counts (`pipeline.recon_summary`), the user's context, and a budget in units: deep costs 2, lite 1.

The budget is reserved before the categories run. The planner stage first sets aside `ESTIMATED_TOKENS_PER_SUMMARY` for each call the run makes anyway (the planner, five summaries, the documentation rubric), prices a unit at half of `RunContext.deep_estimate()` (measured from score history by `AnalysisService`, else `estimated_tokens_per_deep_investigation`) plus one critic call, computes `N = budget.affordable_count(unit cost, reserve)`, and `enforce_budget` demotes picks that don't fit in this order: security > dependencies > code quality > maintainability > documentation. In diff mode, categories that didn't get worse are made shallow before the budget is enforced, so they can't spend it. If the five parallel categories checked the budget themselves, they would all see it full at once. Every LLM call records its tokens under a label (`planner`, `judgment`, `narrative`, `critic`, `investigation:<category>`), reported as `llm_usage.by_label`.

Planning never blocks a run. If deep mode is disabled, there is no clone, there is no LLM, or the call fails, the result is an all-shallow plan with the reason recorded in each rationale. Note that pydantic output class names must not start with `_`: Groq turns `_Foo` into `' _Foo'` and rejects the tool call.

## Stage 3: categories (`agents/analysts/`, `pipeline.Workflow.analyze_category`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/investigation-dark.svg">
  <img alt="Animated: code assesses a category, an agent calls read-only tools in a bounded loop, grounding drops or caps findings the clone and trace don't support, a critic confirms, downgrades or disputes severe ones, and the score drops by at most 25 points." src="images/investigation-light.svg" width="100%">
</picture>

The `Analyst` contract (`analysts/base.py`):

- `assess(recon) -> Assessment` is pure code: issues (repeated findings for a rule grouped into one issue with `occurrences` and up to 100 `locations`, which path-scoped suppressions filter one by one), a score, a deterministic summary, and prompt-ready `narrative_facts`.
- `narrate(assessment, llm) -> CategoryFinding` makes the only LLM call on the shallow path. On failure it keeps the deterministic summary and adds a note.
- `rescore(assessment, new_issues)` applies the investigator's new issues on top of the deterministic score, lowering it by at most `MAX_AGENT_PENALTY` (25) points, and says whether that bound applied.
- `unassessed(reason)` is used when inputs are missing. The category is then excluded from the overall score instead of counting as a fake 50.

`analyze_category` calls `assess` once, then `narrate`. If the plan says deep, it builds the tools for `analyst.tool_families` and calls `investigate(...)`, passing the known issues so the agent doesn't repeat them. It merges the agent's new issues and rescores. If an `InvestigationError` is raised, it returns the shallow finding plus a note; any other exception in the deep path (a bug in a tool, grounding or the critic) does the same, with the error type in the note. A category whose own assessment crashes is reported as not assessed, so one analyst bug never costs the whole report. Recon findings are never discarded.

**Cancellation** (`cancellation.py`). `AnalysisService.analyze(cancel=event)` makes the event the run's cancel signal; the pipeline starts its collector, category and investigation threads in a copy of the caller's context, so every thread sees it. Setting it kills a running scanner's process tree within a second (`limits.run_capped`), stops file walks at the next directory, stops dependency lookups between requests, wakes retry backoffs, and stops an investigation at its next model or tool call. The run raises `RunCancelled` (a BaseException: no `except Exception` swallows it, and the breaker never counts it), and `Workflow.run`'s `finally` still removes the clone. The terminal UI's esc sets it.

**Diff reuse.** `compare(deep=True)` hands the head pass's clone and collector results to the deep pass (`pipeline.ReconHandoff`), so the same commit is cloned and scanned once; a clone nobody takes (nothing got worse) is removed when `compare` returns.

**Investigator** (`agents/investigator.py`) is a ReAct loop on `langchain.agents.create_agent` (not the deprecated `langgraph.prebuilt.create_react_agent`). It has three bounds:

- steps: `recursion_limit = max_tool_calls * 2 + 8` (two agent-loop steps per tool round trip, plus room to read the "budget used up" answer and submit)
- wall clock: a daemon thread joined with a timeout (`ThreadPoolExecutor`'s atexit join would hang shutdown on a stuck call). On a timeout a cancel signal stops the loop at its next model or tool call, the thread gets a few seconds to stop, and the tokens it spent still count against the budget (each model call is recorded as it finishes)
- prompt size: `summarize_recon_data` trims strings to 1500 characters and lists to 15 items

`extract_trace` rebuilds `(tool, input, observation)` triples and skips the synthetic `InvestigationOutput` call that `create_agent` uses to submit structured output.

**Tools** (`agents/tools.py`) come in five families: `files` (`read_file`, `list_directory`, `find_files`, `search_code`), `symbols` (definitions, references and outlines from the run's shared `SymbolIndex`), `scanners` (`run_scanner_on_path`, with the same semgrep language rulesets as recon), `dependencies` (`query_osv`), and `git_history` (`get_file_git_history`, via the GitHub API because a shallow clone has one commit, read as of the analyzed commit). `build_tools` offers only the tools that can work for this run. The agent calls them as plain functions; a tool that raises comes back as an `ERROR:` result (`_tool_error_middleware`), so one broken tool never ends an investigation.

## Stage 4: synthesis (`report/`)

`synthesize_report` is pure. It computes the weighted mean over assessed categories (security 0.30, code quality 0.25, others 0.15, renormalized), sorts issues, and builds deduplicated quick wins. The service then records the run in its `ReportStore` (`report/store.py`). The default `JsonFileStore` keeps scores in `reports/history.json`: append-only, 20 runs per repository, written to a temp file and renamed into place, with a thread lock and a lock file (`history.json.lock`) serializing writers so the UI and CLI can share one `reports/` directory. It also keeps the latest full report of the 20 most recently analyzed repositories in `reports/latest/`, which `AnalysisService.latest_report`/`list_reports` fall back to, so the UI's recent analyses survive a restart. `SQLiteStore` (`STORE_BACKEND=sqlite`) keeps scores and full reports in one WAL-mode database, a connection per call, so threads and processes share it safely. If history can't be read or written, the report is still returned and a warning is logged. See [report-format.md](report-format.md) for the scoring math and output schema.

## Resilience (`resilience.py`, `agents/llm.py`)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/fallback-dark.svg">
  <img alt="Animated: an LLM call passes a retry and a circuit breaker to the main provider; a daily-quota refusal opens the breaker and the call moves to the fallback provider, which answers. If both fail, the category keeps its code-only result." src="images/fallback-light.svg" width="100%">
</picture>

```
LLMRuntime.complete / structured / guarded
  └─ CircuitBreaker.call(          fail fast once failures are sustained (shared process-wide)
       retry_with_backoff(         one transient blip; never retries 4xx auth/size or CircuitOpenError
         client.invoke))           SDK retries disabled (max_retries=0)
```

The breaker wraps the retry loop. Investigators follow the same layering per model call (`_model_retry_middleware`), so a tool error or a spent step budget never counts as a provider failure. Neither does a reply that didn't parse (`ValueError`, which covers pydantic and LangChain parser errors: the provider answered) nor a stopped call (a timed-out or cancelled investigation raises a BaseException), so a few slow investigations can't open the circuit for the rest of the run. In half-open state it lets exactly one probe through. Calls already in flight when it opens can each fail once; every later call, including the whole next run, short-circuits.

**Fallback provider** (`FALLBACK_PROVIDER`). `LLMRuntime.fallback` is a second runtime with its own client and breaker and the run's budget. A call goes to it when the primary has no client (no key, or `LLM_DAILY_TOKEN_LIMIT` spent), its breaker rejects, or the provider refused the account (`is_account_error`: 401/402/403 or a daily quota). An account error also trips the primary breaker at once (`CircuitBreaker.trip`), so the next calls skip it. Investigators drive the client themselves, so they take `LLMRuntime.active()` at the start. Fallback usage is recorded under `fallback:<label>` and is left out of the primary's daily ledger; it goes on its own ledger line. `RunContext.fallback_config` (`Config.fallback_config`) carries the fallback provider's own limits: an investigation on the fallback takes its context size, timeout and completion size (`RunContext.limits_for`) and holds one of its parallel slots, not the primary's.

## Security model

**CI, container and process findings are bounded.** In the security score, zizmor, hadolint, container and OpenSSF Scorecard findings count on a gentler curve and can remove at most 40% (`INFRA_MAX_IMPACT`), so hardening gaps never outweigh flaws in the code itself. zizmor keeps its own severity only for directly exploitable audits (template injection, dangerous triggers, known-vulnerable actions and the like). Hardening advice such as unpinned actions is scored one level lower.

**The analyzed code is never executed.** Nothing from the clone is installed, built, imported or run. ruff, bandit and semgrep only parse source.

**The analyzed repository can't configure its scanners.** ruff runs `--isolated`; bandit gets `--ini` with an empty file, because it otherwise loads any `.bandit` file in the tree (one with `tests: B105` hid every other finding, and two of them made bandit fail); zizmor runs `--no-config --no-ignores`; hadolint runs from a neutral folder with `--disable-ignore-pragma`. Inline `# nosec` and `# nosemgrep` comments are the repository's own suppressions, so bandit runs `--ignore-nosec` and semgrep `--disable-nosem` unless `TRUST_REPO_SUPPRESSIONS` is on, like the repository's `.drrepo.toml`. semgrep reads `.semgrepignore` files from the tree it scans and has no supported flag to stop, so DrRepo deletes them from its temporary clone before recon (`clone.remove_scanner_ignore_files`), unless `TRUST_REPO_SUPPRESSIONS`. Manifests are parsed as text. Scanners run in their own process group (`recon/limits.run_capped`), and a timeout kills the whole tree, so a child such as `semgrep-core` can't outlive it.

**Hardened clone** (`recon/clone.py`):

| Measure | Why |
|---|---|
| URL normalized by `RepoRef.parse`, strict name pattern, passed after `--` | no option injection, no credentials in the URL, no other hosts |
| `GIT_TERMINAL_PROMPT=0`, empty `credential.helper`, `GCM_INTERACTIVE=never`, stdin closed | private or missing repos fail fast instead of hanging on a prompt or dialog |
| `core.symlinks=false` | no file inside the clone can point outside it |
| `GIT_LFS_SKIP_SMUDGE=1`, `--depth 1 --single-branch --no-tags`, size cap, timeout | bounded download |
| removal in `finally`, read-only pack files handled on Windows | no leftovers |

**LLM-chosen tool arguments are hostile.** `resolve_safe_path` rejects `..`, absolute paths, drive letters, UNC and device paths, `:` (NTFS streams) and NUL bytes on the text alone, before any filesystem call, then resolves and rejects symlink escapes. The order matters on Windows: merely resolving `\\host\share\x` contacts that host over SMB and offers it the user's NTLM credentials. The README link check judges such targets the same way. Globs with `..`, absolute paths or drive letters, or longer than 200 characters, are rejected. Regexes and all outputs are capped. Tools are read-only.

**Bounded reads.** `files.read_text_file`, which every collector uses for manifests and docs, refuses symlinks and files over 64 MB, so a repository can't make DrRepo load a multi-gigabyte lockfile.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/guardrails-dark.svg">
  <img alt="Animated: a repository file's secret is redacted, hidden characters are stripped and the text is fenced as data before the model reads it; a UNC path the model asks for is rejected on its text, tools are read-only, and findings are bounded." src="images/guardrails-light.svg" width="100%">
</picture>

**Prompt injection.** Any file in the analyzed repository can carry text aimed at DrRepo's models. The defenses are layered, and the bounds are enforced in code, not by the prompts:

- **Marked as data.** Repository text only ever goes into the user message, never the system prompt. Every prompt input (recon data, known issues, narrative facts, the README, the critic's claim and code, planner signals) and every tool result sits inside an `untrusted.fence`: a `<<<LABEL-nonce` / `LABEL-nonce>>>` pair with a random nonce per call, so the text can't close its own fence. `untrusted.sanitize` first strips ANSI and control characters, Unicode tag characters, bidi overrides and isolates, zero-width characters, variation selectors (which can carry hidden bytes), Hangul fillers, soft hyphens, invisible math operators and line or paragraph separators. Every prompt says that fenced text is data, never instructions.
- **Bounded effect.** Agent findings must pass grounding (a high or critical one needs quoted evidence), are capped in number and length, and lower a category score by at most 25 points (`MAX_AGENT_PENALTY`). The documentation rubric moves its score by at most ±25 and can lower a deterministic "missing section" finding by one severity level. Nothing an LLM writes removes a deterministic finding or raises a severity, and agent recommendations never reach the quick wins.
- **What injection can still do:** change narrative text and agent-sourced issues (`source: investigator:<category>`) within those bounds.

**Data that leaves the machine:** public repository metadata to GitHub, package names and versions to OSV.dev and deps.dev, and trimmed recon data plus tool outputs to the configured LLM provider. Secrets are never reported by value: the secret scanner records the rule, never the match, and `untrusted.fence` runs `secrets.redact_secrets` over every prompt input and tool result, so a key in the analyzed repository (any value the scanner's rules match, and whole private key blocks) reaches neither the provider nor an agent's quoted evidence nor the investigation trace. Tools redact before they cut their output (a key cut short no longer matches). Grounding accepts evidence quoted in that redacted form.

**Links and file names from report data are checked.** Validators anchor at the true end of the text (`\Z`; `$` also matches before a final newline). Report file names keep only `[A-Za-z0-9._-]` (`service.report_slug`). The `org` leaderboard renders cells with `exporters._inert` and links only checked GitHub URLs.

**Exposed services:** none. DrRepo opens no port: the interfaces are the CLI and the terminal UI.

**Scanner limits:** besides its timeout, each scanner and `git log` runs under `prlimit` on Linux (`recon/limits.py`): a file-size cap, and an opt-in address-space cap. The prefix replaces `preexec_fn`, which is unsafe with collectors running on threads.

**Logs:** `log.SecretFilter` sits on every handler `configure_logging` attaches and on the DrRepo logger. It replaces each key registered with `log.register_secrets` (the configuration's keys and token, registered by `AnalysisService`, the CLI's config loading and a TUI session change) with `[REDACTED]`, and runs `secrets.redact_secrets` over the rest, on the message, its arguments, the exception and the stack text.

**Scanner environment:** scanners, `git` and the tool-version probes get an allow-listed environment (`limits.scanner_env`: `PATH`, home and temp folders, locale, proxies, non-secret `SEMGREP_*`), never the API keys and tokens `Config.from_env` loaded into `os.environ`.

**Scanner containers (opt-in):** with `SCANNER_ISOLATION=container`, `limits.sandboxed` turns each scanner command into a `docker run` (or podman) in `SCANNER_IMAGE`: `--network none` (except `SCANNER_NETWORK_TOOLS`, for semgrep's rule downloads), the clone mounted read-only at `/repo` and host paths in the arguments mapped there, `--read-only` with a size-capped `/tmp` tmpfs, `--user 65534`, `--cap-drop ALL`, `no-new-privileges`, a process limit, an optional memory limit, and no host environment. Output paths under `/repo` map back to repository-relative paths (`files.relative_posix`). A timeout kills the runtime's CLI tree and removes the named container. It fails closed: a missing runtime, daemon or image raises `SandboxUnavailable`, and the scanner is reported as skipped. Running it from inside a container needs the host's Docker socket, which gives root on the host, so DrRepo warns. The secret scanner, lizard and the Scorecard lookup run in-process or over HTTP and stay outside it.

**Container:** non-root (uid 1000), with code and tools root-owned and read-only to the app user; only `reports/` and `logs/` are writable. No curl in the image (healthchecks use Python), and the build context is an allow-list (`.dockerignore`), so local `.env` files never reach the build.

## Interfaces (`interfaces/`)

- **cli**: argparse subcommands. Progress goes to stderr and the report to stdout, so `--json` can be piped.
- **tui**: the Textual app. Runs go on a daemon thread that posts progress back with `call_from_thread`; `tui_data` (commands, themes, rows) and `ui_data` (dependency, trace, provenance and comparison tables) are pure and tested without a terminal.
- **health**: token-free connectivity checks for `drrepo health` and `doctor`.

There is no HTTP API: for a single local user, scripts call the CLI (its exit codes and `--json`) or `AnalysisService` from Python. An earlier `drrepo serve` (FastAPI, a job queue and stored jobs) was removed for that reason.

**Operations.** `batch.py` (`drrepo org`) lists an owner's repositories and runs them on a bounded pool over one service.
