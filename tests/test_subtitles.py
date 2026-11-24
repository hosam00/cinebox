"""Unit tests for subtitle tracks, download, and the YIFYS/SubSource fallback."""

import gzip
import io
import zipfile
from contextlib import contextmanager

import cinebox.subtitles as subs
from cinebox.models import MediaType, SubtitleTrack
from cinebox.subtitles import download_subtitle, pick_track


class TestFromApi:
    def test_valid_entry(self):
        track = SubtitleTrack.from_api(
            {"lang": "English - eng", "code": "en", "url": "https://vidapi.cloud/x/eng.srt"}
        )
        assert track is not None
        assert track.code == "en"
        assert track.url.endswith(".srt")
        assert track.label == "English - eng"

    def test_missing_url_returns_none(self):
        assert SubtitleTrack.from_api({"lang": "X"}) is None

    def test_dict_support_in_download(self):
        parsed = SubtitleTrack.from_api({"url": "https://x/y.ar.srt", "lang": "ar"})
        assert parsed is not None and parsed.code == ""


class TestPickTrack:
    def _tracks(self):
        return [
            SubtitleTrack(lang="English - eng", code="en", url="en.srt"),
            SubtitleTrack(lang="العربية - ara", code="ar", url="ar.srt"),
        ]

    def test_code_match(self):
        assert pick_track(self._tracks(), "ar").code == "ar"
        assert pick_track(self._tracks(), "en").code == "en"

    def test_language_substring_match(self):
        tracks = [
            SubtitleTrack(lang="Brazilian Portuguese - por", code="pt", url="pt.srt"),
            SubtitleTrack(lang="English - eng", code="en", url="en.srt"),
        ]
        assert pick_track(tracks, "portuguese").code == "pt"
        # no code or label match -> fall back to first track
        assert pick_track(tracks, "spanish").code == "pt"

    def test_empty_language_returns_first(self):
        assert pick_track(self._tracks(), "").code == "en"

    def test_no_tracks(self):
        assert pick_track([], "en") is None

    def test_unsupported_lang_falls_back_to_first(self):
        assert pick_track(self._tracks(), "zz").code == "en"


class TestDownloadSubtitle:
    def test_writes_srt(self, tmp_path, monkeypatch):
        class Resp:
            def raise_for_status(self):
                pass

        class Client:
            def get(self, url):
                assert url == "https://vidapi.cloud/x/eng.srt"
                resp = Resp()
                resp.content = b"WEBVTT\n\n1\n00:00:01 --> 00:00:03\nHello\n"
                return resp

        order = []

        @contextmanager
        def fake_client(**kwargs):
            order.append(("open", kwargs))
            yield Client()
            order.append(("close", kwargs))

        monkeypatch.setattr(subs, "new_http_client", fake_client)
        track = SubtitleTrack(lang="English - eng", code="en", url="https://vidapi.cloud/x/eng.srt")
        path = download_subtitle(track, tmp_path)
        assert path == tmp_path / "en.srt"
        assert b"WEBVTT" in path.read_bytes()
        assert order[0][0] == "open"

    def test_skips_bad_url(self, tmp_path, monkeypatch):
        class Resp:
            def raise_for_status(self):
                raise ConnectionError("nope")

        class Client:
            def get(self, url):
                return Resp()

        @contextmanager
        def fake_client(**kwargs):
            yield Client()

        monkeypatch.setattr(subs, "new_http_client", fake_client)
        track = SubtitleTrack(lang="x", code="en", url="https://bad/x.en.srt")
        assert download_subtitle(track, tmp_path) is None

    def test_accepts_plain_dict(self, tmp_path, monkeypatch):
        class Resp:
            content = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n"

            def raise_for_status(self):
                pass

        class Client:
            def get(self, url):
                return Resp()

        @contextmanager
        def fake_client(**kwargs):
            yield Client()

        monkeypatch.setattr(subs, "new_http_client", fake_client)
        path = download_subtitle({"url": "https://x/sub.ar.srt", "lang": "ar"}, tmp_path)
        assert path is not None
        assert path.suffix == ".srt"


class TestDecodeSubtitle:
    def test_plain_srt_passes(self):
        srt = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n"
        assert subs._decode_subtitle(srt) == srt

    def test_gzip_payload_decoded(self):
        srt = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n"
        assert subs._decode_subtitle(gzip.compress(srt)) == srt

    def test_zip_extracts_srt(self):
        srt = b"1\n00:00:01,000 --> 00:00:03,000\nMerhaba\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("movie.ar.srt", srt)
        assert subs._decode_subtitle(buf.getvalue()) == srt

    def test_zip_picks_largest_subtitle(self):
        small = b"1\n00:00:01,000 --> 00:00:03,000\nHi\n"
        big = b"1\n00:00:01,000 --> 00:00:03,000\nLonger dialog line here\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a.srt", small)
            zf.writestr("b.srt", big)
        out = subs._decode_subtitle(buf.getvalue())
        assert out == big

    def test_rejects_html_page(self):
        assert subs._decode_subtitle(b"<html><body>captcha</body></html>") is None

    def test_rejects_non_subtitle_bytes(self):
        assert subs._decode_subtitle(b"just some random text") is None

    def test_cp1256_arabic_normalized_to_utf8(self):
        srt = "1\n00:00:01,000 --> 00:00:03,000\nالترجمة من المشاهد\n".encode("cp1256")
        out = subs._decode_subtitle(srt, code="ar")
        assert out is not None
        out.decode("utf-8")  # must now be valid UTF-8
        assert "الترجمة" in out.decode("utf-8")


class TestProviderAttachesSubtitles:
    def test_resolve_parses_default_subs(self, monkeypatch):
        import cinebox.providers.imdb_su as mod

        monkeypatch.setattr(
            mod, "_va_src", lambda *a, **k: "https://player.example/embed/movie/tt0120616?va=x"
        )
        monkeypatch.setattr(
            mod,
            "_player_config",
            lambda *a, **k: {
                "streamDataApiUrl": "https://s/api.php",
                "apiToken": "t",
            },
        )
        monkeypatch.setattr(
            mod,
            "fetch_json",
            lambda *a, **k: {
                "status_code": "200",
                "default_subs": [{"lang": "English - eng", "code": "en", "url": "https://v/e.srt"}],
                "data": {"title": "The Mummy", "stream_urls": "enc", "imdb_id": "tt0120616"},
            },
        )
        monkeypatch.setattr(
            mod, "decrypt_stream_urls", lambda *a, **k: ["https://cd/hls/master.m3u8"]
        )
        monkeypatch.setattr(mod, "fetch_stream_token", lambda *a, **k: "")
        monkeypatch.setattr(mod, "prepare_hls_url", lambda url, token, headers=None: (url, None))
        monkeypatch.setattr(mod, "_quality_variants", lambda url, headers: [])

        stream = mod.ImdbSuProvider().resolve("tt0120616", MediaType.MOVIE)
        assert len(stream.subtitles) == 1
        assert stream.subtitles[0].lang == "English - eng"
        assert stream.subtitles[0].url == "https://v/e.srt"

    def test_resolve_without_subs(self, monkeypatch):
        import cinebox.providers.imdb_su as mod

        monkeypatch.setattr(
            mod, "_va_src", lambda *a, **k: "https://player.example/embed/movie/tt0000001?va=x"
        )
        monkeypatch.setattr(
            mod,
            "_player_config",
            lambda *a, **k: {
                "streamDataApiUrl": "https://s/api.php",
                "apiToken": "t",
            },
        )
        monkeypatch.setattr(
            mod,
            "fetch_json",
            lambda *a, **k: {
                "status_code": "200",
                "default_subs": [],
                "data": {"title": "X", "stream_urls": "enc", "imdb_id": "tt0000001"},
            },
        )
        monkeypatch.setattr(
            mod, "decrypt_stream_urls", lambda *a, **k: ["https://cd/hls/master.m3u8"]
        )
        monkeypatch.setattr(mod, "fetch_stream_token", lambda *a, **k: "")
        monkeypatch.setattr(mod, "prepare_hls_url", lambda url, token, headers=None: (url, None))
        monkeypatch.setattr(mod, "_quality_variants", lambda url, headers: [])

        stream = mod.ImdbSuProvider().resolve("tt0000001", MediaType.MOVIE)
        assert stream.subtitles == []
