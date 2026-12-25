# Usage

## Install

```bash
uv run poe install             # `drrepo` on PATH, running this checkout at uv.lock's versions
uv tool install semgrep        # optional: the semgrep scanner, in its own isolated environment
cp .env.example .env           # optional settings (src/drrepo/defaults.toml lists them all)
drrepo keys set groq           # paste the key at the hidden prompt; also openai, anthropic, openrouter, github
drrepo doctor                  # verifies git, scanners, config, connectivity
```

Then open a **new** terminal (an open one doesn't see the new command) and type:

```bash
drrepo                         # the terminal UI; `drrepo --help` lists every command
```

`uv tool install` puts `drrepo` in uv's tool folder (`uv tool dir --bin`: `~/.local/bin`, on Windows `%USERPROFILE%\.local\bin`), so it runs from any folder, like `claude` or `copilot`. If the shell answers "command not found" or "not recognized", that folder isn't on `PATH`: run `uv tool update-shell` once, then open another terminal.

Without a clone, `uv tool install git+https://github.com/ak-rahul/DrRepo` installs the latest `main` (`@v5.0.0` for a release). Edit settings in a `.env` of your own then, since there is no `.env.example` beside it.

**Where it reads and writes.** `drrepo` reads `.env` and `.env.local` from the current folder, then the per-user `.env.local` and `.env` under them: a setting in the folder's files wins, and a key kept only in the per-user files works in every folder. `drrepo keys set` and the terminal UI's `/set-keys` save to the folder's `.env.local` when the folder has a `.env` or `.env.local`, and to the per-user one otherwise. To move keys you already have into the per-user file, run `drrepo keys import <file> --move` once (add `--keyring` for the OS keyring). An explicit `--env-file` is always used as given. Real environment variables (`GROQ_API_KEY`, `GH_TOKEN`) win over every file. Reports, score history and logs follow the same rule. In a project folder (one with a `.env` or `.env.local`, such as this checkout) they go to its `reports/` and `logs/`, as before. Anywhere else `drrepo` behaves like an installed app, so runs from different folders share their history. Report files, which you open and share, go where documents go; keys, score history, the LLM usage ledger, the watch list and the dependency cache stay in the per-user app folder, out of a Documents folder that OneDrive or iCloud may sync:

| | report files | keys, history and ledgers | log |
|---|---|---|---|
| Windows | `Documents\DrRepo` | `%LOCALAPPDATA%\drrepo` | `%LOCALAPPDATA%\drrepo\Logs\app.log` |
| macOS | `~/Documents/DrRepo` | `~/Library/Application Support/drrepo` | `~/Library/Logs/drrepo/app.log` |
| Linux | `~/.local/share/drrepo/reports` | `~/.local/share/drrepo` (keys in `~/.config/drrepo`) | `~/.local/state/drrepo/log/app.log` |

`drrepo open` shows the reports folder in the file manager (`drrepo open data` or `logs` for the others, `--print` for the path only); the terminal UI has `/open`. Windows' Documents folder is found where it really is, also when OneDrive moved it. On Linux the `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_STATE_HOME` variables move them. `DATA_DIR` puts `reports/` and `logs/` under one folder you choose (the Docker image sets `/app`), and `--output-dir`, `--log-file` and `STORE_PATH` still override single paths. `drrepo doctor` prints the folders in use. If no file has a key, it runs deterministically and the terminal UI's top bar names the missing key (`GROQ_API_KEY not set: deterministic only`). Don't start `drrepo` inside a folder you don't trust, such as a repository you downloaded: its `.env` would be loaded, and a setting like `OPENAI_BASE_URL` sends your API key to whatever server it names. DrRepo's own clones go to a temporary folder and are never read as configuration.

`uv run poe install` runs `uv tool install --editable '.[anthropic,ollama,keyring]' --reinstall` (every optional provider, and the keyring) with the versions in `uv.lock` as constraints (`build/drrepo-pins.txt`). A bare `uv tool install` ignores the lockfile and resolves the newest release of every dependency, which no test has run against. Close every running `drrepo` first: Windows locks the files of a running program, and the reinstall stops halfway with "Access is denied".

**Keeping it current.** With `--editable`, code changes in the checkout apply at once. A change to dependencies (a `git pull` that touches `pyproject.toml` or `uv.lock`) needs `uv run poe install` again; until then a command can fail with `ModuleNotFoundError`. A git install updates with `uv tool upgrade drrepo`. `uv tool uninstall drrepo` removes it.

For development, `uv sync` creates `.venv` with the dev tools too; there, `uv run drrepo ...` runs the same commands without the tool install.

`git` must be on `PATH`. Everything else is installed by uv.

semgrep is installed as a separate uv tool rather than a project dependency because it hard-pins old versions of `mcp`, `opentelemetry` and `wcmatch` (with known CVEs) that would otherwise be forced onto DrRepo. If it isn't installed, the security category runs bandit and the secret scanner and notes that semgrep was skipped. semgrep has no native Windows support; use WSL or the Docker image there. The Docker image includes it.

## CLI

```bash
drrepo quick https://github.com/owner/repo            # fast, deterministic: no LLM call at all
drrepo https://github.com/owner/repo                  # shorthand for `audit`
drrepo quick owner/repo                               # `owner/repo` works wherever a URL does
drrepo https://gitlab.com/group/sub/repo              # GitLab (subgroups too) and Bitbucket work as well
drrepo ./my-project                                   # a git repository on this machine: its committed code
drrepo audit https://github.com/owner/repo \
    --description "We're adopting this; focus on auth" \
    --format json,md,sarif -o reports/ --top 15
```

**Hosts.** GitHub, GitLab (`gitlab.com`, with subgroups) and Bitbucket (`bitbucket.org`) repositories are cloned anonymously over HTTPS. A path to a local git repository (`./x`, `../x`, `/src/x`, `C:\src\x`, `~/x` or a `file://` URL) is cloned from that folder, so DrRepo audits the last commit (or `--ref`). It never reads uncommitted changes and never writes to the folder. Network paths (`\\host\share`) are refused before anything touches them. Repository metadata (stars, activity, contributors) and the investigators' git-history tools use the GitHub API, so they are skipped elsewhere and the categories that need them report what they can. OpenSSF Scorecard covers GitHub and GitLab. Permalinks point at GitLab and Bitbucket files too. `drrepo org` stays GitHub-only.

| Flag | Effect |
|---|---|
| `-d, --description` | context passed to the planner and investigators |
| `--ref REF` | analyze a branch, tag, or full 40-character commit SHA instead of the default branch |
| `--fixes` | also propose a patch for the top findings (one more LLM call): checked against the code, shown in the Markdown and HTML reports, never applied |
| `--shallow` | no deep investigations for this run; LLM summaries and the documentation rubric still run. `drrepo quick` makes no LLM call at all, so the same commit always gets the same scores (`analyze` is an alias of `audit`) |
| `--format` | any of `json,md,sarif,cdx,summary,html`: `cdx` is a CycloneDX 1.6 SBOM (`.cdx.json`), `summary` a short Markdown summary for PR comments (`.summary.md`), `html` a self-contained page to open in any browser; `''` writes nothing |
| `-o, --output-dir` | default `reports/`. Files are named `<owner>__<repo>_<UTC timestamp>.<ext>`, e.g. `psf__requests_20261127-091500Z.json` |
| `--json` | print the full JSON report to stdout (progress stays on stderr) |
| `--fail-under N` | exit code 3 if the overall score is below N |
| `--fail-on SEVERITY` | exit code 3 if any unsuppressed issue is at that severity or above (`critical`, `high`, `medium`, `low`) |
| `--open` | also write the HTML report and open it in the browser |
| `--no-history` | don't compare with or record into `reports/history.json` |
| `--scan-history N` | also scan the lines the last N commits added for secrets that the current tree no longer has (clones N+1 commits) |
| `-q` / `-v` | quiet / debug logs on the console |
| `--env-file`, `--log-file` | alternative `.env` / log path (`''` disables) |
| `--provider NAME`, `--model ID` | the LLM provider and model for this command only (over `MODEL_PROVIDER`/`MODEL_NAME`; nothing is saved). The provider's own defaults apply, as if `MODEL_PROVIDER` had named it |

Exit codes (also in `drrepo --help`): `0` ok, `1` runtime error (including a run that could assess nothing, such as a private or misspelled repository, which is not recorded in history; a clone that failed under a gate; and `org` when any repository failed), `2` usage or configuration error, `3` a failed gate (`--fail-under` or `--fail-on`, or `--fail-on-new`/`--max-score-drop` for `diff`), `130` interrupted.

### Comparing two commits

```bash
drrepo diff https://github.com/owner/repo main <sha> \
    [--deep] [--fail-on-new high] [--max-score-drop 5] [--report-formats sarif,summary]
```

`diff` analyzes both commits and reports what the change made better or worse: new, worsened (higher severity, more occurrences, or found in a file it wasn't in before) and fixed issues, and score deltas per category. An issue's identity is its category, tool and rule, compared file by file: code that only moved is unchanged, a rule fixed in one of its files is not "new plus fixed", and README findings follow the README across a rename. If either commit can't be cloned, `diff` fails (exit 1) instead of reporting everything as fixed. Both runs are deterministic and make no LLM call, so no delta comes from a model grading the two commits differently. With `--deep`, the head commit is analyzed again with tool-calling investigations, but only in the categories that got worse, so tokens go where the change matters; that run reuses the head pass's clone and scanner results instead of cloning and scanning again, and skips the documentation rubric for the same reason. Neither run is recorded in score history.

It writes `<owner>__<repo>_diff_<stamp>.json` and `.md` (`--format`), and with `--report-formats` the head commit's report too. The diff document's contract is `src/drrepo/report/diff.schema.json`. `--fail-on-new SEVERITY` exits 3 when a new or worsened issue is at that severity or above, `--max-score-drop N` when the overall score falls by more than N, and `--fail-under` when the head score is below the floor.

Other commands:

```bash
uv run drrepo                                       # terminal UI (also `drrepo tui [--theme T]`)
uv run drrepo health [--json]                       # LLM provider / GitHub / OSV connectivity
uv run drrepo doctor [--offline]                    # local diagnostics: scanners where runs use them, store, connectivity
uv run drrepo history owner/repo [--json]           # recorded scores, overall and per category
uv run drrepo open [reports|data|logs] [--print]    # show a DrRepo folder in the file manager
uv run drrepo config [--json]                       # every setting, its value and where it came from (secrets masked)
uv run drrepo keys set <key ...|all> [--default]    # save keys to .env.local (hidden prompts), then check them
uv run drrepo keys list                             # which keys are set (masked) and where
uv run drrepo keys unset <key ...|all>              # remove keys from .env.local
uv run drrepo keys import <file> [--move] [--keyring]   # copy a file's keys to the per-user .env.local (read in every folder)
```

**API keys.** `drrepo keys set openrouter` asks for the key with hidden input, so it never reaches your shell history. Name several to set them in one go (`drrepo keys set groq github`, or `groq,github`), or `all` for every one: each gets its own prompt, and Enter with nothing skips one. Piped, they are read one per line in that order. `drrepo keys unset` takes the same names (`drrepo keys unset all`). `--default` takes one LLM provider. It saves the key to the `.env.local` beside `--env-file` (default `./.env.local`, which git ignores here, or the per-user `.env.local` when the current folder has no `.env` or `.env.local`) and checks it with the provider's model listing, which spends no tokens (at `OPENAI_BASE_URL` for an OpenAI-compatible endpoint: the key never goes anywhere else). A failed check exits 1, but the key stays saved. `--default` also sets `MODEL_PROVIDER` (and, when that changes the provider, blanks the old provider's saved `MODEL_NAME`, per-role models and `STRUCTURED_OUTPUT_METHOD`), `--no-check` skips the check, and a key piped on stdin is read instead of the prompt (`pass show openrouter | drrepo keys set openrouter`). Input with spaces, quotes or line breaks is refused, so a paste can't slip a second setting into the file. A key that doesn't start the way that provider's keys do gets a warning, but is saved anyway. You also get a warning if a real environment variable of the same name would win over the file, or if git would commit the file. The key is stored in plain text: anything running as your user can read it. With `--keyring` (after `uv sync --extra keyring`) it goes to the OS keyring instead (Windows Credential Manager, macOS Keychain or Secret Service), any copy in `.env.local` is removed, and `USE_KEYRING=true` is written there so DrRepo reads it back. `drrepo keys unset` removes it from both, and the TUI's `/set-keys` and `/unset-keys` follow `USE_KEYRING`. Output shows only the key's first and last four characters.

`doctor` creates nothing: it reports whether `reports/` and `logs/` exist or can be created. With `SCANNER_ISOLATION=container` it checks the container runtime and image and runs `ruff --version` in an offline container. `health-api`, the old name of `serve`, still works and prints a deprecation warning.

## Terminal UI

<img alt="The start screen: the DrRepo logo, tips for the main commands, recent reports and the prompt." src="images/tui-home.svg" width="100%">

`drrepo` with no arguments, in a terminal, opens the terminal UI (`drrepo tui` does the same; piped or in CI, bare `drrepo` stays a usage error, so scripts never hang on a screen). Paste a repository URL or `owner/repo` at the prompt to audit it, or type a command:

| Command | Does |
|---|---|
| `/audit <repo> [--ref R] [--shallow]` | full audit (what pasting a URL does) |
| `/quick <repo> [--ref R]` | deterministic audit, no LLM call |
| `/diff <repo> <base> [head]` | new, worse and fixed issues between commits |
| `/compare <repo> <repo> [--fresh]` | two repositories side by side (below) |
| `/history <repo>` | recorded scores, with a sparkline |
| `/reports` | recent reports from the store; pick one to reopen it |
| `/find [text]` | show only issues whose title, file, category, tool or rule contains the text; `/find` alone clears |
| `/deps [vulnerable]` | the open report's dependencies (scope, license, advisories) and runtime license counts |
| `/trace [category]` | every tool call the investigators made, with its input and output |
| `/details` | the Lead Investigator's plan, LLM token use per step, the model per role, scanner versions, collector status and suppressed findings |
| `/suppress <reason>` | mark the selected issue a false positive for 90 days (see Suppressions) |
| `/export [html,md,json,sarif,cdx,summary]` | write the open report to the reports folder (default `html`) |
| `/open [reports\|data\|logs]` | show the reports folder (default), the data folder or the log folder in the file manager |
| `/keys` | which API keys are set (masked), what each is used for, and the active provider |
| `/set-keys [groq\|openai\|anthropic\|openrouter\|github\|all ...] [--session]` (or `/key`) | paste keys at a hidden prompt, one after another (several by spaces or commas, `all` for every one; enter with nothing skips one, esc cancels the rest). With no key named, a list shows every key and whether it is set: space picks one, `a` picks all, enter goes on, esc cancels. Keys are saved to `.env.local`, used at once, and checked without spending tokens. With `--session` it is used until you quit and never written anywhere |
| `/unset-keys [key ...\|all] [--session]` (or `/unkey`) | with no key named, pick them from the same list; then stop using those keys now and remove them from `.env.local` (and the OS keyring with `USE_KEYRING`); a warning names any other file or environment variable that would bring one back at the next start. With `--session` the files are untouched and the keys come back when you restart |
| `/provider <name> [model] [--session]` | switch the LLM provider (and model) from the next run; saved to `.env.local` as `MODEL_PROVIDER`/`MODEL_NAME`, or with `--session` for this session only. The provider's own defaults apply (Groq's free-tier limits come and go with Groq), as after a restart |
| `/fallback <name\|off> [model] [--session]` | the provider a call moves to when the main one refuses the account or keeps failing (`FALLBACK_PROVIDER`/`FALLBACK_MODEL_NAME`); `off` turns it off. It says so when the fallback can't be used (no key, or the same provider and model) |
| `/session [reset]` | what this session changed with `--session` (keys masked); `reset` goes back to the saved settings. The top bar says `(session)` while any is active |
| `/theme [name]` | `phosphor`, `amber`, `synthwave`, `ice`, `paper`, or the next one |

A change made during a run applies from the next run; the one in progress keeps its settings. A saved change that a real environment variable of the same name would override at the next start (`MODEL_PROVIDER` set in the shell, say) gets a warning: this session uses the new value, the next start the variable's. To use another key or provider without the terminal UI, set the variable in the shell for that session (`$env:MODEL_PROVIDER = "anthropic"` in PowerShell, `MODEL_PROVIDER=anthropic drrepo ...` in bash), pass `--provider`/`--model`, or keep a second env file and pass `--env-file`.

<img alt="A run in progress: a beating pixel heart with an EKG trace, the current step, and each finished step ticked off with its time." src="images/tui-run.svg" width="49%"> <img alt="A report: the score in pixel digits, issue counts, a bar per category, the issue table and the selected issue's detail." src="images/tui-report.svg" width="49%">

Tab completes commands, theme names and recently audited repositories. While a run goes, a pixel heart beats with an EKG sweep, a readout shows the elapsed time and step count, a live meter shows the tokens used (and the estimated cost with `LLM_COST_PER_MILLION_TOKENS`), a beam of light grows with each step, and each finished step is ticked off with its time; esc cancels the run within about a second (running scanners are killed, investigations stop, and the clone is still removed), and a failed run flatlines. The report view counts the score up in pixel digits and stamps in the grade (confetti at 80 and above, a glint from 60, fire under 60), and shows issue counts, a bar per category, and the issues in a table: tab moves to it, `0`-`4` filter by severity, `o` opens the issue on GitHub at the analyzed commit, `e` writes the HTML report, `f` and `s` start a `/find` or `/suppress`. The detail pane under the table shows an issue's location, rule, description, fix and evidence, and for an agent's finding, the tool calls that read the cited file before the agent reported it. ctrl+t cycles themes, f1 lists every key, ctrl+q quits (twice while a run goes; it then waits up to 20 s for the run to stop, so the clone is still removed). The default theme is `TUI_THEME`; `TEXTUAL_ANIMATIONS=none` turns the animations off (every view shows its final frame). The analysis engine takes a few seconds to load, so it loads in the background while the start screen plays, or as soon as you start typing.

`/compare` shows two repositories side by side: overall and per-category scores with the difference, issue counts by severity, the dependencies both use (with each one's version and advisories) and the rules that fire in both. It reuses each repository's latest report (this session's, else the store's) and audits only one that has none; `--fresh` audits both again.

Every value a report contains is shown as plain text: a title, file name or tool output that holds markup or escape codes is displayed literally, never styled or followed.

Logs go to `logs/app.log` only (`--log-file`): a warning on stderr would tear the screen.

## Python

```python
from pathlib import Path

from drrepo.config import Config
from drrepo.service import AnalysisService, save_report

service = AnalysisService(Config.from_env())
report = service.analyze("https://github.com/psf/requests", deep=True, progress=print)
print(report["overall_score"], report["issue_counts"])
save_report(report, output_dir=Path("reports"), formats=("json", "sarif"))
```

Reuse one `AnalysisService` for many analyses. The circuit breaker and dependency cache are shared; each run gets a fresh token budget. See [examples/](../examples/README.md): `compare_repositories.py` ranks several repositories, `policy_gate.py` applies a custom CI policy, and `custom_collector.py` adds a collector to the pipeline.

## Docker

```bash
docker compose run --rm drrepo                      # the terminal UI
docker compose run --rm drrepo drrepo audit https://github.com/psf/requests --format md
```

The image runs as a non-root user, contains `git` and semgrep, and reads credentials from `.env` at runtime. None are baked in. `reports/` and `logs/` are mounted volumes. On Linux, make them writable by uid 1000 (`sudo chown 1000:1000 reports logs`); if history can't be written, analyses still complete.

The UI's port is published on `127.0.0.1` only, because the UI has no authentication.

`LOG_FORMAT=json` writes one JSON object per log line, for any of the commands.

## Watching repositories

```bash
drrepo watch add pallets/flask gitlab.com/group/repo ./my-project   # save them in reports/watchlist.json
drrepo watch list
drrepo watch run                         # audit each one; exit 3 if a score fell by 5 or more
drrepo watch run --max-drop 2 --json     # tighter threshold, machine-readable rows
drrepo watch remove pallets/flask
```

`watch run` audits every watched repository (two at a time, `--workers`) and compares each with its previous run in score history. A repository is flagged `DROP` when its overall score, or any category's, fell by `--max-drop` or more. The exit code is 3 when one was, and 1 when an audit failed, so a scheduled task (cron, Task Scheduler) can alert on it. Runs are deterministic unless you pass `--llm` (summaries) or `--deep` (investigations): the same commit then scores the same, so a drop means the code changed. Each run is compared only with an earlier run of the same mode (deterministic, `--llm`, or `--deep`), so an earlier LLM-judged `drrepo audit` never shows up as a drop. The first run of a repository (in that mode) has nothing to compare with. Score history must be on (`ENABLE_SCORE_HISTORY`, the default).

## Auditing an organization

```bash
drrepo org pallets --limit 20            # newest-pushed public repositories, forks and archived ones left out
drrepo org my-org --deep --workers 1     # with LLM investigations (costs tokens)
```

It writes `<owner>_leaderboard.md` and `.json` (score, change since the previous run, critical and high counts, and every category score) and `<owner>.sarif` with one run per repository. `--report-formats json,html` also writes each repository's report under `<output-dir>/<owner>/`, and `--suppressions FILE` applies one suppression file to every repository (checked once before the batch starts). A repository that fails is a row with its error and never stops the batch, but the command then exits 1 and lists the failures on stderr. Run it on a schedule for a weekly view; score history supplies the change column.

## Suppressions and baselines

Accept a reviewed finding without disabling the check. In the terminal UI, select the issue and type `/suppress <reason>` (or press `s`): it appends the entry below to `SUPPRESSIONS_FILE`, or to `.drrepo.toml` in the current folder when that setting is empty, with your reason and a 90-day expiry. Audits apply the file named by `SUPPRESSIONS_FILE`, so set it to `.drrepo.toml` for those entries to take effect.

```toml
# .drrepo.toml
[[suppress]]
rule = "bandit/B605"                    # SARIF rule id "<source>/<rule_id>"; "<source>/*" matches a whole tool
path = "src/app/pager.py"               # optional glob; covers only the matching locations
reason = "Launches $PAGER by design"    # required
expires = 2027-06-30                    # optional: the finding counts again after this date
```

```bash
uv run drrepo baseline https://github.com/owner/repo -o .drrepo.toml    # accept every current finding (expires in 90 days)
drrepo audit https://github.com/owner/repo --suppressions .drrepo.toml
```

Suppressed issues are excluded from scores, issue counts and quick wins. They are still listed under `suppressed` in the report, in a Markdown section, and in SARIF as native `suppressions`, which GitHub code scanning hides from its default view. An expired suppression stops applying, and the category notes say so.

A `path` suppression covers only the locations it matches: when one issue groups a rule's findings across several files, the matching ones are suppressed and the rest still count. `/suppress` and `drrepo baseline` therefore write one entry per file (with `[`, `*` and `?` escaped), or a rule-wide entry when the report doesn't list every location.

The documentation score is a README metric rather than an issue penalty, so suppressing a documentation issue hides the issue but doesn't change that score.

**Trust.** A file you pass with `--suppressions` (or `SUPPRESSIONS_FILE`) always applies. A `.drrepo.toml` committed inside the analyzed repository applies only with `--trust-repo-suppressions` (or `TRUST_REPO_SUPPRESSIONS=true`), because otherwise any repository could hide its own findings. The same goes for inline `# nosec` (bandit) and `# nosemgrep` comments: they are ignored unless the repository is trusted. A repository's `.bandit` file is never read. Use it in CI for your own repository. Collector status records which suppressions applied and why a repository file was ignored.

## In CI

Any CI system can run the CLI and gate on its exit code:

```bash
uvx --from git+https://github.com/ak-rahul/DrRepo drrepo audit "https://github.com/owner/repo" \
    --ref "$COMMIT_SHA" --shallow --format sarif,summary -o drrepo --fail-under 60
```

DrRepo analyzes the public GitHub copy of the repository, not the CI checkout. Each SARIF result's `uri` is repo-relative, so GitHub annotates the right files.

## Troubleshooting

Start with `uv run drrepo doctor`. It checks Python, git, the scanners, imports, configuration, writable directories, and connectivity, and marks each item OK, WARN, or FAIL. `uv run drrepo health` checks only connectivity. Detailed logs are in `app.log` in the log folder (`drrepo open logs`; `logs/app.log` in a project folder); set `LOG_LEVEL=DEBUG` or pass `-v` for more.

| Symptom | Cause | Fix |
|---|---|---|
| `drrepo: command not found` / `'drrepo' is not recognized` | not installed as a tool, or uv's tool folder isn't on `PATH` | `uv run poe install` in the checkout, then `uv tool update-shell` and open a new terminal. `uv run drrepo` in the checkout works meanwhile |
| `drrepo` exits with `ModuleNotFoundError` (e.g. `textual`) | the tool install predates a new dependency | `uv run poe install` |
| bare `drrepo` prints a usage error instead of the terminal UI | stdin or stdout isn't a terminal (piped, redirected, CI) | run it in an interactive terminal, or name a command (`drrepo audit <url>`) |
| the terminal UI says `GROQ_API_KEY not set` though a `.env` has one | `drrepo` was started in another folder, and only that folder reads its `.env` | `drrepo keys import <that folder>\.env.local --move` once: the per-user file is read in every folder |
| `configuration error: X=... is not a boolean` | a malformed value in `.env` | use `true`/`false`; numbers must be plain integers |
| `warning: GROQ_API_KEY not set` | no LLM key | add it to `.env`. Without it, reports are deterministic only |
| `LLM problem: Groq rejected the API key (invalid, expired or revoked)` / `Warning: LLM failed (...)` | the key is wrong, expired or revoked | create a new key and save it with `drrepo keys set groq`. The run still finishes, deterministic only |
| `LLM problem: Groq rate limited the run` / `Warning: LLM partly failed (...)` | the provider's per-minute or daily limit (Groq's free tier) | those steps show deterministic results; wait and rerun, or set `FALLBACK_PROVIDER`. `LLM_DAILY_TOKEN_LIMIT` stops a run from starting past the daily quota |
| `LLM problem: could not reach ...` | no network, the provider is down, or Ollama isn't running | check the connection (`drrepo health`), or start `ollama serve` |
| `git clone failed (repository is private or does not exist)` | private repo, typo, or renamed repo | only public repositories are supported; check the URL |
| `Clone timed out` / `over the ...MB analysis limit` | very large repository | raise `CLONE_TIMEOUT_SECONDS` / `CLONE_MAX_SIZE_MB` |
| `GitHub API rate limit exceeded` | 60 requests/hour unauthenticated | set `GH_TOKEN` (no scopes needed). DrRepo falls back to the clone for the README and structure |
| a category shows `n/a` | its inputs were unavailable (see its summary): no Python code for ruff, OSV unreachable, no README source, dependency files only in formats DrRepo can't read (`yarn.lock`, `pnpm-lock.yaml`, Maven, Gradle) | expected; the category is excluded from the overall score |
| `semgrep: skipped: semgrep timed out` | slow first run (ruleset download) or huge repo | raise `COLLECTOR_TIMEOUT_SECONDS`, or `ENABLE_SEMGREP=false` |
| `semgrep not installed` on Windows | semgrep wheels may not support your platform | `ENABLE_SEMGREP=false`; bandit and the secret scanner still run |
| note: `LLM summary unavailable (CircuitOpenError)` | the provider failed repeatedly (quota or outage) and the breaker opened | wait `LLM_CIRCUIT_BREAKER_TIMEOUT_SECONDS`, or check `drrepo health`. The rest of the report is unaffected |
| note: `Deep investigation reached its N-tool-call budget` | the agent didn't conclude in time | raise `MAX_TOOL_CALLS_PER_INVESTIGATOR` / `INVESTIGATOR_TIMEOUT_SECONDS` |
| plan rationale says `downgraded ... token budget` | the per-run budget allows fewer deep dives than the planner wanted | raise `LLM_TOKEN_BUDGET_PER_RUN` or lower `ESTIMATED_TOKENS_PER_DEEP_INVESTIGATION` |
| Groq `413` / `tokens per day` | daily quota exhausted | wait for the reset, switch `MODEL_NAME`, or run `--shallow` |
| `attempted to call tool ' _Something'` | a pydantic output class name starts with `_` | rename it (see the planner section in [architecture.md](architecture.md)) |
| `uv sync` fails behind a proxy | network | set `HTTPS_PROXY`; uv honors it |
| Docker: `failed to connect to the docker API` | the Docker daemon isn't running | start Docker Desktop / `dockerd` |

### Reporting a bug

Include the `drrepo doctor` output, the command you ran, and the relevant part of `logs/app.log`. Remove tokens before sharing.
