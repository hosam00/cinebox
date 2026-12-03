"""cinebox: TUI for searching, streaming, and downloading movies and TV shows."""

from __future__ import annotations

import os
import sys
import time
from typing import Any

import click
from rich.align import Align
from rich.box import HEAVY
from rich.panel import Panel
from rich.text import Text

from . import catalog
from .config import (
    cache_dir,
    configured_provider_id,
    configured_quality,
    ensure_config,
    get,
    set_config,
    subtitle_preference,
)
from .discord_rpc import DiscordRPCManager
from .downloader import (
    download_stream,
    episode_filename,
    format_selector_for_height,
    movie_filename,
    resolution_height,
    season_directory,
)
from .favorites import FavoritesManager
from .history import HistoryManager
from .models import MediaType, SearchResult, StreamInfo, SubtitleTrack
from .player import player_exists
from .providers_new import ProviderManager, ResolutionError
from .search import search_all
from .subtitles import (
    download_subtitle,
    fetch_opensubtitles,
    fetch_subsource,
    fetch_yify,
    pick_track,
)
from .ui import UIManager, themes
from .ui.art import get_goodbye_renderable
from .ui.components import QUIT as UI_QUIT
from .utils import Log, sanitize_filename


def _parse_media_type(raw: str) -> MediaType | None:
    if raw == "movie":
        return MediaType.MOVIE
    if raw == "tv":
        return MediaType.TV
    return None


def _prompt_player() -> str:
    """Return the player to launch, probing what is actually installed.

    ``player.default = ask`` defers to the interactive picker in
    :class:`PlayerManager`. A configured player that is missing falls back to
    the first detected player instead of failing at launch time.
    """
    from .player import PlayerManager

    configured = str(get("player", "default", "mpv") or "mpv").strip()
    if configured.lower() == "ask":
        return "ask"

    available = PlayerManager().get_available_players()
    detected = {name.lower() for name in available}
    if configured.lower() in detected or player_exists(configured) or os.path.exists(configured):
        return configured

    if available:
        fallback = "MPV" if "MPV" in available else next(iter(available))
        Log.warn(f"Configured player '{configured}' not found, falling back to '{fallback}'.")
        return fallback.lower()
    return configured


def _subtitle_rank(track: SubtitleTrack, languages: list[str]) -> int:
    """Rank a track by the configured subtitle language order."""
    code = (track.code or track.lang or "").strip().lower()
    if not code:
        return len(languages)
    for index, language in enumerate(languages):
        wanted = language.strip().lower()
        if not wanted:
            continue
        if code == wanted or code.startswith(wanted) or wanted.startswith(code):
            return index
    return len(languages)


def _unique_labels(labels: list[str]) -> list[str]:
    """Disambiguate duplicate display labels so selection is unambiguous."""
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    reserved = set(labels)
    used: set[str] = set()
    out: list[str] = []
    for label in labels:
        candidate = label
        if counts[label] > 1:
            suffix = 1
            candidate = f"{label} [{suffix}]"
            while candidate in used or candidate in reserved:
                suffix += 1
                candidate = f"{label} [{suffix}]"
        used.add(candidate)
        out.append(candidate)
    return out


def _favorite_label(entry: dict) -> str:
    title = entry.get("title") or entry.get("imdb_id") or "?"
    year = entry.get("year")
    return f"{title} ({year})" if year else str(title)


class CineApp:
    """Drives the TUI through search → select → play/download flows."""

    def __init__(
        self,
        verbose: bool | None = None,
        provider_id: str | None = None,
        quality_override: str | None = None,
        media_type_filter: MediaType | None = None,
        **kwargs: Any,
    ) -> None:
        if verbose is not None:
            Log.verbose = verbose
        self.ui = UIManager()
        self.history = HistoryManager()
        self.favorites = FavoritesManager()
        self.rpc = DiscordRPCManager()
        self.quality_override = quality_override
        self.media_type_filter = media_type_filter
        self.provider_override = provider_id
        self.last_state: dict[str, Any] = {}

        active_provider_id = provider_id or configured_provider_id()
        self.provider = ProviderManager.get_provider(active_provider_id)
        ProviderManager.set_active_provider(active_provider_id)
        self._interactive = self.ui.comfortable_tui() and sys.stdin.isatty() and sys.stdout.isatty()

    # -- entry points ------------------------------------------------------

    def run_direct_query(self, query: str) -> int:
        """Immediately search and enter the selection/play flow."""
        self.run_search(query, self.media_type_filter)
        return 0

    def run_menu(self) -> None:
        """Bare `cinebox` opens the home screen menu."""
        if not self._interactive:
            click.echo(
                "No interactive terminal detected. Use 'cinebox search QUERY',\n"
                "'cinebox play <imdb_id>', or 'cinebox download QUERY' instead."
            )
            return
        while True:
            # Sync provider from settings, keeping an explicit -p override
            # for the whole session.
            active_provider_id = self.provider_override or configured_provider_id()
            self.provider = ProviderManager.get_provider(active_provider_id)
            ProviderManager.set_active_provider(active_provider_id)

            # Check version info for update notification
            from .updater import get_version_status

            version_info = get_version_status()

            try:
                action, payload = self.ui.render_home_screen(
                    self.provider,
                    version_info=version_info,
                )
            except (KeyboardInterrupt, EOFError):
                self._goodbye()
                return

            if action == "quit":
                self._goodbye()
                return
            elif action == "search":
                self.run_search(payload)
            elif action == "latest":
                self.browse("latest", MediaType.TV)
            elif action == "movies":
                self.browse("movies", MediaType.MOVIE)
            elif action == "popular":
                self.browse("popular")
            elif action == "featured":
                self.browse("featured")
            elif action == "genres":
                self.browse_genres()
            elif action == "history":
                self.history_menu()
            elif action == "favorites":
                self.favorites_menu()
            elif action == "provider":
                self._switch_provider()
            elif action == "settings":
                self.settings_menu()
            elif action == "changelog":
                from .changelog import render_changelog_popup

                render_changelog_popup(self.ui.console, force=True)
            elif action == "donate":
                import webbrowser

                webbrowser.open("https://paypal.me/HossamGP?locale.x=en_US&country.x=EG")
            else:
                self._message("Unknown action", f"Action '{action}' not implemented", "error")

    def _menu_command(self, query: str) -> str | None:
        q = query.strip().lower()
        if q in ("q", "quit", "exit"):
            return "quit"
        if q in ("h", "history"):
            self.history_menu()
        elif q in ("f", "favorites"):
            self.favorites_menu()
        elif q in ("s", "settings"):
            self.settings_menu()
        elif not q:
            return None
        else:
            self.run_search(query)
        return None

    def run_search(self, query: str, media_type: MediaType | None = None) -> None:
        """Search, browse results, then route into the play/download flow."""
        try:
            results = self._load(
                f"Searching '{query}'…", search_all, query, media_type, self.provider
            )
        except (KeyboardInterrupt, EOFError):
            return
        except Exception as e:  # noqa: BLE001 - user-facing
            if self._interactive:
                self._message("Search failed", str(e), "error")
            else:
                click.echo(f"Search failed: {e}", err=True)
            return
        if not results:
            if self._interactive:
                self._message("No results", f"No matches for '{query}'.", "error")
            else:
                click.echo(f"No results for '{query}'.")
            return

        def toggle_favorite(result: SearchResult) -> None:
            self._toggle_favorite(result)

        if not self._interactive:
            pick = self._fallback_numbered(
                [r.label for r in results], f"Pick a match for '{query}'"
            )
            if pick is None:
                return
            chosen = next((r for r in results if r.label == pick), None)
            if chosen is not None:
                self._handle_result(chosen, intent="play")
            return

        while True:
            try:
                sel = self.ui.results_menu(results, on_favorite=toggle_favorite)
            except (KeyboardInterrupt, EOFError):
                return
            if sel is None:
                return
            if sel == -1:
                self._goodbye()
                raise SystemExit(0)
            keep = self._handle_result(results[sel], intent="play")
            if not keep:
                return

    def _toggle_favorite(self, result: SearchResult) -> None:
        if self.favorites.has(result.imdb_id):
            self.favorites.remove(result.imdb_id)
            self._message("Favorites", "Removed from favorites.", "info")
        else:
            self.favorites.add(result)
            self._message("Favorites", "Added to favorites.", "success")

    def browse(
        self,
        kind: str,
        media_type: MediaType | None = None,
        genre: str | None = None,
        label: str | None = None,
    ) -> None:
        """Browse a Cinemeta catalog, with L to load the next page."""
        title = label or catalog.CATALOGS.get(kind, ("", kind.title()))[1]
        page = 0
        try:
            results = self._load(
                f"Loading {title}…",
                catalog.fetch_browse,
                kind,
                media_type,
                0,
                genre,
            )
        except (KeyboardInterrupt, EOFError):
            return
        except Exception as e:  # noqa: BLE001 - user-facing
            self._message("Catalog unavailable", str(e), "error")
            return
        if not results:
            self._message(title, "No titles returned.", "info")
            return

        seen = {result.imdb_id for result in results}

        def load_more() -> list[SearchResult]:
            nonlocal page
            page += 1
            try:
                more = catalog.fetch_browse(kind, media_type, page, genre)
            except Exception as e:  # noqa: BLE001 - keep the current page usable
                self._message("Load more failed", str(e), "error")
                return []
            fresh = [result for result in more if result.imdb_id not in seen]
            seen.update(result.imdb_id for result in fresh)
            return fresh

        while True:
            try:
                selected = self.ui.results_menu(
                    results,
                    on_favorite=self._toggle_favorite,
                    on_load_more=load_more,
                )
            except (KeyboardInterrupt, EOFError):
                return
            if selected is None:
                return
            if selected == -1:
                self._goodbye()
                raise SystemExit(0)
            keep = self._handle_result(results[selected], intent="play")
            if not keep:
                return

    def browse_genres(self) -> None:
        """Pick a genre and media type, then browse that catalog."""
        index = self.ui.generic_menu(catalog.GENRES, "Genres")
        if index is None:
            return
        if index == -1:
            self._goodbye()
            raise SystemExit(0)
        genre = catalog.GENRES[index]

        types = [
            ("Movies", MediaType.MOVIE),
            ("Series", MediaType.TV),
            ("Both", None),
        ]
        type_index = self.ui.generic_menu([name for name, _ in types], f"Genre: {genre}")
        if type_index is None:
            return
        if type_index == -1:
            self._goodbye()
            raise SystemExit(0)
        media_type = types[type_index][1]
        self.browse("genre", media_type, genre=genre, label=f"{genre}")

    # -- TV / movie flows --------------------------------------------------

    def _handle_result(self, chosen: SearchResult, intent: str) -> bool:
        """Route to TV or movie flow.  Returns True to keep browsing."""
        self.rpc.update_status(chosen.title, chosen.media_type.value)
        if chosen.media_type == MediaType.TV:
            return self._tv_flow(chosen)
        return self._movie_flow(chosen, intent)

    def _movie_flow(self, chosen: SearchResult, intent: str) -> bool:
        """Resolve, quality-pick, and play a movie.

        Returns True when the user wants to keep browsing (Back to List /
        Replay exhausted) and False when quitting.
        """
        try:
            stream = self._load(
                f"Resolving '{chosen.title}'…",
                ProviderManager.resolve_with_fallback,
                chosen.imdb_id,
                MediaType.MOVIE,
                None,
                None,
            )
        except Exception as e:  # noqa: BLE001 - user-facing
            self._resolution_failure(e, "No stream")
            return True
        try:
            result = self._quality_and_act(stream, chosen, None, None, intent)
        finally:
            # Release local HLS proxy servers/temp .m3u8 files even if the
            # user backs out of the quality picker.
            stream.cleanup()
        if result is None:
            return True
        action, acted = result
        if not self._interactive or action != "watch" or not acted:
            return True
        option = self.ui.post_watch_menu(["Replay", "Back to List"])
        if option == "Replay":
            return self._movie_flow(chosen, intent)
        if option == "Quit":
            self._goodbye()
            raise SystemExit(0)
        return True

    def _tv_flow(self, chosen: SearchResult) -> bool:
        """Show the episode list and handle play/download for a TV show.

        Returns True when the user wants to keep browsing results (Back),
        False when quitting to the home menu (q / Ctrl-C).
        """
        try:
            eps_map = self._load(
                f"Loading episodes for '{chosen.title}'…",
                self._episode_map,
                chosen.imdb_id,
            )
        except Exception as e:  # noqa: BLE001 - user-facing
            self._message("No episodes", f"Could not fetch episodes: {e}", "error")
            return True
        if not eps_map:
            self._message("No episodes", "No episode data returned.", "error")
            return True

        seasons = sorted(eps_map.keys(), key=lambda s: int(s) if str(s).isdigit() else 0)
        season = int(seasons[0]) if seasons else 1
        if len(seasons) > 1:
            pick = self._pick([f"Season {s}" for s in seasons], f"{chosen.title} — Season")
            if pick is None:
                return True
            season = int(pick.split()[-1])

        episodes = sorted({int(e) for e in eps_map.get(str(season), [])})
        if not episodes:
            self._message("No episodes", f"No episodes for season {season}.", "error")
            return True

        if not self._interactive:
            pick = self._pick(
                [f"E{e}" for e in episodes],
                f"{chosen.title} — Season {season}",
            )
            if pick is None:
                return True
            self._play_watched_episode(chosen, season, int(pick[1:]), episodes)
            return True

        progress = self.history.progress_for_show(chosen.imdb_id, season)
        last_watched = max(
            (ep for ep, data in progress.items() if data.get("last_watched")),
            default=None,
            key=lambda ep: progress[ep]["last_watched"],
        )
        while True:
            try:
                choice = self.ui.episode_menu(
                    episodes,
                    f"{chosen.title} — Season {season}",
                    progress=progress,
                    last_watched=last_watched,
                )
            except (KeyboardInterrupt, EOFError):
                return True
            if choice is None:
                return False
            if choice.action == "quit":
                self._goodbye()
                raise SystemExit(0)
            if choice.action == "back":
                return True
            if choice.action == "download":
                if choice.marked:
                    targets = self._marked_episode_numbers(episodes, choice.marked)
                else:
                    targets = [episodes[choice.index]]
                self._download_episodes(chosen, season, targets)
                continue
            self._play_watched_episode(chosen, season, episodes[choice.index], episodes)

    def _play_watched_episode(
        self,
        chosen: SearchResult,
        season: int,
        episode: int,
        episodes: list[int] | None = None,
    ) -> None:
        """Watch episode-by-episode with Next/Previous/Replay/Back navigation.

        Mirrors ani-cli-arabic's ``handle_episode_selection`` inner loop:
        navigation is index-based over the episode list; Next at the last
        episode and Previous at the first show an info message and return.

        Implements binge loop: auto-next after 3s countdown if episode completed (>= 85%).
        """
        if episodes is None:
            try:
                eps_map = self._episode_map(chosen.imdb_id)
            except Exception:  # noqa: BLE001
                eps_map = {}
            episodes = sorted({int(e) for e in eps_map.get(str(season), [])})
            if not episodes:
                episodes = [episode]
            elif episode not in episodes:
                episodes = sorted({*episodes, episode})
        if not episodes:
            self._message("No episodes", f"No episodes for season {season}.", "error")
            return
        try:
            idx = episodes.index(episode)
        except ValueError:
            self._message(
                "No episode",
                f"S{season:02d}E{episode:02d} is not in the episode list.",
                "error",
            )
            return

        while True:
            next_ep = episodes[idx]
            # Keep Discord presence in sync as the binge loop advances.
            self.rpc.update_status(
                chosen.title,
                chosen.media_type.value,
                f"S{season:02d}E{next_ep:02d}",
            )
            try:
                stream = self._load(
                    f"Resolving S{season:02d}E{next_ep:02d}…",
                    ProviderManager.resolve_with_fallback,
                    chosen.imdb_id,
                    MediaType.TV,
                    season,
                    next_ep,
                )
            except Exception as e:  # noqa: BLE001 - user-facing
                self._resolution_failure(e, "No stream")
                return
            self.last_state = {}
            try:
                result = self._quality_and_act(stream, chosen, season, next_ep, "play")
            finally:
                stream.cleanup()
            if result is None:
                return
            action, acted = result
            if not self._interactive or action != "watch" or not acted:
                return

            # Check if episode was completed (>= 85%) for auto-next
            completed = bool(self.last_state.get("completed", False))
            percent = float(self.last_state.get("percent", 0) or 0)
            auto_next = bool(get("player", "auto_next", True))

            # Auto-next if completed and not the last episode
            if auto_next and (completed or percent >= 85):
                if idx + 1 < len(episodes):
                    # 3-second countdown for auto-next
                    self._auto_next_countdown(chosen.title, season, episodes[idx + 1])
                    idx += 1
                    continue
                else:
                    self._message("Info", "No more episodes!", "info")
                    return

            # Not completed or last episode - show post-watch menu
            option = self.ui.post_watch_menu(
                [
                    "Next Episode",
                    "Replay",
                    "Previous Episode",
                    "Download",
                    "Back to List",
                ]
            )
            if option == "Next Episode":
                if idx + 1 < len(episodes):
                    idx += 1
                    continue
                self._message("Info", "No more episodes!", "info")
                return
            if option == "Previous Episode":
                if idx > 0:
                    idx -= 1
                    continue
                self._message("Info", "This is the first episode.", "info")
                return
            if option == "Replay":
                continue
            if option == "Download":
                self._download_episodes(chosen, season, [next_ep])
                continue
            if option == "Quit":
                self._goodbye()
                raise SystemExit(0)
            return  # Back to List

    def _auto_next_countdown(self, title: str, season: int, next_ep: int) -> None:
        """Display 3-second countdown before auto-playing next episode."""
        for i in range(3, 0, -1):
            self.ui.clear()
            content = Text(justify="center")
            content.append(f"Auto-playing next episode in {i}…\n\n", style="bold cyan")
            content.append(f"{title}\n", style="bold yellow")
            content.append(f"Season {season:02d} Episode {next_ep:02d}", style="white")
            panel = Panel(
                Align.center(content, vertical="middle"),
                title=Text("Next Episode", style="bold cyan"),
                box=HEAVY,
                border_style=themes.COLOR_BORDER,
                padding=(2, 4),
            )
            self.ui.print(Align.center(panel, vertical="middle", height=self.ui.console.height))
            time.sleep(1)

    # -- quality / act -----------------------------------------------------

    def _quality_and_act(
        self,
        stream: StreamInfo,
        chosen: SearchResult,
        season: int | None,
        episode: int | None,
        intent: str,
    ) -> tuple[str, bool] | None:
        """Let the user pick a quality and act (watch/download).

        Returns ``(action, acted)`` where action is "watch" or "download";
        None means the user backed out. ``acted`` is False when playback or
        download failed, so callers can skip the post-watch menu.
        """
        qualities = stream.quality_choices or ["1080p (4.5 Mbps)"]
        label = chosen.title
        if season is not None:
            label += f" — S{season:02d}E{episode:02d}"

        action: str
        picked_idx: int | None = None

        # 1. Explicit -q/--quality override: never prompt, even when the
        # provider labels variants as "1920x800 (4.5 Mbps)".
        if self.quality_override:
            picked_idx = self._quality_index(qualities, self.quality_override)
            action = "watch" if intent == "play" else "download"
        # 2. No explicit override: honour the saved playback/download
        #    preference. "ask" keeps the quality picker for interactive runs.
        else:
            configured = configured_quality(intent)
            if configured.strip().lower() != "ask":
                picked_idx = self._quality_index(qualities, configured)
                action = "watch" if intent == "play" else "download"
            elif not self._interactive:
                picked_idx = self._quality_index(qualities, "best")
                action = "watch" if intent == "play" else "download"
            else:
                try:
                    picked = self.ui.quality_menu(qualities, f"{label} — Quality")
                except (KeyboardInterrupt, EOFError):
                    return None
                if picked is None:
                    return None
                if picked[1] == "quit":
                    self._goodbye()
                    raise SystemExit(0)
                picked_idx, action = picked

        quality_label = qualities[picked_idx] if picked_idx is not None else qualities[0]
        acted = self._act(stream, chosen, quality_label, season, episode, action)
        return action, acted

    @staticmethod
    def _quality_index(qualities: list[str], requested: str) -> int:
        """Pick the variant matching *requested* by resolution bucket."""
        if not qualities:
            return 0

        def bucket(height: int) -> int:
            for size in (480, 720, 1080, 2160):
                if height <= size:
                    return size
            return 2160

        heights = [resolution_height(q) for q in qualities]
        target = str(requested or "").strip().lower()
        if target == "best":
            return max(range(len(qualities)), key=lambda i: heights[i])

        if target.endswith("p") and target[:-1].isdigit():
            target_height = int(target[:-1])
        else:
            target_height = resolution_height(target)

        target_bucket = bucket(target_height)
        below = [i for i, h in enumerate(heights) if bucket(h) <= target_bucket]
        if below:
            return max(below, key=lambda i: heights[i])
        return min(range(len(qualities)), key=lambda i: heights[i])

    def _act(
        self,
        stream: StreamInfo,
        chosen: SearchResult,
        quality_label: str,
        season: int | None,
        episode: int | None,
        action: str,
    ) -> bool:
        if action == "download":
            height = resolution_height(quality_label)
            if season is not None:
                out = season_directory(
                    get("download", "tv_dir", "~/Movies/TV"), chosen.title, season
                )
                filename = episode_filename(chosen.title, season, episode, quality_label)
            else:
                out = get("download", "movies_dir", "~/Movies")
                filename = movie_filename(chosen.title, chosen.year, quality_label)
            try:
                path = self._load(
                    f"Downloading {quality_label}…",
                    download_stream,
                    stream,
                    str(out),
                    quality_label,
                    filename,
                    format_selector_for_height(height),
                )
                self._message("Done", f"Saved to {path}", "success")
            except Exception as e:  # noqa: BLE001 - user-facing
                self._message("Download failed", str(e), "error")
                return False
            finally:
                stream.cleanup()
            return True

        # Read resume progress before recording the new history entry so the
        # saved position is not overwritten by ``history.add``.
        progress = self.history.get_progress(chosen.imdb_id, season, episode)
        percent = float(progress.get("percent", 0.0) or 0.0)
        start_time = 0.0
        if 5.0 <= percent < 85.0:
            start_time = float(progress.get("time_pos", 0.0) or 0.0)
            Log.info(f"Resuming from {int(start_time // 60)}m {int(start_time % 60)}s ({percent}%)")

        self._record_history(chosen, season, episode, stream)
        subtitle_file = self._fetch_subtitle(stream, chosen, season, episode)
        player = _prompt_player()
        title = chosen.title
        detail = f"• S{season:02d}E{episode:02d} •" if season is not None else ""

        try:
            self.ui.now_playing(title, detail, quality_label)
            from .player import PlayerManager

            player_mgr = PlayerManager(rpc_manager=self.rpc, console=self.ui.console)
            state = (
                player_mgr.play(
                    url=stream.url,
                    title=stream.title or chosen.title,
                    player_type=player,
                    start_time=start_time,
                    headers=stream.get_headers(),
                    fullscreen=bool(get("player", "fullscreen", True)),
                    audio_lang=get("player", "audio_lang", "jpn,ja,eng,en") or None,
                    subtitle_langs=subtitle_preference(),
                    subtitles_enabled=bool(get("subtitle", "enabled", True)),
                    subtitle_file=subtitle_file,
                )
                or {}
            )

            self.last_state = state
            # Every player returns an all-zero state when it could not launch
            # or exited immediately. Do not mark that as watched and do not
            # show the post-watch menu.
            if not any(
                float(state.get(field, 0) or 0) for field in ("time_pos", "duration", "percent")
            ):
                self._message(
                    "Playback error",
                    "Player exited without reporting playback progress.",
                    "error",
                )
                return False

            self.history.update_progress(chosen.imdb_id, season, episode, state)
            return True
        except Exception as e:  # noqa: BLE001 - user-facing
            self._message("Playback error", str(e), "error")
            return False
        finally:
            # Local HLS proxy servers and temp .m3u8 files must never leak.
            stream.cleanup()

    def _download_one(
        self, chosen: SearchResult, season: int | None, episode: int | None, quality: str
    ) -> None:
        """Resolve and download a single title/episode at the given quality."""
        mtype = MediaType.TV if season is not None else MediaType.MOVIE
        try:
            stream = self._load(
                f"Resolving {mtype.value}…",
                ProviderManager.resolve_with_fallback,
                chosen.imdb_id,
                mtype,
                season,
                episode,
            )
        except Exception as e:  # noqa: BLE001 - user-facing
            self._resolution_failure(e, "No stream")
            return
        if season is not None:
            out = season_directory(get("download", "tv_dir", "~/Movies/TV"), chosen.title, season)
            filename = episode_filename(chosen.title, season, episode, quality)
        else:
            out = get("download", "movies_dir", "~/Movies")
            filename = movie_filename(chosen.title, chosen.year, quality)
        try:
            path = self._load(
                f"Downloading ({quality})…",
                download_stream,
                stream,
                str(out),
                quality,
                filename,
            )
            self._record_history(chosen, season, episode, stream)
            self._message("Done", f"Saved to {path}", "success")
        except Exception as e:  # noqa: BLE001 - user-facing
            self._message("Download failed", str(e), "error")
        finally:
            stream.cleanup()

    @staticmethod
    def _marked_episode_numbers(episodes: list[int], marked: tuple[int, ...]) -> list[int]:
        """Translate episode-picker indices to actual episode numbers."""
        return [episodes[index] for index in marked if 0 <= index < len(episodes)]

    def _download_episodes(self, chosen: SearchResult, season: int, episodes: list[int]) -> None:
        out = get("download", "tv_dir", "~/Movies/TV")
        quality = get("download", "quality", "1080p")
        for ep in episodes:
            try:
                stream = self._load(
                    f"Resolving S{season:02d}E{ep:02d}…",
                    ProviderManager.resolve_with_fallback,
                    chosen.imdb_id,
                    MediaType.TV,
                    season,
                    ep,
                )
            except Exception as e:  # noqa: BLE001 - user-facing
                self._resolution_failure(e, f"No stream S{season:02d}E{ep:02d}")
                continue
            filename = episode_filename(chosen.title, season, ep, quality)
            try:
                path = self._load(
                    f"Downloading S{season:02d}E{ep:02d}…",
                    download_stream,
                    stream,
                    str(season_directory(out, chosen.title, season)),
                    quality,
                    filename,
                )
                self._record_history(chosen, season, ep, stream)
                Log.info(f"Saved: {path}")
            except Exception as e:  # noqa: BLE001 - user-facing
                self._message("Download failed", f"S{season:02d}E{ep:02d}: {e}", "error")
            finally:
                stream.cleanup()

    # -- sub-menus ---------------------------------------------------------

    def history_menu(self) -> None:
        while True:
            entries = self.history.list()
            if not entries:
                self._message("History", "Nothing watched yet.", "info")
                return
            try:
                choice = self.ui.history_menu(entries)
            except (KeyboardInterrupt, EOFError):
                return
            if choice is None:
                return
            index, action = choice
            if action == "quit":
                self._goodbye()
                raise SystemExit(0)
            entry = entries[index]
            if action == "remove":
                self.history.remove(
                    entry.get("imdb_id", ""), entry.get("season"), entry.get("episode")
                )
                continue
            result = self._entry_to_result(entry)
            if result is None:
                continue
            if action == "episodes":
                self._handle_result(result, intent="play")
                continue
            season = entry.get("season")
            episode = entry.get("episode")
            if result.media_type is MediaType.TV and season is not None and episode is not None:
                self._play_watched_episode(result, int(season), int(episode))
            else:
                self._movie_flow(result, intent="play")

    def favorites_menu(self) -> None:
        while True:
            entries = self.favorites.list()
            if not entries:
                self._message("Favorites", "No favorites yet (press F while browsing).", "info")
                return
            try:
                choice = self.ui.favorites_menu(entries)
            except (KeyboardInterrupt, EOFError):
                return
            if choice is None:
                return
            index, action = choice
            if action == "quit":
                self._goodbye()
                raise SystemExit(0)
            entry = entries[index]
            if action == "remove":
                self.favorites.remove(entry.get("imdb_id", ""))
                continue
            result = self.favorites.to_search_result(entry)
            if result is not None:
                self._handle_result(result, intent="play")

    def settings_menu(self) -> None:
        from .settings import SettingsEditor, settings_groups  # noqa: PLC0415

        editor = SettingsEditor(self.ui)
        tab = 0
        row = 0
        while True:
            choice = self.ui.settings_menu(settings_groups(), tab=tab, row=row)
            if choice.action == "back":
                return
            if choice.action == "quit":
                self._goodbye()
                raise SystemExit(0)
            tab, row = choice.tab, choice.row
            editor.edit(choice.edit_id)

    def _hard_download(self, chosen: SearchResult, quality: str) -> None:
        """Direct download path used by the `download` command.

        Movies resolve once and download; TV shows offer the episode
        picker and download the chosen (or marked) episodes.
        """
        if chosen.media_type == MediaType.TV:
            try:
                eps_map = self._load(
                    f"Loading episodes for '{chosen.title}'…", self._episode_map, chosen.imdb_id
                )
            except Exception as e:  # noqa: BLE001 - user-facing
                self._message("No episodes", f"Could not fetch episodes: {e}", "error")
                return
            if not eps_map:
                self._message("No episodes", "No episode data returned.", "error")
                return
            seasons = sorted(eps_map.keys(), key=lambda s: int(s) if str(s).isdigit() else 0)
            season = int(seasons[0]) if seasons else 1
            if len(seasons) > 1:
                pick = self._pick([f"Season {s}" for s in seasons], f"{chosen.title} — Season")
                if pick is None:
                    return
                season = int(pick.split()[-1])
            episodes = sorted({int(e) for e in eps_map.get(str(season), [])})
            if not episodes:
                self._message("No episodes", f"No episodes for season {season}.", "error")
                return
            if self._interactive:
                progress = self.history.progress_for_show(chosen.imdb_id, season)
                last_watched = max(
                    (ep for ep, data in progress.items() if data.get("last_watched")),
                    default=None,
                    key=lambda ep: progress[ep]["last_watched"],
                )
                choice = self.ui.episode_menu(
                    episodes,
                    f"{chosen.title} — Season {season}",
                    progress=progress,
                    last_watched=last_watched,
                )
                if choice is None or choice.action == "back":
                    return
                if choice.action == "quit":
                    self._goodbye()
                    raise SystemExit(0)
                if choice.marked:
                    targets = self._marked_episode_numbers(episodes, choice.marked)
                else:
                    targets = [episodes[choice.index]]
            else:
                nums = [f"E{e}" for e in episodes]
                pick = self._fallback_numbered(nums, f"{chosen.title} S{season}")
                if pick is None:
                    return
                targets = [int(pick[1:])]
            for ep in targets:
                self._download_one(chosen, season, ep, quality)
            return
        self._download_one(chosen, None, None, quality)

    # -- helpers -----------------------------------------------------------

    def _history_label(self, entry: dict) -> str:
        base = entry.get("title", entry.get("imdb_id", "?"))
        if entry.get("year"):
            base += f" ({entry['year']})"
        if entry.get("media_type") == "tv" and entry.get("season") and entry.get("episode"):
            base += f" — S{entry['season']:02d}E{entry['episode']:02d}"
        return base

    def _episode_map(self, imdb_id: str) -> dict[str, list[str]]:
        # Use the active provider's episode map
        if hasattr(self.provider, "get_episode_map"):
            return self.provider.get_episode_map(imdb_id)
        # Fallback to imdb_su if provider doesn't support it
        from .providers_new.imdb_su import ImdbSuProvider

        return ImdbSuProvider.episode_map(imdb_id)

    def _load(self, message: str, func, *args):
        """Run with a progress spinner when interactive, else inline."""
        if self._interactive:
            return self.ui.run_with_loading(message, func, *args)
        Log.info(message)
        return func(*args)

    def _message(self, title: str, body: str, kind: str = "info") -> None:
        """Show a message panel (TUI) or a plain line (headless)."""
        if self._interactive:
            self.ui.render_message(title, body, kind)
        else:
            icon = {"error": "[ERROR]", "success": "[OK]  ", "info": "[INFO]"}.get(kind, "[INFO]")
            click.echo(f"{icon} {title}: {body}")

    def _resolution_failure(self, e: Exception, fallback: str) -> None:
        """Report a failed provider chain: per-provider panel or plain line."""
        if not self._interactive:
            click.echo(f"[ERROR] {fallback}: {e}")
        elif isinstance(e, ResolutionError):
            self.ui.render_error_panel(fallback, e.errors)
        else:
            self._message(fallback, str(e), "error")

    def _pick(self, items: list[str], title: str) -> str | None:
        if self._interactive:
            idx = self.ui.generic_menu(items, title)
            if idx == -1:
                self._goodbye()
                raise SystemExit(0)
            if idx is None:
                return None
            return items[idx]
        return self._fallback_numbered(items, title)

    def _fallback_numbered(self, items: list[str], title: str) -> str | None:
        click.echo(title)
        for i, item in enumerate(items, start=1):
            click.echo(f"  {i:>2}. {item}")
        while True:
            try:
                raw = input("Number: ").strip()
            except (EOFError, KeyboardInterrupt):
                return None
            if not raw.isdigit():
                continue
            idx = int(raw) - 1
            if 0 <= idx < len(items):
                return items[idx]

    def _switch_provider(self) -> None:
        """Switch the active provider."""
        providers = ProviderManager.list_providers()
        current_id = ProviderManager.get_active_provider_id()
        selected = self.ui.provider_selection_menu(providers, current_id)
        if selected:
            set_config("provider", "primary", selected)
            self.provider_override = None
            self.provider = ProviderManager.get_provider(selected)
            ProviderManager.set_active_provider(selected)
            self._message("Provider", f"Switched to {self.provider.name}", "success")

    def _record_history(self, chosen: SearchResult, season, episode, stream: StreamInfo) -> None:
        is_tv = chosen.media_type is MediaType.TV
        self.history.add(
            {
                "imdb_id": chosen.imdb_id,
                "title": stream.title or chosen.title,
                "year": chosen.year,
                "media_type": chosen.media_type.value,
                "image_url": chosen.image_url,
                "cast": chosen.cast,
                "season": season if is_tv else None,
                "episode": episode if is_tv else None,
            }
        )

    def _entry_to_result(self, entry: dict) -> SearchResult | None:
        try:
            return SearchResult(
                imdb_id=entry.get("imdb_id", ""),
                title=entry.get("title", ""),
                year=entry.get("year"),
                media_type=MediaType(entry.get("media_type", "movie")),
                cast=entry.get("cast", ""),
                image_url=entry.get("image_url", ""),
            )
        except (KeyError, ValueError):
            return None

    def _fetch_subtitle(
        self,
        stream: StreamInfo,
        chosen: SearchResult,
        season: int | None = None,
        episode: int | None = None,
    ) -> str | None:
        """Resolve a subtitle file for the stream from the configured source.

        Source is selected by ``[subtitle] source``:
          - ``provider``: only the provider's own tracks (never a network hit
            for titles without them);
          - ``yifysubtitles``: always query YIFYS by IMDb ID (movies only);
          - ``subsource``: always query SubSource by title (+ season/episode
            for episodes);
          - ``opensubtitles``: always query OpenSubtitles by IMDb ID (+
            season/episode), requires an API key and account credentials;
          - ``auto`` (default): merge tracks from every enabled source —
            the provider's own ones plus YIFYS/SubSource and OpenSubtitles
            (when its credentials are set) — and list them all in the picker.

        Every language in ``[subtitle] languages`` (defaults: English +
        Arabic) is searched, with ``default_lang`` taking priority for the
        automatic pick. When several tracks are found, a picker menu is shown
        (mirrors the player's subtitle chooser).
        """
        if not get("subtitle", "enabled", True):
            return None
        source = get("subtitle", "source", "auto")
        lang = get("subtitle", "default_lang", "en")
        langs = list(get("subtitle", "languages", ["en", "ar"]) or [lang])
        if lang and lang in langs:
            langs.remove(lang)
        langs.insert(0, lang)
        tracks = list(stream.subtitles or [])
        use_yify = source in ("auto", "yifysubtitles")
        use_subsource = source in ("auto", "subsource")
        use_opensubtitles = (
            bool(get("opensubtitles", "enabled", True))
            and bool(get("opensubtitles", "api_key", "").strip())
            and bool(get("opensubtitles", "username", "").strip())
            and bool(get("opensubtitles", "password", ""))
            and source in ("auto", "opensubtitles")
        )
        hits: list[SubtitleTrack] = []
        if season is None:
            # YIFYS only indexes movies.
            if use_yify:
                hits += fetch_yify(chosen.imdb_id, langs)
            if use_subsource:
                hits += fetch_subsource(chosen.title, langs, year=chosen.year)
        else:
            # OpenSubtitles first: per-episode and correct where present.
            if use_opensubtitles:
                hits += fetch_opensubtitles(chosen.imdb_id, langs, season=season, episode=episode)
            if use_subsource:
                hits += fetch_subsource(chosen.title, langs, season=season, episode=episode)
        if use_opensubtitles and season is None:
            hits += fetch_opensubtitles(chosen.imdb_id, langs)
        # Merge every enabled source and drop duplicates (provider tracks
        # keep precedence, so identical URLs from external sources vanish).
        seen = {(t.code, t.url) for t in tracks}
        for t in hits:
            if (t.code, t.url) not in seen:
                tracks.append(t)
                seen.add((t.code, t.url))
        if not tracks:
            return None
        # Put the configured language order first so the automatic pick and
        # the subtitle picker both default to the saved preference.
        tracks.sort(key=lambda track: _subtitle_rank(track, langs))
        if not self._interactive or get("subtitle", "auto_download", False) or len(tracks) == 1:
            track = pick_track(tracks, lang)
        else:
            try:
                track = self.ui.subtitle_menu(tracks, f"Subtitles for '{chosen.title}'")
            except (KeyboardInterrupt, EOFError):
                return None
        if track is UI_QUIT:
            self._goodbye()
            raise SystemExit(0)
        if track is None:
            return None
        safe_id = sanitize_filename(chosen.imdb_id).replace("..", "") or "subs"
        dest = str(cache_dir() / "subtitles" / safe_id)
        if season is not None:
            dest += f"/s{season:02d}e{episode:02d}"
        # Some entries can be broken/empty; retry with the next best
        # candidates until a real subtitle file lands.
        candidates = [candidate for candidate in tracks if candidate is not track]
        candidates.insert(0, track)
        for candidate in candidates[:5]:
            try:
                path = download_subtitle(candidate, dest)
            except Exception as e:  # noqa: BLE001 - subtitles are optional
                Log.debug(f"Subtitle candidate skipped: {e}")
                continue
            if path:
                return str(path)
        return None

    def _goodbye(self) -> None:
        self.ui.clear()
        self.ui.print(Align.center(get_goodbye_renderable()))
        self.ui.print()


# -- click CLI ---------------------------------------------------------------


class _CineboxGroup(click.Group):
    """Custom Click group treating unknown commands as direct search queries.

    In Click 8.5+, Group.parse_args splits remaining args into
    _protected_args (first arg as command) and args (rest). We override to:
    1. First parse known options
    2. Check if first remaining arg is a known subcommand
    3. If yes, let normal Group logic handle it
    4. If no, keep ALL remaining as the query
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # First, parse options using Command.parse_args (avoids Group's subcommand splitting)
        remaining = click.Command.parse_args(self, ctx, args)

        # Now check if the first remaining arg is a known subcommand
        if remaining and remaining[0] in self.commands:
            # It's a known subcommand - let Group.parse_args handle it normally
            # We need to re-parse with the original args to let Group logic work
            return super().parse_args(ctx, args)

        # Not a subcommand - keep all remaining as query args
        ctx.args = remaining
        return remaining

    def get_command(self, ctx: click.Context, cmd_name: str):
        # Never match unknown commands - they'll be handled as query args
        if cmd_name not in self.commands:
            return None
        return super().get_command(ctx, cmd_name)

    def invoke(self, ctx: click.Context):
        if ctx.invoked_subcommand is None and self.callback:
            # Manually invoke callback for direct queries
            import inspect

            sig = inspect.signature(self.callback)
            params = list(sig.parameters.values())
            if params and params[0].name in ("ctx", "context"):
                # pass_context callback - the decorator handles context injection
                other_params = {k: v for k, v in ctx.params.items() if k not in ("ctx", "context")}
                return self.callback(**other_params)
            return self.callback(**ctx.params)
        return super().invoke(ctx)


def _build_cineapp(
    verbose: bool,
    provider: str | None,
    quality: str | None,
    media_type: str,
) -> CineApp:
    """Helper to create CineApp with common parameters."""
    return CineApp(
        verbose=verbose,
        provider_id=provider,
        quality_override=quality,
        media_type_filter=_parse_media_type(media_type),
    )


@click.group(
    cls=_CineboxGroup,
    invoke_without_command=True,
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.version_option(package_name="cinebox")
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging.")
@click.option("--update", is_flag=True, help="Check for and install updates.")
@click.option("--no-update", is_flag=True, help="Skip automatic update check on startup.")
@click.option("--provider", "-p", help="Override active provider for this session.")
@click.option("--quality", "-q", help="Override default quality (1080p, 720p, etc.).")
@click.option("--interactive-fzf", "-i", is_flag=True, help="Use fzf for rapid selection.")
@click.option(
    "--type",
    "-t",
    "media_type",
    type=click.Choice(["movie", "tv", "both"]),
    default="both",
    help="Restrict direct searches to movies or TV.",
)
@click.pass_context
def main(
    ctx: click.Context,
    verbose: bool,
    update: bool,
    no_update: bool,
    provider: str | None,
    quality: str | None,
    interactive_fzf: bool,
    media_type: str,
) -> None:
    """cinebox: Search, stream, and download movies and TV shows.

    \b
    Examples:
      cinebox                          # Interactive TUI home screen
      cinebox "breaking bad"           # Search and play directly
      cinebox -i "dune"                # Fast fzf pipeline
      cinebox -p vidsrc "matrix"       # Override provider
      cinebox -q 720p "movie"          # Override quality
      cinebox search "inception" -t movie
      cinebox play tt0133093
      cinebox play tt0903747 -t tv -s 1 -e 1
      cinebox download "the matrix" -q 1080p
      cinebox --update                 # Check for updates
    """
    Log.verbose = verbose
    ensure_config()

    # 1. Startup Pipeline: Handle explicit or automatic updates
    if update:
        from .updater import check_for_updates, restart_application

        if check_for_updates(interactive=True, force=True):
            restart_application()
        ctx.exit(0)

    if not no_update and get("updater", "auto_update", True):
        try:
            from .updater import perform_auto_update, restart_application

            if perform_auto_update():
                restart_application()
                ctx.exit(0)
        except Exception:
            pass

    # If a subcommand was invoked, let Click handle it
    if ctx.invoked_subcommand is not None:
        return

    # 2. Handle Interactive FZF mode (-i)
    if interactive_fzf:
        try:
            from .fzf_mode import run_fzf_mode

            query_str = " ".join(ctx.args) if ctx.args else None
            run_fzf_mode(initial_query=query_str, provider_id=provider, quality=quality)
        except ImportError:
            click.echo("Error: fzf_mode module not found. Please update cinebox.", err=True)
        return

    # 3. Direct-to-Action CLI: cinebox "query" (check ctx.args for unknown tokens)
    if ctx.args:
        # Unknown tokens are in ctx.args when allow_extra_args=True
        query_str = " ".join(ctx.args)
        app = _build_cineapp(verbose, provider, quality, media_type)
        app.run_direct_query(query_str)
        return

    # 4. Default: Launch main interactive loop
    app = _build_cineapp(verbose, provider, quality, media_type)
    app.run_menu()


@main.command()
@click.argument("query")
@click.option(
    "--type",
    "-t",
    "media_type",
    type=click.Choice(["movie", "tv", "both"]),
    default="both",
)
@click.pass_context
def search(ctx: click.Context, query: str, media_type: str) -> None:
    """Search IMDb and browse results in the TUI."""
    params = ctx.parent.params if ctx.parent else {}
    app = CineApp(
        verbose=params.get("verbose"),
        provider_id=params.get("provider"),
        quality_override=params.get("quality"),
    )
    app.run_search(query, _parse_media_type(media_type))


@main.command("play")
@click.argument("imdb_id")
@click.option("--type", "-t", "media_type", type=click.Choice(["movie", "tv"]), default="movie")
@click.option("--season", "-s", type=int, default=None)
@click.option("--episode", "-e", type=int, default=None)
@click.pass_context
def play_cmd(
    ctx: click.Context, imdb_id: str, media_type: str, season: int | None, episode: int | None
) -> None:
    """Stream a title directly by IMDb ID."""
    params = ctx.parent.params if ctx.parent else {}
    app = CineApp(
        verbose=params.get("verbose"),
        provider_id=params.get("provider"),
        quality_override=params.get("quality"),
    )
    mtype = MediaType.MOVIE if media_type == "movie" else MediaType.TV
    result = app._entry_to_result({"imdb_id": imdb_id, "title": imdb_id, "media_type": mtype.value})
    if result is None:
        click.echo("Invalid IMDb ID.", err=True)
        return
    if mtype == MediaType.TV:
        if season is None and episode is None:
            app._tv_flow(result)
            return
        if season is None or episode is None:
            click.echo("TV playback requires both --season and --episode.", err=True)
            return
        app._play_watched_episode(result, season, episode)
        return
    app._movie_flow(result, "play")


@main.command("download")
@click.argument("query")
@click.option(
    "--quality",
    "-q",
    type=click.Choice(["480p", "720p", "1080p", "best"]),
    default=None,
)
@click.option(
    "--type",
    "-t",
    "media_type",
    type=click.Choice(["movie", "tv", "both"]),
    default="both",
)
@click.pass_context
def download_cmd(ctx: click.Context, query: str, quality: str | None, media_type: str) -> None:
    """Search and download a title locally."""
    params = ctx.parent.params if ctx.parent else {}
    # Use quality override from flag first, then global option, then config
    target_quality = quality or params.get("quality") or get("download", "quality", "1080p")
    app = CineApp(
        verbose=params.get("verbose"),
        provider_id=params.get("provider"),
        quality_override=target_quality,
    )
    try:
        results = app._load(
            f"Searching '{query}'…", search_all, query, _parse_media_type(media_type), app.provider
        )
    except Exception as e:  # noqa: BLE001 - user-facing
        click.echo(f"Error: {e}", err=True)
        return
    if not results:
        click.echo(f"No results for '{query}'.")
        return

    if app._interactive:
        try:
            sel = app.ui.results_menu(results)
        except (KeyboardInterrupt, EOFError):
            return
        if sel is None:
            return
        if sel == -1:
            app._goodbye()
            raise SystemExit(0)
        chosen = results[sel]
    else:
        pick = app._fallback_numbered([r.label for r in results], f"Pick a match for '{query}'")
        if pick is None:
            return
        chosen = next((r for r in results if r.label == pick), None)
    if chosen is None:
        return
    app._hard_download(chosen, target_quality)


if __name__ == "__main__":
    main()
