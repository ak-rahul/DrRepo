"""The claims check: what a repository says about itself, against what it contains."""

from datetime import UTC, datetime

import pytest

from drrepo.agents.analysts.documentation import DocumentationAnalyst, claim_issues
from drrepo.models import RepoRef
from drrepo.recon.claims import (
    check_maintained,
    collect_claims,
    license_from_text,
    license_matches,
    license_names,
    prose_lines,
    requires_python_minor,
    static_badge,
)
from drrepo.recon.files import collect_repo_layout
from tests.conftest import ok

MIT = """MIT License

Copyright (c) 2026 Someone

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction.
"""
APACHE = """
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/
"""
GPL3 = """                    GNU GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007
"""
LGPL3 = """                   GNU LESSER GENERAL PUBLIC LICENSE
                       Version 3, 29 June 2007

  This version of the GNU Lesser General Public License incorporates
the terms and conditions of version 3 of the GNU General Public License.
"""
BSD3 = """Copyright (c) 2026, Someone
Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:
3. Neither the name of the copyright holder nor the names of its contributors
may be used to endorse or promote products derived from this software.
"""
REPO = RepoRef("octo", "demo")


def _claims(root, github=None, repo=REPO):
    layout = collect_repo_layout(str(root)).data
    return collect_claims(str(root), layout, github, repo).data


def _checks(data):
    return {m["check"] for m in data["mismatches"]}


@pytest.mark.parametrize(
    ("text", "spdx"),
    [
        (MIT, "MIT"),
        (APACHE, "Apache-2.0"),
        (GPL3, "GPL-3.0"),
        (LGPL3, "LGPL-3.0"),
        (BSD3, "BSD-3-Clause"),
    ],
)
def test_license_texts_are_recognized(text, spdx):
    assert license_from_text(text) == spdx


def test_an_unknown_license_text_is_left_unclassified():
    assert license_from_text("All rights reserved. Do not copy.") is None


def test_license_names_prefer_the_longest_name():
    assert license_names("Apache License, Version 2.0") == {"Apache-2.0"}
    assert license_names("Licensed under either of Apache-2.0 or the MIT license") == {
        "Apache-2.0",
        "MIT",
    }
    assert license_names("GPLv3") == {"GPL-3.0"}
    assert license_names("lgpl") == {"LGPL"}  # not also GPL
    assert license_names("submitted to MITRE") == set()


def test_license_families_match_any_version():
    assert license_matches("GPL", "GPL-3.0")
    assert license_matches("GPL-3.0-or-later", "GPL-3.0")
    assert license_matches("MIT", "MIT-0") and license_matches("MIT-0", "MIT")
    assert not license_matches("GPL", "LGPL-3.0")
    assert not license_matches("BSD-3-Clause", "BSD-2-Clause")


def test_static_badges_are_unescaped():
    assert static_badge("https://img.shields.io/badge/License-Apache_2.0-blue.svg") == (
        "license",
        "Apache 2.0",
    )
    assert static_badge("https://img.shields.io/badge/python-3.8%2B-blue") == ("python", "3.8+")
    assert static_badge("https://img.shields.io/badge/BSD--3--Clause-green")[1] == "BSD-3-Clause"
    assert static_badge("https://img.shields.io/pypi/pyversions/x") is None


def test_prose_lines_close_a_fence_only_on_a_matching_one():
    readme = "\n".join(
        [
            "before",  # 1
            "````markdown",
            "```",
            "![CI](https://example.com/badge.svg)",  # still code: ``` can't close ````
            "~~~",
            "```",
            "````",
            "after",  # 8
            "~~~",
            "````",  # a backtick run can't close a tilde fence
            "~~~~ ",  # closes it: longer, same character, only trailing space
            "last",  # 12
        ]
    )
    assert [n for n, _ in prose_lines(readme)] == [1, 8, 12]


@pytest.mark.parametrize(
    ("spec", "minor"),
    [
        (">=3.10,<4", 10),
        ("^3.9", 9),
        ("~=3.11", 11),
        (">3.7", 7),  # PEP 440: 3.7.1 satisfies >3.7
        (">3.7.1", 7),
        (">=3.8 || >=3.10", 8),
        ("*", None),
    ],
)
def test_requires_python_lower_bound(spec, minor):
    assert requires_python_minor(spec) == minor


def test_a_readme_license_that_differs_from_the_license_file_is_reported(make_repo):
    root = make_repo(
        {
            "README.md": "# Demo\n\n![License: MIT](https://img.shields.io/badge/license-MIT-green)\n\n"
            "## License\n\nReleased under the MIT License.\n",
            "LICENSE": APACHE,
            "pyproject.toml": '[project]\nname = "demo"\nlicense = "Apache-2.0"\n',
        }
    )
    data = _claims(root)
    found = [m for m in data["mismatches"] if m["check"] == "license"]
    assert [(m["file"], m["line"]) for m in found] == [("README.md", 3), ("README.md", 7)]
    assert "Apache-2.0" in found[0]["actual"] and data["claims_checked"] == 3


def test_dual_licenses_and_matching_claims_are_not_reported(make_repo):
    root = make_repo(
        {
            "README.md": "# Demo\n\n## License\n\nLicensed under either of\n- Apache License, Version 2.0\n- MIT license\n",
            "LICENSE-APACHE": APACHE,
            "LICENSE-MIT": MIT,
            "Cargo.toml": '[package]\nname = "demo"\nlicense = "MIT OR Apache-2.0"\n',
        }
    )
    assert _claims(root)["mismatches"] == []


def test_a_manifest_license_that_differs_is_reported_at_its_line(make_repo):
    root = make_repo(
        {"LICENSE": GPL3, "package.json": '{\n  "name": "demo",\n  "license": "MIT"\n}\n'}
    )
    (mismatch,) = _claims(root)["mismatches"]
    assert (mismatch["file"], mismatch["line"], mismatch["check"]) == ("package.json", 3, "license")


def test_no_license_file_means_no_license_claim_is_checked(make_repo):
    root = make_repo({"README.md": "![l](https://img.shields.io/badge/license-MIT-green)\n"})
    assert "license" not in _checks(_claims(root))


def test_an_older_python_than_required_is_reported(make_repo):
    root = make_repo(
        {
            "README.md": "# Demo\n\n![py](https://img.shields.io/badge/python-3.8%2B-blue)\n\n"
            "Works on Python 3.9 or later.\n\n```\npython 3.7+\n```\n",
            "pyproject.toml": '[project]\nname = "demo"\nrequires-python = ">=3.10"\n',
        }
    )
    found = [m for m in _claims(root)["mismatches"] if m["check"] == "python-version"]
    assert [(m["line"], m["severity"]) for m in found] == [(3, "medium"), (5, "medium")]


def test_a_newer_python_is_held_to_the_badge_only(make_repo):
    root = make_repo(
        {
            "README.md": "![py](https://img.shields.io/badge/python-3.12%2B-blue)\n\n"
            "On Python 3.13+ the fast path is used.\n",
            "pyproject.toml": '[project]\nname = "demo"\nrequires-python = ">=3.10"\n',
        }
    )
    (mismatch,) = _claims(root)["mismatches"]
    assert (mismatch["line"], mismatch["severity"]) == (1, "low")


def test_a_ci_badge_for_a_missing_workflow_is_reported(make_repo):
    badge = "[![CI](https://github.com/octo/demo/actions/workflows/{}/badge.svg)](x)\n"
    root = make_repo(
        {
            "README.md": badge.format("ci.yml")
            + badge.format("gone.yml")
            + "[![up](https://github.com/up/stream/actions/workflows/x.yml/badge.svg)](y)\n",
            ".github/workflows/ci.yml": "on: push\n",
        }
    )
    (mismatch,) = _claims(root)["mismatches"]
    assert (mismatch["check"], mismatch["line"], mismatch["severity"]) == ("ci-badge", 2, "low")
    assert _claims(root, repo=RepoRef("other", "x", host="gitlab.com"))["mismatches"] == []


def test_a_coverage_badge_without_tests_is_reported(make_repo):
    readme = "![cov](https://codecov.io/gh/octo/demo/branch/main/graph/badge.svg)\n"
    without = make_repo({"README.md": readme, "src/a.py": "x = 1\n"})
    assert _checks(_claims(without)) == {"coverage-badge"}
    (without / "tests").mkdir()
    (without / "tests" / "test_a.py").write_text("def test(): pass\n", encoding="utf-8")
    assert _claims(without)["mismatches"] == []


def test_zero_dependencies_with_dependencies_is_reported(make_repo):
    root = make_repo(
        {
            "README.md": "# Demo\n\nA tiny library with zero dependencies.\n",
            "pyproject.toml": '[project]\nname = "demo"\ndependencies = ["httpx>=0.27", "rich"]\n',
        }
    )
    (mismatch,) = _claims(root)["mismatches"]
    assert mismatch["check"] == "zero-dependencies" and "httpx, rich" in mismatch["actual"]
    (root / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert _claims(root)["mismatches"] == []


def test_no_dependencies_on_something_is_not_a_claim(make_repo):
    root = make_repo(
        {
            "README.md": "The core has no dependencies on the GUI toolkit.\n",
            "package.json": '{"name": "demo", "dependencies": {"left-pad": "1.0.0"}}',
        }
    )
    assert _claims(root)["mismatches"] == []


def test_actively_maintained_is_checked_against_archived_and_idle():
    lines = [(4, "This project is actively maintained.")]
    now = datetime(2026, 12, 24, tzinfo=UTC)
    _, archived = check_maintained(lines, "README.md", {"archived": True}, now)
    assert archived[0]["severity"] == "medium" and archived[0]["line"] == 4
    _, idle = check_maintained(
        lines, "README.md", {"archived": False, "pushed_at": "2024-01-01T00:00:00+00:00"}, now
    )
    assert idle[0]["severity"] == "low" and "days ago" in idle[0]["actual"]
    recent = {"archived": False, "pushed_at": "2026-12-01T00:00:00+00:00"}
    assert check_maintained(lines, "README.md", recent, now)[1] == []
    assert check_maintained(lines, "README.md", None, now) == (0, [])


def test_the_collector_skips_without_a_clone_or_layout(tmp_path):
    assert collect_claims(str(tmp_path / "missing"), {}).status.value == "skipped"
    assert collect_claims(str(tmp_path), None).status.value == "skipped"


def test_mismatches_become_bounded_documentation_issues():
    mismatches = [
        {
            "check": "license",
            "file": "README.md",
            "line": 3,
            "claim": "a README badge says MIT",
            "actual": "the license file (LICENSE) is Apache-2.0",
            "severity": "medium",
        },
        {
            "check": "maintained",
            "file": "README.md",
            "line": 9,
            "claim": "the README says 'actively maintained'",
            "actual": "the last push was 900 days ago",
            "severity": "low",
        },
    ]
    issues = claim_issues({"mismatches": mismatches})
    assert [(i.source, i.rule_id, i.severity.value) for i in issues] == [
        ("claims", "claim-license", "medium"),
        ("claims", "claim-maintained", "low"),
    ]
    assert issues[0].description.startswith("A README badge says MIT, but")
    assert issues[0].locations[0].line == 3

    readme = {
        "quality_score": 80.0,
        "word_count": 400,
        "missing_sections": [],
        "code_block_count": 2,
    }
    recon = {
        "readme": ok(readme, name="readme"),
        "repo_layout": ok({"readme_path": "README.md", "file_structure": {}}, name="repo_layout"),
        "claims": ok({"claims_checked": 2, "mismatches": mismatches}, name="claims"),
    }
    assessment = DocumentationAnalyst().assess(recon)
    assert {"claim-license", "claim-maintained"} <= {i.rule_id for i in assessment.issues}
    assert assessment.score < 80.0


def test_manifests_of_the_wrong_shape_are_not_a_crash(make_repo):
    root = make_repo(
        {
            "README.md": "# Demo\n\nZero dependencies. Python 3.8+.\n",
            "pyproject.toml": 'project = "x"\n[tool]\npoetry = "y"\n',
            "Cargo.toml": 'package = "x"\n',
            "LICENSE": MIT,
        }
    )
    assert _claims(root)["mismatches"] == []
