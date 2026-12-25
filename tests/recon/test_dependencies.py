import json
import time
from datetime import UTC, datetime

import httpx
import pytest

from drrepo.config import Config
from drrepo.recon.dependencies import (
    DependencyLookupCache,
    build_vulnerabilities,
    collect_dependency_audit,
    import_evidence,
    query_archived,
    query_licenses,
    query_maintenance,
    query_osv_ids,
    source_repository,
)
from tests.conftest import mock_http

VULN_RECORD = {
    "id": "GHSA-aaaa",
    "summary": "Bad thing",
    "aliases": ["CVE-2024-1"],
    "database_specific": {"severity": "MODERATE"},
    "affected": [
        {
            "package": {"ecosystem": "PyPI", "name": "Requests"},
            "ranges": [
                {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.31.0"}]},
                {"type": "GIT", "events": [{"introduced": "0"}, {"fixed": "506b3fa44aee"}]},
            ],
        },
        {
            "package": {"ecosystem": "PyPI", "name": "other"},
            "ranges": [{"events": [{"fixed": "9.9"}]}],
        },
    ],
}


def _batch_handler(request: httpx.Request) -> httpx.Response:
    queries = json.loads(request.content)["queries"]
    results = [
        {"vulns": [{"id": "GHSA-aaaa"}]} if q["package"]["name"] == "requests" else {}
        for q in queries
    ]
    return httpx.Response(200, json={"results": results})


def test_query_osv_ids_uses_and_fills_cache():
    cache = DependencyLookupCache()
    cache.set_osv(("PyPI", "cached", "1.0"), ["GHSA-cached"])
    seen_queries: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_queries.append(len(json.loads(request.content)["queries"]))
        return _batch_handler(request)

    client = mock_http({"POST querybatch": handler})
    pkgs = [("PyPI", "requests", "2.0.0"), ("PyPI", "cached", "1.0"), ("PyPI", "clean", "1.0")]
    ids = query_osv_ids(client, pkgs, cache)
    assert ids[("PyPI", "requests", "2.0.0")] == ["GHSA-aaaa"]
    assert ids[("PyPI", "cached", "1.0")] == ["GHSA-cached"]
    assert ids[("PyPI", "clean", "1.0")] == []
    assert seen_queries == [2]  # cached package never sent
    assert cache.get_osv(("PyPI", "clean", "1.0")) == []


def test_query_osv_ids_length_mismatch_raises():
    client = mock_http({"POST querybatch": {"results": []}})
    try:
        query_osv_ids(client, [("PyPI", "a", "1")])
    except ValueError:
        return
    raise AssertionError("expected strict zip to raise")


def test_build_vulnerabilities_details_and_dev_flag():
    client = mock_http({"GET /v1/vulns/GHSA-aaaa": VULN_RECORD})
    pkg = ("PyPI", "requests", "2.0.0")
    [vuln] = build_vulnerabilities(client, {pkg: ["GHSA-aaaa"]}, dev_packages={pkg})
    assert vuln["severity"] == "medium"
    assert vuln["fixed_versions"] == ["2.31.0"]  # only for this package, name-normalized
    assert vuln["aliases"] == ["CVE-2024-1"]
    assert vuln["dev"] is True


def test_cached_vuln_records_do_not_spend_the_detail_budget(monkeypatch):
    from drrepo.recon import dependencies

    monkeypatch.setattr(dependencies, "MAX_VULN_DETAIL_LOOKUPS", 1)
    cache = DependencyLookupCache()
    cache.set_vuln("GHSA-aaaa", VULN_RECORD)
    client = mock_http({"GET /v1/vulns/GHSA-bbbb": {**VULN_RECORD, "id": "GHSA-bbbb"}})
    vulns = build_vulnerabilities(
        client, {("PyPI", "requests", "2.0.0"): ["GHSA-aaaa", "GHSA-bbbb"]}, cache
    )
    assert [v["severity"] for v in vulns] == ["medium", "medium"]


def test_build_vulnerabilities_survives_detail_failure():
    client = mock_http({"GET /v1/vulns/": httpx.Response(500)})
    [vuln] = build_vulnerabilities(client, {("npm", "x", "1.0.0"): ["GHSA-x"]})
    assert vuln["severity"] is None and vuln["summary"] == ""


def test_query_licenses_per_package_failure_is_none():
    client = mock_http(
        {
            "GET /packages/requests/versions/2.0.0": {"licenses": ["Apache-2.0"]},
            "GET /packages/broken/": httpx.Response(500),
        }
    )
    results = query_licenses(
        client, [("PyPI", "requests", "2.0.0"), ("PyPI", "broken", "1"), ("Go", "x", "1")]
    )
    assert [r["license"] for r in results] == ["Apache-2.0", None, None]


def test_collect_end_to_end_with_mock_http(make_repo):
    root = make_repo(
        {
            "requirements.txt": "requests==2.0.0\nflask>=2\n",
            "requirements-dev.txt": "pytest==8.0.0\n",
        }
    )
    client = mock_http(
        {
            "POST querybatch": _batch_handler,
            "GET /v1/vulns/GHSA-aaaa": VULN_RECORD,
            "GET /packages/requests/": {"licenses": ["Apache-2.0"]},
        }
    )
    result = collect_dependency_audit(str(root), Config(), http_client=client)
    data = result.data
    assert result.status.value == "ok"
    assert data["packages_checked"] == 2
    assert data["dev_packages"] == 1
    assert data["unpinned"] == ["flask"]
    assert [v["package"] for v in data["vulnerabilities"]] == ["requests"]
    assert [lic["package"] for lic in data["licenses"]] == [
        "requests"
    ]  # dev deps not license-checked


def test_a_failed_license_or_maintenance_pass_is_reported_not_hidden(make_repo, monkeypatch):
    root = make_repo({"requirements.txt": "requests==2.0.0\n"})
    client = mock_http({"POST querybatch": _batch_handler, "GET /v1/vulns/GHSA-aaaa": VULN_RECORD})

    def boom(*_args, **_kwargs):
        raise RuntimeError("deps.dev down")

    monkeypatch.setattr("drrepo.recon.dependencies.query_licenses", boom)
    monkeypatch.setattr("drrepo.recon.dependencies.query_maintenance", boom)
    result = collect_dependency_audit(str(root), Config(), http_client=client)
    assert result.status.value == "ok"  # the vulnerability data still stands
    assert result.detail == (
        "license audit failed (RuntimeError); maintenance audit failed (RuntimeError)"
    )


def test_collect_osv_failure_is_error(make_repo):
    root = make_repo({"requirements.txt": "requests==2.0.0\n"})
    client = mock_http({"POST querybatch": httpx.Response(503)})
    result = collect_dependency_audit(str(root), Config(), http_client=client)
    assert result.status.value == "error"
    assert "OSV.dev lookup failed" in result.detail


def test_collect_no_manifests_and_disabled(make_repo):
    root = make_repo({"main.go": "package main"})
    assert (
        collect_dependency_audit(str(root), Config()).detail == "No supported manifest files found"
    )
    disabled = collect_dependency_audit(str(root), Config(enable_dependency_audit=False))
    assert disabled.status.value == "skipped"


def test_import_evidence_counts_files_per_package(make_repo):
    root = make_repo(
        {
            "app/main.py": "import requests\nfrom yaml import safe_load\n",
            "app/util.py": "from requests.adapters import HTTPAdapter\nimport requests_toolbelt\n",
            "app/notes.md": "import requests\n",  # not source
            "web/index.ts": "import express from 'express';\nconst x = require(\"@scope/pkg/sub\");\n",
            "web/other.js": "// express is mentioned, never imported\n",
            "cmd/main.go": 'import (\n\t"golang.org/x/net/http2"\n\t"github.com/spf13/cobrax"\n)\n',
            "src/lib.rs": "use serde_json::Value;\nfn f() { my_serde_json::x(); }\n",
        }
    )
    counts = import_evidence(
        root,
        [
            ("PyPI", "requests"),
            ("PyPI", "pyyaml"),
            ("PyPI", "requests-toolbelt"),
            ("PyPI", "flask"),
            ("npm", "express"),
            ("npm", "@scope/pkg"),
            ("Go", "golang.org/x/net"),  # a package of the module
            ("Go", "github.com/spf13/cobra"),  # `cobrax` is another module
            ("crates.io", "serde-json"),
            ("RubyGems", "rails"),  # no detection: absent, never a false zero
        ],
    )
    assert counts == {
        ("PyPI", "requests"): 2,  # `requests_toolbelt` is not `requests`
        ("PyPI", "pyyaml"): 1,  # via the import alias
        ("PyPI", "requests-toolbelt"): 1,
        ("PyPI", "flask"): 0,
        ("npm", "express"): 1,
        ("npm", "@scope/pkg"): 1,
        ("Go", "golang.org/x/net"): 1,
        ("Go", "github.com/spf13/cobra"): 0,
        ("crates.io", "serde-json"): 1,  # `my_serde_json::` is another crate
    }


def test_import_evidence_is_linear_on_a_file_of_blank_lines(make_repo):
    """A planted file of newlines used to take minutes per package."""
    root = make_repo({"blank.py": "\n" * 200_000 + "    import requests\n"})
    started = time.monotonic()
    assert import_evidence(root, [("PyPI", "requests")]) == {("PyPI", "requests"): 1}
    assert time.monotonic() - started < 2


def test_collect_reports_inventory_policy_and_reachability(make_repo):
    root = make_repo(
        {
            "requirements.txt": "requests==2.0.0\n",
            "requirements-dev.txt": "pytest==8.0.0\n",
            "src/app.py": "import requests\n",
        }
    )
    client = mock_http(
        {
            "POST querybatch": _batch_handler,
            "GET /v1/vulns/GHSA-aaaa": VULN_RECORD,
            "GET /packages/requests/": {"licenses": ["Apache-2.0"]},
        }
    )
    config = Config(license_deny=("GPL-3.0",), license_allow=("MIT", "Apache-2.0"))
    data = collect_dependency_audit(str(root), config, http_client=client).data
    assert sorted((p["name"], p["scope"]) for p in data["packages"]) == [
        ("pytest", "dev"),
        ("requests", "runtime"),
    ]
    assert data["license_policy"] == {"deny": ["GPL-3.0"], "allow": ["MIT", "Apache-2.0"]}
    [vuln] = data["vulnerabilities"]
    assert vuln["imported_in"] == 1


class TestCache:
    def test_osv_roundtrip_and_copy_semantics(self):
        cache = DependencyLookupCache()
        key = ("PyPI", "requests", "2.0.0")
        assert cache.get_osv(key) is None
        cache.set_osv(key, ["GHSA-1"])
        got = cache.get_osv(key)
        assert got == ["GHSA-1"]
        got.append("mutated")
        assert cache.get_osv(key) == ["GHSA-1"]

    def test_metadata_distinguishes_none_from_miss(self):
        cache = DependencyLookupCache()
        key = ("npm", "left-pad", "1.0.0")
        assert cache.get_version_meta(key) == (False, None)
        cache.set_version_meta(key, None)
        assert cache.get_version_meta(key) == (True, None)
        assert cache.get_package_meta(("npm", "left-pad")) == (False, None)
        cache.set_package_meta(("npm", "left-pad"), {"last_release": None})
        assert cache.get_package_meta(("npm", "left-pad")) == (True, {"last_release": None})

    def test_entries_expire_after_the_ttl(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr("drrepo.recon.dependencies.time.monotonic", lambda: clock[0])
        cache = DependencyLookupCache(ttl_seconds=60)
        key = ("PyPI", "requests", "2.0.0")
        cache.set_osv(key, ["GHSA-1"])
        clock[0] += 59
        assert cache.get_osv(key) == ["GHSA-1"]
        clock[0] += 2
        assert cache.get_osv(key) is None
        assert cache.stats()["osv_entries"] == 0

    def test_oldest_entries_are_dropped_past_the_cap(self):
        cache = DependencyLookupCache(max_entries=2)
        for n in range(3):
            cache.set_vuln(f"GHSA-{n}", {"id": n})
        assert cache.get_vuln("GHSA-0") is None
        assert cache.get_vuln("GHSA-2") == {"id": 2}

    def test_failed_deps_dev_lookups_are_not_cached(self):
        from drrepo.recon.dependencies import version_metadata

        calls = []

        def flaky(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"licenses": ["MIT"]})

        cache = DependencyLookupCache()
        client = mock_http({"GET /versions/1.0.0": flaky})
        key = ("npm", "left-pad", "1.0.0")
        assert version_metadata(client, key, cache) is None  # 503: not cached
        assert cache.get_version_meta(key) == (False, None)
        assert version_metadata(client, key, cache)["license"] == "MIT"
        assert cache.get_version_meta(key)[0] is True

    def test_unknown_packages_are_cached_as_none(self):
        from drrepo.recon.dependencies import version_metadata

        cache = DependencyLookupCache()
        key = ("npm", "nope", "1.0.0")
        assert version_metadata(mock_http({}), key, cache) is None  # 404
        assert cache.get_version_meta(key) == (True, None)

    def test_stats(self):
        cache = DependencyLookupCache()
        cache.set_vuln("GHSA-1", {"id": "GHSA-1"})
        assert cache.stats() == {
            "osv_entries": 0,
            "vuln_entries": 1,
            "version_entries": 0,
            "package_entries": 0,
            "archived_entries": 0,
        }

    def test_a_saved_cache_is_read_back_by_a_new_one(self, tmp_path):
        path = tmp_path / "cache.json"
        cache = DependencyLookupCache(ttl_seconds=3600)
        assert not cache.changed
        cache.set_osv(("PyPI", "jinja2", "2.0"), ["GHSA-1"])
        cache.set_vuln("GHSA-1", {"id": "GHSA-1"})
        cache.set_version_meta(("npm", "nope", "1.0.0"), None)  # "not covered" survives too
        cache.set_package_meta(("npm", "left-pad"), {"latest": "1.3.0"})
        assert cache.changed
        cache.save(path)
        assert not cache.changed

        again = DependencyLookupCache(ttl_seconds=3600)
        assert again.load(path) == 4
        assert again.get_osv(("PyPI", "jinja2", "2.0")) == ["GHSA-1"]
        assert again.get_vuln("GHSA-1") == {"id": "GHSA-1"}
        assert again.get_version_meta(("npm", "nope", "1.0.0")) == (True, None)
        assert again.get_package_meta(("npm", "left-pad")) == (True, {"latest": "1.3.0"})
        assert not again.changed  # loading is not a new answer to save

    def test_expired_and_malformed_saved_entries_are_skipped(self, tmp_path):
        path = tmp_path / "cache.json"
        now = time.time()
        path.write_text(
            json.dumps(
                {
                    "format": 2,
                    "osv": [
                        [["PyPI", "old", "1"], now - 7200, ["GHSA-old"]],  # past the TTL
                        [["PyPI", "future", "1"], now + 60, []],  # stamped in the future
                        [["PyPI", "bad"], now, []],  # wrong key shape
                        [["PyPI", "ids", "1"], now, [1, 2]],  # ids must be strings
                        "junk",
                        [["PyPI", "ok", "1"], now - 10, ["GHSA-2"]],
                    ],
                    "vuln": {"not": "a list"},
                }
            ),
            encoding="utf-8",
        )
        cache = DependencyLookupCache(ttl_seconds=3600)
        assert cache.load(path) == 1
        assert cache.get_osv(("PyPI", "ok", "1")) == ["GHSA-2"]
        assert cache.get_osv(("PyPI", "old", "1")) is None

    @pytest.mark.parametrize("content", ["{not json", "[]", '{"format": 99, "osv": []}', ""])
    def test_an_unreadable_cache_file_adds_nothing(self, tmp_path, content):
        path = tmp_path / "cache.json"
        path.write_text(content, encoding="utf-8")
        assert DependencyLookupCache().load(path) == 0
        assert DependencyLookupCache().load(tmp_path / "missing.json") == 0

    def test_an_oversized_cache_file_is_not_read(self, tmp_path, monkeypatch):
        import drrepo.recon.dependencies as deps

        cache = DependencyLookupCache()
        cache.set_vuln("GHSA-1", {"id": "GHSA-1"})
        path = tmp_path / "cache.json"
        cache.save(path)
        monkeypatch.setattr(deps, "MAX_CACHE_FILE_BYTES", 10)
        assert DependencyLookupCache().load(path) == 0


NOW = datetime(2026, 11, 28, tzinfo=UTC)
LEFT_PAD = {
    "GET /packages/left-pad/versions/1.3.0": {
        "licenses": ["WTFPL"],
        "isDeprecated": True,
        "deprecatedReason": "use String.prototype.padStart()",
    },
    "GET /packages/left-pad": {
        "versions": [
            {"versionKey": {"version": "1.2.0"}, "publishedAt": "2017-01-01T00:00:00Z"},
            {
                "versionKey": {"version": "1.3.0"},
                "publishedAt": "2018-04-09T01:10:45Z",
                "isDefault": True,
            },
        ]
    },
}


def test_query_maintenance_reads_deprecation_and_the_newest_release():
    requests_seen = []

    def count(routes):
        def handler(request):
            requests_seen.append(request.url.path)
            for key, value in routes.items():
                if key.split(" ", 1)[1] in request.url.path:
                    return httpx.Response(200, json=value)
            return httpx.Response(404)

        return handler

    client = httpx.Client(transport=httpx.MockTransport(count(LEFT_PAD)))
    cache = DependencyLookupCache()
    packages = [("npm", "left-pad", "1.3.0"), ("Go", "x", "1"), ("npm", "gone", "1.0.0")]
    licenses = query_licenses(client, packages, cache)
    [entry] = query_maintenance(client, packages, cache, now=NOW)
    assert licenses[0]["license"] == "WTFPL"
    assert entry == {
        "package": "left-pad",
        "ecosystem": "npm",
        "version": "1.3.0",
        "deprecated": True,
        "deprecated_reason": "use String.prototype.padStart()",
        "last_release": "2018-04-09T01:10:45Z",
        "days_since_release": 3154,
        "latest_version": "1.3.0",
        "source_repo": None,
        "archived": None,
    }
    # The license pass's version lookup is reused; failed lookups aren't repeated.
    assert requests_seen.count("/v3/systems/npm/packages/left-pad/versions/1.3.0") == 1
    assert requests_seen.count("/v3/systems/npm/packages/gone/versions/1.0.0") == 1


def test_collect_reports_maintenance_for_runtime_packages_only(make_repo):
    root = make_repo(
        {
            "package.json": json.dumps(
                {"dependencies": {"left-pad": "1.3.0"}, "devDependencies": {"jest": "29.0.0"}}
            )
        }
    )
    client = mock_http({"POST querybatch": {"results": [{}, {}]}, **LEFT_PAD})
    data = collect_dependency_audit(str(root), Config(), http_client=client).data
    assert [m["package"] for m in data["maintenance"]] == ["left-pad"]
    off = Config(enable_maintenance_audit=False)
    assert collect_dependency_audit(str(root), off, http_client=client).data["maintenance"] == []


def test_a_version_names_its_github_source_repository():
    def related(project_id, relation="SOURCE_REPO"):
        return {"relatedProjects": [{"projectKey": {"id": project_id}, "relationType": relation}]}

    assert source_repository(related("github.com/psf/requests")) == "psf/requests"
    assert source_repository(related("github.com/psf/requests.git")) == "psf/requests"
    assert source_repository(related("github.com/psf/requests", "ISSUE_TRACKER")) is None
    assert source_repository(related("gitlab.com/a/b")) is None
    assert source_repository(related('github.com/a/b") { x }')) is None  # never a query
    assert source_repository({}) is None


def test_archived_repositories_come_from_one_batched_query_and_are_cached():
    seen = []

    def graphql(request):
        seen.append(json.loads(request.content)["query"])
        assert request.headers["authorization"] == "Bearer tok"
        return httpx.Response(
            200,
            json={"data": {"r0": {"isArchived": True}, "r1": {"isArchived": False}, "r2": None}},
        )

    client = mock_http({"POST graphql": graphql})
    cache = DependencyLookupCache()
    repos = ["pkg/errors", "psf/requests", "gone/missing", "pkg/errors"]
    answers = query_archived(repos, "tok", timeout=5, cache=cache, client=client)
    assert answers == {"pkg/errors": True, "psf/requests": False}  # unknown: left out
    assert len(seen) == 1 and 'owner: "pkg", name: "errors"' in seen[0]
    assert query_archived(repos[:2], "tok", timeout=5, cache=cache, client=client) == answers
    assert len(seen) == 1  # answered from the cache
    # No token: nothing is asked, and nothing is claimed.
    assert query_archived(["a/b"], "", timeout=5, client=client) == {}
    failing = mock_http({"POST graphql": httpx.Response(401, json={"message": "Bad credentials"})})
    assert query_archived(["a/b"], "tok", timeout=5, client=failing) == {}


def test_maintenance_marks_packages_whose_source_repository_is_archived():
    version = {
        "licenses": ["MIT"],
        "relatedProjects": [
            {"projectKey": {"id": "github.com/pkg/errors"}, "relationType": "SOURCE_REPO"}
        ],
    }
    client = mock_http({"GET versions/0.9.1": version, "GET packages/github.com": {"versions": []}})
    asked = []

    def archived(repos):
        asked.append(repos)
        return {"pkg/errors": True}

    [entry] = query_maintenance(
        client, [("Go", "github.com/pkg/errors", "0.9.1")], now=NOW, archived=archived
    )
    assert asked == [["pkg/errors"]]
    assert entry["source_repo"] == "pkg/errors" and entry["archived"] is True
