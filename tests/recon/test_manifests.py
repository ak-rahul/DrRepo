import json

from drrepo.recon.manifests import (
    discover,
    parse_cargo_lock,
    parse_cargo_toml,
    parse_composer_lock,
    parse_gemfile_lock,
    parse_go_mod,
    parse_package_json,
    parse_package_lock_json,
    parse_pdm_lock,
    parse_pipfile_lock,
    parse_poetry_lock,
    parse_pyproject_toml,
    parse_requirements_txt,
    parse_uv_lock,
)


def test_requirements_exact_pins_extras_markers_and_ranges():
    deps = parse_requirements_txt(
        "uvicorn[standard]==0.49.0\n"
        "Django==4.2.1 ; python_version >= '3.8'\n"
        "requests>=2.6  # range, not auditable\n"
        "-r other.txt\n"
        "git+https://github.com/x/y.git\n"
        "# comment\n"
        "Flask_Login===0.6.3\n"
    )
    assert deps.packages == [
        ("PyPI", "uvicorn", "0.49.0"),
        ("PyPI", "django", "4.2.1"),
        ("PyPI", "flask-login", "0.6.3"),
    ]
    assert deps.unpinned == ["requests"]
    assert not deps.dev


def test_pyproject_project_groups_and_poetry():
    deps = parse_pyproject_toml(
        """
[project]
dependencies = ["httpx==0.28.1", "pydantic>=2"]
[project.optional-dependencies]
cli = ["click==8.1.7"]
[dependency-groups]
dev = ["pytest==8.0.0", {include-group = "lint"}]
[tool.poetry.dependencies]
python = "^3.11"
rich = "13.7.1"
typer = "^0.9"
[tool.poetry.group.test.dependencies]
coverage = {version = "7.4.0"}
"""
    )
    assert ("PyPI", "httpx", "0.28.1") in deps.packages
    assert ("PyPI", "click", "8.1.7") in deps.packages
    assert ("PyPI", "rich", "13.7.1") in deps.packages
    assert deps.dev == {("PyPI", "pytest", "8.0.0"), ("PyPI", "coverage", "7.4.0")}
    assert set(deps.unpinned) == {"pydantic", "typer"}


def test_invalid_toml_and_json_are_empty():
    assert parse_pyproject_toml("not = [valid").packages == []
    assert parse_package_json("{nope").packages == []


def test_package_json_exact_vs_ranges():
    deps = parse_package_json(
        json.dumps(
            {
                "dependencies": {"lodash": "4.17.20", "react": "^18.0.0"},
                "devDependencies": {"jest": "=29.0.0"},
            }
        )
    )
    assert deps.packages == [("npm", "lodash", "4.17.20"), ("npm", "jest", "29.0.0")]
    assert deps.dev == {("npm", "jest", "29.0.0")}
    assert deps.unpinned == ["react"]


UV_LOCK = """
version = 1
[[package]]
name = "demo"
version = "0.1.0"
source = { editable = "." }
dependencies = [{ name = "httpx" }]
[package.optional-dependencies]
cli = [{ name = "click" }]
[package.dev-dependencies]
dev = [{ name = "pytest" }]

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "idna" }]

[[package]]
name = "idna"
version = "3.10"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "click"
version = "8.1.7"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.3.5"
source = { registry = "https://pypi.org/simple" }
"""


def test_uv_lock_runtime_closure():
    deps = parse_uv_lock(UV_LOCK)
    names = {name for _, name, _ in deps.packages}
    assert names == {"httpx", "idna", "click", "pytest"}  # the editable project itself is excluded
    assert deps.dev == {("PyPI", "pytest", "8.3.5")}  # idna is a transitive runtime dep


def test_poetry_lock_legacy_category():
    deps = parse_poetry_lock('[[package]]\nname = "Black"\nversion = "24.1.0"\ncategory = "dev"\n')
    assert deps.dev == {("PyPI", "black", "24.1.0")}


def test_package_lock_v3_and_v1():
    v3 = parse_package_lock_json(
        json.dumps(
            {
                "packages": {
                    "": {"name": "app"},
                    "node_modules/lodash": {"version": "4.17.20"},
                    "node_modules/jest": {"version": "29.0.0", "dev": True},
                    "node_modules/linked": {"link": True},
                }
            }
        )
    )
    assert set(v3.packages) == {("npm", "lodash", "4.17.20"), ("npm", "jest", "29.0.0")}
    assert v3.dev == {("npm", "jest", "29.0.0")}
    v1 = parse_package_lock_json(json.dumps({"dependencies": {"a": {"version": "1.0.0"}}}))
    assert v1.packages == [("npm", "a", "1.0.0")]


def test_discover_lockfile_wins_and_dedupes(make_repo):
    root = make_repo(
        {
            "uv.lock": UV_LOCK,
            "pyproject.toml": '[project]\ndependencies = ["httpx==0.1.0"]\n',  # ignored: lockfile present
            "services/api/requirements.txt": "httpx==0.28.1\nrequests>=2\n",
            "node_modules/x/package.json": json.dumps(
                {"dependencies": {"evil": "1.0.0"}}
            ),  # vendored, skipped
        }
    )
    found = discover(root)
    deps, used = found.deps, found.manifests
    assert set(used) == {"uv.lock", "services/api/requirements.txt"}
    assert deps.packages.count(("PyPI", "httpx", "0.28.1")) == 1
    assert ("PyPI", "httpx", "0.1.0") not in deps.packages
    assert deps.unpinned == ["requests"]


def test_discover_package_runtime_anywhere_is_not_dev(make_repo):
    root = make_repo(
        {
            "a/requirements-dev.txt": "pytest==8.0.0\n",
            "b/requirements.txt": "pytest==8.0.0\n",
        }
    )
    assert discover(root).deps.dev == set()


GO_MOD = """module example.com/app

go 1.22

require github.com/spf13/cobra v1.8.0 // direct

require (
\tgolang.org/x/net v0.20.0 // indirect
\tgithub.com/old/lib v1.0.0
\texample.com/local v0.0.0
)

replace github.com/old/lib => github.com/new/lib v1.2.0
replace (
\texample.com/local => ../local
)
"""


def test_go_mod_requires_and_replaces():
    deps = parse_go_mod(GO_MOD)
    assert deps.packages == [
        ("Go", "github.com/spf13/cobra", "v1.8.0"),
        ("Go", "golang.org/x/net", "v0.20.0"),
        ("Go", "github.com/new/lib", "v1.2.0"),  # replaced; the local one is dropped
    ]
    assert deps.dev == set()


CARGO_LOCK = """version = 3

[[package]]
name = "app"
version = "0.1.0"
dependencies = ["serde", "criterion"]

[[package]]
name = "serde"
version = "1.0.190"
source = "registry+https://github.com/rust-lang/crates.io-index"
dependencies = ["serde_derive 1.0.190"]

[[package]]
name = "serde_derive"
version = "1.0.190"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "criterion"
version = "0.5.1"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "forked"
version = "0.1.0"
source = "git+https://github.com/x/forked#abc"
"""


def test_cargo_lock_runtime_closure():
    deps = parse_cargo_lock(CARGO_LOCK, runtime_roots={"serde"})
    assert ("crates.io", "serde_derive", "1.0.190") in deps.packages  # via serde
    assert deps.dev == {("crates.io", "criterion", "0.5.1")}
    assert not any(name == "forked" for _, name, _ in deps.packages)  # a git source
    everything = parse_cargo_lock(CARGO_LOCK)  # no Cargo.toml: all of the members' deps
    assert everything.dev == set() and len(everything.packages) == 3


def test_cargo_toml_without_a_lockfile():
    deps = parse_cargo_toml(
        '[dependencies]\nserde = "1.0"\nexact = "=2.1.0"\nlocal = { path = "../x" }\n'
        'renamed = { package = "real-name", version = "=0.3.0" }\n'
        '[dev-dependencies]\ncriterion = "0.5"\n'
        "[target.'cfg(unix)'.dependencies]\nlibc = \"=0.2.150\"\n"
    )
    assert set(deps.packages) == {
        ("crates.io", "exact", "2.1.0"),
        ("crates.io", "real-name", "0.3.0"),
        ("crates.io", "libc", "0.2.150"),
    }
    assert deps.unpinned == ["serde", "criterion"]


def test_discover_cargo_workspace_uses_member_manifests(make_repo):
    root = make_repo(
        {
            "Cargo.lock": CARGO_LOCK,
            "Cargo.toml": '[workspace]\nmembers = ["crates/app"]\n',
            "crates/app/Cargo.toml": (
                "[dependencies]\nserde = { workspace = true }\n"
                '[dev-dependencies]\ncriterion = "0.5"\n'
            ),
        }
    )
    found = discover(root)
    assert found.manifests == ["Cargo.lock"]  # members are covered by the workspace lock
    assert found.deps.unpinned == []
    assert found.deps.dev == {("crates.io", "criterion", "0.5.1")}


def test_python_ruby_and_php_lockfiles():
    pdm = parse_pdm_lock(
        '[[package]]\nname = "Requests"\nversion = "2.31.0"\ngroups = ["default"]\n'
        '[[package]]\nname = "pytest"\nversion = "8.0.0"\ngroups = ["test"]\n'
    )
    assert pdm.packages == [("PyPI", "requests", "2.31.0"), ("PyPI", "pytest", "8.0.0")]
    assert pdm.dev == {("PyPI", "pytest", "8.0.0")}
    pipfile = parse_pipfile_lock(
        json.dumps(
            {
                "default": {"requests": {"version": "==2.31.0"}},
                "develop": {"pytest": {"version": "==8.0.0"}, "git-only": {"git": "x"}},
            }
        )
    )
    assert pipfile.packages == [("PyPI", "requests", "2.31.0"), ("PyPI", "pytest", "8.0.0")]
    assert pipfile.dev == {("PyPI", "pytest", "8.0.0")}
    gems = parse_gemfile_lock(
        "GEM\n  remote: https://rubygems.org/\n  specs:\n"
        "    nokogiri (1.16.0-x86_64-linux)\n      racc (~> 1.4)\n    rack (3.0.8)\n\n"
        "PLATFORMS\n  x86_64-linux\n"
    )
    assert gems.packages == [("RubyGems", "nokogiri", "1.16.0"), ("RubyGems", "rack", "3.0.8")]
    composer = parse_composer_lock(
        json.dumps(
            {
                "packages": [{"name": "guzzlehttp/guzzle", "version": "v7.8.1"}],
                "packages-dev": [
                    {"name": "phpunit/phpunit", "version": "10.5.0"},
                    {"name": "x/y", "version": "dev-main"},
                ],
            }
        )
    )
    assert composer.packages == [
        ("Packagist", "guzzlehttp/guzzle", "7.8.1"),
        ("Packagist", "phpunit/phpunit", "10.5.0"),
    ]
    assert composer.dev == {("Packagist", "phpunit/phpunit", "10.5.0")}


def test_discover_reports_dependency_files_it_cannot_read(make_repo):
    root = make_repo(
        {
            "web/package.json": json.dumps({"dependencies": {"react": "^18.0.0"}}),
            "web/yarn.lock": "# yarn lockfile v1\n",
            "java/pom.xml": "<project/>",
            "ruby/Gemfile": "gem 'rack'\n",
            "ruby/Gemfile.lock": "GEM\n  specs:\n    rack (3.0.8)\n",  # read: the Gemfile isn't needed
            "lib/Gemfile": "gem 'rails'\n",  # no lockfile next to it
            # Samples, not the project's own dependencies.
            "tests/fixtures/java/pom.xml": "<project/>",
            "examples/go/go.mod": "module x\n",
            "docs/Gemfile": "gem 'jekyll'\n",
            "testdata/build.gradle": "",
        }
    )
    found = discover(root)
    assert sorted(found.unsupported) == ["java/pom.xml", "lib/Gemfile", "web/yarn.lock"]
    assert ("RubyGems", "rack", "3.0.8") in found.deps.packages


def test_discover_lists_a_malformed_manifest_as_unreadable(make_repo):
    root = make_repo(
        {
            "package.json": json.dumps(["not", "an", "object"]),
            "requirements.txt": "httpx==0.28.1\n",
        }
    )
    found = discover(root)
    assert ("PyPI", "httpx", "0.28.1") in found.deps.packages
    assert "requirements.txt" in found.manifests
    assert "package.json" in found.unsupported
