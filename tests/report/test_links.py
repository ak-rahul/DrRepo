"""Links built from report data: permalinks and rule docs, checked before rendering."""

import pytest

from drrepo.report.links import help_url, issue_permalink, permalink

SHA = "a" * 40
REPO = {"url": "https://github.com/octo/demo", "commit_sha": SHA}


def test_permalink_points_at_the_analyzed_commit():
    assert (
        permalink(REPO, "src/app.py", 12)
        == f"https://github.com/octo/demo/blob/{SHA}/src/app.py#L12"
    )
    assert permalink(REPO, "src/app.py") == f"https://github.com/octo/demo/blob/{SHA}/src/app.py"
    issue = {"file": "a.py", "line": 3}
    assert issue_permalink({"repository": REPO}, issue).endswith("/a.py#L3")


def test_hostile_paths_cannot_end_the_link():
    link = permalink(REPO, 'x) [click](https://evil.example/<b>".py', 1)
    assert link is not None
    for char in ' )(<>"[]':
        assert char not in link.split(SHA)[1]


@pytest.mark.parametrize(
    "repo",
    [
        {"url": "https://github.com/octo/demo", "commit_sha": None},  # no pinned commit
        {"url": "https://github.com/octo/demo", "commit_sha": "main"},
        {"url": "https://evil.example/octo/demo", "commit_sha": SHA},
        {"url": "javascript:alert(1)//github.com/a/b", "commit_sha": SHA},
    ],
)
def test_no_permalink_without_a_github_url_and_full_sha(repo):
    assert permalink(repo, "a.py", 1) is None


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://docs.astral.sh/ruff/rules/unused-import", True),
        (
            "https://bandit.readthedocs.io/en/latest/plugins/b602_subprocess_popen_with_shell_equals_true.html",
            True,
        ),
        ("http://plain.example/rule", False),
        ("javascript:alert(1)", False),
        ("https://x.example/a) [b](https://evil.example", False),
        ('https://x.example/"onmouseover="alert(1)', False),
        ("https://x.example/<script>", False),
        ("https://x.example/" + "a" * 600, False),
        (None, False),
    ],
)
def test_help_url_accepts_plain_https_only(url, ok):
    assert help_url(url) == (url if ok else None)


def test_a_trailing_newline_never_passes_a_check():
    """`$` matches before a final newline; the checks anchor at the true end."""
    from drrepo.report.links import GITHUB_REPO_URL, help_url, permalink

    assert help_url("https://example.com/rule\n") is None
    assert GITHUB_REPO_URL.match("https://github.com/o/r\n") is None
    repo = {"url": "https://github.com/o/r", "commit_sha": "a" * 40 + "\n"}
    assert permalink(repo, "a.py") is None


def test_gitlab_and_bitbucket_permalinks():
    from drrepo.report.links import permalink, repo_url

    sha = "b" * 40
    gitlab = {"url": "https://gitlab.com/a/b/c", "commit_sha": sha}
    assert (
        permalink(gitlab, "src/x y.py", 3)
        == f"https://gitlab.com/a/b/c/-/blob/{sha}/src/x%20y.py#L3"
    )
    bitbucket = {"url": "https://bitbucket.org/ws/r", "commit_sha": sha}
    assert permalink(bitbucket, "a.py", 9) == f"https://bitbucket.org/ws/r/src/{sha}/a.py#lines-9"
    assert permalink({"url": "https://gitlab.com/a/../b", "commit_sha": sha}, "a.py") is None
    assert permalink({"url": "file:///D:/src/r", "commit_sha": sha}, "a.py") is None
    assert repo_url("https://gitlab.com/a/b") and repo_url("https://evil.example/a/b") is None
