"""Tokens spent by all runs on this machine in the last 24 hours, per provider.

A provider's daily quota (Groq's free tier: 200,000 tokens a day) is shared by
every run, so no single run's budget can keep a batch (an eval, `drrepo org`)
under it. `AnalysisService` reads this ledger before a run, shrinks the run's
budget to what `LLM_DAILY_TOKEN_LIMIT` leaves, and records what the run used.
Past the limit a run is deterministic instead of failing on the provider's 429.

The file is `llm_usage.json` next to the report store (`reports/` by default):
a JSON list of `{"ts": <unix seconds>, "provider": "groq", "tokens": 1234}`.
Writes are atomic and locked like the score history; a failed read or write
only logs, so the ledger can never fail a run.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from filelock import FileLock

from drrepo.config import Config
from drrepo.log import logger
from drrepo.paths import reports_dir

WINDOW_SECONDS = 24 * 60 * 60
LEDGER_FILE = "llm_usage.json"
_LOCK_TIMEOUT_SECONDS = 10.0
_thread_lock = threading.Lock()


def ledger_path(config: Config) -> Path:
    """`llm_usage.json` in the store's folder (the reports folder unless STORE_PATH moves it)."""
    folder = Path(config.store_path).parent if config.store_path else reports_dir(config.data_dir)
    return folder / LEDGER_FILE


def estimated_cost(tokens: int, per_million: float) -> float | None:
    """USD for `tokens` at LLM_COST_PER_MILLION_TOKENS, or None when no price is set."""
    if per_million <= 0:
        return None
    return round(tokens * per_million / 1_000_000, 4)


def token_meter(used: int, limit: int, per_million: float = 0.0) -> str:
    """`12,345 / 60,000 tokens · ~$0.0123`: the live meter and the summary line."""
    text = f"{used:,} / {limit:,} tokens" if limit else f"{used:,} tokens"
    cost = estimated_cost(used, per_million)
    return text + (f" · ~${cost:.4f}" if cost is not None else "")


class DailyLedger:
    def __init__(self, path: Path):
        self.path = path

    def used(self, provider: str, now: float | None = None) -> int:
        """Tokens recorded for `provider` in the last 24 hours (0 if unreadable)."""
        cutoff = (time.time() if now is None else now) - WINDOW_SECONDS
        return sum(
            int(e["tokens"])
            for e in self._read()
            if e.get("provider") == provider and float(e.get("ts", 0)) > cutoff
        )

    def record(self, provider: str, tokens: int, now: float | None = None) -> None:
        """Add one run's usage and drop entries older than the window.

        Raises OSError (including `filelock.Timeout`) if the file can't be written.
        """
        if tokens <= 0:
            return
        now = time.time() if now is None else now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = FileLock(f"{self.path}.lock", timeout=_LOCK_TIMEOUT_SECONDS)
        with _thread_lock, lock:
            entries = [e for e in self._read() if float(e.get("ts", 0)) > now - WINDOW_SECONDS]
            entries.append({"ts": round(now, 3), "provider": provider, "tokens": int(tokens)})
            fd, tmp_name = tempfile.mkstemp(
                dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
            )
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(entries, f)
                tmp.replace(self.path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logger.warning(f"Token ledger {self.path} unreadable ({type(e).__name__}); ignoring it")
            return []
        if not isinstance(data, list):
            return []
        return [
            e
            for e in data
            if isinstance(e, dict)
            and isinstance(e.get("tokens"), int)
            and isinstance(e.get("ts"), (int, float))
        ]
