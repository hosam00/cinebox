"""Fallback provider: vidsrc.to / vsembed chain."""

from __future__ import annotations

import re
from urllib.parse import quote, urlparse

from ..config import USER_AGENT
from ..models import MediaType, StreamInfo
from ..utils import ProviderError, retry
from .base import BaseProvider
from .vaplayer import (
    decrypt_stream_urls,
    fetch_json,
    fetch_stream_token,
    fetch_text,
    parse_window_json,
    prepare_hls_url,
)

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

    def _do() -> str:
        body = fetch_text(url, headers={"Referer": embed_url, "Origin": VSTEMBED_BASE})
        match = re.search(r'"src"\s*:\s*"([^"]+)"', body)
        if not match:
            raise VidSrcError(f"vs_src.php returned unexpected JSON for {imdb_id}.")
        return match.group(1).replace("\\/", "/")

    return retry(_do)


class VidSrcProvider(BaseProvider):
    name = "vidsrc"
    priority = 20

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
            # Older/newer shape: derive from metaApi and advertised pool host.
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
            # legacy/plain fallback
            legacy = (payload.get("data") or {}).get("stream_urls")
            if isinstance(legacy, list):
                stream_urls = [u for u in legacy if isinstance(u, str) and u]
        if not stream_urls:
            raise VidSrcError("vidsrc API returned no usable stream URLs.")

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

        title = (payload.get("data") or {}).get("title") or data.get("title") or imdb_id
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
            title=title,
        )
        if hls_session is not None:
            stream._hls_session = hls_session  # type: ignore[attr-defined]
        return stream
