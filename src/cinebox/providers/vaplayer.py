"""Shared vaplayer/vidsrc WASM decryption and HLS token handling."""

from __future__ import annotations

import base64
import json
import re
import tempfile
import threading
from dataclasses import dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx

from ..utils import ProviderError, new_http_client

_WASM_IMPORTS: dict = {}
_WASM_LOCK = threading.Lock()
_WASM_MODULES: dict[str, object] = {}


class StreamDecryptError(ProviderError):
    pass


class _QuietHlsHandler(SimpleHTTPRequestHandler):
    """Serve rewritten playlists from one temp dir without TUI-spamming logs."""

    def log_message(self, fmt: str, *args: object) -> None:
        return


@dataclass
class HlsSession:
    """Loopback HTTP server for rewritten HLS playlists.

    Players and yt-dlp only accept HTTP(S) URLs. The playlist files are
    generated locally so tokenized variant/segment URLs survive playback;
    serving them over 127.0.0.1 keeps that contract without weakening URL
    validation for provider-supplied streams.
    """

    tempdir: str
    master_path: Path
    base_url: str = ""
    server: ThreadingHTTPServer | None = field(default=None, repr=False, compare=False)
    thread: threading.Thread | None = field(default=None, repr=False, compare=False)

    @property
    def playback_url(self) -> str:
        return f"{self.base_url}/{self.master_path.name}"

    def cleanup(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2.0)
        try:
            for child in Path(self.tempdir).glob("*"):
                if child.is_file():
                    child.unlink(missing_ok=True)
            Path(self.tempdir).rmdir()
        except OSError:
            pass


def _wasmtime():
    try:
        import wasmtime  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise StreamDecryptError(
            "WASM decryption requires the 'wasmtime' package. "
            "Install cinebox dependencies with uv sync or uv tool install --upgrade cinebox."
        ) from e
    return wasmtime


def _require_https_url(url: str, label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise StreamDecryptError(f"Refusing non-HTTPS {label}: {url[:120]!r}")
    return url


def fetch_text(url: str, headers: dict[str, str] | None = None, timeout: float = 20.0) -> str:
    url = _require_https_url(url, "URL")
    with new_http_client(timeout=timeout, headers=headers) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.text


def fetch_json(url: str, headers: dict[str, str] | None = None, timeout: float = 20.0) -> dict:
    text = fetch_text(url, headers=headers, timeout=timeout)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        preview = text[:120].replace("\n", " ")
        raise StreamDecryptError(f"Expected JSON from stream endpoint, got: {preview!r}") from e
    if not isinstance(data, dict):
        raise StreamDecryptError("Stream endpoint returned non-object JSON.")
    return data


def parse_window_json(text: str, var_name: str) -> dict:
    patterns = [
        rf"window\.{re.escape(var_name)}\s*=\s*(\{{.*?\}})\s*;",
        rf"(?:var|let|const)\s+{re.escape(var_name)}\s*=\s*(\{{.*?\}})\s*;",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if not match:
            continue
        raw = match.group(1).replace("\\u0026", "&")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise StreamDecryptError(f"Could not parse {var_name} config from player page.")


def decrypt_stream_urls(payload: dict, headers: dict[str, str] | None = None) -> list[str]:
    data = payload.get("data") or {}
    stream_urls = data.get("stream_urls")
    if isinstance(stream_urls, list):
        return [u for u in stream_urls if isinstance(u, str) and u]
    if isinstance(stream_urls, str) and stream_urls:
        decrypted = _decrypt_encrypted_string(stream_urls, payload, headers=headers)
        urls = [line.strip() for line in decrypted.splitlines() if line.strip()]
        if not urls:
            raise StreamDecryptError("Decrypted stream_urls were empty.")
        return urls
    return []


def _decrypt_encrypted_string(
    enc_b64: str, payload: dict, headers: dict[str, str] | None = None
) -> str:
    meta = payload.get("va") or payload.get("vp") or payload.get("vs")
    if not isinstance(meta, dict):
        raise StreamDecryptError("Encrypted stream_urls missing WASM metadata.")
    module = _load_wasm_module(meta, headers=headers)
    try:
        ciphertext = base64.b64decode(enc_b64, validate=True)
    except Exception as e:  # noqa: BLE001
        raise StreamDecryptError("Encrypted stream_urls were not valid base64.") from e
    if len(ciphertext) > 256_000:
        raise StreamDecryptError("Encrypted stream_urls payload too large.")

    wasmtime = _wasmtime()
    store = wasmtime.Store(module.engine)
    instance = wasmtime.Instance(store, module, [])
    exports = instance.exports(store)
    alloc = exports["alloc"]
    decrypt = exports["decrypt"]
    memory = exports["memory"]

    ptr = int(alloc(store, len(ciphertext)))
    mem_len = int(memory.data_len(store))
    if ptr < 0 or ptr + len(ciphertext) + 64 > mem_len:
        raise StreamDecryptError("WASM memory allocation out of bounds.")
    memory.write(store, ciphertext, ptr)
    out_len = int(decrypt(store, ptr, len(ciphertext)))
    if out_len <= 0 or ptr + 12 + out_len > mem_len:
        raise StreamDecryptError("WASM decryption returned invalid length.")
    plaintext = bytes(memory.read(store, ptr + 12, ptr + 12 + out_len))
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as e:
        raise StreamDecryptError("Decrypted stream_urls were not UTF-8.") from e


def _load_wasm_module(meta: dict, headers: dict[str, str] | None = None):
    wasmtime = _wasmtime()
    wasm_url = meta.get("wasm_url")
    wasm_b64 = meta.get("wasm")
    key = str(wasm_url) if wasm_url else f"b64:{hash(wasm_b64)}"
    with _WASM_LOCK:
        cached = _WASM_MODULES.get(key)
        if cached is not None:
            return cached
        if wasm_url:
            wasm_bytes = _fetch_wasm(str(wasm_url), headers=headers)
        elif isinstance(wasm_b64, str) and wasm_b64:
            wasm_bytes = base64.b64decode(wasm_b64)
        else:
            raise StreamDecryptError("WASM metadata missing wasm_url/wasm.")
        if len(wasm_bytes) > 2_000_000:
            raise StreamDecryptError("Refusing oversized WASM module.")
        engine = wasmtime.Engine()
        module = wasmtime.Module(engine, wasm_bytes)
        module.engine = engine  # type: ignore[attr-defined]
        _WASM_MODULES[key] = module
        return module


def _fetch_wasm(url: str, headers: dict[str, str] | None = None) -> bytes:
    url = _require_https_url(url, "WASM URL")
    req_headers = dict(headers or {})
    with new_http_client(timeout=20.0, headers=req_headers) as client:
        resp = client.get(url)
        resp.raise_for_status()
        content = resp.content
    if not content.startswith(b"\0asm"):
        raise StreamDecryptError("Downloaded WASM module has invalid header.")
    return content


def fetch_stream_token(origin: str, api_token: str, headers: dict[str, str] | None = None) -> str:
    if not api_token:
        return ""
    origin = _require_https_url(origin.rstrip("/"), "stream origin")
    url = f"{origin}/generate.php?api_token={api_token}"
    text = fetch_text(url, headers=headers, timeout=15.0).strip().strip('"')
    if not text:
        return ""
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return ""
        if isinstance(data, dict):
            for key in ("token", "data", "string", "result"):
                val = data.get(key)
                if isinstance(val, str) and val:
                    return val
        return ""
    return text


def _with_token(url: str, token: str) -> str:
    parsed = urlparse(url)
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k not in {"token", "cast_token"}
    ]
    query.append(("token", token))
    return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))


def _is_m3u8(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(".m3u8")


def prepare_hls_url(
    stream_url: str, token: str, headers: dict[str, str] | None = None
) -> tuple[str, HlsSession | None]:
    url = _require_https_url(stream_url, "stream URL")
    if not token:
        return url, None

    tempdir = tempfile.mkdtemp(prefix="cinebox-hls-")
    root = Path(tempdir)
    client = new_http_client(timeout=20.0, headers=headers)
    cache: dict[str, Path] = {}
    session: HlsSession | None = None

    try:
        probe = client.get(_with_token(url, token))
        probe.raise_for_status()
        content_type = probe.headers.get("content-type", "").lower()
        body = probe.text
        is_playlist = "#EXTM3U" in body or "mpegurl" in content_type or _is_m3u8(url)
        if not is_playlist:
            try:
                root.rmdir()
            except OSError:
                pass
            return _with_token(url, token), None

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(_QuietHlsHandler, directory=str(root))
        )
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.2},
            daemon=True,
        )
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        session = HlsSession(
            tempdir=tempdir,
            master_path=root / "p0.m3u8",
            base_url=base_url,
            server=server,
            thread=thread,
        )
        master_path = _rewrite_m3u8_from_text(url, body, token, client, root, cache, base_url)
        session.master_path = master_path
        return session.playback_url, session
    except Exception:
        if session is not None:
            session.cleanup()
        else:
            try:
                root.rmdir()
            except OSError:
                pass
        raise
    finally:
        client.close()


def _rewrite_m3u8(
    url: str,
    token: str,
    client: httpx.Client,
    root: Path,
    cache: dict[str, Path],
    base_url: str,
) -> Path:
    cached = cache.get(url)
    if cached is not None:
        return cached
    resp = client.get(_with_token(url, token))
    resp.raise_for_status()
    return _rewrite_m3u8_from_text(url, resp.text, token, client, root, cache, base_url)


def _local_playlist_url(base_url: str, path: Path) -> str:
    return f"{base_url}/{path.name}"


def _rewrite_m3u8_from_text(
    url: str,
    text: str,
    token: str,
    client: httpx.Client,
    root: Path,
    cache: dict[str, Path],
    base_url: str,
) -> Path:
    cached = cache.get(url)
    if cached is not None:
        return cached
    if "#EXTM3U" not in text:
        raise StreamDecryptError("Expected HLS playlist, got non-m3u8 response.")

    name = f"p{len(cache)}.m3u8"
    out = root / name
    cache[url] = out

    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if 'URI="' in line:

                def repl(match: re.Match[str]) -> str:
                    child_url = urljoin(url, match.group(1))
                    if _should_rewrite_playlist(child_url):
                        child = _rewrite_m3u8(child_url, token, client, root, cache, base_url)
                        return f'URI="{_local_playlist_url(base_url, child)}"'
                    return f'URI="{_with_token(child_url, token)}"'

                line = re.sub(r'URI="([^"]+)"', repl, line)
            lines.append(line)
            continue

        child_url = urljoin(url, line)
        if _should_rewrite_playlist(child_url):
            child = _rewrite_m3u8(child_url, token, client, root, cache, base_url)
            lines.append(_local_playlist_url(base_url, child))
        else:
            lines.append(_with_token(child_url, token))

    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _should_rewrite_playlist(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(".m3u8") or "/pl/" in path


def cleanup_hls_session(stream) -> None:
    session = getattr(stream, "_hls_session", None)
    if session is not None:
        session.cleanup()
        try:
            stream._hls_session = None
        except Exception:
            pass
