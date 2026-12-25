"""Provenance: what produced a report, so two reports can be compared fairly.

Recorded in every report under `provenance`:

- `instructions`: a short SHA-256 of each agent instructions file, computed
  over the text actually sent to models (maintainer comments excluded), so a
  prompt change is visible and a comment edit isn't;
- `llm`: the provider and model, or null when the run used no LLM;
- `tools`: the version of each external scanner (null if not installed).

Scanner versions are looked up once per process; instruction hashes once per
process too (the files ship in the package and don't change while running).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from functools import cache
from typing import Any

from drrepo.agents import prompts
from drrepo.config import Config
from drrepo.models import Category
from drrepo.recon.limits import SandboxUnavailable, sandboxed, scanner_env
from drrepo.recon.scanners import find_executable

TOOLS = ("git", "ruff", "bandit", "semgrep", "zizmor", "hadolint")
_VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)*")
# Every instructions file a run can send: the planner, shared rules, each category,
# and the critic and fixer (agents/prompts.py).
INSTRUCTION_FILES = ("planner", "shared", *(c.value for c in Category), "critic", "fixer")


def tool_version(tool: str, config: Config | None = None) -> str | None:
    """`tool --version` where the run uses it: on this machine, or, in scanner
    container mode, inside `SCANNER_IMAGE` (git clones on the host either way)."""
    if tool != "git" and config is not None and config.scanner_isolation == "container":
        return _image_tool_version(tool, config.scanner_container_runtime, config.scanner_image)
    return _host_tool_version(tool)


@cache
def _host_tool_version(tool: str) -> str | None:
    exe = "git" if tool == "git" else find_executable(tool)
    if exe is None:
        return None
    return _version_of([exe, "--version"], scanner_env())


@cache
def _image_tool_version(tool: str, runtime: str, image: str) -> str | None:
    config = Config(
        scanner_isolation="container", scanner_container_runtime=runtime, scanner_image=image
    )
    try:
        command = sandboxed([tool, "--version"], config, root=None, cwd=None)
    except SandboxUnavailable:
        return None
    return _version_of(command.argv, command.env, timeout=60)


def _version_of(argv: list[str], env: dict[str, str], timeout: float = 15) -> str | None:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = _VERSION_RE.search(proc.stdout or proc.stderr or "")
    return match.group(0) if match else None


@cache
def instruction_hashes() -> dict[str, str]:
    hashes = {}
    for name in INSTRUCTION_FILES:
        sent = json.dumps(prompts.sections(name), sort_keys=True)
        hashes[name] = hashlib.sha256(sent.encode("utf-8")).hexdigest()[:12]
    return hashes


def build_provenance(config: Config, llm_used: bool) -> dict[str, Any]:
    llm: dict[str, Any] | None = None
    if llm_used:
        llm = {
            "provider": config.model_provider,
            "model": config.model_for(),
            "roles": config.models_by_role(),
        }
        if (fallback := config.fallback_config()) is not None:
            llm["fallback"] = {"provider": fallback.model_provider, "model": fallback.model_for()}
    return {
        "instructions": dict(instruction_hashes()),
        "llm": llm,
        "tools": {tool: tool_version(tool, config) for tool in TOOLS},
    }
