"""Rich TUI components and screens for cinebox.

Provides a UIManager that renders themed full-screen menus driven by raw
terminal arrow-key input (ported from ani-cli-arabic). It only renders
and captures input; flow orchestration lives in the CLI entry point.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from rich.align import Align
from rich.box import HEAVY
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Prompt
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from ..config import get
from ..metadata import fetch_metadata_cached
from ..models import SearchResult, SubtitleTrack
from . import themes
from .art import get_header_renderable
from .poster import configured_poster_scale, render_poster
from .terminal import (
    RawTerminal,
    enter_raw_mode_after_input,
    flush_stdin,
    get_key,
    restore_terminal_for_input,
)

# Sentinel returned by menus whose normal "skip/back" value is ``None``.
QUIT = object()


@dataclass
class EpisodeChoice:
    """Result of the episode picker."""

    action: str  # 'play' | 'download' | 'back' | 'quit'
    index: int | None  # highlighted episode's index in the list
    marked: tuple[int, ...] = ()  # marked episode indices


@dataclass
class Setting:
    """One editable settings row."""

    label: str
    value_text: str
    edit_id: str


@dataclass
class SettingsChoice:
    """Result of the tabbed settings menu."""

    action: str  # 'edit' | 'back' | 'quit'
    edit_id: str = ""
    tab: int = 0
    row: int = 0


def _progress_bar(percent: float, width: int = 6) -> str:
    """Render a compact filled/empty progress bar."""
    try:
        value = max(0.0, min(100.0, float(percent or 0.0)))
    except (TypeError, ValueError):
        value = 0.0
    filled = int(round(value / 100 * width))
    return "▰" * filled + "▱" * (width - filled)


def _entry_percent(entry: dict) -> float:
    try:
        return float(entry.get("percent", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


class UIManager:
    """Renders themed screens and captures raw key input."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self._meta_cache: dict[str, object] = {}
        self._poster_ready: dict[str, bool] = {}
        self._poster_lock = threading.Lock()

    # -- basic helpers -----------------------------------------------------

    def clear(self) -> None:
        self.console.clear()
        # Also erase scrollback — matches ani-cli-arabic's `os.system('clear')`.
        # Without this, every re-render pushes the previous screen down, making
        # the terminal grow on each screen transition.
        self.console.file.write("\033[3J")
        self.console.file.flush()

    def print(self, renderable="") -> None:
        self.console.print(renderable)

    def comfortable_tui(self) -> bool:
        """True when the terminal is wide enough for the full-screen TUI."""
        return shutil.get_terminal_size().columns >= 80

    def ask(self, prompt: str, default: str = "", secret: bool = False) -> str:
        """Prompt for text input, restoring cooked mode if inside raw mode."""
        if RawTerminal._active_instance is not None:
            restore_terminal_for_input()
        try:
            value = Prompt.ask(prompt, console=self.console, password=secret)
            return value or default
        finally:
            enter_raw_mode_after_input()

    # -- loading screen ----------------------------------------------------

    def run_with_loading(self, message: str, target_func, *args):
        """Show a spinner while target_func(*args) runs in a thread."""
        self.clear()
        result_container: dict = {}
        done = threading.Event()

        def worker() -> None:
            try:
                result_container["result"] = target_func(*args)
            except Exception as e:  # noqa: BLE001 - surfaced to caller
                result_container["error"] = e
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()

        spinner = Spinner("dots", text=Text(f" {message}", style=themes.COLOR_LOADING_SPINNER))
        panel = Panel(
            Align.center(spinner, vertical="middle"),
            box=HEAVY,
            border_style=themes.COLOR_BORDER,
            padding=(2, 4),
            title=Text("LOADING", style=themes.COLOR_TITLE),
        )
        try:
            with Live(
                Align.center(panel, vertical="middle", height=self.console.height),
                console=self.console,
                refresh_per_second=12,
                screen=True,
            ):
                while not done.is_set():
                    time.sleep(0.05)
        except KeyboardInterrupt:
            done.set()
            raise

        self.clear()
        if "error" in result_container:
            raise result_container["error"]
        return result_container.get("result")

    # -- message panels ----------------------------------------------------

    def render_message(self, title: str, body: str, kind: str = "info") -> None:
        """Centered panel with a 'press any key' prompt."""
        if kind == "error":
            color = themes.COLOR_ERROR
        elif kind == "success":
            color = themes.COLOR_TITLE
        else:
            color = themes.COLOR_PROMPT
        icon = {"error": "✗", "success": "✓", "info": "•"}.get(kind, "•")
        content = Text(f"{icon} {body}", style=themes.COLOR_PRIMARY_TEXT)
        panel = Panel(
            Align.center(content, vertical="middle"),
            title=Text(f"{title}", style=f"bold {color}"),
            subtitle=Text("press any key", style="dim"),
            box=HEAVY,
            border_style=themes.COLOR_BORDER,
            padding=(2, 4),
        )
        self.clear()
        with RawTerminal():
            with Live(
                Align.center(panel, vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                live.update(
                    Align.center(panel, vertical="middle", height=self.console.height),
                    refresh=True,
                )
                while True:
                    key = get_key()
                    if key is not None:
                        break

    def render_error_panel(
        self,
        title: str,
        provider_errors: list[str],
        hint: str = "Try again later or pick a different title.",
    ) -> None:
        """Centered red panel listing one failed provider per line."""
        content = Text()
        for err in provider_errors:
            content.append("✗ ", style=themes.COLOR_ERROR)
            content.append(f"{err}\n", style=themes.COLOR_PRIMARY_TEXT)
        content.append(f"— {hint}", style="dim")
        panel = Panel(
            Align.center(content, vertical="middle"),
            title=Text(f"✗ {title}", style=f"bold {themes.COLOR_ERROR}"),
            subtitle=Text("press any key", style="dim"),
            box=HEAVY,
            border_style=themes.COLOR_ERROR,
            padding=(2, 4),
        )
        self.clear()
        with RawTerminal():
            with Live(
                Align.center(panel, vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                live.update(
                    Align.center(panel, vertical="middle", height=self.console.height),
                    refresh=True,
                )
                while True:
                    key = get_key()
                    if key is not None:
                        break

    def now_playing(self, title: str, detail: str, quality: str) -> None:
        """Draw a 'Now Playing' panel while the player runs in its own window."""
        content = Text(justify="center")
        content.append("▶ Now Playing\n\n", style=f"bold {themes.COLOR_PROMPT}")
        content.append(f"{title}\n", style=f"bold {themes.COLOR_TITLE}")
        if detail:
            content.append(f"{detail}\n", style=themes.COLOR_PRIMARY_TEXT)
        if quality:
            content.append(f"Quality: {quality}\n\n", style=themes.COLOR_SECONDARY_TEXT)
        content.append("Close your player to return.", style="dim")
        panel = Panel(
            Align.center(content, vertical="middle"),
            title=Text("NOW PLAYING", style=f"bold {themes.COLOR_TITLE}"),
            box=HEAVY,
            border_style=themes.COLOR_BORDER,
            padding=(2, 6),
        )
        self.clear()
        self.print(Align.center(panel, vertical="middle", height=self.console.height))

    # -- main menu ---------------------------------------------------------

    def render_main_menu(self, lb: str, keybinds: str) -> str:
        """Render the home screen and return the raw query line (not raw mode)."""
        flush_stdin()
        return self.ask(f"[{themes.COLOR_PROMPT}]› [/]", default=lb)

    def show_banner(self, keybinds: str) -> None:
        self.clear()
        height = self.console.height
        top_padding = max(0, (height - 14) // 2 - 2)
        self.print(Text("\n" * top_padding))
        self.print(Align.center(get_header_renderable()))
        self.print()
        panel = Panel(
            Text(keybinds, style=themes.COLOR_SECONDARY_TEXT, justify="center"),
            box=HEAVY,
            border_style=themes.COLOR_BORDER,
        )
        self.print(Align.center(panel))
        self.print()

    # -- generic list menu -------------------------------------------------

    def generic_menu(
        self,
        items: list[str],
        title: str,
        subtitle: str | None = None,
    ) -> int | None:
        """Arrow-key list. Returns selected index, None on b/q, -1 on q-quit."""
        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(items))):
                item = items[idx]
                if idx == selected:
                    content.append(f"▶ {item}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {item}\n", style=themes.COLOR_PRIMARY_TEXT)
            if len(items) > max_display:
                content.append("\n  ▾ scroll for more", style="dim")
            return Panel(
                content,
                title=Text(title, style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    subtitle or "↑↓ Navigate | ENTER Select | b Back | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(items) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- subtitle picker -----------------------------------------------------

    def subtitle_menu(
        self,
        tracks: list[SubtitleTrack],
        title: str,
    ) -> SubtitleTrack | object | None:
        """Pick a subtitle track from the ones the provider offers.

        Returns the chosen track, ``QUIT`` on q, or None to skip subtitles.
        """
        labels = [t.label for t in tracks] + ["No subtitles"]
        try:
            idx = self.generic_menu(
                labels,
                title,
                subtitle="↑↓ Navigate | ENTER Select | b Back | q Quit",
            )
        except (KeyboardInterrupt, EOFError):
            return None
        if idx == -1:
            return QUIT
        if idx is None or idx >= len(tracks):
            return None
        return tracks[idx]

    # -- two-pane results menu ---------------------------------------------

    def _warm_result(
        self,
        result: SearchResult,
        poster_height: int,
        poster_max_chars: int | None = None,
    ) -> None:
        """Background-fetch metadata + poster for a highlighted result."""
        try:
            meta = fetch_metadata_cached(result.imdb_id)
            with self._poster_lock:
                self._meta_cache[result.imdb_id] = meta
        except Exception:  # noqa: BLE001
            pass
        render_poster(
            result.image_url,
            poster_height,
            poster_max_chars,
            scale=configured_poster_scale(),
        )
        with self._poster_lock:
            self._poster_ready[result.imdb_id] = True

    def results_menu(
        self,
        results: list[SearchResult],
        on_favorite=None,
        on_load_more=None,
    ) -> int | None:
        """Two-pane browse: results list left, details + poster right.

        Returns the selected index, None for back, -1 to quit.
        ``on_favorite(result)`` is invoked when the user presses F.
        ``on_load_more()`` fetches the next page when the user presses L.
        """
        if not results:
            return None
        selected = 0
        scroll_offset = 0
        screen_height = self.console.height
        screen_width = self.console.width
        target_height = min(screen_height, 35)
        if target_height < 20:
            target_height = screen_height
        header_size = 10
        footer_size = 3
        max_display = max(5, target_height - header_size - footer_size - 4)
        body_rows = max(20, screen_height - header_size - footer_size)
        poster_height = max(12, min(45, body_rows - 6))
        pane_inner = max(10, (screen_width * 2 // 5) - 6)
        warmed: set[str] = set()

        def build_layout() -> Layout:
            layout = Layout(name="root")
            layout.split(
                Layout(name="header", size=header_size),
                Layout(name="body"),
                Layout(name="footer", size=footer_size),
            )
            layout["body"].split_row(Layout(name="left", ratio=3), Layout(name="right", ratio=2))
            return layout

        header = get_header_renderable()
        layout = build_layout()

        def make_left() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(results))):
                r = results[idx]
                line = f"{r.title}"
                if r.year:
                    line += f" ({r.year})"
                if idx == selected:
                    content.append(f"▶ {line}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {line}\n", style=themes.COLOR_PRIMARY_TEXT)
            if len(results) > max_display:
                content.append("\n▾ scroll for more", style="dim")
            return Panel(
                content,
                title=Text(f"Results: {len(results)}", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                padding=(0, 1),
            )

        def make_right() -> Panel:
            result = results[selected]
            content = Text()
            with self._poster_lock:
                meta = self._meta_cache.get(result.imdb_id)
                ready = self._poster_ready.get(result.imdb_id, False)
            if result.image_url:
                if ready:
                    poster = render_poster(
                        result.image_url,
                        poster_height,
                        pane_inner,
                        scale=configured_poster_scale(),
                    )
                else:
                    poster = Text("Loading poster…", style="dim")
                content.append(poster)
                content.append("\n\n")
            content.append(f"{result.title}", style=themes.COLOR_TITLE)
            content.append("\n")
            desc = f"{result.media_type.value.upper()} • {result.year or 'year n/a'}"
            content.append(f"{desc}", style=themes.COLOR_SECONDARY_TEXT)
            if result.cast:
                content.append("\nCast: ", style=themes.COLOR_SECONDARY_TEXT)
                content.append(result.cast, style="dim")
            if meta is not None and not getattr(meta, "is_empty", False):
                rating = meta.rating[0] if meta.rating else "N/A"
                star = "⭐ " if meta.rating else ""
                content.append(f"\n{star}{rating}", style="bold #FFA500")
                if meta.genres:
                    content.append(f" · {', '.join(meta.genres[:3])}", style="dim")
                if meta.runtime:
                    content.append(f" · {meta.runtime}")
                if meta.plot:
                    content.append(f"\n{meta.plot}", style="dim")
            if not result.image_url:
                content.append("\nNo poster available", style="dim")
            return Panel(
                content,
                title=Text("Details", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                padding=(0, 1),
            )

        def generate() -> Layout:
            layout["header"].update(Align.center(header))
            layout["left"].update(make_left())
            layout["right"].update(make_right())
            hint = "↑↓ Navigate | ENTER Play (F=Favorite)"
            if on_load_more is not None:
                hint += " | L Load More"
            hint += " | b Back | q Quit"
            layout["footer"].update(
                Panel(
                    Text(
                        hint,
                        justify="center",
                        style=themes.COLOR_SECONDARY_TEXT,
                    ),
                    box=HEAVY,
                    border_style=themes.COLOR_BORDER,
                )
            )
            return layout

        self._warm_result(results[0], poster_height, pane_inner)
        warmed.add(results[0].imdb_id)

        self.clear()
        with RawTerminal():
            with Live(generate(), console=self.console, auto_refresh=False, screen=True) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(results) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected
                    elif key == "f":
                        if on_favorite is not None:
                            on_favorite(results[selected])
                        live.update(generate(), refresh=True)
                    elif key == "l" and on_load_more is not None:
                        more = on_load_more()
                        if more:
                            results.extend(more)
                            live.update(generate(), refresh=True)
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1
                    else:
                        continue
                    if results[selected].imdb_id not in warmed:
                        self._warm_result(results[selected], poster_height, pane_inner)
                        warmed.add(results[selected].imdb_id)
                    live.update(generate(), refresh=True)

    # -- quality & action menu ----------------------------------------------

    def quality_menu(self, qualities: list[str], title: str) -> tuple[int, str] | None:
        """Mirror ani-cli-arabic: quality list; ENTER watch, D download."""
        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(qualities))):
                if idx == selected:
                    content.append(f"▶ {qualities[idx]}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {qualities[idx]}\n", style=themes.COLOR_PRIMARY_TEXT)
            return Panel(
                content,
                title=Text(title, style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "ENTER Watch | D Download | b Back",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(2, 4),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                    elif key == "DOWN" and selected < len(qualities) - 1:
                        selected += 1
                    elif key == "ENTER":
                        return selected, "watch"
                    elif key == "d":
                        return selected, "download"
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1, "quit"
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- episode picker ------------------------------------------------------

    def episode_menu(
        self,
        episodes: list[int],
        title: str,
        subtitle: str | None = None,
        progress: dict[int, dict] | None = None,
        last_watched: int | None = None,
    ) -> EpisodeChoice | None:
        """Episode list with marks, range selection, jump and progress badges.

        ENTER plays the highlighted episode; SPACE toggles a mark;
        ``d`` downloads marked episodes (or the highlight if none marked);
        ``g`` jumps to an episode number; ``r`` marks a range;
        ``a``/``n`` mark or clear every episode; ``b`` goes back; ``q`` quits.
        """
        selected = 0
        marked: set[int] = set()
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)
        progress = progress or {}
        max_episodes = max(episodes) if episodes else None

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(episodes))):
                num = episodes[idx]
                style = themes.highlight_style() if idx == selected else themes.COLOR_PRIMARY_TEXT
                content.append("▶ " if idx == selected else "  ", style=style)
                content.append("[*] " if idx in marked else "[ ] ", style=style)
                content.append(f"Episode {num:<3}", style=style)
                pct = float(progress.get(num, {}).get("percent", 0.0) or 0.0)
                if pct >= 85:
                    content.append("  ✓ watched", style=f"bold {themes.COLOR_TITLE}")
                elif pct > 0:
                    content.append(
                        f"  {_progress_bar(pct)} {pct:>3.0f}%",
                        style=themes.COLOR_SECONDARY_TEXT,
                    )
                if last_watched is not None and num == last_watched:
                    content.append("  ● last", style=f"bold {themes.COLOR_TITLE}")
                content.append("\n")
            heading = f"{title}  ·  {len(marked)} marked" if marked else title
            tip = subtitle or (
                "↑↓ Nav | ↵ Play | space Mark | d Download | g Jump | "
                "r Range | a All | n None | b Back | q Quit"
            )
            return Panel(
                content,
                title=Text(heading, style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(tip, style=themes.COLOR_SECONDARY_TEXT),
                padding=(1, 2),
            )

        def prompt_value(label: str) -> str:
            live.stop()
            try:
                return self.ask(label, default="")
            finally:
                live.start()
                live.update(generate(), refresh=True)

        def jump_to(raw: str) -> None:
            nonlocal selected, scroll_offset
            text = raw.strip()
            if not text.isdigit():
                return
            target = int(text)
            if target in episodes:
                selected = episodes.index(target)
            else:
                selected = min(range(len(episodes)), key=lambda i: abs(episodes[i] - target))
            scroll_offset = max(0, min(selected, max(0, len(episodes) - max_display)))

        def mark_range(raw: str) -> None:
            from ..downloader import parse_batch_ranges  # noqa: PLC0415

            numbers = set(parse_batch_ranges(raw, max_episodes))
            marked.update(i for i, num in enumerate(episodes) if num in numbers)

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(episodes) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == " ":
                        marked.symmetric_difference_update({selected})
                    elif key in ("a", "A"):
                        marked = set(range(len(episodes)))
                    elif key in ("n", "N"):
                        marked.clear()
                    elif key in ("g", "G"):
                        jump_to(prompt_value("Jump to episode:"))
                    elif key in ("r", "R"):
                        mark_range(prompt_value("Episodes (1-12, 3,5, all):"))
                    elif key == "ENTER":
                        return EpisodeChoice(
                            action="play", index=selected, marked=tuple(sorted(marked))
                        )
                    elif key == "d":
                        return EpisodeChoice(
                            action="download", index=selected, marked=tuple(sorted(marked))
                        )
                    elif key == "b":
                        return EpisodeChoice(
                            action="back", index=None, marked=tuple(sorted(marked))
                        )
                    elif key == "q":
                        return EpisodeChoice(action="quit", index=None)
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- history & favorites ------------------------------------------------

    def history_menu(self, entries: list[dict]) -> tuple[int, str] | None:
        """Watch history with progress bars and remove/episode actions.

        Returns ``(index, action)`` where action is ``resume``, ``episodes``,
        ``remove`` or ``quit``. ``None`` means back.
        """
        selected = 0
        scroll_offset = 0
        max_display = max(5, min(self.console.height, 25) - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(entries))):
                entry = entries[idx]
                style = themes.highlight_style() if idx == selected else themes.COLOR_PRIMARY_TEXT
                title = entry.get("title", entry.get("imdb_id", "?"))
                year = entry.get("year")
                line = f"{title} ({year})" if year else str(title)
                if entry.get("media_type") == "tv" and entry.get("season") and entry.get("episode"):
                    line += f" — S{int(entry['season']):02d}E{int(entry['episode']):02d}"
                pct = _entry_percent(entry)
                content.append("▶ " if idx == selected else "  ", style=style)
                content.append(line, style=style)
                if pct >= 85:
                    content.append("  ✓", style=f"bold {themes.COLOR_TITLE}")
                elif pct > 0:
                    content.append(
                        f"  {_progress_bar(pct)} {pct:>3.0f}%",
                        style=themes.COLOR_SECONDARY_TEXT,
                    )
                content.append("\n")
            return Panel(
                content,
                title=Text("History", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "↑↓ Nav | ↵ Resume | e Episodes | r Remove | b Back | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(entries) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected, "resume"
                    elif key in ("e", "E"):
                        return selected, "episodes"
                    elif key in ("r", "R"):
                        return selected, "remove"
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1, "quit"
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    def favorites_menu(self, entries: list[dict]) -> tuple[int, str] | None:
        """Favorites list with open/remove actions.

        Returns ``(index, action)`` where action is ``open``, ``remove`` or
        ``quit``. ``None`` means back.
        """
        selected = 0
        scroll_offset = 0
        max_display = max(5, min(self.console.height, 25) - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(entries))):
                entry = entries[idx]
                style = themes.highlight_style() if idx == selected else themes.COLOR_PRIMARY_TEXT
                title = entry.get("title", entry.get("imdb_id", "?"))
                year = entry.get("year")
                line = f"{title} ({year})" if year else str(title)
                kind = "TV" if entry.get("media_type") == "tv" else "Movie"
                content.append("▶ " if idx == selected else "  ", style=style)
                content.append(f"{line}  ·  {kind}", style=style)
                content.append("\n")
            return Panel(
                content,
                title=Text("Favorites", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "↑↓ Nav | ↵ Open | r Remove | b Back | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(entries) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected, "open"
                    elif key in ("r", "R"):
                        return selected, "remove"
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1, "quit"
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- post-watch menu ------------------------------------------------------

    def post_watch_menu(self, options: list[str] | None = None) -> str | None:
        """Post-playback options, mirroring ani-cli-arabic's 'Finished Watching'.

        *options* may be overridden (e.g. movies show only Replay/Back).
        """
        if options is None:
            options = [
                "Next Episode",
                "Replay",
                "Previous Episode",
                "Download",
                "Back to List",
            ]
        selected = 0

        def generate() -> Panel:
            content = Text()
            for idx, opt in enumerate(options):
                if idx == selected:
                    content.append(f"▶ {opt}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {opt}\n", style=themes.COLOR_PRIMARY_TEXT)
            return Panel(
                Align.center(content, vertical="middle"),
                title=Text("What next?", style=themes.COLOR_TITLE),
                box=HEAVY,
                padding=(1, 4),
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "↑↓ Navigate | ENTER Select | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                    elif key == "DOWN" and selected < len(options) - 1:
                        selected += 1
                    elif key == "ENTER":
                        return options[selected]
                    elif key == "q":
                        return "Quit"
                    else:
                        continue
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- settings menu --------------------------------------------------------

    def settings_menu(
        self,
        groups: list[tuple[str, list[Setting]]],
        tab: int = 0,
        row: int = 0,
    ) -> SettingsChoice:
        """Tabbed settings browser.

        LEFT/RIGHT (or 1-9) switch tabs, ENTER edits the highlighted row.
        Returns a :class:`SettingsChoice`; callers pass ``tab``/``row`` back
        so the cursor survives an edit.
        """
        if not groups:
            return SettingsChoice(action="back")
        tab = max(0, min(int(tab), len(groups) - 1))
        rows = groups[tab][1]
        row = max(0, min(int(row), max(0, len(rows) - 1)))

        def generate() -> Panel:
            tabs_bar = Text()
            for index, (name, _) in enumerate(groups):
                if index == tab:
                    tabs_bar.append(f" {index + 1} {name} ", style=themes.highlight_style())
                else:
                    tabs_bar.append(f" {index + 1} {name} ", style=themes.COLOR_SECONDARY_TEXT)
                tabs_bar.append(" ")

            body = Text()
            body.append(tabs_bar)
            body.append("\n\n")
            for index, setting in enumerate(rows):
                line = f"{setting.label}   → {setting.value_text}"
                if index == row:
                    body.append(f"▶ {line}\n", style=themes.highlight_style())
                else:
                    body.append(f"  {line}\n", style=themes.COLOR_PRIMARY_TEXT)

            return Panel(
                body,
                title=Text("Settings", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "←→ Tabs | ↑↓ Nav | ↵ Edit | b Back | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "LEFT":
                        tab = (tab - 1) % len(groups)
                        row = 0
                    elif key == "RIGHT":
                        tab = (tab + 1) % len(groups)
                        row = 0
                    elif key.isdigit() and 1 <= int(key) <= len(groups):
                        tab = int(key) - 1
                        row = 0
                    elif key == "UP" and row > 0:
                        row -= 1
                    elif key == "DOWN" and row < len(rows) - 1:
                        row += 1
                    elif key == "ENTER":
                        return SettingsChoice(
                            action="edit",
                            edit_id=rows[row].edit_id,
                            tab=tab,
                            row=row,
                        )
                    elif key in ("b", "ESC"):
                        return SettingsChoice(action="back", tab=tab, row=row)
                    elif key == "q":
                        return SettingsChoice(action="quit", tab=tab, row=row)
                    else:
                        continue
                    rows = groups[tab][1]
                    row = max(0, min(row, max(0, len(rows) - 1)))
                    live.update(
                        Align.center(generate(), vertical="middle", height=self.console.height),
                        refresh=True,
                    )

    # -- home screen (enhanced) ----------------------------------------------

    def render_home_screen(
        self,
        provider,
        rpc_status=None,
        version_info=None,
    ) -> tuple[str, str]:
        """Render the interactive home screen and return (action, payload).

        Mirrors ani-cli-arabic: centered logo, metadata badges, a live search
        box and a keybind grid. Typing a shortcut key or label then pressing
        Enter runs that action; any other text is searched.
        """
        from ..version import __version__

        provider_name = getattr(provider, "name", "Unknown")
        supports = getattr(provider, "supports", lambda feature: True)

        features = [
            ("e", "latest", "latest"),
            ("m", "movies", "movies"),
            ("p", "popular", "popular"),
            ("r", "featured", "featured"),
            ("g", "genres", "genres"),
        ]
        active_features = [item for item in features if supports(item[2])]

        def format_item(key: str, label: str, color: str) -> Text:
            item = Text()
            if key == "↵":
                item.append("↵", style=f"bold {color}")
                item.append(f" {label}", style="dim")
            else:
                item.append("[", style="dim")
                item.append(key, style=f"bold {color}")
                item.append("]", style="dim")
                item.append(f" {label}", style="dim")
            return item

        def generate(query: str):
            table = Table.grid(expand=False)
            table.add_column(justify="center")
            table.add_row(Align.center(get_header_renderable()))
            table.add_row(Text(""))

            meta = Text()
            meta.append("[ ", style="dim")
            meta.append(__version__, style="bold white")
            meta.append(" ]   ", style="dim")
            meta.append("[ ", style="dim")
            meta.append(str(provider_name), style=f"bold {themes.COLOR_TITLE}")
            meta.append(" ]", style="dim")
            if version_info and version_info.get("is_outdated"):
                meta.append("   [ ", style="dim")
                meta.append(f"update: v{version_info['latest']}", style="bold #a9e34b")
                meta.append(" ]", style="dim")
            table.add_row(Align.center(meta))
            table.add_row(Text(""))

            box_width = min(68, max(40, self.console.width - 4))
            input_text = Text()
            input_text.append("> ", style=f"bold {themes.COLOR_TITLE}")
            if query:
                input_text.append(query, style="bold white")
            else:
                input_text.append("Search movies or TV...", style="dim")
            input_text.append("█", style=f"bold {themes.COLOR_TITLE}")
            search_panel = Panel(
                Align.center(input_text),
                title=Text("Search", style=f"bold {themes.COLOR_TITLE}"),
                title_align="center",
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                padding=(0, 1),
                width=box_width,
            )
            table.add_row(Align.center(search_panel))
            table.add_row(Text(""))

            grid = Table.grid(padding=(0, 3))
            for _ in range(4):
                grid.add_column(justify="left")

            top_items = [("↵", "search", themes.COLOR_TITLE)]
            top_items += [(key, label, themes.COLOR_TITLE) for key, label, _ in active_features]
            for i in range(0, len(top_items), 4):
                chunk = list(top_items[i : i + 4])
                cells = [format_item(key, label, color) for key, label, color in chunk]
                while len(cells) < 4:
                    cells.append(Text(""))
                grid.add_row(*cells)

            bottom_items = [
                ("l", "history", themes.COLOR_TITLE),
                ("f", "favorites", themes.COLOR_TITLE),
                ("c", "settings", themes.COLOR_TITLE),
                ("q", "quit", themes.COLOR_ERROR),
            ]
            grid.add_row(*(format_item(key, label, color) for key, label, color in bottom_items))
            table.add_row(Align.center(grid))
            table.add_row(Text(""))

            extra = Text()
            extra.append("[", style="dim")
            extra.append("n", style=f"bold {themes.COLOR_TITLE}")
            extra.append("]", style="dim")
            extra.append(" changelog", style="dim")
            if get("ui", "show_donation", True):
                extra.append("      ", style="dim")
                extra.append("[", style="dim")
                extra.append("d", style=f"bold {themes.COLOR_TITLE}")
                extra.append("]", style="dim")
                extra.append(" donate", style="dim")
            table.add_row(Align.center(extra))
            return Align.center(table, vertical="middle", height=self.console.height)

        shortcuts: dict[str, tuple[str, str]] = {
            "l": ("history", ""),
            "history": ("history", ""),
            "f": ("favorites", ""),
            "favorites": ("favorites", ""),
            "c": ("settings", ""),
            "o": ("settings", ""),
            "settings": ("settings", ""),
            "q": ("quit", ""),
            "quit": ("quit", ""),
            "exit": ("quit", ""),
            "n": ("changelog", ""),
            "changelog": ("changelog", ""),
            "provider": ("provider", ""),
        }
        if get("ui", "show_donation", True):
            shortcuts["d"] = ("donate", "")
            shortcuts["donate"] = ("donate", "")
        for key, label, action in features:
            shortcuts[key] = (action, "")
            shortcuts[label] = (action, "")

        def resolve(query: str) -> tuple[str, str] | None:
            q = query.strip().lower()
            if not q or q == "search":
                return None
            if q in shortcuts:
                return shortcuts[q]
            return "search", query

        query = ""
        self.clear()
        flush_stdin()
        with RawTerminal():
            with Live(
                generate(query),
                console=self.console,
                auto_refresh=False,
                screen=True,
                refresh_per_second=20,
            ) as live:
                while True:
                    key = get_key()
                    if key is None:
                        continue
                    if key == "ESC":
                        if query:
                            query = ""
                            live.update(generate(query), refresh=True)
                        else:
                            return "quit", ""
                    elif key == "ENTER":
                        resolved = resolve(query)
                        if resolved is not None:
                            return resolved
                    elif key in ("\x7f", "\b", "BACKSPACE"):
                        if query:
                            query = query[:-1]
                            live.update(generate(query), refresh=True)
                    elif len(key) == 1 and key.isprintable():
                        query += key
                        live.update(generate(query), refresh=True)

    # -- lazy-load anime selection -----------------------------------------

    def anime_selection_menu(
        self,
        results: list[SearchResult],
        load_more_callback: Callable[[int], list[SearchResult]] | None = None,
        api=None,
    ) -> int | None:
        """Anime selection with optional lazy loading for pagination."""
        if not results:
            return None

        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)
        all_results = list(results)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(all_results))):
                r = all_results[idx]
                line = f"{r.title}"
                if r.year:
                    line += f" ({r.year})"
                if idx == selected:
                    content.append(f"▶ {line}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {line}\n", style=themes.COLOR_PRIMARY_TEXT)
            if len(all_results) > max_display:
                content.append("\n▾ scroll for more", style="dim")
            return Panel(
                content,
                title=Text(f"Results: {len(all_results)}", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "↑↓ Navigate | ENTER Select | L Load More | b Back | q Quit",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(all_results) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected
                    elif key == "l" and load_more_callback:
                        # Load more
                        more = load_more_callback(len(all_results))
                        if more:
                            all_results.extend(more)
                        live.update(generate(), refresh=True)
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1
                    else:
                        continue
                    live.update(generate(), refresh=True)

    # -- latest episodes ----------------------------------------------------

    def latest_episodes_menu(self, episodes: list[dict]) -> tuple[int, str] | None:
        """Latest episodes selection with action."""
        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(episodes))):
                ep = episodes[idx]
                ep_num = ep.get("ep_num", ep.get("number", 1))
                title = ep.get("title", f"Episode {ep_num}")
                line = f"Episode {ep_num}: {title}"
                if idx == selected:
                    content.append(f"▶ {line}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {line}\n", style=themes.COLOR_PRIMARY_TEXT)
            return Panel(
                content,
                title=Text("Latest Episodes", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "ENTER Select | b Back",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as live:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(episodes) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == "ENTER":
                        return selected, "select"
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1
                    else:
                        continue
                    live.update(generate(), refresh=True)

    # -- provider selection -------------------------------------------------

    def provider_selection_menu(self, providers: list[dict], current_id: str) -> str | None:
        """Provider selection menu."""
        items = []
        for p in providers:
            active_badge = " [green][Active][/green]" if p["id"] == current_id else ""
            desc = f" ({p['description']})" if p.get("description") else ""
            items.append(f"{p['name']} [{p['id']}]{active_badge}{desc}")

        idx = self.generic_menu(
            items, "Select Provider", subtitle="↑↓ Navigate | ENTER Select | b Back"
        )
        if idx is None or idx == -1:
            return None
        return providers[idx]["id"]

    # -- quality selection --------------------------------------------------

    def quality_selection_menu(
        self,
        title: str,
        episode_num: int,
        available: list[object],
        rpc=None,
        thumbnail: str | None = None,
    ) -> tuple[int, str] | None:
        """Quality selection with action (watch/download)."""
        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(available))):
                q = available[idx]
                q_name = getattr(q, "name", "HD")
                if idx == selected:
                    content.append(f"▶ {q_name}\n", style=themes.highlight_style())
                else:
                    content.append(f"  {q_name}\n", style=themes.COLOR_PRIMARY_TEXT)
            return Panel(
                content,
                title=Text(f"{title} • Ep {episode_num} — Quality", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(
                    "ENTER Watch | D Download | b Back",
                    style=themes.COLOR_SECONDARY_TEXT,
                ),
                padding=(2, 4),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as _:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                    elif key == "DOWN" and selected < len(available) - 1:
                        selected += 1
                    elif key == "ENTER":
                        return selected, "watch"
                    elif key == "d":
                        return selected, "download"
                    elif key == "b":
                        return None
                    elif key == "q":
                        return -1
                    else:
                        continue

    # -- batch selection ----------------------------------------------------

    def batch_selection_menu(self, episodes: list[object]) -> list[int] | None:
        """Multi-select for batch download."""
        marked: set[int] = set()
        selected = 0
        scroll_offset = 0
        target_height = min(self.console.height, 25)
        max_display = max(5, target_height - 5)

        def generate() -> Panel:
            content = Text()
            for idx in range(scroll_offset, min(scroll_offset + max_display, len(episodes))):
                ep = episodes[idx]
                ep_num = getattr(ep, "display_num", getattr(ep, "number", idx + 1))
                mark = "[*] " if idx in marked else "[ ] "
                line = f"{mark}Episode {ep_num:>3}"
                style = themes.highlight_style() if idx == selected else themes.COLOR_PRIMARY_TEXT
                content.append(f"▶ {line}\n" if idx == selected else f"  {line}\n", style=style)
            tip = "↑↓ Navigate | SPACE Toggle | ENTER Confirm | b Back | q Quit"
            return Panel(
                content,
                title=Text("Select Episodes for Batch Download", style=themes.COLOR_TITLE),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                subtitle=Text(tip, style=themes.COLOR_SECONDARY_TEXT),
                padding=(1, 2),
            )

        self.clear()
        with RawTerminal():
            with Live(
                Align.center(generate(), vertical="middle", height=self.console.height),
                console=self.console,
                auto_refresh=False,
                screen=True,
            ) as _:
                while True:
                    key = get_key()
                    if key == "UP" and selected > 0:
                        selected -= 1
                        if selected < scroll_offset:
                            scroll_offset = selected
                    elif key == "DOWN" and selected < len(episodes) - 1:
                        selected += 1
                        if selected >= scroll_offset + max_display:
                            scroll_offset = selected - max_display + 1
                    elif key == " ":
                        if selected in marked:
                            marked.remove(selected)
                        else:
                            marked.add(selected)
                    elif key == "ENTER":
                        return sorted(marked)
                    elif key == "b":
                        return None
                    elif key == "q":
                        return []
                    else:
                        continue
