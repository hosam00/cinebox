"""Render the bundled ``CHANGELOG.md`` inside the TUI."""

from __future__ import annotations

from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel


def _find_changelog() -> Path | None:
    """Locate ``CHANGELOG.md`` for source checkouts and installed wheels."""
    candidates = [
        Path.cwd() / "CHANGELOG.md",
        Path(__file__).resolve().parents[2] / "CHANGELOG.md",
        Path(__file__).resolve().parent / "CHANGELOG.md",
    ]
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def render_changelog_popup(console: Console, force: bool = False) -> None:
    """Print the changelog as a Rich markdown panel.

    ``force`` is accepted for callers that want to bypass a cached "already
    seen" check; this renderer never caches, so it is informational only.
    """
    del force
    path = _find_changelog()
    if path is None:
        console.print(
            Panel(
                "CHANGELOG.md was not found in this installation.",
                title="Changelog",
                border_style="yellow",
            )
        )
        return

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        console.print(Panel(f"Could not read {path}: {e}", title="Changelog", border_style="red"))
        return

    console.print(
        Panel(
            Markdown(text),
            title="Changelog",
            subtitle=str(path),
            border_style="cyan",
            padding=(1, 2),
        )
    )
