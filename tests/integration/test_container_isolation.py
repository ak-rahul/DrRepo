"""Container isolation against a live Docker daemon (`pytest -m docker`).

CI's docker job runs this against the image it just built (`SCANNER_IMAGE`), so
`SCANNER_ISOLATION=container` is tested end to end, not only against mocks: the
scanners run in the image, read the clone through the read-only mount, and
report repo-relative paths. A container that can't start must fail the test,
never fall back to the host.
"""

import os
import shutil

import pytest

from drrepo.config import Config
from drrepo.models import CollectorStatus
from drrepo.recon.scanners import collect_security, collect_static_analysis

pytestmark = pytest.mark.docker

SOURCE = """import pickle


def load(blob):
    return pickle.loads(blob)


value = undefined_name
"""


@pytest.fixture
def repo(tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("docker is not on PATH")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text(SOURCE, encoding="utf-8")
    # The scanners run as nobody: the mounted clone must be readable by anyone.
    root.chmod(0o755)
    (root / "app.py").chmod(0o644)
    return root


def _config() -> Config:
    return Config(
        scanner_isolation="container",
        scanner_image=os.environ.get("SCANNER_IMAGE", "drrepo:latest"),
        enable_semgrep=False,  # slow to start; ruff and bandit cover the mount and paths
    )


def test_ruff_runs_in_the_container_and_reports_repo_relative_paths(repo):
    result = collect_static_analysis(str(repo), _config())
    assert result.status is CollectorStatus.OK, result.detail
    assert {(f["rule"], f["file"]) for f in result.data["findings"]} >= {("F821", "app.py")}


def test_bandit_runs_in_the_container_and_reports_repo_relative_paths(repo):
    result = collect_security(str(repo), _config())
    assert result.status is CollectorStatus.OK, result.detail
    bandit = [f for f in result.data["findings"] if f["tool"] == "bandit"]
    assert {(f["rule"], f["file"]) for f in bandit} >= {("B301", "app.py")}
