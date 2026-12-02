"""Primary provider: imdb.su/player.imdb.su stream resolver."""

from __future__ import annotations

import re
from urllib.parse import quote, urlparse

from ..config import USER_AGENT
from ..models import MediaType, StreamInfo, SubtitleTrack
from ..utils import Log, ProviderError, new_http_client
from .base import BaseProvider
from .vaplayer import (
    StreamDecryptError,
    decrypt_stream_urls,
    fetch_json,
    fetch_stream_token,
    fetch_text,
    parse_window_json,
    prepare_hls_url,
)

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
    name = "imdb_su"
    priority = 10

    def resolve(
        self,
        imdb_id: str,
        media_type: MediaType,
        season: int | None = None,
        episode: int | None = None,
    ) -> StreamInfo:
        if (season is None) != (episode is None):
            raise ImdbSuError("season and episode must be supplied together.")

        path = _embed_path(imdb_id, media_type, season, episode)
        wrapper = f"{PLAYER_BASE}{path}"
        src = _va_src(imdb_id, media_type, season, episode)
        player_host = urlparse(src).hostname or PLAYER_HOST
        origin = f"https://{player_host}"
        config = _player_config(src, wrapper)

        api = config.get("streamDataApiUrl")
        api_token = config.get("apiToken")
        if not isinstance(api, str) or not api.startswith("https://"):
            raise ImdbSuError("Player config missing streamDataApiUrl.")
        if not isinstance(api_token, str) or not api_token:
            raise ImdbSuError("Player config missing apiToken.")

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
        url = api + "?" + "&".join(params)

        payload = fetch_json(url, headers={"Referer": src, "Origin": origin})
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
            stream_origin, api_token, headers={"Referer": src, "Origin": origin}
        )
        local_url, hls_session = prepare_hls_url(
            raw_url,
            token,
            headers={"Referer": src, "Origin": origin, "User-Agent": USER_AGENT},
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
                "Origin": origin,
            },
            referer=src,
            title=title,
            quality_choices=quality_flags,
            subtitles=subtitles,
        )
        if hls_session is not None:
            stream._hls_session = hls_session  # type: ignore[attr-defined]
        return stream

    @staticmethod
    def episode_map(imdb_id: str, host: str | None = None) -> dict[str, list[str]]:
        try:
            src = _va_src(imdb_id, MediaType.TV, 1, 1)
            wrapper = f"{PLAYER_BASE}/embed/tv/{imdb_id}/1/1"
            cfg = _player_config(src, wrapper)
            api = cfg.get("streamDataApiUrl")
            api_token = cfg.get("apiToken")
            if not isinstance(api, str) or not isinstance(api_token, str):
                return {}
            from urllib.parse import quote

            url = f"{api}?imdb={imdb_id}&type=tv&api_token={quote(api_token, safe='')}"
            data = fetch_json(url, headers={"Referer": src, "Origin": wrapper})
            eps = data.get("data", {}).get("eps")
            return eps if isinstance(eps, dict) else {}
        except Exception as e:  # noqa: BLE001
            Log.debug(f"Episode map unavailable for {imdb_id}: {e}")
            return {}
