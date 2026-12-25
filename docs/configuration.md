# Configuration

Every setting and its default is in one file, [`src/drrepo/defaults.toml`](../src/drrepo/defaults.toml), grouped into sections with a comment on each. Its `[providers.<name>]` tables hold per-provider defaults, applied when `MODEL_PROVIDER` is that provider (today only `groq`, for its free tier). Don't edit the file to change a setting; override it with an environment variable named after the key in upper case (`max_tokens` becomes `MAX_TOKENS`), set in the shell, `.env.local` (machine-specific, never committed) or `.env`. The order, each layer winning over the next: real environment variables, `.env.local`, `.env`, the provider's table, the file. API keys are never in the file; they come from the environment only. `--env-file` names another `.env` file, and its `.local` sibling is read too. Under those, in every folder, come the per-user `.env.local` and `.env` (in `%LOCALAPPDATA%\drrepo` on Windows, `~/.config/drrepo` on Linux, `~/Library/Application Support/drrepo` on macOS) (`drrepo keys import <file> --move` moves keys there), so the full order is: real environment variables, `.env.local`, `.env`, the per-user `.env.local`, the per-user `.env`, the provider's table, the file. `Config.from_env()` is the only code that reads the environment, and `Config()` built in code gets the file's defaults without any provider table.

The tables below list each variable with its default. Invalid values (`ENABLE_SEMGREP=maybe`, `MAX_TOKENS=lots`, an unknown provider) fail at startup with a `ConfigurationError` that names the variable. Booleans accept `true/false/1/0/yes/no/on/off`. Values are also range-checked however `Config` is built (from the environment or in code): timeouts, limits and the breaker threshold must be at least 1, the token budget and breaker timeout must not be negative, `TEMPERATURE` must be 0–2, and `LOG_LEVEL` must be a standard level name. `Config` is immutable; derive variants with `dataclasses.replace`.

## LLM provider

| Variable | Default | Notes |
|---|---|---|
| `MODEL_PROVIDER` | `groq` | `groq`, `openai`, `anthropic` (extra `anthropic`), `openrouter` (one key, hundreds of models), or `ollama` (extra `ollama`, local models: code never leaves the machine) |
| `MODEL_NAME` | provider default | groq `openai/gpt-oss-120b` (Groq retired `llama-3.3-70b-versatile`), openai `gpt-4o-mini`, anthropic `claude-sonnet-5-5`, openrouter `openai/gpt-oss-120b` (OpenRouter ids are `vendor/model`), ollama `llama3.1`. Must support tool calling for deep mode |
| `MODEL_NAME_PLANNER` | `MODEL_NAME` | model for the Lead Investigator and the documentation rubric (structured output) |
| `MODEL_NAME_NARRATIVE` | `MODEL_NAME` | model for the short category summaries (a small, cheap model is fine) |
| `MODEL_NAME_INVESTIGATION` | `MODEL_NAME` | model for deep tool-calling investigations (pick your most reliable tool-user) |
| `MODEL_NAME_CRITIC` | `MODEL_NAME` | model for the critic's second look at severe agent findings (a different model family makes it more independent) |
| `GROQ_API_KEY` | — | required when the provider is `groq` |
| `OPENAI_API_KEY` | — | required when the provider is `openai` |
| `ANTHROPIC_API_KEY` | — | required when the provider is `anthropic` |
| `OPENROUTER_API_KEY` | — | required when the provider is `openrouter` |
| `USE_KEYRING` | `false` | also read keys from the OS keyring (Windows Credential Manager, macOS Keychain, Secret Service; service `drrepo`, one entry per variable) when the environment and `.env` files don't set them. `drrepo keys set --keyring` stores a key there and turns this on. Needs the `keyring` extra (`uv sync --extra keyring`); an unreadable keyring only leaves the key unset |
| `FALLBACK_PROVIDER` | empty | a second provider (any of the above, with its key) for when the first can't serve: its circuit breaker opened, it refused the account (daily quota, no credits, rejected key), or `LLM_DAILY_TOKEN_LIMIT` is spent. Its calls show as `fallback:<label>` in `llm_usage.by_label` and don't count toward the primary's daily limit. Work on it runs under its own provider's limits (`[providers.<name>]`: context size, parallel investigations, daily limit), and a fallback whose daily limit is spent isn't used |
| `FALLBACK_MODEL_NAME` | provider default | the fallback's model, for every role |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama server for the `ollama` provider (no key) |
| `OPENAI_BASE_URL` | empty | any OpenAI-compatible endpoint (OpenRouter, Gemini, Cerebras, Mistral, DeepSeek, NVIDIA, vLLM…) with `MODEL_PROVIDER=openai`; needs `OPENAI_API_KEY` and `MODEL_NAME` |
| `STRUCTURED_OUTPUT_METHOD` | empty | how structured outputs are requested: `function_calling`, `json_schema` or `json_mode`. Empty is the provider's default, or `function_calling` with `openrouter` or when `OPENAI_BASE_URL` is set (compatible servers support it more widely) |
| `TEMPERATURE` | `0.3` | not sent to Anthropic or to OpenAI's reasoning models (`o1`, `o3`, `o4-mini`, `gpt-5`): they accept only their default |
| `MAX_TOKENS` | `2000` | max completion tokens per call |
| `LLM_REQUEST_TIMEOUT_SECONDS` | `60` | per HTTP request to the provider |

All roles share one circuit breaker and one per-run token budget, so routing roles to different models can't hide an outage or double the spend. `drrepo health` checks that the provider offers every configured model. Optional providers are installed as extras: `uv sync --extra anthropic` or `uv sync --extra ollama` (`pip install "drrepo[anthropic]"` from a wheel).

Set a key with `drrepo keys set <provider>`: hidden input, saved to `.env.local`, checked without spending tokens (see [usage](usage.md#cli)).

If the provider's key is missing, DrRepo runs without an LLM: findings and scores are produced as usual, summaries come from templates, and the plan is all-shallow.

## GitHub

| Variable | Default | Notes |
|---|---|---|
| `GH_TOKEN` (or `GITHUB_TOKEN`) | — | optional. Raises the API limit from 60 to 5000 requests/hour. A token with no scopes is enough for public repositories |

## Clone and collectors

| Variable | Default | Notes |
|---|---|---|
| `CLONE_TIMEOUT_SECONDS` | `60` | |
| `CLONE_MAX_SIZE_MB` | `300` | larger clones are deleted and clone-based collectors are skipped |
| `CLONE_CACHE_TTL_SECONDS` | `0` | reuse a clone of the same commit for this long (`0` = off). Worth it for the UI and `drrepo diff --deep` |
| `CLONE_CACHE_MAX_MB` | `2000` | the cache's size cap; the oldest entries go first |
| `CLONE_CACHE_DIR` | system temp `drrepo-clone-cache` | where cached clones live. On Linux and macOS it must belong to you and be writable only by you (another user could otherwise plant a clone); if not, the cache stays off with a warning |
| `ENABLE_SCANNER_LIMITS` | `true` | on Linux, run scanners and `git log` under `prlimit` caps |
| `SCANNER_FILE_SIZE_MB` | `512` | largest file a scanner process may write |
| `SCANNER_MEMORY_MB` | `0` | address-space cap per scanner process (`0` = off; tools like hadolint reserve far more virtual memory than they use). In container mode, the container's memory limit |
| `SCANNER_ISOLATION` | `process` | `process`: scanners run on this machine. `container`: each scanner (ruff, bandit, semgrep, zizmor, hadolint, and the history scan's `git log`) runs in a throwaway container: no network, the clone mounted read-only, read-only root file system, `/tmp` capped at `SCANNER_FILE_SIZE_MB`, user `nobody`, no capabilities, at most 256 processes, none of the host's environment. Fails closed: without the runtime or image, those scanners are reported as skipped and never fall back to the host |
| `SCANNER_CONTAINER_RUNTIME` | `docker` | `docker` or `podman`, found on `PATH` |
| `SCANNER_IMAGE` | `drrepo:latest` | an image with the scanners on `PATH`; DrRepo's own image works (`docker build -t drrepo .`) |
| `SCANNER_NETWORK_TOOLS` | `semgrep` | container mode: tools that may use the network (semgrep downloads its rulesets); comma-separated |
| `COLLECTOR_TIMEOUT_SECONDS` | `120` | per scanner subprocess and HTTP client |
| `ENABLE_SEMGREP` | `true` | semgrep is the slowest scanner and downloads its ruleset. It runs only if installed (`uv tool install semgrep`) |
| `ENABLE_BANDIT` | `true` | |
| `ENABLE_DEPENDENCY_AUDIT` | `true` | OSV.dev lookups |
| `ENABLE_LICENSE_AUDIT` | `true` | deps.dev license lookups (runtime dependencies only, max 30) |
| `ENABLE_MAINTENANCE_AUDIT` | `true` | deps.dev deprecation flags and newest release dates (runtime dependencies only, max 30): deprecated packages, and packages with no release in two years |
| `ENABLE_COMPLEXITY_METRICS` | `true` | lizard cyclomatic complexity and function length, and copy-paste detection, over product code in 20 languages (tests, examples, docs and vendored code excluded) |
| `SCAN_HISTORY_COMMITS` | `0` | opt-in: also scan the lines the last N commits added for secrets (`--scan-history N`). The clone then fetches N+1 commits, which counts toward `CLONE_MAX_SIZE_MB`; at most 1000 |
| `LICENSE_DENY` | empty | comma-separated SPDX ids (case-insensitive). A runtime dependency under one is a high `license-denied` issue |
| `LICENSE_ALLOW` | empty | comma-separated SPDX ids. A runtime dependency under any other known license is a medium `license-not-allowed` issue |
| `ENABLE_WORKFLOW_AUDIT` | `true` | zizmor over the repository's GitHub Actions workflows (offline) |
| `ENABLE_DOCKERFILE_AUDIT` | `true` | hadolint plus a root-user check over the repository's Dockerfiles |
| `ENABLE_SCORECARD` | `true` | OpenSSF Scorecard lookup (public API; repositories without a published Scorecard are skipped) |

Setting either license variable replaces the built-in heuristic (copyleft dependencies in a permissively licensed repository). Dependencies with no license metadata are not policy violations; compound expressions such as `MIT OR Apache-2.0` are matched as written.

## Agentic investigation

| Variable | Default | Notes |
|---|---|---|
| `ENABLE_DEEP_INVESTIGATION` | `true` | `false` = every category shallow (the CLI equivalent is `--shallow`) |
| `ENABLE_LLM_JUDGMENT` | `true` | bounded LLM judgment that can adjust a score: the documentation rubric, at most ±25 points. `false` = README metrics only |
| `ENABLE_SUGGESTED_FIXES` | `false` | after the report is built, one LLM call proposes a unified diff for the most severe findings that cite a line (`drrepo audit --fixes` for one run). A patch is kept only if it touches the cited file alone and every removed or context line is in that file; kept ones go to `suggested_fixes`, the Markdown and HTML reports and the terminal UI's `/details`. They are suggestions: never applied, and scores don't change. Budget line `fixes` |
| `MAX_SUGGESTED_FIXES` | `5` | findings sent to the fixer |
| `ENABLE_AGENT_CRITIC` | `true` | re-check grounded high/critical agent findings; the critic can lower a severity or mark a finding disputed, never raise or remove one |
| `MAX_TOOL_CALLS_PER_INVESTIGATOR` | `8` | step budget per investigation |
| `MAX_AGENT_ISSUES_PER_CATEGORY` | `10` | agent findings kept per investigation, most severe first |
| `INVESTIGATOR_TIMEOUT_SECONDS` | `90` (`240` on Groq) | wall-clock budget per investigation |
| `INVESTIGATION_CONTEXT_TOKENS` | `32000` (`7000` on Groq) | most tokens one investigator request may use (system prompt, tool schemas, conversation, plus `MAX_TOKENS` for the reply). Older tool results are cleared and long ones cut to stay under it |
| `LLM_MAX_PARALLEL_INVESTIGATIONS` | `0` (`1` on Groq) | investigations allowed at once (`0` = unlimited); `1` runs them one after another |

## Resilience and cost

| Variable | Default | Notes |
|---|---|---|
| `ENABLE_LLM_CIRCUIT_BREAKER` | `true` | shared across parallel nodes and across runs in one process |
| `LLM_CIRCUIT_BREAKER_THRESHOLD` | `3` | consecutive failed logical calls before opening |
| `LLM_CIRCUIT_BREAKER_TIMEOUT_SECONDS` | `300` | open time before one probe call is allowed |
| `ENABLE_LLM_BUDGET_TRACKING` | `true` | |
| `LLM_TOKEN_BUDGET_PER_RUN` | `60000` | reset at the start of every run |
| `ENFORCE_LLM_TOKEN_BUDGET` | `true` | no LLM call starts that the rest of the budget can't cover: summaries fall back to automated text, an investigation that can't afford its first request is skipped, and one that runs out stops calling tools and submits what it found. `false`: the budget only sizes the plan |
| `LLM_DAILY_TOKEN_LIMIT` | `0` (`200000` on Groq) | tokens all runs on this machine may use in any 24 hours, per provider (`0` = no limit). Usage is kept in `llm_usage.json` next to the store. A run's budget shrinks to what is left, and runs in progress in the same process hold theirs, so parallel runs (`drrepo org`, API workers) share the limit; with less than one summary's worth left the run is deterministic. Needs `ENABLE_LLM_BUDGET_TRACKING`. `drrepo doctor` shows the last 24 hours' usage |
| `ESTIMATED_TOKENS_PER_DEEP_INVESTIGATION` | `12000` (`30000` on Groq) | expected cost of one deep investigation (a lite one costs half) until score history has measurements; measured estimates stay within ¼× and 4× of this |
| `LLM_COST_PER_MILLION_TOKENS` | `0` | blended USD price per million tokens, for the estimated cost in `llm_usage.estimated_cost_usd`, the CLI summary and the terminal UI's live meter (`0` = no estimate). One number for input and output, so it is an estimate |
| `ESTIMATED_TOKENS_PER_SUMMARY` | `1500` | expected cost of one summary, rubric, planner or critic call; the planner sets these aside before sizing investigations, so a tight budget still leaves room for every category's summary |
| `ENABLE_DEPENDENCY_LOOKUP_CACHE` | `true` | OSV and deps.dev answers, shared by every run in one process |
| `PERSIST_DEPENDENCY_CACHE` | `true` | also keep unexpired answers in `dependency_cache.json` beside the score history, so separate `drrepo` runs within `DEPENDENCY_CACHE_TTL_SECONDS` skip lookups already made. Delete the file to clear it |
| `DEPENDENCY_CACHE_TTL_SECONDS` | `3600` | a cached OSV/deps.dev answer is looked up again after this; failed lookups are never cached |
| `DEPENDENCY_CACHE_MAX_ENTRIES` | `20000` | per kind of lookup; the oldest entries are dropped first |
| `ENABLE_SCORE_HISTORY` | `true` | records each run so the next one shows deltas |
| `STORE_BACKEND` | `json` | `json`: scores in `reports/history.json` (20 runs per repository), the latest full report of the 20 most recently analyzed repositories in `reports/latest/`, API jobs in memory. `sqlite`: scores, full reports (200 runs per repository) and API jobs in `reports/drrepo.db`, safe for several processes |
| `STORE_PATH` | backend default | another file for the store |
| `DATA_DIR` | auto | one folder for `reports/` (report files, score history and ledgers) and `logs/`; empty means the current folder when it has a `.env` or `.env.local`, else the per-user folders: report files in `Documents/DrRepo` on Windows and macOS, the rest in the app folder (see "Where it reads and writes" in [usage](usage.md)) |
| `TUI_THEME` | `phosphor` | the terminal UI's colour theme: `phosphor`, `amber`, `synthwave`, `ice`, `paper`, or any built-in Textual theme (an unknown name falls back to `phosphor` with a notice) |
| `SUPPRESSIONS_FILE` | empty | suppression file (`.drrepo.toml` format) applied to every analysis |
| `TRUST_REPO_SUPPRESSIONS` | `false` | also honor the analyzed repository's own `.drrepo.toml` and its inline `# nosec` (bandit) and `# nosemgrep` comments. Enable only for your own repositories: otherwise a repository could hide its own findings |

## Logging

| Variable | Default | Notes |
|---|---|---|
| `LOG_FORMAT` | `text` | `json`: one JSON object per line (`timestamp`, `level`, `logger`, `message`, `exception`) |
| `LOG_LEVEL` | `INFO` | applies to the log file (`logs/app.log`, override with `--log-file`; `--log-file ''` disables it). The CLI console shows only warnings unless `-v` is passed |

## Tuning recipes

- **Fast and cheap:** `ENABLE_DEEP_INVESTIGATION=false ENABLE_SEMGREP=false` gives a typical run in under 30 seconds.
- **Free-tier Groq** (8,000 tokens per minute per model) is the default: `[providers.groq]` sets `LLM_MAX_PARALLEL_INVESTIGATIONS=1`, `INVESTIGATION_CONTEXT_TOKENS=7000`, `INVESTIGATOR_TIMEOUT_SECONDS=240` and `ESTIMATED_TOKENS_PER_DEEP_INVESTIGATION=30000`. Investigations then run one at a time, each request fits the per-minute limit, and rate-limit waits (the provider's `retry-after`) fit in the time budget. At about 5,000 tokens a request, only one or two model calls fit in a minute, so an investigation stops calling tools once the time left can't fit the calls it needs to submit, and the planner plans about one deep and one lite investigation per run. A run takes several minutes. If the provider keeps failing, the breaker opens after 3 failures and the rest of the run finishes deterministically. On a paid Groq tier, raise the first three in `.env.local` (for example `0`, `32000` and `90`) and lower the estimate (score history then measures it).
- **Thorough:** raise `LLM_TOKEN_BUDGET_PER_RUN` to `150000` and `MAX_TOOL_CALLS_PER_INVESTIGATOR` to `15`.
- **Batches on a free tier** (`drrepo org`, `drrepo eval`): `LLM_DAILY_TOKEN_LIMIT` keeps every run together under the provider's daily quota (Groq's free tier sets it to 200,000); once it is spent, later runs finish deterministically instead of failing on the provider's 429.
- **OpenRouter:** `MODEL_PROVIDER=openrouter`, `OPENROUTER_API_KEY=…`, and optionally `MODEL_NAME=anthropic/claude-sonnet-4.5` (any id from openrouter.ai/models).
- **Another provider through an OpenAI-compatible API:** `MODEL_PROVIDER=openai`, `OPENAI_BASE_URL=https://api.example.com/v1`, `OPENAI_API_KEY=…`, `MODEL_NAME=<a model that endpoint serves>`. If structured outputs fail, try `STRUCTURED_OUTPUT_METHOD=json_mode`.
