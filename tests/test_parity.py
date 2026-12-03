"""Regression tests for ani-cli-arabic behavioral parity."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner
from rich.console import Console

import cinebox as cine
from cinebox import downloader
from cinebox.downloader import (
    DownloadConfig,
    episode_filename,
    execute_batch_download,
    find_existing_download,
    movie_filename,
    quality_tag,
    season_directory,
)
from cinebox.history import HistoryManager
from cinebox.models import Episode, MediaType, SearchResult, StreamInfo, SubtitleTrack
from cinebox.providers_new import manager as provider_manager


def _tv_result() -> SearchResult:
    return SearchResult(
        imdb_id="tt0903747",
        title="Breaking Bad",
        year=2008,
        media_type=MediaType.TV,
    )


class TestResumeAndCleanup:
    def test_re_adding_history_keeps_saved_progress(self, tmp_path):
        history = HistoryManager(path=tmp_path / "history.json")
        history.add(
            {
                "imdb_id": "tt001",
                "title": "Alpha",
                "season": 1,
                "episode": 1,
                "time_pos": 120.0,
                "percent": 50.0,
                "duration": 240.0,
            }
        )
        history.add({"imdb_id": "tt001", "title": "Alpha v2", "season": 1, "episode": 1})

        progress = history.get_progress("tt001", 1, 1)
        assert progress["time_pos"] == 120.0
        assert progress["percent"] == 50.0

    def test_act_resumes_between_5_and_85_percent_and_cleans_up(self, monkeypatch, tmp_path):
        app = cine.CineApp()
        app._interactive = False
        app.history = HistoryManager(path=tmp_path / "history.json")
        app.history.add(
            {
                "imdb_id": "tt0903747",
                "title": "Breaking Bad",
                "season": 1,
                "episode": 1,
                "time_pos": 123.0,
                "percent": 50.0,
                "duration": 246.0,
            }
        )

        captured: dict[str, object] = {}
        cleaned: list[bool] = []
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")
        monkeypatch.setattr(stream, "cleanup", lambda: cleaned.append(True))
        monkeypatch.setattr(cine, "_prompt_player", lambda: "mpv")
        monkeypatch.setattr(app, "_fetch_subtitle", lambda *args: None)
        monkeypatch.setattr(app.ui, "now_playing", lambda *args: None)

        from cinebox.player import PlayerManager

        def fake_play(self, **kwargs):
            captured.update(kwargs)
            return {"time_pos": 130.0, "duration": 246.0, "percent": 52.8, "completed": False}

        monkeypatch.setattr(PlayerManager, "play", fake_play)

        assert app._act(stream, _tv_result(), "1080p", 1, 1, "watch") is True
        assert captured["start_time"] == 123.0
        assert cleaned

    def test_failed_playback_preserves_resume_position(self, monkeypatch, tmp_path):
        app = cine.CineApp()
        app._interactive = False
        app.history = HistoryManager(path=tmp_path / "history.json")
        app.history.add(
            {
                "imdb_id": "tt0903747",
                "title": "Breaking Bad",
                "season": 1,
                "episode": 1,
                "time_pos": 123.0,
                "percent": 50.0,
                "duration": 246.0,
            }
        )
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")
        monkeypatch.setattr(cine, "_prompt_player", lambda: "mpv")
        monkeypatch.setattr(app, "_fetch_subtitle", lambda *args: None)
        monkeypatch.setattr(app.ui, "now_playing", lambda *args: None)
        monkeypatch.setattr(app, "_message", lambda *args, **kwargs: None)

        from cinebox.player import PlayerManager

        monkeypatch.setattr(
            PlayerManager,
            "play",
            lambda self, **kwargs: {
                "time_pos": 0.0,
                "duration": 0.0,
                "percent": 0.0,
                "completed": False,
            },
        )

        assert app._act(stream, _tv_result(), "1080p", 1, 1, "watch") is False
        progress = app.history.get_progress("tt0903747", 1, 1)
        assert progress["time_pos"] == 123.0
        assert progress["percent"] == 50.0

    def test_completed_episode_starts_from_zero(self, monkeypatch, tmp_path):
        app = cine.CineApp()
        app._interactive = False
        app.history = HistoryManager(path=tmp_path / "history.json")
        app.history.add(
            {
                "imdb_id": "tt0903747",
                "title": "Breaking Bad",
                "season": 1,
                "episode": 1,
                "time_pos": 1400.0,
                "percent": 95.0,
                "duration": 1470.0,
            }
        )

        captured: dict[str, object] = {}
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")
        monkeypatch.setattr(cine, "_prompt_player", lambda: "mpv")
        monkeypatch.setattr(app, "_fetch_subtitle", lambda *args: None)
        monkeypatch.setattr(app.ui, "now_playing", lambda *args: None)

        from cinebox.player import PlayerManager

        def fake_play(self, **kwargs):
            captured.update(kwargs)
            return {"time_pos": 0.0, "duration": 1470.0, "percent": 0.0, "completed": False}

        monkeypatch.setattr(PlayerManager, "play", fake_play)

        app._act(stream, _tv_result(), "1080p", 1, 1, "watch")
        assert captured["start_time"] == 0.0


class TestQualityOverride:
    def test_pixel_labels_match_requested_bucket(self):
        qualities = [
            "1920x800 (4.5 Mbps)",
            "1280x720 (2.5 Mbps)",
            "640x266 (0.7 Mbps)",
        ]
        assert cine.CineApp._quality_index(qualities, "1080p") == 0
        assert cine.CineApp._quality_index(qualities, "720p") == 1
        assert cine.CineApp._quality_index(qualities, "480p") == 2
        assert cine.CineApp._quality_index(qualities, "best") == 0

    def test_override_does_not_open_quality_picker(self, monkeypatch):
        app = cine.CineApp()
        app._interactive = True
        app.quality_override = "720p"
        chosen = _tv_result()
        stream = StreamInfo(
            url="https://cdn.example/e.m3u8",
            provider="fake",
            quality_choices=["1920x800 (4.5 Mbps)", "1280x720 (2.5 Mbps)"],
        )
        captured: dict[str, object] = {}

        def fail_menu(*args, **kwargs):
            raise AssertionError("quality picker must not open with -q")

        def fake_act(stream_arg, chosen_arg, quality, season, episode, action):
            captured.update(quality=quality, action=action)
            return True

        monkeypatch.setattr(app.ui, "quality_menu", fail_menu)
        monkeypatch.setattr(app, "_act", fake_act)

        assert app._quality_and_act(stream, chosen, 1, 1, "play") == ("watch", True)
        assert captured == {"quality": "1280x720 (2.5 Mbps)", "action": "watch"}


class TestSavedPlaybackPreferences:
    def test_saved_playback_quality_skips_picker(self, monkeypatch):
        from cinebox.config import set_config

        set_config("player", "quality", "720p")
        app = cine.CineApp()
        app._interactive = True
        chosen = _tv_result()
        stream = StreamInfo(
            url="https://cdn.example/e.m3u8",
            provider="fake",
            quality_choices=["1920x800 (4.5 Mbps)", "1280x720 (2.5 Mbps)"],
        )
        captured: dict[str, object] = {}

        def fail_menu(*args, **kwargs):
            raise AssertionError("quality picker must not open for a saved quality")

        def fake_act(stream_arg, chosen_arg, quality, season, episode, action):
            captured.update(quality=quality, action=action)
            return True

        monkeypatch.setattr(app.ui, "quality_menu", fail_menu)
        monkeypatch.setattr(app, "_act", fake_act)

        assert app._quality_and_act(stream, chosen, 1, 1, "play") == ("watch", True)
        assert captured == {"quality": "1280x720 (2.5 Mbps)", "action": "watch"}

    def test_ask_keeps_quality_picker(self, monkeypatch):
        from cinebox.config import set_config

        set_config("player", "quality", "ask")
        app = cine.CineApp()
        app._interactive = True
        chosen = _tv_result()
        stream = StreamInfo(
            url="https://cdn.example/e.m3u8",
            provider="fake",
            quality_choices=["1920x800 (4.5 Mbps)", "1280x720 (2.5 Mbps)"],
        )
        captured: dict[str, object] = {}

        def fake_menu(qualities, title):
            captured["qualities"] = list(qualities)
            return 1, "download"

        def fake_act(stream_arg, chosen_arg, quality, season, episode, action):
            captured.update(quality=quality, action=action)
            return True

        monkeypatch.setattr(app.ui, "quality_menu", fake_menu)
        monkeypatch.setattr(app, "_act", fake_act)

        assert app._quality_and_act(stream, chosen, 1, 1, "play") == ("download", True)
        assert captured["quality"] == "1280x720 (2.5 Mbps)"
        assert captured["action"] == "download"

    def test_act_forwards_audio_and_subtitle_language_defaults(self, monkeypatch, tmp_path):
        from cinebox.config import set_config

        set_config("subtitle", "default_lang", "ar")
        set_config("subtitle", "languages", ["ar", "en"])
        app = cine.CineApp()
        app._interactive = False
        app.history = HistoryManager(path=tmp_path / "history.json")
        captured: dict[str, object] = {}
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")

        monkeypatch.setattr(cine, "_prompt_player", lambda: "mpv")
        monkeypatch.setattr(app, "_fetch_subtitle", lambda *args: "/tmp/sub.srt")
        monkeypatch.setattr(app.ui, "now_playing", lambda *args: None)

        from cinebox.player import PlayerManager

        def fake_play(self, **kwargs):
            captured.update(kwargs)
            return {"time_pos": 10.0, "duration": 100.0, "percent": 10.0, "completed": False}

        monkeypatch.setattr(PlayerManager, "play", fake_play)

        assert app._act(stream, _tv_result(), "1080p", 1, 1, "watch") is True
        assert captured["audio_lang"] == "jpn,ja,eng,en"
        assert captured["subtitle_langs"] == "ar,en"
        assert captured["subtitles_enabled"] is True
        assert captured["subtitle_file"] == "/tmp/sub.srt"

    def test_subtitle_tracks_follow_configured_language_order(self):
        tracks = [
            SubtitleTrack(lang="French", code="fr"),
            SubtitleTrack(lang="English", code="en"),
            SubtitleTrack(lang="Arabic", code="ar"),
        ]

        tracks.sort(key=lambda track: cine._subtitle_rank(track, ["ar", "en"]))

        assert [track.code for track in tracks] == ["ar", "en", "fr"]

    def test_prompt_player_falls_back_to_detected_player(self, monkeypatch):
        from cinebox.config import set_config
        from cinebox.player import PlayerManager

        set_config("player", "default", "mpv")
        monkeypatch.setattr(cine, "player_exists", lambda player: False)
        monkeypatch.setattr(
            PlayerManager,
            "get_available_players",
            lambda self: {"VLC": "/usr/bin/vlc"},
        )

        assert cine._prompt_player() == "vlc"

    def test_prompt_player_ask_defers_to_picker(self, monkeypatch):
        from cinebox.config import set_config
        from cinebox.player import PlayerManager

        set_config("player", "default", "ask")
        monkeypatch.setattr(
            PlayerManager,
            "get_available_players",
            lambda self: (_ for _ in ()).throw(AssertionError("must not probe")),
        )

        assert cine._prompt_player() == "ask"


class TestDownloadNaming:
    def test_quality_tag_buckets(self):
        assert quality_tag("1920x800 (4.5 Mbps)") == "1080p"
        assert quality_tag("1280x720 (2.5 Mbps)") == "720p"
        assert quality_tag("best") == "best"

    def test_movie_and_episode_names(self):
        assert movie_filename("Inception", 2010, "1080p") == "Inception (2010) [1080p]"
        assert episode_filename("Breaking Bad", 2, 5, "720p") == "Breaking Bad - S02E05 [720p]"
        assert season_directory("/tv", "Breaking Bad", 2) == Path("/tv/Breaking Bad/Season 02")

    def test_find_existing_ignores_partial_files(self, tmp_path):
        base = tmp_path / "Show - S01E01 [1080p]"
        (tmp_path / f"{base.name}.mp4.part").write_bytes(b"partial")
        assert find_existing_download(base) is None

        (tmp_path / f"{base.name}.mkv").write_bytes(b"video")
        assert find_existing_download(base) == tmp_path / f"{base.name}.mkv"

    def test_stale_part_blocks_skip_for_that_extension(self, tmp_path):
        base = tmp_path / "Show - S01E01 [1080p]"
        video = tmp_path / f"{base.name}.mp4"
        video.write_bytes(b"video")
        video.with_suffix(".mp4.part").write_bytes(b"stale")
        assert find_existing_download(base) is None


class TestProviderConfig:
    def test_configured_primary_drives_active_provider(self, monkeypatch):
        monkeypatch.setattr(provider_manager, "configured_provider_id", lambda: "vidsrc")
        monkeypatch.setattr(provider_manager, "get", lambda *args, **kwargs: True)
        monkeypatch.setattr(provider_manager.ProviderManager, "_ACTIVE_ID", None)

        assert provider_manager.ProviderManager.get_active_provider_id() == "vidsrc"
        assert provider_manager.ProviderManager._build_fallback_chain() == [
            "vidsrc",
            "imdb_su",
        ]

    def test_fallback_can_be_disabled(self, monkeypatch):
        monkeypatch.setattr(provider_manager, "configured_provider_id", lambda: "vidsrc")
        monkeypatch.setattr(provider_manager, "get", lambda *args, **kwargs: False)
        monkeypatch.setattr(provider_manager.ProviderManager, "_ACTIVE_ID", None)

        assert provider_manager.ProviderManager._build_fallback_chain() == ["vidsrc"]


class TestEpisodeSeason:
    def test_episode_season_is_coerced(self):
        assert Episode(number="5", display_num="5", season="2").season == 2


class TestAutoNext:
    def test_countdown_renders_without_name_error(self, monkeypatch):
        app = cine.CineApp()
        monkeypatch.setattr(app.ui, "clear", lambda: None)
        monkeypatch.setattr(app.ui, "print", lambda *args, **kwargs: None)
        monkeypatch.setattr(cine.time, "sleep", lambda *_: None)

        app._auto_next_countdown("Breaking Bad", 1, 2)


def _episode(number: int, season: int = 1) -> Episode:
    return Episode(number=str(number), display_num=number, season=season)


class TestPostWatchMenu:
    def test_default_options_offer_download(self, monkeypatch):
        app = cine.CineApp()
        app._interactive = True
        captured: list[list[str]] = []

        def fake_menu(options=None):
            captured.append(list(options) if options else [])
            return "Back to List"

        app.ui.post_watch_menu = fake_menu
        chosen = _tv_result()
        episodes = [1, 2]
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")

        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "resolve_with_fallback",
            staticmethod(lambda *args, **kwargs: stream),
        )
        app._load = lambda message, func, *args: func(*args)
        app._quality_and_act = lambda *args: ("watch", True)
        app._play_watched_episode(chosen, 1, 1, episodes)

        assert "Download" in captured[0]
        assert "Replay" in captured[0]
        assert "Previous Episode" in captured[0]

    def test_download_action_downloads_current_episode(self, monkeypatch):
        app = cine.CineApp()
        app._interactive = True
        chosen = _tv_result()
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="fake")
        downloaded: list[tuple[int, list[int]]] = []

        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "resolve_with_fallback",
            staticmethod(lambda *args, **kwargs: stream),
        )
        app._load = lambda message, func, *args: func(*args)
        app._quality_and_act = lambda *args: ("watch", True)
        app._download_episodes = lambda media, season, eps: downloaded.append((season, eps))

        responses = iter(["Download", "Back to List"])
        app.ui.post_watch_menu = lambda *args, **kwargs: next(responses)

        app._play_watched_episode(chosen, 1, 1, [1, 2])

        assert downloaded == [(1, [1])]


class TestStartupRouting:
    def test_positional_query_skips_home_menu(self, monkeypatch):
        calls: list[str] = []

        class FakeApp:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def run_direct_query(self, query):
                calls.append(query)
                return 0

            def run_menu(self):
                calls.append("menu")

        monkeypatch.setattr(cine, "CineApp", lambda **kwargs: FakeApp(**kwargs))

        result = CliRunner().invoke(cine.main, ["--no-update", "Breaking Bad"])

        assert result.exit_code == 0
        assert calls == ["Breaking Bad"]

    def test_fzf_flag_routes_to_pipeline(self, monkeypatch):
        calls: list[tuple] = []
        from cinebox import fzf_mode

        monkeypatch.setattr(
            fzf_mode,
            "run_fzf_mode",
            lambda **kwargs: calls.append(kwargs),
        )

        result = CliRunner().invoke(
            cine.main,
            ["--no-update", "-i", "-p", "vidsrc", "-q", "720p", "Dune"],
        )

        assert result.exit_code == 0
        assert calls == [{"initial_query": "Dune", "provider_id": "vidsrc", "quality": "720p"}]

    def test_provider_override_survives_home_menu_sync(self, monkeypatch):
        monkeypatch.setattr(provider_manager.ProviderManager, "_ACTIVE_ID", None, raising=False)
        app = cine.CineApp(provider_id="vidsrc")
        app._interactive = True
        app.ui.render_home_screen = lambda *args, **kwargs: ("quit", None)
        app._goodbye = lambda: None
        monkeypatch.setattr("cinebox.updater.get_version_status", lambda: None)

        app.run_menu()

        assert provider_manager.ProviderManager.get_active_provider_id() == "vidsrc"
        assert app.provider.id == "vidsrc"

    def test_provider_and_quality_reach_direct_app(self, monkeypatch):
        received: dict[str, object] = {}

        class FakeApp:
            def __init__(self, **kwargs):
                received.update(kwargs)

            def run_direct_query(self, query):
                received["query"] = query
                return 0

        monkeypatch.setattr(cine, "CineApp", lambda **kwargs: FakeApp(**kwargs))

        result = CliRunner().invoke(
            cine.main,
            ["--no-update", "-p", "vidsrc", "-q", "480p", "-t", "movie", "Dune"],
        )

        assert result.exit_code == 0
        assert received["provider_id"] == "vidsrc"
        assert received["quality_override"] == "480p"
        assert received["media_type_filter"] == MediaType.MOVIE
        assert received["query"] == "Dune"

    def test_update_flag_restarts_after_install(self, monkeypatch):
        restarted: list[bool] = []
        monkeypatch.setattr("cinebox.updater.check_for_updates", lambda **kwargs: True)
        monkeypatch.setattr("cinebox.updater.restart_application", lambda: restarted.append(True))

        result = CliRunner().invoke(cine.main, ["--update"])

        assert result.exit_code == 0
        assert restarted == [True]

    def test_update_flag_does_not_restart_when_current(self, monkeypatch):
        monkeypatch.setattr("cinebox.updater.check_for_updates", lambda **kwargs: False)
        monkeypatch.setattr(
            "cinebox.updater.restart_application",
            lambda: pytest.fail("must not restart without an update"),
        )

        result = CliRunner().invoke(cine.main, ["--update"])

        assert result.exit_code == 0

    def test_auto_update_restarts_before_tui(self, monkeypatch):
        restarted: list[bool] = []
        monkeypatch.setattr("cinebox.updater.perform_auto_update", lambda **kwargs: True)
        monkeypatch.setattr("cinebox.updater.restart_application", lambda: restarted.append(True))

        result = CliRunner().invoke(cine.main, [])

        assert result.exit_code == 0
        assert restarted == [True]


class TestBatchDownload:
    def _run(self, media, episodes, save_dir, stream_factory, monkeypatch):
        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "resolve_with_fallback",
            staticmethod(stream_factory),
        )
        targets: list[Path] = []

        def fake_download(self, url, dest, progress, task_id, headers=None):
            targets.append(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"video")
            return True

        monkeypatch.setattr(downloader.StreamDownloader, "download", fake_download)
        cfg = DownloadConfig(save_dir=save_dir, max_parallel=2, quality="1080p")
        out = io.StringIO()
        result = execute_batch_download(None, media, episodes, cfg, Console(file=out))
        return result, targets, out.getvalue()

    def test_nested_season_paths_and_preflight_skip(self, tmp_path, monkeypatch):
        media = _tv_result()
        complete = tmp_path / "Breaking Bad" / "Season 02" / "Breaking Bad - S02E01 [1080p].mp4"
        complete.parent.mkdir(parents=True)
        complete.write_bytes(b"complete")

        resolved: list[int | None] = []
        cleaned: list[int] = []

        def stream_factory(imdb_id, media_type, season=None, episode=None):
            resolved.append(episode)
            return SimpleNamespace(
                url=f"https://cdn.example/e{episode}.mp4",
                local_playback=False,
                get_headers=lambda: {},
                cleanup=lambda: cleaned.append(episode),
            )

        result, targets, _ = self._run(
            media, [_episode(1, 2), _episode(2, 2)], tmp_path, stream_factory, monkeypatch
        )

        assert result == {"success": 1, "failed": 0, "skipped": 1}
        assert resolved == [2]
        assert targets == [
            tmp_path / "Breaking Bad" / "Season 02" / "Breaking Bad - S02E02 [1080p].mp4"
        ]
        assert cleaned == [2]

    def test_hls_and_local_playback_route_through_ytdlp(self, tmp_path, monkeypatch):
        media = _tv_result()
        stream = SimpleNamespace(
            url="https://cdn.example/e1.m3u8",
            local_playback=True,
            get_headers=lambda: {"Referer": "https://x"},
            cleanup=lambda: None,
        )
        calls: list[tuple[str, Path, dict[str, str], str]] = []

        def fake_hls(url, dest_path, headers, quality):
            calls.append((url, dest_path, headers, quality))
            return None

        monkeypatch.setattr(downloader, "_download_hls_with_ytdlp", fake_hls)

        result, targets, _ = self._run(
            media, [_episode(1, 1)], tmp_path, lambda *a, **k: stream, monkeypatch
        )

        assert result == {"success": 1, "failed": 0, "skipped": 0}
        assert targets == []
        assert calls == [
            (
                "https://cdn.example/e1.m3u8",
                tmp_path / "Breaking Bad" / "Season 01" / "Breaking Bad - S01E01 [1080p]",
                {"Referer": "https://x"},
                "1080p",
            )
        ]

    def test_quality_tag_in_movie_and_tv_names(self):
        assert quality_tag("720p") == "720p"
        assert downloader.resolution_height("720p") == 720
        assert downloader.resolution_height("1080p") == 1080


class TestProviderFallback:
    def test_unreachable_stream_fails_over_and_cleans_up(self, monkeypatch):
        media = MediaType.MOVIE
        cleaned: list[bool] = []
        bad = SimpleNamespace(
            url="https://bad.example/x.mp4",
            get_headers=lambda: {},
            cleanup=lambda: cleaned.append(True),
        )
        good = SimpleNamespace(url="https://good.example/x.mp4", get_headers=lambda: {})

        class FakeProvider:
            def __init__(self, stream):
                self.stream = stream

            def resolve(self, imdb_id, media_type, season=None, episode=None):
                return self.stream

        providers = {"imdb_su": FakeProvider(bad), "vidsrc": FakeProvider(good)}
        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "get_provider",
            staticmethod(lambda pid=None: providers[pid]),
        )
        monkeypatch.setattr(provider_manager, "get", lambda *args, **kwargs: True)
        monkeypatch.setattr(
            provider_manager,
            "check_stream_reachable_sync",
            lambda url, headers=None: url.startswith("https://good."),
        )

        result = provider_manager.ProviderManager.resolve_with_fallback(
            "tt1", media, active_provider_id="imdb_su"
        )

        assert result is good
        assert cleaned == [True]

    def test_all_providers_fail_raises_resolution_error(self, monkeypatch):
        class FailingProvider:
            def resolve(self, *args, **kwargs):
                raise RuntimeError("down")

        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "get_provider",
            staticmethod(lambda pid=None: FailingProvider()),
        )
        monkeypatch.setattr(provider_manager, "get", lambda *args, **kwargs: True)

        with pytest.raises(provider_manager.ResolutionError) as exc_info:
            provider_manager.ProviderManager.resolve_with_fallback(
                "tt1", MediaType.MOVIE, active_provider_id="imdb_su"
            )

        assert "imdb_su: down" in exc_info.value.errors


class TestHealthCheck:
    def test_head_405_retries_with_range_get(self, monkeypatch):
        from cinebox import utils

        calls: list[tuple[str, str]] = []

        class FakeResponse:
            def __init__(self, status_code):
                self.status_code = status_code

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def head(self, url, headers=None, follow_redirects=True):
                calls.append(("HEAD", url))
                return FakeResponse(405)

            def get(self, url, headers=None, follow_redirects=True):
                calls.append(("GET", url))
                assert headers.get("Range") == "bytes=0-0"
                return FakeResponse(206)

        monkeypatch.setattr(httpx, "Client", FakeClient)

        assert utils.check_stream_reachable_sync("https://cdn.example/x.mp4") is True
        assert calls == [
            ("HEAD", "https://cdn.example/x.mp4"),
            ("GET", "https://cdn.example/x.mp4"),
        ]

    def test_404_is_unreachable(self, monkeypatch):
        from cinebox import utils

        class FakeResponse:
            status_code = 404

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def head(self, *args, **kwargs):
                return FakeResponse()

        monkeypatch.setattr(httpx, "Client", FakeClient)

        assert utils.check_stream_reachable_sync("https://cdn.example/missing.mp4") is False


class TestFzfPipeline:
    def test_title_episode_action_uses_episode_season(self, monkeypatch):
        from cinebox import fzf_mode

        media = _tv_result()
        episode = Episode(number="5", display_num=5, season=2, title="Breakage")
        fake_provider = SimpleNamespace(
            id="imdb_su",
            name="IMDb.su",
            get_episodes=lambda imdb_id: [episode],
        )
        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "get_provider",
            staticmethod(lambda *a, **k: fake_provider),
        )
        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "set_active_provider",
            staticmethod(lambda pid: None),
        )

        search_calls: list[tuple] = []
        monkeypatch.setattr(
            fzf_mode,
            "search_all",
            lambda query, media_type, provider: (
                search_calls.append((query, media_type, provider)) or [media]
            ),
        )
        monkeypatch.setattr(
            fzf_mode,
            "_fzf_select",
            lambda items, prompt, header="": {
                "Title > ": "[TV] Breaking Bad (2008) [tt0903747]",
                "Episode > ": "S02E05: Breakage",
                "Action > ": "Play",
            }[prompt],
        )

        resolved: dict[str, object] = {}
        stream = StreamInfo(url="https://cdn.example/e.m3u8", provider="imdb_su")

        monkeypatch.setattr(
            provider_manager.ProviderManager,
            "resolve_with_fallback",
            staticmethod(lambda *args, **kwargs: resolved.update(kwargs) or stream),
        )

        played: dict[str, object] = {}

        class FakePlayerManager:
            def play(self, **kwargs):
                played.update(kwargs)
                return {"time_pos": 10.0, "duration": 100.0, "percent": 10.0}

        monkeypatch.setattr(fzf_mode, "PlayerManager", FakePlayerManager)

        fzf_mode.run_fzf_mode(initial_query="breaking bad", quality="720p")

        assert search_calls and search_calls[0][0] == "breaking bad"
        assert resolved["season"] == 2
        assert resolved["episode"] == 5
        assert played["url"] == stream.url


def test_search_all_survives_keyword_provider_failure(monkeypatch):
    import importlib

    search_mod = importlib.import_module("cinebox.search")

    imdb = SearchResult(imdb_id="tt1", title="IMDb Hit", media_type=MediaType.MOVIE)
    monkeypatch.setattr(search_mod, "search", lambda query, media_type=None: [imdb])

    class BrokenProvider:
        def search(self, query, media_type=None):
            raise RuntimeError("keyword endpoint down")

    assert search_mod.search_all("x", None, BrokenProvider()) == [imdb]


class TestHomeScreen:
    class _Provider:
        name = "imdb_su"

        def supports(self, feature):
            return feature in {"latest", "movies", "popular", "featured", "genres"}

    def _run(self, monkeypatch, keys):
        from cinebox.ui.components import UIManager

        ui = UIManager(Console(file=io.StringIO(), force_terminal=False, width=100))
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: keys.pop(0))
        return ui.render_home_screen(self._Provider())

    def test_typed_query_is_searched(self, monkeypatch):
        assert self._run(monkeypatch, ["d", "u", "n", "e", "ENTER"]) == ("search", "dune")

    @pytest.mark.parametrize(
        ("keys", "expected"),
        [
            (["l", "ENTER"], ("history", "")),
            (["f", "ENTER"], ("favorites", "")),
            (["c", "ENTER"], ("settings", "")),
            (["d", "ENTER"], ("donate", "")),
            (["n", "ENTER"], ("changelog", "")),
            (["e", "ENTER"], ("latest", "")),
            (["m", "ENTER"], ("movies", "")),
            (["p", "ENTER"], ("popular", "")),
            (["r", "ENTER"], ("featured", "")),
            (["g", "ENTER"], ("genres", "")),
            (["q", "ENTER"], ("quit", "")),
        ],
    )
    def test_shortcut_keys_resolve_on_enter(self, monkeypatch, keys, expected):
        assert self._run(monkeypatch, keys) == expected

    def test_backspace_edits_query(self, monkeypatch):
        assert self._run(monkeypatch, ["d", "u", "n", "x", "\x7f", "ENTER"]) == (
            "search",
            "dun",
        )

    def test_escape_clears_query_then_quits(self, monkeypatch):
        assert self._run(monkeypatch, ["D", "U", "N", "E", "ESC", "ESC"]) == ("quit", "")


class TestResultsMenuPagination:
    def test_load_more_appends_next_page(self, monkeypatch):
        from cinebox.ui.components import UIManager

        first = SearchResult(imdb_id="tt0000001", title="Alpha", media_type=MediaType.MOVIE)
        second = SearchResult(imdb_id="tt0000002", title="Beta", media_type=MediaType.MOVIE)
        results = [first]
        ui = UIManager(Console(file=io.StringIO(), force_terminal=False, width=100, height=30))
        monkeypatch.setattr(ui, "_warm_result", lambda *args, **kwargs: None)
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))
        keys = iter(["l", "b"])

        picked = ui.results_menu(results, on_load_more=lambda: [second])

        assert picked is None
        assert results == [first, second]


class TestCatalogBrowse:
    def test_browse_load_more_dedupes_and_returns(self, monkeypatch):
        app = cine.CineApp()
        first = SearchResult(imdb_id="tt0000001", title="Alpha", media_type=MediaType.MOVIE)
        second = SearchResult(imdb_id="tt0000002", title="Beta", media_type=MediaType.MOVIE)
        calls: list[tuple] = []

        def fake_fetch(kind, media_type=None, page=0, genre=None):
            calls.append((kind, media_type, page, genre))
            return [first] if page == 0 else [first, second]

        monkeypatch.setattr(cine.catalog, "fetch_browse", fake_fetch)
        captured: dict[str, object] = {}

        def fake_menu(results, on_favorite=None, on_load_more=None):
            captured["initial"] = list(results)
            captured["more"] = on_load_more()
            return None

        app.ui.results_menu = fake_menu
        app.browse("popular")

        assert captured["initial"] == [first]
        assert captured["more"] == [second]
        assert calls == [
            ("popular", None, 0, None),
            ("popular", None, 1, None),
        ]

    def test_browse_reports_catalog_errors(self, monkeypatch):
        app = cine.CineApp()
        messages: list[tuple] = []
        monkeypatch.setattr(
            cine.catalog,
            "fetch_browse",
            lambda *args, **kwargs: (_ for _ in ()).throw(cine.catalog.CatalogError("down")),
        )
        app._message = lambda title, body, kind="info": messages.append((title, body, kind))

        app.browse("latest", MediaType.TV)

        assert messages == [("Catalog unavailable", "down", "error")]

    def test_browse_genres_picks_type_then_browses(self, monkeypatch):
        app = cine.CineApp()
        picks = iter([1, 2])
        app.ui.generic_menu = lambda items, title: next(picks)
        browsed: list[tuple] = []
        app.browse = lambda kind, media_type=None, genre=None, label=None: browsed.append(
            (kind, media_type, genre, label)
        )

        app.browse_genres()

        assert browsed == [("genre", None, "Adventure", "Adventure")]


class TestEpisodePicker:
    def _ui(self):
        from cinebox.ui.components import UIManager

        return UIManager(Console(file=io.StringIO(), force_terminal=False, width=100, height=30))

    def test_select_all_then_clear_then_mark(self, monkeypatch):
        ui = self._ui()
        keys = iter(["a", "n", " ", "DOWN", " ", "d"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))

        choice = ui.episode_menu([1, 2, 3], "Show")

        assert choice.action == "download"
        assert choice.index == 1
        assert choice.marked == (0, 1)

    def test_jump_prompt_moves_highlight(self, monkeypatch):
        ui = self._ui()
        keys = iter(["g", "ENTER"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))
        monkeypatch.setattr(ui, "ask", lambda *args, **kwargs: "5")

        choice = ui.episode_menu([1, 3, 5, 7], "Show")

        assert choice.action == "play"
        assert choice.index == 2

    def test_range_prompt_marks_matching_episodes(self, monkeypatch):
        ui = self._ui()
        keys = iter(["r", "d"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))
        monkeypatch.setattr(ui, "ask", lambda *args, **kwargs: "2-3")

        choice = ui.episode_menu([1, 2, 3, 4], "Show")

        assert choice.action == "download"
        assert choice.marked == (1, 2)

    def test_progress_and_last_badges_are_rendered(self, monkeypatch):
        import re

        from cinebox.ui.components import UIManager

        buffer = io.StringIO()
        ui = UIManager(Console(file=buffer, force_terminal=True, width=100, height=30))
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: "b")

        choice = ui.episode_menu(
            [1, 2],
            "Show",
            progress={1: {"percent": 100.0}, 2: {"percent": 42.0}},
            last_watched=2,
        )

        assert choice.action == "back"
        output = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", buffer.getvalue())
        assert "✓ watched" in output
        assert "42%" in output
        assert "● last" in output


class TestHistoryAndFavoritesMenus:
    def test_history_menu_remove_then_quit(self, monkeypatch):
        from cinebox.ui.components import UIManager

        entries = [
            {"imdb_id": "tt0000001", "title": "Alpha", "media_type": "movie", "percent": 100},
            {
                "imdb_id": "tt0000002",
                "title": "Beta",
                "media_type": "tv",
                "season": 1,
                "episode": 2,
            },
        ]
        ui = UIManager(Console(file=io.StringIO(), force_terminal=False, width=100, height=30))
        keys = iter(["DOWN", "r", "q"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))

        assert ui.history_menu(entries) == (1, "remove")
        assert ui.history_menu(entries) == (-1, "quit")

    def test_favorites_menu_remove_then_back(self, monkeypatch):
        from cinebox.ui.components import UIManager

        entries = [{"imdb_id": "tt0000001", "title": "Alpha", "media_type": "movie"}]
        ui = UIManager(Console(file=io.StringIO(), force_terminal=False, width=100, height=30))
        keys = iter(["r", "b"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))

        assert ui.favorites_menu(entries) == (0, "remove")
        assert ui.favorites_menu(entries) is None

    def test_app_history_removes_entry_and_refreshes(self, tmp_path, monkeypatch):
        app = cine.CineApp()
        app.history = HistoryManager(tmp_path / "history.json")
        app.history.add({"imdb_id": "tt0000001", "title": "Alpha", "media_type": "movie"})
        messages: list[tuple] = []
        monkeypatch.setattr(app, "_message", lambda *args: messages.append(args))
        prompts = iter([(0, "remove"), None])
        monkeypatch.setattr(app.ui, "history_menu", lambda entries: next(prompts))

        app.history_menu()

        assert app.history.list() == []
        assert messages == [("History", "Nothing watched yet.", "info")]

    def test_app_favorites_removes_entry_and_refreshes(self, tmp_path, monkeypatch):
        from cinebox.favorites import FavoritesManager

        app = cine.CineApp()
        app.favorites = FavoritesManager(tmp_path / "favorites.json")
        app.favorites.add(
            SearchResult(imdb_id="tt0000001", title="Alpha", media_type=MediaType.MOVIE)
        )
        messages: list[tuple] = []
        monkeypatch.setattr(app, "_message", lambda *args: messages.append(args))
        prompts = iter([(0, "remove"), None])
        monkeypatch.setattr(app.ui, "favorites_menu", lambda entries: next(prompts))

        app.favorites_menu()

        assert app.favorites.list() == []
        assert messages == [("Favorites", "No favorites yet (press F while browsing).", "info")]


class TestSettingsTabs:
    def test_groups_cover_every_setting(self):
        from cinebox.settings import all_settings, settings_groups

        names = [name for name, _ in settings_groups()]
        assert names == ["General", "Playback", "Downloads", "Subtitles", "Stardima", "System"]
        assert len(all_settings()) == sum(len(rows) for _, rows in settings_groups())

    def test_app_editor_loop_restores_tab_and_row(self, monkeypatch):
        from cinebox.ui.components import SettingsChoice

        app = cine.CineApp()
        choices = iter(
            [
                SettingsChoice(action="edit", edit_id="fullscreen", tab=1, row=1),
                SettingsChoice(action="back", tab=1, row=1),
            ]
        )
        calls: list[tuple] = []

        def fake_menu(groups, tab=0, row=0):
            calls.append((tab, row))
            return next(choices)

        monkeypatch.setattr(app.ui, "settings_menu", fake_menu)
        monkeypatch.setattr(
            "cinebox.settings.SettingsEditor.edit",
            lambda self, edit_id: calls.append(("edit", edit_id)),
        )

        app.settings_menu()

        assert calls == [(0, 0), ("edit", "fullscreen"), (1, 1)]

    def test_menu_switches_tabs_and_preserves_cursor_on_back(self, monkeypatch):
        from cinebox.settings import settings_groups
        from cinebox.ui.components import UIManager

        groups = settings_groups()
        ui = UIManager(Console(file=io.StringIO(), force_terminal=False, width=100, height=30))
        keys = iter(["RIGHT", "DOWN", "ENTER"])
        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: next(keys))

        picked = ui.settings_menu(groups)

        assert picked.action == "edit"
        assert picked.tab == 1
        assert picked.row == 1
        assert picked.edit_id == groups[1][1][1].edit_id

        monkeypatch.setattr("cinebox.ui.components.get_key", lambda: "b")
        back = ui.settings_menu(groups, tab=picked.tab, row=picked.row)
        assert back.action == "back"
        assert (back.tab, back.row) == (1, 1)


class TestChangelog:
    def test_popup_module_renders_bundled_changelog(self):
        from cinebox.changelog import render_changelog_popup

        out = io.StringIO()
        render_changelog_popup(Console(file=out), force=True)
        assert "Changelog" in out.getvalue()
