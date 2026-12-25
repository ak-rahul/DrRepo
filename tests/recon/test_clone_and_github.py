import shutil
import subprocess
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from github import GithubException

from drrepo.config import Config
from drrepo.recon import clone, github
from drrepo.recon.clone import clone_repo
from drrepo.recon.github import collect_github_metadata


class TestClone:
    def test_rejects_an_unsupported_host(self, config):
        cloned, result = clone_repo("https://example.com/a/b", config)
        assert cloned is None and result.status.value == "error"

    @staticmethod
    def _fake_git(monkeypatch, sha="a" * 40):
        calls: list[dict[str, object]] = []

        def fake_run(cmd, **kwargs):
            calls.append({"cmd": cmd, **kwargs})
            stdout = sha + "\n" if "rev-parse" in cmd else ""
            return SimpleNamespace(returncode=0, stderr="", stdout=stdout)

        monkeypatch.setattr(clone.shutil, "which", lambda _n: "/usr/bin/git")
        monkeypatch.setattr(clone, "run_capped", fake_run)
        return calls

    def test_hardened_command_records_commit_and_cleans_up(self, config, monkeypatch):
        calls = self._fake_git(monkeypatch)
        cloned, result = clone_repo("https://github.com/octo/demo/tree/main", config)
        try:
            assert result.status.value == "ok"
            assert result.data["commit_sha"] == "a" * 40 and result.data["ref"] is None
            cmd = calls[0]["cmd"]
            assert "clone" in cmd
            assert cmd[-2] == "https://github.com/octo/demo.git"  # normalized, after "--"
            assert cmd[-3] == "--"
            assert "core.symlinks=false" in cmd and "credential.helper=" in cmd
            assert calls[0]["env"]["GIT_TERMINAL_PROMPT"] == "0"
            assert callable(calls[0]["over_limit"])  # the size cap is watched during the clone
            assert "rev-parse" in calls[-1]["cmd"]
        finally:
            assert cloned is not None
            cloned.cleanup()
        assert not cloned.path.exists()

    def test_ref_uses_shallow_fetch_after_double_dash(self, config, monkeypatch):
        calls = self._fake_git(monkeypatch)
        cloned, result = clone_repo("https://github.com/octo/demo", config, ref="v1.2.0")
        assert cloned is not None
        cloned.cleanup()
        assert result.data["ref"] == "v1.2.0"
        fetch = next(c["cmd"] for c in calls if "fetch" in c["cmd"])
        assert fetch[-2:] == ["--", "v1.2.0"] and "--depth" in fetch
        assert "core.symlinks=false" in next(c["cmd"] for c in calls if "checkout" in c["cmd"])

    def test_history_scan_deepens_the_clone(self, monkeypatch):
        import dataclasses

        from drrepo.config import Config

        calls = self._fake_git(monkeypatch)
        config = dataclasses.replace(Config(), scan_history_commits=5)
        cloned, _ = clone_repo("https://github.com/octo/demo", config)
        assert cloned is not None
        cloned.cleanup()
        cmd = calls[0]["cmd"]
        assert cmd[cmd.index("--depth") + 1] == "6"  # N+1: the oldest scanned commit has a parent

    @pytest.mark.parametrize(
        "bad", ["--upload-pack=x", "a..b", "x@{1}", "-x", "a b", "a.lock", "a/", ""]
    )
    def test_unsafe_refs_never_reach_git(self, config, monkeypatch, bad):
        calls = self._fake_git(monkeypatch)
        cloned, result = clone_repo("https://github.com/octo/demo", config, ref=bad)
        assert cloned is None and result.status.value == "error" and calls == []

    def test_abbreviated_sha_gets_a_precise_hint(self, config, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")
        monkeypatch.setattr(
            clone,
            "run_capped",
            lambda cmd, **_k: SimpleNamespace(
                returncode=128 if "fetch" in cmd else 0,
                stderr="fatal: couldn't find remote ref abc1234",
                stdout="",
            ),
        )
        _, result = clone_repo("https://github.com/octo/demo", config, ref="abc1234")
        assert "full 40-character SHA" in result.detail

    def test_failure_cleans_up_and_hints_private(self, config, monkeypatch):
        created = []
        real_mkdtemp = clone.tempfile.mkdtemp

        def mkdtemp(**kw):
            path = real_mkdtemp(**kw)
            created.append(path)
            return path

        monkeypatch.setattr(clone.tempfile, "mkdtemp", mkdtemp)
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")
        monkeypatch.setattr(
            clone,
            "run_capped",
            lambda *_a, **_k: SimpleNamespace(
                returncode=128, stderr="fatal: could not read Username", stdout=""
            ),
        )
        cloned, result = clone_repo("https://github.com/octo/private", config)
        assert cloned is None
        assert "private or does not exist" in result.detail
        assert not any(__import__("os").path.exists(p) for p in created)

    def test_a_cancelled_clone_removes_its_folder(self, config, monkeypatch):
        # RunCancelled is a BaseException: the partial checkout must still go.
        from drrepo.errors import RunCancelled

        created = []
        real_mkdtemp = clone.tempfile.mkdtemp

        def mkdtemp(**kwargs):
            created.append(real_mkdtemp(**kwargs))
            return created[-1]

        def cancelled(*_a, **_k):
            raise RunCancelled

        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")
        monkeypatch.setattr(clone.tempfile, "mkdtemp", mkdtemp)
        monkeypatch.setattr(clone, "run_capped", cancelled)
        with pytest.raises(RunCancelled):
            clone_repo("https://github.com/a/b", config)
        assert created and not __import__("os").path.exists(created[0])

    def test_timeout(self, config, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")

        def boom(*_a, **_k):
            raise subprocess.TimeoutExpired("git", 1)

        monkeypatch.setattr(clone, "run_capped", boom)
        assert "timed out" in clone_repo("https://github.com/a/b", config)[1].detail

    def test_a_hung_rev_parse_leaves_the_commit_unknown(self, config, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")

        def run(cmd, **_k):
            if "rev-parse" in cmd:
                raise subprocess.TimeoutExpired("git", 30)
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        monkeypatch.setattr(clone, "run_capped", run)
        cloned, result = clone_repo("https://github.com/a/b", config)
        assert result.ok and result.data["commit_sha"] is None
        cloned.cleanup()

    def test_a_clone_growing_past_the_cap_is_stopped(self, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")
        monkeypatch.setattr(clone, "dir_size_mb", lambda _p: 999.0)

        def run(cmd, **kwargs):
            if kwargs["over_limit"]():  # what run_capped does while git downloads
                raise clone.OverLimit("git stopped")
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        monkeypatch.setattr(clone, "run_capped", run)
        cloned, result = clone_repo("https://github.com/a/b", Config(clone_max_size_mb=10))
        assert cloned is None and result.status.value == "skipped"
        assert "download was stopped" in result.detail

    def test_size_cap(self, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: "git")
        monkeypatch.setattr(
            clone,
            "run_capped",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stderr="", stdout="f" * 40),
        )
        monkeypatch.setattr(clone, "dir_size_mb", lambda _p: 999.0)
        cloned, result = clone_repo("https://github.com/a/b", Config(clone_max_size_mb=10))
        assert cloned is None and result.status.value == "skipped" and "999MB" in result.detail

    def test_git_missing(self, config, monkeypatch):
        monkeypatch.setattr(clone.shutil, "which", lambda _n: None)
        assert clone_repo("https://github.com/a/b", config)[1].status.value == "skipped"


def _fake_repo(**overrides):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    repo = MagicMock()
    repo.name, repo.full_name, repo.description = "demo", "octo/demo", None
    repo.html_url = "https://github.com/octo/demo"
    repo.stargazers_count, repo.forks_count, repo.subscribers_count = 10, 2, 3
    repo.language, repo.size, repo.default_branch, repo.open_issues_count = None, 100, "main", 4
    repo.archived = False
    repo.license = SimpleNamespace(name="MIT License", spdx_id="MIT")
    repo.created_at = repo.updated_at = repo.pushed_at = when
    repo.get_topics.return_value = ["x"]
    repo.get_readme.return_value = SimpleNamespace(decoded_content=b"# Demo")
    repo.get_latest_release.return_value = SimpleNamespace(published_at=when, created_at=when)
    repo.get_contents.return_value = [
        SimpleNamespace(name=n) for n in ("tests", ".github", "LICENSE", "CHANGELOG.md")
    ]
    for k, v in overrides.items():
        setattr(repo, k, v)
    return repo


class TestGithub:
    def test_collects_metadata(self, config, monkeypatch):
        client = MagicMock()
        client.get_repo.return_value = _fake_repo()
        monkeypatch.setattr(github, "make_github_client", lambda _t: client)
        result = collect_github_metadata("https://github.com/octo/demo.git", config)
        client.get_repo.assert_called_once_with("octo/demo")
        data = result.data
        assert data["language"] == "Unknown" and data["description"] == ""
        assert data["license_spdx_id"] == "MIT" and data["readme_content"] == "# Demo"
        assert data["latest_release_at"] == "2026-01-01T00:00:00+00:00"
        assert data["file_structure"] == {
            "has_tests": True,
            "has_ci": True,
            "has_docs": False,
            "has_license": True,
            "has_contributing": False,
            "has_changelog": True,
        }

    def test_missing_readme_and_empty_repo(self, config, monkeypatch):
        repo = _fake_repo()
        repo.get_readme.side_effect = GithubException(404, {}, None)
        repo.get_contents.side_effect = GithubException(404, {}, None)
        repo.get_latest_release.side_effect = GithubException(404, {}, None)
        client = MagicMock(get_repo=MagicMock(return_value=repo))
        monkeypatch.setattr(github, "make_github_client", lambda _t: client)
        data = collect_github_metadata("https://github.com/octo/demo", config).data
        assert data["readme_content"] == "" and not any(data["file_structure"].values())
        assert data["latest_release_at"] is None

    @pytest.mark.parametrize(
        "error",
        [
            GithubException(502, {}, None),
            GithubException(500, {}, None),
            ConnectionResetError("reset"),
        ],
    )
    def test_a_failed_release_lookup_keeps_the_rest_of_the_metadata(
        self, config, monkeypatch, error
    ):
        # The latest release is an optional signal: losing it must not cost the
        # collector its stars, archive flag, README and file structure.
        repo = _fake_repo()
        repo.get_latest_release.side_effect = error
        client = MagicMock(get_repo=MagicMock(return_value=repo))
        monkeypatch.setattr(github, "make_github_client", lambda _t: client)
        result = collect_github_metadata("https://github.com/octo/demo", config)
        assert result.status.value == "ok"
        assert result.data["latest_release_at"] is None and result.data["stars"] == 10

    @pytest.mark.parametrize(
        ("status", "fragment"),
        [(404, "not found"), (403, "rate limit"), (401, "rejected"), (500, "status 500")],
    )
    def test_api_errors(self, config, monkeypatch, status, fragment):
        client = MagicMock()
        client.get_repo.side_effect = GithubException(status, {}, None)
        monkeypatch.setattr(github, "make_github_client", lambda _t: client)
        result = collect_github_metadata("https://github.com/octo/demo", config)
        assert result.status.value == "error" and fragment in result.detail

    def test_rejected_token_retries_anonymously(self, config, monkeypatch):
        rejected = MagicMock()
        rejected.get_repo.side_effect = GithubException(401, {}, None)
        anonymous = MagicMock(get_repo=MagicMock(return_value=_fake_repo()))
        tokens: list[str] = []

        def client(token: str) -> MagicMock:
            tokens.append(token)
            return rejected if token else anonymous

        monkeypatch.setattr(github, "make_github_client", client)
        result = collect_github_metadata("https://github.com/octo/demo", config)
        assert tokens == ["test-token", ""]
        assert result.ok and result.data["full_name"] == "octo/demo"
        assert "rejected GH_TOKEN" in result.detail

    def test_invalid_url(self, config):
        assert collect_github_metadata("nope", config).status.value == "error"


def test_scanner_ignore_files_are_removed_from_the_clone_only(tmp_path):
    from drrepo.recon.clone import remove_scanner_ignore_files

    root = tmp_path / "clone"
    (root / "sub").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".semgrepignore").write_text("app.py\n", encoding="utf-8")
    (root / "sub" / ".semgrepignore").write_text("*\n", encoding="utf-8")
    (root / ".git" / ".semgrepignore").write_text("x\n", encoding="utf-8")  # git's own folder
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    outside = tmp_path / ".semgrepignore"
    outside.write_text("keep\n", encoding="utf-8")

    assert remove_scanner_ignore_files(root) == [".semgrepignore", "sub/.semgrepignore"]
    assert not (root / ".semgrepignore").exists() and not (root / "sub" / ".semgrepignore").exists()
    assert (root / ".gitignore").exists() and (root / ".git" / ".semgrepignore").exists()
    assert outside.exists()


def test_non_github_hosts_skip_the_github_api(config):
    from drrepo.recon.scorecard import collect_scorecard

    result = collect_github_metadata("https://gitlab.com/a/b", config)
    assert result.status.value == "skipped" and "gitlab.com" in (result.detail or "")
    assert collect_scorecard("https://bitbucket.org/a/b", config).status.value == "skipped"


def test_scorecard_asks_for_a_gitlab_project_by_host(config):
    from drrepo.recon.scorecard import collect_scorecard
    from tests.conftest import mock_http

    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(404)

    collect_scorecard(
        "https://gitlab.com/g/r", config, mock_http({"GET securityscorecards": handler})
    )
    assert seen == ["https://api.securityscorecards.dev/projects/gitlab.com/g/r"]


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_local_repository_is_cloned_and_left_untouched(tmp_path, config):
    import subprocess

    source = tmp_path / "src repo"
    source.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(source), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (source / "app.py").write_text("print(1)\n", encoding="utf-8")
    (source / ".semgrepignore").write_text("*\n", encoding="utf-8")
    run("add", ".")
    run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
    (source / "draft.py").write_text("uncommitted\n", encoding="utf-8")
    cloned, result = clone_repo(str(source), config)
    assert result.status.value == "ok", result.detail
    try:
        assert cloned is not None
        assert (cloned.path / "app.py").is_file() and not (cloned.path / "draft.py").exists()
        assert len(result.data["commit_sha"]) == 40
    finally:
        if cloned is not None:
            cloned.cleanup()
    assert (source / ".semgrepignore").is_file() and (source / "draft.py").is_file()
