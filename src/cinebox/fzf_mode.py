"""Fast ``fzf`` pipeline: Title -> Episode -> Action.

Mirrors ``ani-cli-arabic -i``: every selection resolves straight to playback,
a single download, or a just-in-time batch download.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from rich.console import Console

from cinebox.config import get, subtitle_preference
from cinebox.downloader import (
    DownloadConfig,
    download_stream,
    episode_filename,
    execute_batch_download,
    find_existing_download,
    movie_filename,
    parse_batch_ranges,
    season_directory,
)
from cinebox.history import HistoryManager
from cinebox.models import Episode, MediaType, SearchResult, StreamInfo
from cinebox.player import PlayerManager
from cinebox.providers_new.manager import ProviderManager
from cinebox.search import search_all

console = Console()


def _fzf_select(items: list[str], prompt: str, header: str = "") -> str | None:
    """Run fzf, or fall back to a numbered prompt when fzf is missing."""
    if not items:
        return None

    if not shutil.which("fzf"):
        if header:
            console.print(header, style="bold cyan", markup=False)
        for i, item in enumerate(items, 1):
            console.print(f"  {i:>2}. {item}", markup=False)
        try:
            raw = input(f"\n{prompt}").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return items[int(raw) - 1]
        return None

    cmd = ["fzf", "--reverse", "--border", "--mouse", "--ansi", f"--prompt={prompt}"]
    if header:
        cmd.append(f"--header={header}")

    try:
        res = subprocess.run(cmd, input="\n".join(items), text=True, capture_output=True)
        return res.stdout.strip() if res.returncode == 0 else None
    except Exception:
        return None


def _unique_labels(labels: list[str]) -> list[str]:
    """Disambiguate duplicate labels while keeping selection order."""
    counts: dict[str, int] = {}
    out: list[str] = []
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
        occurrence = counts[label]
        out.append(label if occurrence == 1 else f"{label} #{occurrence}")
    return out


def _select(items: list[Any], labels: list[str], prompt: str, header: str = "") -> Any | None:
    unique = _unique_labels(labels)
    picked = _fzf_select(unique, prompt, header)
    if picked is None:
        return None
    try:
        return items[unique.index(picked)]
    except ValueError:
        return None


def _resolve(
    provider: Any,
    media: SearchResult,
    season: int | None = None,
    episode: int | None = None,
) -> StreamInfo:
    return ProviderManager.resolve_with_fallback(
        media.imdb_id,
        media.media_type,
        season=season,
        episode=episode,
        active_provider_id=getattr(provider, "id", None),
    )


def _record_watch(
    history: HistoryManager,
    media: SearchResult,
    season: int | None,
    episode: int | None,
) -> None:
    history.add(
        {
            "imdb_id": media.imdb_id,
            "title": media.title,
            "year": media.year,
            "media_type": media.media_type.value,
            "image_url": media.image_url,
            "cast": media.cast,
            "season": season if media.media_type == MediaType.TV else None,
            "episode": episode if media.media_type == MediaType.TV else None,
        }
    )


def run_fzf_mode(
    initial_query: str | None = None,
    provider_id: str | None = None,
    quality: str | None = None,
) -> None:
    """Fast selection pipeline: Search -> Title -> Episode -> Action."""
    if provider_id:
        ProviderManager.set_active_provider(provider_id)
    provider = ProviderManager.get_provider()

    try:
        query = initial_query or input("Search: ").strip()
    except (EOFError, KeyboardInterrupt):
        return

    if not query:
        return

    try:
        results = search_all(query, None, provider)
    except Exception as e:  # noqa: BLE001 - user-facing
        console.print(f"Search failed: {e}", style="red", markup=False)
        return
    if not results:
        console.print(f"No matches for '{query}'.", markup=False)
        return

    labels = [
        f"[{r.media_type.value.upper()}] {r.title} ({r.year or 'N/A'}) [{r.imdb_id}]"
        for r in results
    ]
    media: SearchResult | None = _select(
        list(results), labels, "Title > ", f"Provider: {provider.name}"
    )
    if media is None:
        return

    season: int | None = None
    ep_num: int | None = None
    episodes: list[Episode] = []
    if media.media_type == MediaType.TV:
        try:
            episodes = provider.get_episodes(media.imdb_id) or []
        except Exception as e:  # noqa: BLE001 - user-facing
            console.print(f"Could not load episodes: {e}", style="red", markup=False)
            episodes = []
        if episodes:
            ep_labels = [
                f"S{e.season:02d}E{e.display_num:02d}: {e.title or 'Episode'}" for e in episodes
            ]
            selected_ep: Episode | None = _select(episodes, ep_labels, "Episode > ", media.title)
            if selected_ep is None:
                return
            ep_num = selected_ep.display_num
            season = selected_ep.season

    action_items = ["Play", "Download"]
    if episodes:
        action_items.append("Batch Download")
    action_items.append("Select Quality")

    action = _fzf_select(
        action_items,
        "Action > ",
        f"{media.title}" + (f" - S{season:02d}E{ep_num:02d}" if ep_num else ""),
    )
    if not action:
        return

    target_quality = quality or get("download", "quality", "1080p")
    if action == "Select Quality":
        q = _fzf_select(["best", "1080p", "720p", "480p"], "Quality > ")
        if q:
            target_quality = q
        action = "Play"

    if action == "Play":
        console.print(
            f"Resolving {media.title}" + (f" S{season:02d}E{ep_num:02d}" if ep_num else "") + "...",
            markup=False,
        )
        try:
            stream = _resolve(provider, media, season, ep_num)
        except Exception as e:  # noqa: BLE001 - user-facing
            console.print(f"Could not resolve stream: {e}", style="red", markup=False)
            return
        history = HistoryManager()
        progress = history.get_progress(media.imdb_id, season, ep_num)
        percent = float(progress.get("percent", 0.0) or 0.0)
        start_time = float(progress.get("time_pos", 0.0) or 0.0) if 5.0 <= percent < 85.0 else 0.0
        _record_watch(history, media, season, ep_num)
        try:
            state = (
                PlayerManager().play(
                    url=stream.url,
                    title=stream.title or media.title,
                    player_type=get("player", "default", "mpv"),
                    start_time=start_time,
                    headers=stream.get_headers(),
                    fullscreen=bool(get("player", "fullscreen", True)),
                    audio_lang=get("player", "audio_lang", "jpn,ja,eng,en") or None,
                    subtitle_langs=subtitle_preference(),
                    subtitles_enabled=bool(get("subtitle", "enabled", True)),
                )
                or {}
            )
            history.update_progress(media.imdb_id, season, ep_num, state)
        finally:
            stream.cleanup()

    elif action == "Download":
        if media.media_type == MediaType.TV and season is not None:
            out = season_directory(get("download", "tv_dir", "~/Movies/TV"), media.title, season)
            filename = episode_filename(media.title, season, ep_num, target_quality)
        else:
            out = Path(get("download", "movies_dir", "~/Movies")).expanduser()
            filename = movie_filename(media.title, media.year, target_quality)
        if find_existing_download(out / filename):
            console.print(f"Already downloaded: {out / filename}", markup=False)
            return

        console.print(f"Resolving {media.title} for download...", markup=False)
        try:
            stream = _resolve(provider, media, season, ep_num)
        except Exception as e:  # noqa: BLE001 - user-facing
            console.print(f"Could not resolve stream: {e}", style="red", markup=False)
            return
        try:
            download_stream(stream, str(out), target_quality, filename)
        finally:
            stream.cleanup()

    elif action == "Batch Download" and episodes:
        try:
            spec = input("Range (e.g. 1-5, 8, all): ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        # A range always applies to the season the user picked from.
        season_eps = [e for e in episodes if e.season == season] if season is not None else episodes
        max_ep = max((e.display_num for e in season_eps), default=len(season_eps))
        nums = set(parse_batch_ranges(spec, max_eps=max_ep))
        batch_eps = [e for e in season_eps if e.display_num in nums]
        if not batch_eps:
            console.print("No episodes selected.", markup=False)
            return

        save_dir = Path(get("download", "tv_dir", "~/Movies/TV")).expanduser()
        save_dir.mkdir(parents=True, exist_ok=True)

        cfg = DownloadConfig(
            save_dir=save_dir,
            max_parallel=get("download", "parallel_downloads", 2),
            quality=target_quality,
        )
        execute_batch_download(provider, media, batch_eps, cfg, console)
