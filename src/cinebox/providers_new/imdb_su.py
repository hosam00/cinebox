"""Primary provider: imdb.su/player.imdb.su stream resolver."""

from __future__ import annotations

import re
from urllib.parse import quote, urlparse

from cinebox.config import USER_AGENT
from cinebox.models import AnimeResult, Episode, MediaType, StreamInfo, SubtitleTrack
from cinebox.providers_new.base import BaseProvider, ProviderError
from cinebox.providers_new.vaplayer import (
    StreamDecryptError,
    decrypt_stream_urls,
    fetch_json,
    fetch_stream_token,
    fetch_text,
    parse_window_json,
    prepare_hls_url,
)
from cinebox.utils import Log, new_http_client

SW_BASE = "https://imdb.su"
PLAYER_BASE = "https://player.imdb.su"
PLAYER_HOST = "player.imdb.su"


class ImdbSuError(ProviderError):
    pass


def _embed_path(
    imdb_id: str, media_type: MediaType, season: int | None = None, episode: int | None = None
) -> str:
    path = f"/embed/{media_type.value}/{imdb_id}"
    if season is not None:
        path += f"/{season}"
        if episode is not None:
            path += f"/{episode}"
    return path


def _va_src(
    imdb_id: str, media_type: MediaType, season: int | None = None, episode: int | None = None
) -> str:
    path = _embed_path(imdb_id, media_type, season, episode)
    wrapper = f"{PLAYER_BASE}{path}"
    api_url = f"{PLAYER_BASE}/embed/va_src.php?path={quote(path, safe='')}"
    data = fetch_json(api_url, headers={"Referer": wrapper, "Origin": PLAYER_BASE})
    src = data.get("src")
    if not isinstance(src, str) or not src.startswith("https://"):
        raise ImdbSuError("imdb.su did not return a player URL.")
    return src


def _player_config(src: str, referer: str) -> dict:
    html = fetch_text(src, headers={"Referer": referer, "Origin": PLAYER_BASE})
    try:
        return parse_window_json(html, "CONFIG")
    except StreamDecryptError as e:
        raise ImdbSuError(str(e)) from e


def _quality_variants(master_url: str, headers: dict[str, str]) -> list[str]:
    try:
        with new_http_client(timeout=8.0, headers=headers) as client:
            resp = client.get(master_url)
            resp.raise_for_status()
            text = resp.text
    except Exception as e:  # noqa: BLE001
        Log.debug(f"Could not parse quality variants: {type(e).__name__}")
        return []

    variants: list[str] = []
    for line in text.splitlines():
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        res = re.search(r"RESOLUTION=(\d+x\d+)", line)
        band = re.search(r"BANDWIDTH=(\d+)", line)
        resolution = res.group(1) if res else "unknown"
        bandwidth = int(band.group(1)) if band else 0
        if bandwidth:
            variants.append(f"{resolution} ({round(bandwidth / 1_000_000, 1)} Mbps)")
        else:
            variants.append(resolution)
    return variants


class ImdbSuProvider(BaseProvider):
    id = "imdb_su"
    name = "imdb_su"
    description = "Primary provider: imdb.su/player.imdb.su stream resolver"
    supported_features = {"search", "movies", "tv", "latest", "popular", "featured", "genres"}

    def search(self, query: str, media_type: MediaType | None = None):
        """Search for movies/TV using IMDb suggestion endpoint."""
        from cinebox.search import SearchResult, _fetch_suggestions

        raw = _fetch_suggestions(query)
        results: list[SearchResult] = []
        seen: set[str] = set()
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            result = SearchResult.from_imdb_suggestion(entry)
            if result is None:
                continue
            if media_type is not None and result.media_type != media_type:
                continue
            if result.imdb_id in seen:
                continue
            seen.add(result.imdb_id)
            results.append(result)
        return results

    def resolve(
        self,
        imdb_id: str,
        media_type: MediaType,
        season: int | None = None,
        episode: int | None = None,
    ) -> StreamInfo:
        if (season is None) != (episode is None):
            raise ImdbSuError("season and episode must be supplied together.")

        src = _va_src(imdb_id, media_type, season, episode)
        referer = f"{PLAYER_BASE}{_embed_path(imdb_id, media_type, season, episode)}"
        cfg = _player_config(src, referer)

        api_token = cfg.get("apiToken")
        stream_data_api = cfg.get("streamDataApiUrl")

        if not isinstance(api_token, str) or not api_token:
            raise ImdbSuError("No API token found in player config.")
        if not isinstance(stream_data_api, str) or not stream_data_api:
            raise ImdbSuError("No stream data API URL found in player config.")

        params = [
            f"imdb={imdb_id}",
            f"type={media_type.value}",
            "stream_urls",
            f"api_token={quote(api_token, safe='')}",
        ]
        if season is not None:
            params.append(f"season={season}")
        if episode is not None:
            params.append(f"episode={episode}")
        url = stream_data_api + "?" + "&".join(params)

        payload = fetch_json(url, headers={"Referer": src, "Origin": PLAYER_BASE})
        if str(payload.get("status_code")) != "200":
            raise ImdbSuError(
                f"Stream API error: {payload.get('status_code')} {payload.get('error', '')}"
            )

        stream_urls = decrypt_stream_urls(payload, headers={"Referer": src})
        if not stream_urls:
            raise ImdbSuError("API returned no stream URLs.")

        info = payload.get("data") or {}
        if season is not None and episode is not None:
            served_season = str(info.get("season", "")).strip()
            served_episode = str(info.get("episode", "")).strip()
            if served_season and served_season != str(season):
                raise ImdbSuError(
                    f"Server returned season {served_season} instead of requested "
                    f"S{season:02d}E{episode:02d}; this episode may be unavailable."
                )
            if served_episode and served_episode != str(episode):
                raise ImdbSuError(
                    f"Server returned episode {served_episode} instead of requested "
                    f"S{season:02d}E{episode:02d}; this episode may be unavailable."
                )

        raw_url = stream_urls[0]
        stream_origin = f"{urlparse(raw_url).scheme}://{urlparse(raw_url).netloc}"
        token = fetch_stream_token(
            stream_origin, api_token, headers={"Referer": src, "Origin": PLAYER_BASE}
        )
        local_url, hls_session = prepare_hls_url(
            raw_url,
            token,
            headers={"Referer": src, "Origin": PLAYER_BASE, "User-Agent": USER_AGENT},
        )

        quality_flags = _quality_variants(local_url, headers={"User-Agent": USER_AGENT})
        title = info.get("title") or imdb_id
        subtitles = [
            t
            for raw in (payload.get("default_subs") or [])
            if (t := SubtitleTrack.from_api(raw)) is not None
        ]
        stream = StreamInfo(
            url=local_url,
            original_url=raw_url,
            local_playback=hls_session is not None,
            provider=self.name,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": src,
                "Origin": PLAYER_BASE,
            },
            referer=src,
            title=title,
            quality_choices=quality_flags,
            subtitles=subtitles,
        )
        if hls_session is not None:
            stream._hls_session = hls_session  # type: ignore[attr-defined]
        return stream

    def get_episode_map(self, imdb_id: str) -> dict[str, list[str]]:
        try:
            src = _va_src(imdb_id, MediaType.TV, 1, 1)
            wrapper = f"{PLAYER_BASE}/embed/tv/{imdb_id}/1/1"
            cfg = _player_config(src, wrapper)
            api = cfg.get("streamDataApiUrl")
            api_token = cfg.get("apiToken")
            if not isinstance(api, str) or not isinstance(api_token, str):
                return {}
            url = f"{api}?imdb={imdb_id}&type=tv&api_token={quote(api_token, safe='')}"
            data = fetch_json(url, headers={"Referer": src, "Origin": wrapper})
            eps = data.get("data", {}).get("eps")
            return eps if isinstance(eps, dict) else {}
        except Exception as e:  # noqa: BLE001
            Log.debug(f"Episode map unavailable for {imdb_id}: {e}")
            return {}

    def get_anime_details(self, anime_id: str) -> AnimeResult | None:
        """Fetch rich metadata for a movie/TV show."""
        try:
            # Use the IMDb suggestion search to get basic info
            from cinebox.search import SearchResult, _fetch_suggestions

            # anime_id is an IMDb ID like "tt1234567"
            # We can't easily get details from imdb.su without the player page
            # Fall back to basic info from search
            raw = _fetch_suggestions(anime_id)
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                if entry.get("id") == anime_id:
                    result = SearchResult.from_imdb_suggestion(entry)
                    if result:
                        # Convert to AnimeResult with extra fields
                        return AnimeResult(**result.model_dump())
            return None
        except Exception as e:  # noqa: BLE001
            Log.debug(f"Anime details unavailable for {anime_id}: {e}")
            return None

    def get_episodes(self, anime_id: str) -> list[Episode]:
        """Fetch all episodes for a TV show."""
        try:
            src = _va_src(anime_id, MediaType.TV, 1, 1)
            wrapper = f"{PLAYER_BASE}/embed/tv/{anime_id}/1/1"
            cfg = _player_config(src, wrapper)
            api = cfg.get("streamDataApiUrl")
            api_token = cfg.get("apiToken")
            if not isinstance(api, str) or not isinstance(api_token, str):
                return []
            url = f"{api}?imdb={anime_id}&type=tv&api_token={quote(api_token, safe='')}"
            data = fetch_json(url, headers={"Referer": src, "Origin": wrapper})
            eps_data = data.get("data", {}).get("eps", {})
            episodes = []
            for season, ep_list in eps_data.items():
                try:
                    season_num = int(season)
                except (TypeError, ValueError):
                    season_num = 1
                for ep_num in ep_list:
                    episodes.append(
                        Episode(
                            number=str(ep_num),
                            display_num=int(ep_num),
                            season=season_num,
                            anime_id=anime_id,
                        )
                    )
            return episodes
        except Exception as e:  # noqa: BLE001
            Log.debug(f"Episodes unavailable for {anime_id}: {e}")
            return []
