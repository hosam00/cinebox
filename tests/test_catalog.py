"""Catalog browsing tests (Cinemeta mapping, pagination, caching)."""

from __future__ import annotations

import pytest

from cinebox import catalog
from cinebox.models import MediaType


@pytest.fixture(autouse=True)
def _clear_catalog_cache():
    catalog.clear_cache()
    yield
    catalog.clear_cache()


def _payload() -> dict:
    return {
        "metas": [
            {
                "imdb_id": "tt0000001",
                "name": "Alpha",
                "year": "2020",
                "type": "movie",
                "cast": ["One", "Two", "Three", "Four"],
                "genre": ["Action", "Drama"],
                "poster": "https://img/alpha.jpg",
                "imdbRating": "7.5",
                "description": "Alpha plot.",
            },
            {
                "id": "tt0000002",
                "name": "Beta",
                "releaseInfo": "2019–",
                "type": "series",
            },
            {
                "imdb_id": "tt0000001",
                "name": "Alpha duplicate",
                "type": "movie",
            },
            {"imdb_id": "not-an-imdb-id", "name": "Broken"},
            {"imdb_id": "tt0000003", "name": ""},
        ]
    }


def test_fetch_catalog_maps_metas(monkeypatch):
    urls: list[str] = []

    def fake_get_json(url: str) -> dict:
        urls.append(url)
        return _payload()

    monkeypatch.setattr(catalog, "_get_json", fake_get_json)

    results = catalog.fetch_catalog("popular", MediaType.MOVIE)

    assert [result.imdb_id for result in results] == ["tt0000001", "tt0000002"]
    first = results[0]
    assert first.title == "Alpha"
    assert first.year == 2020
    assert first.media_type is MediaType.MOVIE
    assert first.cast == "One, Two, Three"
    assert first.rating == "7.5"
    assert first.genres == "Action, Drama"
    assert first.synopsis == "Alpha plot."
    assert results[1].year == 2019
    assert urls == ["https://v3-cinemeta.strem.io/catalog/movie/top.json"]


def test_fetch_catalog_builds_genre_and_skip_url(monkeypatch):
    urls: list[str] = []
    monkeypatch.setattr(
        catalog,
        "_get_json",
        lambda url: urls.append(url) or {"metas": []},
    )

    catalog.fetch_catalog("genre", MediaType.TV, page=2, genre="Sci-Fi")

    assert urls == ["https://v3-cinemeta.strem.io/catalog/series/top/genre=Sci-Fi&skip=100.json"]


def test_fetch_catalog_rejects_unknown_kind(monkeypatch):
    monkeypatch.setattr(catalog, "_get_json", lambda url: {"metas": []})

    with pytest.raises(catalog.CatalogError, match="Unknown catalog"):
        catalog.fetch_catalog("studios", MediaType.MOVIE)


def test_fetch_catalog_rejects_missing_metas(monkeypatch):
    monkeypatch.setattr(catalog, "_get_json", lambda url: {})

    with pytest.raises(catalog.CatalogError, match="metas"):
        catalog.fetch_catalog("popular", MediaType.MOVIE)


def test_catalog_pages_are_cached(monkeypatch):
    calls = 0

    def fake_get_json(url: str) -> dict:
        nonlocal calls
        calls += 1
        return _payload()

    monkeypatch.setattr(catalog, "_get_json", fake_get_json)

    first = catalog.fetch_catalog("latest", MediaType.TV)
    second = catalog.fetch_catalog("latest", MediaType.TV)

    assert calls == 1
    assert [result.imdb_id for result in first] == [result.imdb_id for result in second]
    # Cached lists are copied so callers cannot mutate the cache.
    second.append(first[0])
    third = catalog.fetch_catalog("latest", MediaType.TV)
    assert len(third) == 2


def test_fetch_browse_interleaves_movies_and_series(monkeypatch):
    movie = catalog.SearchResult(imdb_id="tt0000010", title="Movie", media_type=MediaType.MOVIE)
    show = catalog.SearchResult(imdb_id="tt0000011", title="Show", media_type=MediaType.TV)
    calls: list[tuple] = []

    def fake_fetch(kind, media_type, page=0, genre=None):
        calls.append((kind, media_type, page, genre))
        return [movie] if media_type is MediaType.MOVIE else [show]

    monkeypatch.setattr(catalog, "fetch_catalog", fake_fetch)

    results = catalog.fetch_browse("popular", None, page=1, genre="Drama")

    assert [result.imdb_id for result in results] == ["tt0000010", "tt0000011"]
    assert calls == [
        ("popular", MediaType.MOVIE, 1, "Drama"),
        ("popular", MediaType.TV, 1, "Drama"),
    ]


def test_fetch_browse_honours_explicit_type(monkeypatch):
    monkeypatch.setattr(
        catalog,
        "fetch_catalog",
        lambda kind, media_type, page=0, genre=None: [
            catalog.SearchResult(
                imdb_id="tt0000020",
                title="Only",
                media_type=media_type,
            )
        ],
    )

    results = catalog.fetch_browse("movies", MediaType.MOVIE)

    assert [result.media_type for result in results] == [MediaType.MOVIE]
