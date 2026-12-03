"""Catalog browsing via Cinemeta (no API key required).

Cinemeta is Stremio's public IMDb catalog addon. It exposes the same IMDb
ids cinebox already uses for playback, so a catalog item can be resolved by
any provider without extra mapping.

Available catalogs:

* ``top``       — popular titles ("Popular")
* ``year``      — newest releases ("New")
* ``imdbRating``— featured titles ("Featured")

Each catalog supports ``genre`` and ``skip`` extras, which gives us genre
browsing and pagination. There is no studio or trending endpoint, so those
home-screen actions are intentionally not advertised.
"""

from __future__ import annotations

import time
from itertools import zip_longest
from typing import Any
from urllib.parse import quote

from .config import get
from .models import MediaType, SearchResult
from .utils import Log, new_http_client

BASE_URL = "https://v3-cinemeta.strem.io"
PAGE_SIZE = 50
CACHE_TTL_SECONDS = 30 * 60

# kind -> (Cinemeta catalog id, display label)
CATALOGS: dict[str, tuple[str, str]] = {
    "latest": ("year", "Latest"),
    "movies": ("top", "Movies"),
    "popular": ("top", "Popular"),
    "featured": ("imdbRating", "Featured"),
    "genre": ("top", "Genre"),
}

GENRES: list[str] = [
    "Action",
    "Adventure",
    "Animation",
    "Biography",
    "Comedy",
    "Crime",
    "Documentary",
    "Drama",
    "Family",
    "Fantasy",
    "History",
    "Horror",
    "Mystery",
    "Romance",
    "Sci-Fi",
    "Sport",
    "Thriller",
    "War",
    "Western",
    "Reality-TV",
    "Talk-Show",
    "Game-Show",
]


class CatalogError(Exception):
    """Raised when a catalog request fails or returns unusable data."""


_cache: dict[tuple[str, str, int, str | None], tuple[float, list[SearchResult]]] = {}


def _cache_enabled() -> bool:
    return bool(get("cache", "enabled", True))


def clear_cache() -> None:
    """Drop every cached catalog page (used by tests)."""
    _cache.clear()


def _catalog_type(media_type: MediaType) -> str:
    return "movie" if media_type == MediaType.MOVIE else "series"


def _catalog_id(kind: str) -> str:
    try:
        return CATALOGS[kind][0]
    except KeyError as e:
        raise CatalogError(f"Unknown catalog '{kind}'.") from e


def _catalog_url(
    kind: str,
    media_type: MediaType,
    page: int,
    genre: str | None,
) -> str:
    catalog_id = _catalog_id(kind)
    extras: list[str] = []
    if genre:
        extras.append(f"genre={quote(genre, safe='')}")
    if page > 0:
        extras.append(f"skip={page * PAGE_SIZE}")
    suffix = "/" + "&".join(extras) if extras else ""
    return f"{BASE_URL}/catalog/{_catalog_type(media_type)}/{catalog_id}{suffix}.json"


def _get_json(url: str) -> dict[str, Any]:
    try:
        with new_http_client(timeout=15.0) as client:
            response = client.get(url)
            response.raise_for_status()
            payload = response.json()
    except Exception as e:  # noqa: BLE001 - surface a single catalog error
        raise CatalogError(f"Catalog request failed: {e}") from e
    if not isinstance(payload, dict):
        raise CatalogError("Catalog returned an unexpected payload.")
    return payload


def _parse_year(raw: object) -> int | None:
    text = str(raw or "").strip()
    digits = text[:4]
    if len(digits) == 4 and digits.isdigit():
        return int(digits)
    return None


def _parse_meta(meta: object, media_type: MediaType) -> SearchResult | None:
    if not isinstance(meta, dict):
        return None
    imdb_id = meta.get("imdb_id") or meta.get("id")
    title = meta.get("name")
    if not isinstance(imdb_id, str) or not imdb_id.startswith("tt"):
        return None
    if not isinstance(title, str) or not title.strip():
        return None

    cast = meta.get("cast")
    cast_text = ", ".join(str(name) for name in cast[:3]) if isinstance(cast, list) else ""
    genres = meta.get("genre") or meta.get("genres")
    genre_text = ", ".join(str(name) for name in genres) if isinstance(genres, list) else ""
    poster = meta.get("poster") or meta.get("background") or ""

    try:
        return SearchResult(
            imdb_id=imdb_id,
            title=title.strip(),
            year=_parse_year(meta.get("year") or meta.get("releaseInfo")),
            media_type=media_type,
            cast=cast_text,
            image_url=str(poster) if poster else "",
            rating=str(meta.get("imdbRating") or "N/A"),
            synopsis=str(meta.get("description") or ""),
            genres=genre_text or "N/A",
        )
    except ValueError:
        return None


def fetch_catalog(
    kind: str,
    media_type: MediaType,
    page: int = 0,
    genre: str | None = None,
) -> list[SearchResult]:
    """Fetch one catalog page for a single media type."""
    page = max(0, int(page))
    key = (kind, media_type.value, page, genre)
    now = time.monotonic()
    if _cache_enabled():
        cached = _cache.get(key)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            return list(cached[1])

    url = _catalog_url(kind, media_type, page, genre)
    payload = _get_json(url)
    metas = payload.get("metas")
    if not isinstance(metas, list):
        raise CatalogError("Catalog payload has no 'metas' list.")

    results: list[SearchResult] = []
    seen: set[str] = set()
    for meta in metas:
        result = _parse_meta(meta, media_type)
        if result is None or result.imdb_id in seen:
            continue
        seen.add(result.imdb_id)
        results.append(result)

    if _cache_enabled():
        _cache[key] = (now, results)
    Log.debug(f"Catalog {kind} {media_type.value} page={page}: {len(results)} items")
    return list(results)


def fetch_browse(
    kind: str,
    media_type: MediaType | None = None,
    page: int = 0,
    genre: str | None = None,
) -> list[SearchResult]:
    """Fetch a catalog page, merging movies and series when no type is set."""
    if media_type is not None:
        return fetch_catalog(kind, media_type, page, genre)

    movies = fetch_catalog(kind, MediaType.MOVIE, page, genre)
    series = fetch_catalog(kind, MediaType.TV, page, genre)
    merged: list[SearchResult] = []
    seen: set[str] = set()
    for movie, show in zip_longest(movies, series):
        for item in (movie, show):
            if item is None or item.imdb_id in seen:
                continue
            seen.add(item.imdb_id)
            merged.append(item)
    return merged
