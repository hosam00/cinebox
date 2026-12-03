"""Fallback provider: vidsrc.to / vsembed chain."""

from __future__ import annotations

import re
from urllib.parse import quote, urlparse

from cinebox.config import USER_AGENT
from cinebox.models import AnimeResult, Episode, MediaType, StreamInfo
from cinebox.providers_new.base import BaseProvider
from cinebox.providers_new.vaplayer import (
    decrypt_stream_urls,
    fetch_json,
    fetch_stream_token,
    fetch_text,
    parse_window_json,
    prepare_hls_url,
)
from cinebox.utils import ProviderError

VSTEMBED_BASE = "https://vsembed.ru"


class VidSrcError(ProviderError):
    pass


class EncryptedStreamError(VidSrcError):
    """Legacy name retained for compatibility; decryption is now supported."""


def _episode_query(media_type: MediaType, season: int | None, episode: int | None) -> str:
    if media_type != MediaType.TV or season is None:
        return ""
    return f"&season={season}&episode={episode or 1}"


def _vs_src(
    media_type: MediaType, imdb_id: str, season: int | None = None, episode: int | None = None
) -> str:
    query = _episode_query(media_type, season, episode)
    url = f"{VSTEMBED_BASE}/vs_src.php?type={media_type.value}&id={imdb_id}{query}"
    embed_url = f"{VSTEMBED_BASE}/embed/{media_type.value}/{imdb_id}/"
    if media_type == MediaType.TV and season is not None:
        embed_url += f"{season}/{episode or 1}/"

    body = fetch_text(url, headers={"Referer": embed_url, "Origin": VSTEMBED_BASE})
    match = re.search(r'"src"\s*:\s*"([^"]+)"', body)
    if not match:
        raise VidSrcError(f"vs_src.php returned unexpected JSON for {imdb_id}.")
    return match.group(1).replace("\\/", "/")


class VidSrcProvider(BaseProvider):
    id = "vidsrc"
    name = "vidsrc"
    description = "Fallback provider: vidsrc.to / vsembed chain"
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
        src = _vs_src(media_type, imdb_id, season, episode)
        parsed = re.match(r"https://([^/]+)/embed/", src)
        if not parsed:
            raise VidSrcError(f"Unexpected embed URL: {src[:80]}")
        embed_host = parsed.group(1)
        origin = f"https://{embed_host}"

        embed_html = fetch_text(
            src, headers={"Referer": f"{VSTEMBED_BASE}/", "Origin": VSTEMBED_BASE}
        )
        cfg = parse_window_json(embed_html, "CFG")
        meta_api = cfg.get("metaApi")
        player_path = cfg.get("playerUrl")
        if not isinstance(meta_api, str) or not isinstance(player_path, str):
            raise VidSrcError("vidsrc embed missing meta/player config.")

        meta = fetch_json(meta_api, headers={"Referer": src, "Origin": origin})
        data = meta.get("data") or {}

        player_url = player_path if player_path.startswith("https://") else origin + player_path
        player_html = fetch_text(player_url, headers={"Referer": src, "Origin": origin})
        config = parse_window_json(player_html, "CONFIG")

        api_token = config.get("apiToken")
        stream_base = config.get("streamBase") or config.get("streamDataApiUrl")
        if not isinstance(api_token, str) or not api_token:
            raise VidSrcError("vidsrc player missing apiToken.")

        if isinstance(stream_base, str) and stream_base.startswith("https://"):
            stream_api = stream_base
            stream_host = data.get("stream_urls_api_host")
            if isinstance(stream_host, str) and stream_host:
                u = urlparse(stream_base)
                stream_api = u._replace(netloc=stream_host).geturl()
            query = _episode_query(media_type, season, episode)
            api_url = f"{stream_api}{query}&stream_urls&api_token={quote(api_token, safe='')}"
        else:
            if not isinstance(meta_api, str) or not meta_api.startswith("https://"):
                raise VidSrcError("vidsrc player missing streamBase/metaApi.")
            u = urlparse(meta_api)
            stream_host = data.get("stream_urls_api_host")
            if isinstance(stream_host, str) and stream_host:
                u = u._replace(netloc=stream_host)
            q = (
                f"type={media_type.value}&imdb={imdb_id}"
                f"{_episode_query(media_type, season, episode)}"
                f"&stream_urls&api_token={quote(api_token, safe='')}"
            )
            api_url = u._replace(query=q).geturl()

        payload = fetch_json(api_url, headers={"Referer": player_url, "Origin": origin})

        stream_urls = decrypt_stream_urls(payload, headers={"Referer": player_url})
        if not stream_urls:
            raise VidSrcError("vidsrc API returned no usable stream URLs.")

        info = payload.get("data") or {}
        if season is not None and episode is not None:
            served_season = str(info.get("season", "")).strip()
            served_episode = str(info.get("episode", "")).strip()
            if served_season and served_season != str(season):
                raise VidSrcError(
                    f"Server returned season {served_season} instead of requested "
                    f"S{season:02d}E{episode:02d}; this episode may be unavailable."
                )
            if served_episode and served_episode != str(episode):
                raise VidSrcError(
                    f"Server returned episode {served_episode} instead of requested "
                    f"S{season:02d}E{episode:02d}; this episode may be unavailable."
                )

        raw_url = stream_urls[0]
        stream_origin = f"{urlparse(raw_url).scheme}://{urlparse(raw_url).netloc}"
        token = fetch_stream_token(
            stream_origin, api_token, headers={"Referer": player_url, "Origin": origin}
        )
        local_url, hls_session = prepare_hls_url(
            raw_url,
            token,
            headers={"Referer": player_url, "Origin": origin, "User-Agent": USER_AGENT},
        )

        stream = StreamInfo(
            url=local_url,
            original_url=raw_url,
            local_playback=hls_session is not None,
            provider=self.name,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": player_url,
                "Origin": origin,
            },
            referer=player_url,
            title=info.get("title") or imdb_id,
            quality_choices=[],
            subtitles=[],
        )
        if hls_session is not None:
            stream._hls_session = hls_session  # type: ignore[attr-defined]
        return stream

    def get_anime_details(self, anime_id: str) -> AnimeResult | None:
        """Fetch rich metadata for a movie/TV show."""
        try:
            from cinebox.search import SearchResult, _fetch_suggestions

            raw = _fetch_suggestions(anime_id)
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                if entry.get("id") == anime_id:
                    result = SearchResult.from_imdb_suggestion(entry)
                    if result:
                        return AnimeResult(**result.model_dump())
            return None
        except Exception:
            return None

    def get_episodes(self, anime_id: str) -> list[Episode]:
        """Fetch all episodes for a TV show."""
        try:
            src = _vs_src(MediaType.TV, anime_id, 1, 1)
            embed_host_match = re.match(r"https://([^/]+)/embed/", src)
            if not embed_host_match:
                return []
            embed_host = embed_host_match.group(1)
            origin = f"https://{embed_host}"

            embed_html = fetch_text(
                src, headers={"Referer": f"{VSTEMBED_BASE}/", "Origin": VSTEMBED_BASE}
            )
            cfg = parse_window_json(embed_html, "CFG")
            meta_api = cfg.get("metaApi")
            if not isinstance(meta_api, str):
                return []

            meta = fetch_json(meta_api, headers={"Referer": src, "Origin": origin})
            data = meta.get("data") or {}
            eps_data = data.get("eps", {})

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
        except Exception:
            return []
