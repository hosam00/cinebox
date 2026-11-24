"""Tests for provider auto-discovery, keyword search, and merged search."""

from __future__ import annotations

from pathlib import Path

import pytest

from cinebox.models import MediaType, SearchResult, StreamInfo
from cinebox.providers import (
    ImdbSuProvider,
    ProviderRegistry,
    ResolutionError,
    VidSrcProvider,
    build_providers,
    build_registry,
    iter_provider_classes,
)
from cinebox.providers.base import BaseProvider
from cinebox.providers.discovery import _import_module
from cinebox.providers.keyword import KeywordProvider
from cinebox.search import search_all


class FakeKeywordProvider(KeywordProvider):
    """Deterministic keyword provider used across the keyword tests."""

    name = "testkw"
    priority = 5
    scheme = "testkw"

    def resolve(self, imdb_id, media_type, season=None, episode=None) -> StreamInfo:
        return StreamInfo(url="https://example.com/stream", provider=self.name)

    def search(self, query, media_type=None) -> list[SearchResult]:
        return [
            SearchResult(
                imdb_id=self.synthetic_id("42"),
                title="Keyword Hit",
                media_type=MediaType.MOVIE,
            ),
            SearchResult(
                imdb_id="tt1111111",
                title="IMDb Lookalike",
                media_type=MediaType.MOVIE,
            ),
        ]


class DuplicateKeywordProvider(KeywordProvider):
    name = "testdup"
    priority = 6
    scheme = "testdup"

    def resolve(self, imdb_id, media_type, season=None, episode=None) -> StreamInfo:
        return StreamInfo(url="https://example.com/dup", provider=self.name)

    def search(self, query, media_type=None) -> list[SearchResult]:
        return [
            SearchResult(
                imdb_id="tt1111111",
                title="Duplicated ID",
                media_type=MediaType.MOVIE,
            ),
            SearchResult(
                imdb_id="tt9999999",
                title="Only From Dup",
                media_type=MediaType.MOVIE,
            ),
        ]


class _ExplodingProvider(BaseProvider):
    name = "boom"

    def __init__(self) -> None:
        raise RuntimeError("constructor failure")

    def resolve(self, imdb_id, media_type, season=None, episode=None) -> StreamInfo:
        raise NotImplementedError


# -- auto-discovery ---------------------------------------------------------


def test_discovery_finds_all_concrete_providers() -> None:
    names = [c.name for c in iter_provider_classes()]
    assert sorted(names) == ["imdb_su", "multiembed", "vidsrc"]


def test_discovery_orders_by_priority() -> None:
    classes = iter_provider_classes()
    assert [c.name for c in classes] == ["imdb_su", "vidsrc", "multiembed"]
    priorities = [c.priority for c in classes]
    assert priorities == sorted(priorities)


def test_build_registry_instantiates_in_priority_order() -> None:
    registry = build_registry()
    assert registry.names() == ["imdb_su", "vidsrc"]

    types = {p.__class__ for p in registry.providers}
    assert types == {ImdbSuProvider, VidSrcProvider}


def test_discovery_skips_broken_module(monkeypatch) -> None:
    real_import = _import_module

    def flaky(name: str):
        if name == "vidsrc":
            return None
        return real_import(name)

    monkeypatch.setattr("cinebox.providers.discovery._import_module", flaky)
    names = [c.name for c in iter_provider_classes()]
    assert "vidsrc" not in names
    assert "imdb_su" in names and "multiembed" in names


def test_build_providers_skips_constructor_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        "cinebox.providers.discovery.iter_provider_classes",
        lambda: [_ExplodingProvider],
    )
    providers = build_providers()
    assert providers == []


# -- ResolutionError --------------------------------------------------------


def test_resolution_error_carries_errors() -> None:
    err = ResolutionError(["imdb_su: down", "vidsrc: encrypted"])
    assert err.errors == ["imdb_su: down", "vidsrc: encrypted"]
    assert "imdb_su: down" in str(err)


def test_registry_resolve_collects_all_errors() -> None:
    class AlwaysFails(BaseProvider):
        name = "fails"

        def resolve(self, imdb_id, media_type, season=None, episode=None) -> StreamInfo:
            raise RuntimeError("kaput")

    registry = ProviderRegistry([AlwaysFails(), AlwaysFails()])
    with pytest.raises(ResolutionError) as exc_info:
        registry.resolve("tt0000001", MediaType.MOVIE)
    assert exc_info.value.errors == ["fails: kaput", "fails: kaput"]


# -- KeywordProvider --------------------------------------------------------


def test_synthetic_id_round_trip() -> None:
    provider = FakeKeywordProvider()
    assert provider.synthetic_id("12345") == "testkw:12345"
    assert provider.ref_from_id("testkw:12345") == "12345"


def test_ref_from_id_rejects_foreign_and_imdb() -> None:
    provider = FakeKeywordProvider()
    assert provider.ref_from_id("tt0133093") is None
    assert provider.ref_from_id("otherkw:9") is None


def test_registry_keyword_providers_only_lists_searchable() -> None:
    registry = ProviderRegistry([ImdbSuProvider(), FakeKeywordProvider()])
    names = [p.name for p in registry.keyword_providers()]
    assert names == ["testkw"]


def test_registry_search_merges_and_dedupes() -> None:
    registry = ProviderRegistry([FakeKeywordProvider(), DuplicateKeywordProvider()])
    results = registry.search("inception", MediaType.MOVIE)
    ids = [r.imdb_id for r in results]
    assert ids[0] == "testkw:42"
    assert set(ids) == {"testkw:42", "tt1111111", "tt9999999"}
    assert len(ids) == len(set(ids))
    assert "tt9999999" in ids  # unique to the second provider
    assert "tt1111111" in ids  # shared ID appears only once


def test_registry_search_skips_failing_provider() -> None:
    class BrokenKeyword(KeywordProvider):
        name = "brokenkw"
        scheme = "brokenkw"

        def resolve(self, imdb_id, media_type, season=None, episode=None) -> StreamInfo:
            raise NotImplementedError

        def search(self, query, media_type=None) -> list[SearchResult]:
            raise RuntimeError("endpoint down")

    registry = ProviderRegistry([FakeKeywordProvider(), BrokenKeyword()])
    results = registry.search("inception")
    assert [r.imdb_id for r in results] == ["testkw:42", "tt1111111"]


# -- merged search_all ------------------------------------------------------


def test_search_all_imdb_first_then_keyword(monkeypatch) -> None:
    import importlib

    search_mod = importlib.import_module("cinebox.search")

    def fake_search(query, media_type=None) -> list[SearchResult]:
        return [
            SearchResult(
                imdb_id="tt0000001",
                title="IMDb Result",
                media_type=MediaType.MOVIE,
            )
        ]

    monkeypatch.setattr(search_mod, "search", fake_search)
    registry = ProviderRegistry([FakeKeywordProvider()])
    results = search_all("inception", MediaType.MOVIE, registry)
    ids = [r.imdb_id for r in results]
    assert ids == ["tt0000001", "testkw:42", "tt1111111"]


def test_search_all_without_registry_is_imdb_only(monkeypatch) -> None:
    import importlib

    search_mod = importlib.import_module("cinebox.search")

    def fake_search(query, media_type=None) -> list[SearchResult]:
        return [
            SearchResult(
                imdb_id="tt0000001",
                title="IMDb Result",
                media_type=MediaType.MOVIE,
            )
        ]

    monkeypatch.setattr(search_mod, "search", fake_search)
    results = search_all("inception")
    assert [r.imdb_id for r in results] == ["tt0000001"]


# -- synthetic id validation -------------------------------------------------


def test_search_result_accepts_synthetic_id() -> None:
    result = SearchResult(
        imdb_id="stardima:12345",
        title="Platform Hit",
        media_type=MediaType.MOVIE,
    )
    assert result.imdb_id == "stardima:12345"


def test_search_result_rejects_unscoped_garbage() -> None:
    with pytest.raises(ValueError):
        SearchResult(imdb_id="garbage", title="x", media_type=MediaType.MOVIE)


def test_prepared_hls_serves_http_playlist_with_tokenized_children(monkeypatch) -> None:
    from urllib.parse import urlparse

    import httpx

    from cinebox.providers import vaplayer

    bodies = {
        "master": "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttps://cdn.example/pl/variant\n",
        "variant": "#EXTM3U\nhttps://cdn.example/seg/seg1.ts\n",
    }

    class FakeResponse:
        def __init__(self, text: str) -> None:
            self.text = text
            self.headers = {"content-type": "application/vnd.apple.mpegurl"}

        def raise_for_status(self) -> None:
            return

    class FakeClient:
        def __init__(self) -> None:
            self.closed = False

        def get(self, url: str) -> FakeResponse:
            parsed = urlparse(url)
            name = parsed.path.rsplit("/", 1)[-1]
            assert parsed.query == "token=jwt"
            if name in bodies:
                return FakeResponse(bodies[name])
            return FakeResponse("segment")

        def close(self) -> None:
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(vaplayer, "new_http_client", lambda *a, **k: client)

    url, session = vaplayer.prepare_hls_url(
        "https://cdn.example/pl/master", "jwt", headers={"Referer": "https://player.example/"}
    )
    assert session is not None
    assert url == session.playback_url
    assert url.startswith("http://127.0.0.1:")

    master = httpx.get(url, timeout=10.0)
    assert "#EXTM3U" in master.text
    child_url = next(line for line in master.text.splitlines() if line and not line.startswith("#"))
    assert child_url.startswith("http://127.0.0.1:")

    variant = httpx.get(child_url, timeout=10.0)
    assert "token=jwt" in variant.text
    assert "file://" not in variant.text

    session.cleanup()
    assert client.closed
    assert not Path(session.tempdir).exists()


def test_imdb_su_resolve_uses_va_src_and_decrypt(monkeypatch) -> None:
    from cinebox.providers import imdb_su

    monkeypatch.setattr(
        imdb_su, "_va_src", lambda *a, **k: "https://player.example/embed/movie/tt0133093?va=x"
    )
    monkeypatch.setattr(
        imdb_su,
        "_player_config",
        lambda *a, **k: {
            "streamDataApiUrl": "https://streamdata.example/api.php",
            "apiToken": "tok",
        },
    )
    monkeypatch.setattr(
        imdb_su,
        "fetch_json",
        lambda url, headers=None, timeout=20.0: {
            "status_code": "200",
            "data": {"title": "The Matrix", "stream_urls": "enc"},
        },
    )
    monkeypatch.setattr(
        imdb_su, "decrypt_stream_urls", lambda payload, headers=None: ["https://cdn.example/pl/abc"]
    )
    monkeypatch.setattr(imdb_su, "fetch_stream_token", lambda *a, **k: "jwt")
    monkeypatch.setattr(
        imdb_su,
        "prepare_hls_url",
        lambda url, token, headers=None: (
            "http://127.0.0.1:12345/p0.m3u8",
            None,
        ),
    )
    monkeypatch.setattr(imdb_su, "_quality_variants", lambda *a, **k: ["1920x1080 (5.0 Mbps)"])

    stream = imdb_su.ImdbSuProvider().resolve("tt0133093", MediaType.MOVIE)
    assert stream.url == "http://127.0.0.1:12345/p0.m3u8"
    assert stream.original_url == "https://cdn.example/pl/abc"
    assert stream.provider == "imdb_su"


def test_imdb_su_rejects_mismatched_season(monkeypatch) -> None:
    from cinebox.providers import imdb_su

    monkeypatch.setattr(
        imdb_su, "_va_src", lambda *a, **k: "https://player.example/embed/tv/tt0903747/1/1?va=x"
    )
    monkeypatch.setattr(
        imdb_su,
        "_player_config",
        lambda *a, **k: {
            "streamDataApiUrl": "https://s/api.php",
            "apiToken": "t",
        },
    )
    monkeypatch.setattr(
        imdb_su,
        "fetch_json",
        lambda *a, **k: {
            "status_code": "200",
            "data": {"season": "2", "episode": "1", "stream_urls": "enc"},
        },
    )
    monkeypatch.setattr(imdb_su, "decrypt_stream_urls", lambda *a, **k: ["https://cdn/x.m3u8"])
    with pytest.raises(imdb_su.ImdbSuError, match="season 2"):
        imdb_su.ImdbSuProvider().resolve("tt0903747", MediaType.TV, season=1, episode=1)


def test_imdb_su_requires_season_and_episode_together() -> None:
    from cinebox.providers import imdb_su

    with pytest.raises(imdb_su.ImdbSuError, match="together"):
        imdb_su.ImdbSuProvider().resolve("tt0903747", MediaType.TV, season=1)
