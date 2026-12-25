"""rules.toml: the reference tables load, and a broken edit fails loudly."""

from importlib import resources

import pytest

from drrepo import rules
from drrepo.agents import rubric
from drrepo.agents.analysts.dependencies import license_category


def _packaged() -> str:
    return resources.files("drrepo").joinpath(rules.RULES_FILE).read_text(encoding="utf-8")


def test_the_packaged_rules_load():
    loaded = rules.load()
    assert "MIT" in loaded.permissive_licenses and "GPL-3.0" in loaded.strong_copyleft_licenses
    assert loaded.readme_sections["Installation"][0] == "install"
    assert loaded.injection["llm-directive"][0] == "Text addressed to AI reviewers"
    assert loaded.license_texts[0][0] == "AGPL-3.0"  # specific texts first
    assert set(rubric.CRITERIA) == set(rubric.SECTIONS_BY_CRITERION) | {"configuration", "status"}


def test_consumers_read_the_tables():
    assert license_category("apache-2.0") == "permissive"
    assert license_category("AGPL-3.0-only") == "strong_copyleft"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (
            lambda t: t.replace("[code_quality]", "[code_quality]\nextra = 1"),
            "code_quality.extra: unknown key",
        ),
        (
            lambda t: t.replace('high_prefixes = ["E9"', 'high_prefixez = ["E9"'),
            "high_prefixez: unknown key",
        ),
        (lambda t: t.replace("permissive = [", "permissive = 3\nunused = ["), "licenses"),
        (lambda t: t.replace('title = "Text addressed to AI reviewers"\n', ""), "title: missing"),
        (lambda t: t + "\n[[claims.license_texts]]\nspdx = 'X'\nphrases = []\n", "phrases"),
        (lambda t: t.replace("[licenses]", "[licenses"), "rules.toml"),
    ],
)
def test_a_broken_table_raises(edit, message):
    with pytest.raises(ValueError, match=r"rules\.toml") as raised:
        rules.parse(edit(_packaged()))
    assert message in str(raised.value)
