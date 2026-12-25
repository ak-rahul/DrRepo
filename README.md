<div align="center">

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-dark.svg">
  <img src="docs/images/hero-light.svg" alt="DrRepo: a beating pixel heart beside the word DrRepo, written in pixels with a broad pen, over an ECG trace" width="860">
</picture>

<sub>REAL SCANNERS FIRST &nbsp;·&nbsp; A BOUNDED AGENT SECOND &nbsp;·&nbsp; THE CODE IS NEVER RUN</sub>

<br><br>

<img src="docs/images/tui-report.svg" alt="The DrRepo terminal UI showing the report for pallets/click: a score of 65, issue counts, a bar per category and the issue table" width="860">

_The report for pallets/click: one score, five categories, every finding at a file and line._

<br>

</div>

---

<div align="center">

|                                                                   |                                                                                    |
| ----------------------------------------------------------------: | :--------------------------------------------------------------------------------- |
|                         [_audit a repository_](docs/usage.md#cli) | ruff, bandit, semgrep, secrets, OSV.dev and more, then an agent where it pays off |
|                  [_browse the report_](docs/usage.md#terminal-ui) | issues, the agents' tool calls, dependencies and licenses, export to any format   |
|     [_compare two commits_](docs/usage.md#comparing-two-commits) | what a change made new, worse or fixed                                             |
| [_audit an organization_](docs/usage.md#auditing-an-organization) | its public repositories, ranked on a leaderboard                                   |
|           [_keep watch_](docs/usage.md#watching-repositories) | re-audit saved repositories and flag a falling score                               |
|                      [_gate a pull request_](docs/usage.md#in-ci) | exit codes, `--fail-under`, SARIF for code scanning                                |
|      [_choose the model_](docs/configuration.md#llm-provider) | Groq, OpenAI, Anthropic, OpenRouter or local Ollama, a fallback, or none at all    |
|                [_read the evidence_](docs/report-format.md) | JSON, Markdown, SARIF, CycloneDX SBOM, a self-contained HTML page                  |

<sub>[_how it works_](docs/architecture.md): the pipeline, its guards, how it degrades &nbsp;·&nbsp; [_the agents_](docs/agents.md): what each may do, and its bounds &nbsp;·&nbsp; [_every setting_](docs/configuration.md)</sub>

</div>

---

<div align="center">

_set in motion_

</div>

```bash
git clone https://github.com/ak-rahul/DrRepo && cd DrRepo
uv run poe install          # drrepo on your PATH
drrepo                      # the terminal UI: paste owner/repo
```

<div align="center"><sub>Python 3.11+, <a href="https://docs.astral.sh/uv/">uv</a> and git &nbsp;·&nbsp; no API key needed; <code>drrepo keys set groq</code> adds the agent &nbsp;·&nbsp; <a href="docs/usage.md">every command</a></sub></div>

---

<div align="center">

_how a run goes_

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/pipeline-dark.svg">
  <img src="docs/images/pipeline-light.svg" alt="Animated: a pulse runs along an ECG trace through five dials: clone, recon with 13 collectors, the Lead Investigator's plan, five categories in parallel, and a report scored 0 to 100" width="860">
</picture>

<sub>Scores and findings come from code. The agent plans, explains and adds findings that code has checked; it can lower a score by 25 at most and never removes a scanner's finding. Three more plates in <a href="docs/architecture.md">how it works</a>.</sub>

</div>

---

<div align="center">

_with thanks to_

|                |                                                                                                                                                                                  |
| -------------: | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
|         _code_ | [ruff](https://github.com/astral-sh/ruff), [bandit](https://github.com/PyCQA/bandit), [semgrep](https://github.com/semgrep/semgrep), [lizard](https://github.com/terryyin/lizard) |
|   _advisories_ | [OSV.dev](https://osv.dev), [deps.dev](https://deps.dev)                                                                                                                         |
| _supply chain_ | [OpenSSF Scorecard](https://github.com/ossf/scorecard), [zizmor](https://github.com/zizmorcore/zizmor), [hadolint](https://github.com/hadolint/hadolint)                         |
|   _the screen_ | [Textual](https://github.com/Textualize/textual) and [Rich](https://github.com/Textualize/rich)                                                                                  |
|      _colours_ | the terminal UI's five themes                                                                                                                                                    |

<br>

<img src="docs/images/themes.svg" alt="" width="600">

<br><br>

<sub>Code under [MIT](LICENSE.md) &nbsp;·&nbsp; [changelog](CHANGELOG.md) &nbsp;·&nbsp; [security](SECURITY.md) &nbsp;·&nbsp; [contributing](CONTRIBUTING.md)</sub>

</div>
