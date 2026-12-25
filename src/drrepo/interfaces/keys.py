"""API keys in `.env.local`, for `drrepo keys`.

Pure file logic, no prompts or output: the CLI reads the key (hidden input) and
reports. Keys go to the `.env.local` next to the `--env-file` (or, for `keys import`,
the per-user `.env.local`, `drrepo.paths`), files `Config.from_env` already reads,
so nothing new reads configuration.

A key is checked on its text before it is written: one with whitespace, quotes
or a newline is refused, so a pasted value can't add a second setting (such as
`OPENAI_BASE_URL`, which would send the key elsewhere) to the file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from drrepo.config import KEYRING_SERVICE, SECRET_VARIABLES, keyring_module

# `drrepo keys` target -> the Config field it sets.
KEY_TARGETS = {
    "groq": "groq_api_key",
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "openrouter": "openrouter_api_key",
    "github": "github_token",
}
# Most specific first: OpenRouter and Anthropic keys also start with `sk-`.
_PREFIXES = (
    ("openrouter", ("sk-or-v1-",)),
    ("anthropic", ("sk-ant-",)),
    ("openai", ("sk-",)),
    ("groq", ("gsk_",)),
    ("github", ("ghp_", "github_pat_", "gho_", "ghu_", "ghs_", "ghr_")),
)
# Every provider's keys and GitHub's tokens fit; whitespace, quotes and `#` don't.
_KEY_RE = re.compile(r"[A-Za-z0-9_\-.:+/=]{8,512}")


ALL_TARGETS = "all"


def expand_targets(names: list[str] | tuple[str, ...]) -> list[str]:
    """`names` (each a target, `all`, or a comma-separated list of them) as targets,
    in `KEY_TARGETS` order for `all`, else as given, without repeats.

    Raises:
        ValueError: a name that is neither a target nor `all`, or no name at all.
    """
    wanted: list[str] = []
    for part in (p.strip().lower() for name in names for p in name.split(",")):
        if not part:
            continue
        if part == ALL_TARGETS:
            wanted.extend(KEY_TARGETS)
        elif part in KEY_TARGETS:
            wanted.append(part)
        else:
            raise ValueError(f"unknown key {part!r}; choose from {', '.join(KEY_TARGETS)} or all")
    if not wanted:
        raise ValueError(f"name a key: {', '.join(KEY_TARGETS)} or all")
    return list(dict.fromkeys(wanted))


def still_set(target: str, files: list[Path]) -> list[tuple[Path, list[str]]]:
    """The files among `files` (each checked once) that still set one of `target`'s
    variables, with those variables."""
    found: list[tuple[Path, list[str]]] = []
    seen: set[Path] = set()
    for path in files:
        if (where := path.absolute()) in seen:
            continue
        seen.add(where)
        if names := sorted(set(variables(target)) & file_keys(path)):
            found.append((path, names))
    return found


class InvalidKeyError(ValueError):
    """A key that can't be saved: empty, too long, or with characters no key has."""


def variable(target: str) -> str:
    """The environment variable `target`'s key is saved as (GH_TOKEN for github)."""
    return SECRET_VARIABLES[KEY_TARGETS[target]][0]


def variables(target: str) -> tuple[str, ...]:
    """Every variable `target`'s key is read from (GH_TOKEN and GITHUB_TOKEN for github)."""
    return SECRET_VARIABLES[KEY_TARGETS[target]]


def guess_target(key: str) -> str | None:
    """The provider `key`'s prefix belongs to, if it has a known one."""
    return next(
        (name for name, prefixes in _PREFIXES if key.startswith(prefixes)),
        None,
    )


def validate_key(target: str, raw: str) -> tuple[str, str | None]:
    """`raw` stripped, and a warning if it doesn't look like a `target` key.

    Raises:
        InvalidKeyError: empty, or with characters an API key never has.
    """
    key = raw.strip()
    if not key:
        raise InvalidKeyError("no key given")
    if not _KEY_RE.fullmatch(key):
        raise InvalidKeyError(
            "that doesn't look like an API key: it may hold only letters, digits and "
            "_ - . : + / = (8 to 512 characters, no spaces, quotes or line breaks)"
        )
    guess = guess_target(key)
    if guess == target:
        return key, None
    if guess is None:
        return key, f"this doesn't start like a {target} key; saved anyway"
    return key, f"this looks like a {guess} key, not a {target} key; saved anyway"


def mask(key: str) -> str:
    """Enough of `key` to tell which one it is: its first and last four characters."""
    return f"{key[:4]}...{key[-4:]}" if len(key) >= 16 else "***"


def _restrict(path: Path) -> None:
    if os.name != "nt":  # Windows: the file inherits the user profile's ACL
        path.chmod(0o600)


def set_value(path: Path, name: str, value: str) -> None:
    """Set `name=value` in the dotenv file `path`, keeping its other lines."""
    from dotenv import set_key

    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
        _restrict(path)  # before the key is in it
    set_key(path, name, value)
    _restrict(path)


def write_key(path: Path, target: str, key: str) -> str:
    """Save `key` for `target` in `path`; returns the variable it was saved as."""
    name = variable(target)
    set_value(path, name, key)
    return name


def remove_key(path: Path, target: str) -> list[str]:
    """Remove `target`'s variables from `path`; returns the ones that were there."""
    from dotenv import dotenv_values, unset_key

    if not path.is_file():
        return []
    present = [name for name in variables(target) if name in dotenv_values(path)]
    for name in present:
        unset_key(path, name)
    return present


def write_keyring(target: str, key: str) -> str:
    """Save `key` for `target` in the OS keyring; returns the variable it is under.

    Raises:
        ConfigurationError: the `keyring` extra isn't installed.
        keyring.errors.KeyringError: no usable keyring backend.
    """
    name = variable(target)
    keyring_module().set_password(KEYRING_SERVICE, name, key)
    return name


def remove_keyring(target: str) -> list[str]:
    """Remove `target`'s variables from the OS keyring; returns the ones that were there."""
    keyring = keyring_module()
    removed = []
    for name in variables(target):
        if keyring.get_password(KEYRING_SERVICE, name) is not None:
            keyring.delete_password(KEYRING_SERVICE, name)
            removed.append(name)
    return removed


def clear_provider_models(local: Path, env_file: Path, *, model_name: bool = True) -> list[str]:
    """Blank, in `local`, every saved setting that names the old provider's models
    (MODEL_NAME unless `model_name` is False, the per-role models,
    STRUCTURED_OUTPUT_METHOD) when the saved provider changes: the next start would
    send those names to the new provider. Blank rather than removed, because an
    empty value in `.env.local` also hides one in `.env`. Returns the names blanked."""
    from drrepo.config import PROVIDER_MODEL_SETTINGS

    names = [n.upper() for n in (("model_name",) if model_name else ()) + PROVIDER_MODEL_SETTINGS]
    saved = file_keys(local) | file_keys(env_file)
    blanked = [name for name in names if name in saved]
    for name in blanked:
        set_value(local, name, "")
    return blanked


def read_keys(path: Path) -> tuple[dict[str, str], list[str]]:
    """The API keys and tokens in the dotenv file `path`, by target, and the
    variables skipped because their value isn't a key. Other settings are ignored."""
    from dotenv import dotenv_values

    values = dotenv_values(path)
    found: dict[str, str] = {}
    skipped: list[str] = []
    for target in KEY_TARGETS:
        name = next((n for n in variables(target) if (values.get(n) or "").strip()), None)
        if name is None:
            continue
        try:
            found[target] = validate_key(target, values[name] or "")[0]
        except InvalidKeyError:
            skipped.append(name)
    return found, skipped


def file_keys(path: Path) -> set[str]:
    """The variables set (non-empty) in the dotenv file `path`."""
    from dotenv import dotenv_values

    if not path.is_file():
        return set()
    return {name for name, value in dotenv_values(path).items() if value}
