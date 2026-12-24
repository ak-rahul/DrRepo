"""Reference tables from `rules.toml`: data the analysts and collectors read.

License families, the README sections DrRepo expects, the documentation rubric's
criteria, ruff severity prefixes, prompt-injection titles and fixes, and the
license names and texts the claims check recognizes. They are kept as data so
they can be read and changed without touching code.

They are not settings: nothing overrides them per run (settings live in
`defaults.toml` and `Config`). `load()` parses the file once and checks it
against `_SCHEMA`; a missing key, an unknown key or a wrong type raises
`ValueError`, so a broken edit fails the first import that needs it, and the tests.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

RULES_FILE = "rules.toml"

_STR_LIST = "list[str]"
_STR = "str"
_STR_MAP = "dict[str, str]"
_LIST_MAP = "dict[str, list[str]]"
# Table path -> expected shape. Tables of free-form keys (`*_MAP`) take any key.
_SCHEMA: dict[str, Any] = {
    "licenses": {"permissive": _STR_LIST, "strong_copyleft": _STR_LIST},
    "readme": {"sections": _LIST_MAP},
    "rubric": {"criteria": _STR_MAP, "sections": _LIST_MAP},
    "code_quality": {"high_prefixes": _STR_LIST, "medium_prefixes": _STR_LIST},
    "security": {"injection": "dict[str, injection]"},
    "claims": {"license_names": _STR_MAP, "license_texts": "list[license_text]"},
}


@dataclass(frozen=True)
class Rules:
    permissive_licenses: frozenset[str]
    strong_copyleft_licenses: frozenset[str]
    # Section name -> heading words that count as it (lower-case substrings).
    readme_sections: dict[str, tuple[str, ...]]
    rubric_criteria: dict[str, str]
    rubric_sections: dict[str, tuple[str, ...]]
    ruff_high_prefixes: tuple[str, ...]
    ruff_medium_prefixes: tuple[str, ...]
    # Injection rule -> (issue title, recommendation).
    injection: dict[str, tuple[str, str]]
    # Lower-case license name -> SPDX id or family ("GPL", "BSD").
    license_names: dict[str, str]
    # (SPDX id, phrases that must all occur), in match order.
    license_texts: tuple[tuple[str, tuple[str, ...]], ...]


def _fail(path: str, problem: str) -> ValueError:
    return ValueError(f"{RULES_FILE}: {path}: {problem}")


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def _check_value(path: str, kind: Any, value: Any) -> None:
    if kind == _STR_LIST:
        ok = _is_str_list(value) and bool(value)
    elif kind == _STR:
        ok = isinstance(value, str) and bool(value)
    elif kind == _STR_MAP:
        ok = isinstance(value, dict) and all(isinstance(v, str) and v for v in value.values())
    elif kind == _LIST_MAP:
        ok = isinstance(value, dict) and all(_is_str_list(v) and v for v in value.values())
    elif kind == "dict[str, injection]":
        ok = isinstance(value, dict)
        for rule, entry in value.items() if ok else ():
            _check_table(f"{path}.{rule}", {"title": _STR, "fix": _STR}, entry)
    elif kind == "list[license_text]":
        ok = isinstance(value, list) and bool(value)
        for n, entry in enumerate(value if ok else ()):
            _check_table(f"{path}[{n}]", {"spdx": _STR, "phrases": _STR_LIST}, entry)
    else:  # a nested table
        _check_table(path, kind, value)
        return
    if not ok or (isinstance(value, dict) and not value):
        raise _fail(path, f"expected a non-empty {kind}")


def _check_table(path: str, schema: dict[str, Any], table: Any) -> None:
    if not isinstance(table, dict):
        raise _fail(path or "(top level)", "expected a table")
    for key in table.keys() - schema.keys():
        raise _fail(f"{path}.{key}".lstrip("."), "unknown key")
    for key, kind in schema.items():
        if key not in table:
            raise _fail(f"{path}.{key}".lstrip("."), "missing")
        _check_value(f"{path}.{key}".lstrip("."), kind, table[key])


def parse(text: str) -> Rules:
    """Rules from TOML text, checked against the schema (ValueError if it doesn't fit)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{RULES_FILE}: {e}") from e
    _check_table("", _SCHEMA, data)
    claims = data["claims"]
    return Rules(
        permissive_licenses=frozenset(s.upper() for s in data["licenses"]["permissive"]),
        strong_copyleft_licenses=frozenset(s.upper() for s in data["licenses"]["strong_copyleft"]),
        readme_sections={k: tuple(v) for k, v in data["readme"]["sections"].items()},
        rubric_criteria=dict(data["rubric"]["criteria"]),
        rubric_sections={k: tuple(v) for k, v in data["rubric"]["sections"].items()},
        ruff_high_prefixes=tuple(data["code_quality"]["high_prefixes"]),
        ruff_medium_prefixes=tuple(data["code_quality"]["medium_prefixes"]),
        injection={
            rule: (entry["title"], entry["fix"])
            for rule, entry in data["security"]["injection"].items()
        },
        license_names={k.lower(): v for k, v in claims["license_names"].items()},
        license_texts=tuple(
            (entry["spdx"], tuple(p.lower() for p in entry["phrases"]))
            for entry in claims["license_texts"]
        ),
    )


@cache
def load() -> Rules:
    """The packaged `rules.toml`, parsed and checked once per process."""
    return parse(resources.files("drrepo").joinpath(RULES_FILE).read_text(encoding="utf-8"))
