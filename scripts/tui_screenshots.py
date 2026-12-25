"""Regenerate the terminal UI screenshots in docs/images/ (SVG, from Textual).

The UI runs headless through Textual's pilot. The analysis service is a stand-in
that replays a stored report, so no network, clone or API key is involved and the
pictures change only when the UI does:

    uv run python scripts/tui_screenshots.py [--report reports/eval/click.json]

The default report is one that `drrepo eval` writes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

from drrepo.config import Config
from drrepo.interfaces.tui import DrRepoApp

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
SIZE = (128, 34)  # wide enough for the heart beside the logo
STEPS = (
    "Cloning pallets/click",
    "Fetching GitHub metadata",
    "Running ruff",
    "Running bandit, semgrep and the secret scanner",
    "Measuring complexity and duplication",
    "Lead Investigator is planning the investigation",
    "Security: lite investigation started (9 tools)",
)


class _Store:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    def runs(self, url: str) -> list[dict[str, Any]]:
        return []

    def recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        repo = self.report["repository"]
        return [{"repository": repo["full_name"], "overall_score": self.report["overall_score"]}]

    def latest_report(self, url: str) -> dict[str, Any] | None:
        return self.report


class _Service:
    """Replays STEPS, then holds the run at the last one until `gate` opens."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        self.store = _Store(report)
        self.gate = threading.Event()
        self.held = threading.Event()

    def analyze(self, repo: str, **kwargs: Any) -> dict[str, Any]:
        progress = kwargs["progress"]
        for step in STEPS:
            progress(step)
            time.sleep(0.35)  # so the run log shows plausible step times
        self.held.set()
        while not self.gate.wait(0.05):
            pass
        progress("Synthesizing report")
        return self.report


async def _settle(pilot: Any, seconds: float) -> None:
    await pilot.pause(seconds)


async def _shoot(report: dict[str, Any]) -> list[Path]:
    service = _Service(report)
    app = DrRepoApp(
        Config(),
        service_factory=lambda _config: cast("Any", service),
        store_factory=lambda _config: cast("Any", service.store),
    )
    written: list[Path] = []

    def save(name: str) -> None:
        path = OUT / f"tui-{name}.svg"
        svg = app.export_screenshot(title="drrepo")
        # One newline at the end and none of the trailing spaces the hooks strip.
        path.write_bytes(("\n".join(line.rstrip() for line in svg.splitlines()) + "\n").encode())
        written.append(path)

    async with app.run_test(size=SIZE) as pilot:
        await _settle(pilot, 3.5)  # the start screen's animation settles at 2.5 s
        save("home")

        app.query_one("#prompt").value = report["repository"]["full_name"]  # type: ignore[attr-defined]
        await pilot.press("enter")
        while not service.held.is_set():
            await pilot.pause(0.05)
        await _settle(pilot, 1.0)
        save("run")

        service.gate.set()
        while app.running or app.report is None:
            await pilot.pause(0.05)
        await _settle(pilot, 0.5)
        app.query_one("#issues").focus()
        await _settle(pilot, 0.3)
        save("report")
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--report", default=str(ROOT / "reports" / "eval" / "click.json"))
    args = parser.parse_args()
    path = Path(args.report)
    if not path.is_file():
        print(f"{path} not found: run `drrepo eval` first, or pass --report.", file=sys.stderr)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    for written in asyncio.run(_shoot(json.loads(path.read_text(encoding="utf-8")))):
        print(written.relative_to(ROOT).as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
