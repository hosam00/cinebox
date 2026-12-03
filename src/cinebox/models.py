"""Pydantic data models for cinebox."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class MediaType(StrEnum):
    MOVIE = "movie"
    TV = "tv"


class SearchResult(BaseModel):
    """A single result from the IMDb suggestion endpoint or provider search."""

    imdb_id: str = Field(pattern=r"^tt\d+$|^[a-z0-9]+:[a-zA-Z0-9_-]+$")
    title: str
    year: int | None = None
    media_type: MediaType
    cast: str = ""
    image_url: str = ""

    # Enhanced rich metadata fields
    title_ar: str = ""
    synopsis: str = ""
    studio: str = ""
    score: str = "N/A"
    rank: str = "N/A"
    popularity: str = "N/A"
    rating: str = "N/A"
    premiered: str = ""
    creators: str = ""
    duration: str = "N/A"
    genres: str = "N/A"
    status: str = "N/A"
    episodes: str = "N/A"
    type: str = "SERIES"  # SERIES, MOVIE, OVA, SPECIAL
    mal_id: str = "0"
    relation_id: str = ""
    title_romaji: str = ""
    trailer: str = ""
    yt_trailer: str = ""
    thumbnail: str = ""
    language: str = ""  # "dub" | "sub" | ""
    content_type: str = ""  # "movie" | "tv" | "ova" | "special" | "unknown"
    other_names: list[str] = Field(default_factory=list)
    external_links: dict[str, str] = Field(default_factory=dict)
    trailers: list[str] = Field(default_factory=list)

    @property
    def label(self) -> str:
        """fzf-friendly line format."""
        type_tag = "MOVIE" if self.media_type == MediaType.MOVIE else "TV"
        year = f" ({self.year})" if self.year else ""
        return f"[{type_tag}] {self.title}{year} — {self.imdb_id}"

    @property
    def display_title(self) -> str:
        """Title for display (prefers English, falls back to Arabic)."""
        return self.title or self.title_ar or self.imdb_id

    @classmethod
    def from_imdb_suggestion(cls, entry: object) -> SearchResult | None:
        """Parse a raw IMDb suggestion JSON entry into a SearchResult."""
        if not isinstance(entry, dict):
            return None
        media_type = _classify_media(entry)
        if media_type is None:
            return None

        imdb_id = entry.get("id")
        title = entry.get("l")
        if not isinstance(imdb_id, str) or not imdb_id.strip():
            return None
        if not isinstance(title, str) or not title.strip():
            return None

        year = entry.get("y") or entry.get("tl")
        try:
            year = int(year) if year else None
        except (TypeError, ValueError):
            year = None

        image = ""
        image_info = entry.get("i")
        if isinstance(image_info, dict):
            image = image_info.get("imageUrl")
            if not isinstance(image, str):
                image = ""

        cast = entry.get("s")
        if not isinstance(cast, str):
            cast = ""

        try:
            return cls(
                imdb_id=imdb_id.strip(),
                title=title.strip(),
                year=year,
                media_type=media_type,
                cast=cast,
                image_url=image,
                thumbnail=image,
            )
        except ValueError:
            return None


class AnimeResult(SearchResult):
    """Detailed anime/movie result with rich metadata.

    Inherits all fields from SearchResult. Used for detailed views
    where full metadata (synopsis, genres, studio, etc.) is available.
    """

    pass


def _classify_media(entry: dict) -> MediaType | None:
    """Map IMDb suggestion q/qid fields to a MediaType, or None to skip."""
    q = entry.get("q") if isinstance(entry.get("q"), str) else ""
    qid = entry.get("qid") if isinstance(entry.get("qid"), str) else ""
    q = q.lower()
    qid = qid.lower()
    raw = f"{q} {qid}"

    movies = {"feature", "movie", "film", "short", "video"}
    tv = {"tv series", "tvseries", "tv", "series", "miniseries"}
    skip = {"tv episode", "video game", "podcast", "person", "title"}

    if any(k in raw for k in skip):
        return None
    if q in movies or qid in movies:
        return MediaType.MOVIE
    if q in tv or qid in tv:
        return MediaType.TV

    # Aliases found in the wild
    if "tv" in raw or "series" in raw:
        return MediaType.TV
    if "movie" in raw or "video" in raw:
        return MediaType.MOVIE
    return None


@dataclass
class Episode:
    """An episode with rich metadata."""

    number: str
    type: str = "Episode"
    display_num: int = 1
    season: int = 1
    title: str = ""  # Arabic/English episode title
    duration: str = ""  # e.g. "23:44"
    thumbnail: str = ""
    is_last: bool = False
    url: str = ""
    servers: list[dict[str, Any]] = field(default_factory=list)
    anime_id: str = ""

    def __post_init__(self):
        # Ensure numeric fields are ints (providers return strings).
        try:
            self.display_num = int(self.display_num)
        except (TypeError, ValueError):
            self.display_num = 1
        try:
            self.season = int(self.season)
        except (TypeError, ValueError):
            self.season = 1
        if self.season < 1:
            self.season = 1


@dataclass
class QualityOption:
    """A stream quality option with direct URL and metadata."""

    name: str  # e.g. "FHD • 1080p (Full HD)"
    server_key: str = "1080p"  # e.g. "1080p", "720p", "480p"
    style: str = "info"  # UI style: info, warning, danger, success
    direct_url: str = ""
    res: str = ""
    premium: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    audio_lang: str = ""  # mpv --alang preference, e.g. "ara,ar"
    ext: str = "mp4"  # container extension for downloads

    @property
    def url(self) -> str:
        return self.direct_url

    @url.setter
    def url(self, val: str):
        self.direct_url = val

    @property
    def resolution(self) -> str:
        return self.res or self.server_key

    @property
    def server(self) -> str:
        return self.name


class SubtitleTrack(BaseModel):
    """A subtitle track offered by the provider or OpenSubtitles."""

    lang: str
    code: str = ""
    url: str = ""

    @classmethod
    def from_api(cls, entry: dict) -> SubtitleTrack | None:
        url = entry.get("url") or entry.get("link") or ""
        if not url:
            return None
        return cls(
            lang=entry.get("lang") or entry.get("label") or url,
            code=entry.get("code") or "",
            url=url,
        )

    @property
    def label(self) -> str:
        return self.lang or (self.code or "subtitles")


class StreamInfo(BaseModel):
    """A resolved playable stream (backward compatible)."""

    url: str
    provider: str
    headers: dict[str, str] = Field(default_factory=dict)
    referer: str = ""
    title: str = ""
    quality_choices: list[str] = Field(default_factory=list)
    subtitles: list[SubtitleTrack] = Field(default_factory=list)
    original_url: str = ""
    local_playback: bool = False

    model_config = {"arbitrary_types_allowed": True, "extra": "allow"}

    def playback_url(self) -> str:
        return self.url

    def cleanup(self) -> None:
        session = getattr(self, "_hls_session", None)
        if session is not None and hasattr(session, "cleanup"):
            try:
                session.cleanup()
            finally:
                try:
                    object.__setattr__(self, "_hls_session", None)
                except Exception:
                    self._hls_session = None  # type: ignore[attr-defined]

    def get_headers(self) -> dict[str, str]:
        """Build final headers, injecting referer when present."""
        headers = dict(self.headers)
        if self.referer and "Referer" not in headers:
            headers["Referer"] = self.referer
        return headers
