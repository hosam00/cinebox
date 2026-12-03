"""Shared helpers: http client, logging, retries, shell detection."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable
from typing import TypeVar
from urllib.parse import urlparse

import httpx

from .config import DEFAULT_HEADERS

T = TypeVar("T")


class CineError(Exception):
    """Base exception for cinebox."""


class SearchError(CineError):
    pass


class ProviderError(CineError):
    pass


class PlayerNotFoundError(CineError):
    pass


class Log:
    """Tiny leveled logger respecting --verbose."""

    verbose = False

    @staticmethod
    def info(msg: str) -> None:
        print(f"[INFO] {msg}")

    @staticmethod
    def warn(msg: str) -> None:
        print(f"[WARN] {msg}")

    @staticmethod
    def error(msg: str) -> None:
        print(f"[ERROR] {msg}")

    @staticmethod
    def debug(msg: str) -> None:
        if Log.verbose:
            print(f"[DEBUG] {msg}")


def new_http_client(
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> httpx.Client:
    """Build an httpx client with sane defaults."""
    merged = dict(DEFAULT_HEADERS)
    if headers:
        merged.update(headers)
    return httpx.Client(
        timeout=timeout,
        headers=merged,
        follow_redirects=follow_redirects,
    )


def retry(
    func: Callable[[], T],
    retries: int = 2,
    delay: float = 1.0,
    backoff: float = 2.0,
) -> T:
    """Retry a zero-arg callable with exponential backoff."""
    attempt = 0
    current_delay = delay
    while True:
        try:
            return func()
        except CineError:
            raise
        except Exception as e:
            attempt += 1
            if attempt > retries:
                raise e
            Log.debug(f"Retry {attempt}/{retries} after error: {e}")
            time.sleep(current_delay)
            current_delay *= backoff


def validate_stream_url(url: str) -> str:
    """Return *url* if it is an absolute HTTP(S) URL, else raise ValueError."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Refusing non-HTTP(S) stream URL: {url[:80]!r}")
    return url


async def check_stream_reachable(
    url: str, headers: dict[str, str] | None = None, timeout: float = 5.0
) -> bool:
    """Quick HEAD request to verify a stream URL is reachable (not 403/404).

    Returns True if the stream responds with a success status (2xx).
    """
    try:
        import httpx

        from .config import DEFAULT_HEADERS

        merged_headers = dict(DEFAULT_HEADERS)
        if headers:
            merged_headers.update(headers)

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.head(url, headers=merged_headers, follow_redirects=True)
            if resp.status_code in (405, 501):
                # Some CDNs reject HEAD but serve GET.
                resp = await client.get(
                    url,
                    headers={**merged_headers, "Range": "bytes=0-0"},
                    follow_redirects=True,
                )
            if resp.status_code == 416:
                return True
            return 200 <= resp.status_code < 400
    except Exception:
        return False


def check_stream_reachable_sync(
    url: str, headers: dict[str, str] | None = None, timeout: float = 5.0
) -> bool:
    """Synchronous version of check_stream_reachable for use in non-async contexts."""
    try:
        import httpx

        from .config import DEFAULT_HEADERS

        merged_headers = dict(DEFAULT_HEADERS)
        if headers:
            merged_headers.update(headers)

        with httpx.Client(timeout=timeout) as client:
            resp = client.head(url, headers=merged_headers, follow_redirects=True)
            if resp.status_code in (405, 501):
                # Some CDNs reject HEAD but serve GET.
                resp = client.get(
                    url,
                    headers={**merged_headers, "Range": "bytes=0-0"},
                    follow_redirects=True,
                )
            if resp.status_code == 416:
                return True
            return 200 <= resp.status_code < 400
    except Exception:
        return False


def which(cmd: str) -> str | None:
    """Return absolute path to a command, or None if missing."""
    return shutil.which(cmd)


def ensure_command(cmd: str, hint: str = "") -> str:
    """Raise PlayerNotFoundError if a required command is missing."""
    path = which(cmd)
    if path is None:
        extra = f" ({hint})" if hint else ""
        raise PlayerNotFoundError(f"Required command '{cmd}' not found{extra}. ")
    return path


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """Strip characters unsafe in filenames."""
    import re

    cleaned = re.sub(r'[<>:"/\\|?*]', "", name).strip()
    return cleaned[:max_len].rstrip(" .")
