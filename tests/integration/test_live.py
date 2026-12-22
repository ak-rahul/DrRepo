"""Live checks against real services. Run with `uv run pytest -m integration`.

These need network access (GH_TOKEN optional, for the GitHub rate limit) and no
LLM key: the LLM paths are covered hermetically in tests/agents/test_agent_loop.py.
"""

from __future__ import annotations

import shutil

import pytest

from drrepo.config import Config

pytestmark = pytest.mark.integration

SMALL_REPO = "https://github.com/pallets/itsdangerous"


@pytest.fixture(scope="module")
def live_config() -> Config:
    return Config.from_env()


@pytest.fixture(autouse=True)
def _no_real_network():
    """Override the unit-suite network block: these tests are supposed to hit the network."""
    yield


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_deterministic_analysis_of_real_repo(live_config):
    from dataclasses import replace

    from drrepo.service import AnalysisService

    config = replace(live_config, groq_api_key="", openai_api_key="", enable_score_history=False)
    report = AnalysisService(config).analyze(SMALL_REPO)
    assert report["repository"]["full_name"] == "pallets/itsdangerous"
    assert report["collector_status"]["repo_clone"]["status"] == "ok"
    assert 0 < report["overall_score"] <= 100


def test_osv_lookup_finds_known_vulnerability(live_config):
    from drrepo.agents.tools import lookup_package

    out = lookup_package("jinja2", "PyPI", "2.4.1", live_config)
    assert "GHSA-" in out or "PYSEC-" in out
