# Development

## Setup

```bash
uv sync                          # runtime + dev group (pytest, mypy, pre-commit, pip-audit)
uv tool install semgrep          # optional; only the live integration tests run it
uv run pre-commit install
```

uv is the only supported package manager. Change dependencies with `uv add <pkg>` or `uv add --dev <pkg>` and commit `uv.lock`; CI runs `uv sync --locked`.

Never add semgrep back as a project dependency. It hard-pins `mcp`, `opentelemetry` and `wcmatch` to versions with known CVEs, which would then be installed with DrRepo. It is installed as an isolated uv tool instead (locally, in CI's integration job, and in the Docker image), and `recon/scanners.find_executable` finds it on `PATH`.

## Commands

```bash
uv run poe test / lint / fmt / types / fix / check   # short forms of the commands below (`uv run poe` lists them)
uv run pytest                                   # unit tests: hermetic, ~30 s
uv run pytest tests/test_pipeline.py            # one file
uv run pytest tests/test_pipeline.py::test_every_node_runs_exactly_once
uv run pytest -k dependencies                   # by keyword
uv run pytest -m integration -v                 # live: network, git, API keys (skip themselves if missing)
uv run pytest --cov                             # coverage (path-based; see pyproject)
uv run ruff check src tests examples scripts    # lint
uv run ruff format src tests examples scripts   # format
uv run mypy src examples scripts                # types
```

Before pushing, run `uv run pre-commit run --all-files` (ruff, strict mypy, uv.lock sync, zizmor/actionlint for workflows, hadolint for the Dockerfile, schema checks for workflows, Dependabot and compose) and `uv run pytest`. That is what CI's lint and test jobs run. CI also builds the wheel and sdist, checks them with `twine`, installs the wheel into a clean venv, and builds and smoke-tests the Docker image.

mypy runs in `strict` mode over `src/` and `examples/`. Supported Python versions are 3.11 to 3.14, and all of them are in the CI matrix.

## Tests

- `tests/` mirrors `src/drrepo/`: top-level modules map to `tests/test_<module>.py`, and packages to `tests/recon/`, `tests/agents/`, `tests/report/`, `tests/interfaces/`. Live tests are in `tests/integration/`.
- Unit tests are hermetic. Autouse fixtures in `tests/conftest.py` fail any real HTTP request (recorded and failed at teardown, so a broad `except` in production code can't swallow it) and any real clone started by the pipeline, and they stub the pipeline's Scorecard collector. Use `mock_http({...})` (an `httpx.MockTransport`) or inject `http_client=`.
- Helpers: `ok(data)`, `skipped()` and `failed(detail)` build `CollectorResult`s. `make_repo({...})` creates a fake clone. Build `Config(...)` directly; nothing reads `.env`. A new setting needs a `Config` field and a key in `defaults.toml` (an import-time check rejects a missing, unknown or mistyped key).
- Pipeline tests patch the collector functions as module attributes (`drrepo.pipeline.collect_security`, ...) and pass their own `RunContext`.
- The investigator is tested by mocking `create_agent` with real `AIMessage`/`ToolMessage` objects (`GenericFakeChatModel` has no `bind_tools`). `tests/agents/test_agent_loop.py` additionally runs the *real* `create_agent` loop, real tools on a temporary clone, and the real planner, using `ScriptedChatModel`, a `BaseChatModel` that calls `read_file` and then submits `InvestigationOutput`. Extend it when changing the investigator or planner. The live provider check is in `tests/integration/test_live.py`.
- A plain `Mock()` auto-vivifies `usage_metadata`. Keep the `isinstance(..., dict)` guards in `extract_actual_tokens`.
- The terminal UI is driven headless with Textual's `App.run_test()` pilot and a fake service (`tests/interfaces/test_tui.py`, run under `asyncio.run`, so no async plugin). Themes and command parsing are pure functions in `tui_data.py`; the pixel renderer and its scenes (start screen, heart, beam, score) are in `tui_px.py`, the cell canvas and the braille EKG in `tui_fx.py`, all with plain tests. A scene is a function of time in seconds and is seeded, so any frame can be drawn on its own; colours come from indexed ramps, glow goes into a separate light buffer. Animated widgets subclass `FxWidget`: `draw()` returns a canvas that becomes the strips of Textual's line API, `refresh()` repaints without a layout pass (never `Static.update` per frame), and they draw their final frame when `animation_level` is `none`. A tick repaints only the changed span of each row (`FxWidget._advance`) and frames follow the clock, so a slow terminal drops frames instead of playing in slow motion. The budget is bytes sent to the terminal more than Python time: conhost, ConPTY and VS Code's terminal choke on full-screen truecolor frames. So light is added in `LIGHT_STEP` steps and pulses come in a few brightness steps, which leaves cells unchanged between frames. Keep a frame under about 10 ms, bake what doesn't move (`tui_px._still`), and benchmark with a 220-column terminal. Anything a report contains is rendered as `rich.text.Text`: Textual parses a `str` in a `DataTable` cell, an `OptionList` option or `notify()` as markup.
- `tests/test_examples.py` imports every script in `examples/` and tests its logic. Examples are linted and type-checked like `src/`.

## Evaluation

`drrepo eval` runs a small set of public repositories, each pinned to an exact commit (`evals/repos.toml`), and compares the results with the recorded baseline (`evals/baseline.json`):

```bash
uv run drrepo eval                       # shallow: compare with the baseline, exit 3 on a regression
uv run drrepo eval --case click          # one case
uv run drrepo eval --update-baseline     # accept the current results as the new baseline
uv run drrepo eval --deep                # with an LLM key: compare with evals/baseline-deep.json
```

It prints a Markdown table of scores per category (with deltas), findings added and removed, deep categories, tool calls, tokens and time.
- **Regressions:** a score drop beyond `--tolerance` (default 5 points), a category that is no longer assessed, or a failed case is a regression. It is listed under the table and gives exit code 3.
- **Why a tolerance:** even at a pinned commit, OSV advisories and GitHub metadata are live, so some drift is expected over time.
- **Precision:** to measure how often agent findings are right, run `drrepo eval --deep` (it keeps each case's full report in `reports/eval/`), then `drrepo label`. It shows each unlabeled agent finding with a GitHub link to the cited line at the analyzed commit and the tool output the agent read; you answer true positive, false positive, or skip, and every answer is saved to `evals/labels.toml` at once. Unlabeled findings are counted, never guessed.
- **What changed:** each result records the report's `provenance` (prompt hashes, model, scanner versions), and the table lists any change since the baseline, such as "instructions changed: security" or "ruff 0.17.6 -> 0.18.0", so drift can be traced to its cause.
- **Environment problems:** a collector that failed (most often an unauthenticated GitHub API rate limit) makes a case "not comparable" instead of producing misleading score deltas. `--update-baseline` refuses to record a degraded run. Set `GH_TOKEN` when running the eval.

When to use it:
- **Prompt edits:** run `drrepo eval --deep` before and after any change to `agents/instructions/`, and paste both tables into the pull request.
- **Updating the baseline:** after an intentional scoring change, run `--update-baseline` and commit the new baseline with the change that caused it.
- **CI:** the integration job runs the shallow eval on every push and same-repository PR, and writes the table to the job summary. The baseline is recorded without semgrep, so CI runs the eval with `ENABLE_SEMGREP=false`.

**What to watch.** A change to the scoring, the prompts or the tools should move at least one of these, and none the wrong way:
- **Reproducibility:** the same commit audited with `drrepo quick` gives an identical report (target 100%; `quick` makes no LLM call).
- **Agent precision:** the share of agent findings labeled true positive, per instruction hash (aim above 80%).
- **Grounding drop rate:** the share of agent findings grounding removed or capped; it should fall as prompts improve.
- **Critic agreement:** how often a critic downgrade or dispute matches a labeled false positive.
- **Recall** of the known issues in `evals/repos.toml`.
- **Cost:** tokens and wall time per analysis.

## Extending

**A collector.** Write `collect_<name>(...) -> CollectorResult` in `recon/`, documenting the `data` schema in its docstring and returning `skipped`/`error` with a `detail` rather than raising. Add a `CollectorSpec` to `pipeline.COLLECTORS` (set `needs_clone`, and `after` if it consumes another collector's output). It starts as soon as its `after` collectors finish; `Workflow()` rejects unknown names and cycles. Read its output in an analyst with `collector_data(recon, "<name>")`. [examples/custom_collector.py](../examples/custom_collector.py) is a complete, tested walk-through.

**An agent's behaviour.** Edit its markdown in `src/drrepo/agents/instructions/` (format and guidelines in [agents.md](agents.md#the-instruction-files)); no Python change is needed. Rules for every category go in `shared.md`.

**A reference table.** License families, README sections, rubric criteria wording, ruff severity prefixes, injection titles and fixes, and the license names and texts the claims check recognizes live in `src/drrepo/rules.toml`, read through `rules.load()`. Edit the TOML; a new table also needs its shape in `rules._SCHEMA` and a field on `Rules`. These are not settings: per-run or per-user values belong in `defaults.toml` and `Config`.

**A check in a category.** Add it to that analyst's `assess()`. Give each issue a stable `source` and `rule_id`: SARIF rule ids are `source/rule_id`, so a new source must not collide with an existing one.

**An investigator tool.** Add a `make_<x>_tools(...)` factory to `agents/tools.py`, register its family in `TOOL_FAMILIES`/`build_tools`, and list the family in the relevant analysts' `tool_families`. Treat every argument as hostile, and cap the output.

**An interface.** Call `AnalysisService`, never `Workflow` directly. The service owns the shared breaker, cache and client, builds a per-run `RunContext`, and records history.

**The docs' pictures.** Everything in `docs/images/` is generated, so edit the script rather than the SVG:

- `uv run python scripts/docs_diagrams.py` writes the README's hero, the four animated plates and the themes strip. Each plate is one function in that script, written in a light version (ink on ECG chart paper) and a dark one (phosphor, the terminal UI's default theme). The hero's pixel logo and heart are the terminal UI's own masks from `tui_px`, and the themes strip reads `tui_data.THEMES`, so they follow the code. Motion is CSS keyframes only, and it stops under `prefers-reduced-motion`. Every element's static attributes are its finished state, so a still render reads correctly. Keep the plates in step with the code they describe.
- `uv run python scripts/tui_screenshots.py [--report reports/eval/click.json]` writes the terminal UI screenshots. It drives the real UI headless with a service that replays a stored report, so no network or key is involved. Rerun it after changing what a screen looks like.

## Releasing

Releases are automatic; don't tag or create a GitHub Release by hand. On the branch you will merge:

1. Bump `version` in `pyproject.toml` (`drrepo.version.__version__` reads the installed metadata) and run `uv lock`.
2. Move the `Unreleased` entries in [CHANGELOG.md](../CHANGELOG.md) under `## [X.Y.Z] - YYYY-MM-DD`.
3. Run the checks above and merge to `main`.

When a push to `main` changes the version in `pyproject.toml`, [release.yml](../.github/workflows/release.yml) checks that no `vX.Y.Z` tag exists and that the version is higher than the latest tag, and that the CHANGELOG section is dated and not empty. It then runs the tests, builds the sdist and wheel, and creates the `vX.Y.Z` tag and a GitHub Release with that CHANGELOG section as its notes and the built files attached. A push that doesn't change the version releases nothing. The checks live in `scripts/release.py`, tested by `tests/test_release_script.py`; `uv run python scripts/release.py notes` previews the notes.
