"""Native Downloader for cinebox.
Provides resumable chunked downloads, speed throttling, concurrent workers,
and interactive batch link resolution without external tools (yt-dlp/aria2/IDM).
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from .config import get
from .models import Episode, SearchResult, StreamInfo
from .providers_new.manager import ProviderManager
from .utils import Log, ensure_command, sanitize_filename


@dataclass
class DownloadConfig:
    """Configuration for download operations."""

    save_dir: Path
    max_parallel: int = 2
    speed_limit_bytes: int | None = None
    quality: str = "1080p"


def parse_batch_ranges(prompt: str, max_eps: int | None = None) -> list[int]:
    """Parse episode range expressions like '1-12', '1, 3, 5', '5-1', 'all' into
    sorted episode numbers."""
    if not prompt:
        return []
    p = prompt.strip().lower()
    if p in ("all", "*"):
        if max_eps and max_eps > 0:
            return list(range(1, max_eps + 1))
        return []

    tokens = re.split(r"[\s,;]+", p)
    nums = set()

    for token in tokens:
        if not token:
            continue
        range_match = re.match(r"^(\d+)(?:-|\.\.)(\d+)$", token)
        if range_match:
            s, e = int(range_match.group(1)), int(range_match.group(2))
            low, high = min(s, e), max(s, e)
            if max_eps:
                high = min(high, max_eps)
            nums.update(range(low, high + 1))
            continue

        prefix_match = re.match(r"^-(?:\.\.)?(\d+)$", token)
        if prefix_match:
            high = int(prefix_match.group(1))
            if max_eps:
                high = min(high, max_eps)
            nums.update(range(1, max(1, high) + 1))
            continue

        if max_eps and re.match(r"^(\d+)(?:-|\.\.)$", token):
            low = int(token.rstrip("-.").rstrip("."))
            if low <= max_eps:
                nums.update(range(low, max_eps + 1))
            continue

        if token.isdigit():
            val = int(token)
            if not max_eps or val <= max_eps:
                nums.add(val)

    return sorted(nums)


def sanitize_filename_download(filename: str) -> str:
    """Sanitize filename for safe filesystem usage."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).strip()
    return cleaned or "download.mp4"


def parse_speed_limit(input_str: str | None) -> int | None:
    """Parse speed limit input like '2M', '500K', '1.5MB' into bytes/sec."""
    if not input_str:
        return None
    val = str(input_str).strip().upper()
    if val in ("0", "NONE", "UNLIMITED", "NO", "OFF", ""):
        return None
    m = re.match(r"^([\d.]+)\s*(K|KB|M|MB|G|GB)?$", val)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "K").upper()
    if "G" in unit:
        return int(num * 1024 * 1024 * 1024)
    if "M" in unit:
        return int(num * 1024 * 1024)
    if "K" in unit:
        return int(num * 1024)
    return int(num)


def format_speed(bytes_per_sec: int | None) -> str:
    """Format speed in human-readable form."""
    if not bytes_per_sec or bytes_per_sec <= 0:
        return "Unlimited"
    if bytes_per_sec >= 1024 * 1024:
        return f"{bytes_per_sec / (1024 * 1024):.1f} MB/s"
    return f"{bytes_per_sec / 1024:.0f} KB/s"


def prompt_download_options(
    console: Console,
    default_dir: str = "downloads",
    default_quality: str = "1080p",
    batch_mode: bool = False,
) -> DownloadConfig | None:
    """Interactive CLI prompt to ask for download preferences."""
    console.print()
    console.print("[bold cyan]─── Download Options ───[/bold cyan]")

    try:
        # 1. Save Directory
        dir_prompt = f"  [cyan]Save Directory[/cyan] [dim]({default_dir})[/dim]: "
        path_prompt = console.input(dir_prompt).strip()
        save_path = Path(path_prompt or default_dir).expanduser().resolve()
        save_path.mkdir(parents=True, exist_ok=True)

        # 2. Quality
        q_prompt = console.input(
            f"  [cyan]Preferred Quality[/cyan] "
            f"[dim]({default_quality} / 720p / 480p / best)[/dim]: "
        ).strip()
        quality = q_prompt or default_quality

        # 3. Parallel workers (if multiple episodes)
        parallel = 2
        if batch_mode:
            p_prompt = console.input(
                "  [cyan]Parallel Downloads[/cyan] [dim](1-5, default 2)[/dim]: "
            ).strip()
            if p_prompt.isdigit():
                parallel = max(1, min(5, int(p_prompt)))

        # 4. Speed Limit
        s_prompt = console.input(
            "  [cyan]Speed Limit[/cyan] [dim](0=Unlimited, or e.g. 2M, 500K)[/dim]: "
        ).strip()
        speed_limit = parse_speed_limit(s_prompt)

        console.print(
            "Quality={quality} | Parallel={parallel} | Speed={format_speed(speed_limit)}[/dim]\n"
        )
        return DownloadConfig(
            save_dir=save_path,
            max_parallel=parallel,
            speed_limit_bytes=speed_limit,
            quality=quality,
        )
    except (KeyboardInterrupt, EOFError):
        console.print("\n[yellow]Download cancelled.[/yellow]")
        return None


class StreamDownloader:
    """Handles chunked resumable downloads with optional speed throttling."""

    def __init__(self, speed_limit_bytes: int | None = None):
        self.speed_limit = speed_limit_bytes
        self.stop_requested = threading.Event()

    def download(
        self,
        url: str,
        dest_path: Path,
        progress: Progress,
        task_id: Any,
        headers: dict[str, str] | None = None,
    ) -> bool:
        if self.stop_requested.is_set():
            return False

        part_path = dest_path.with_suffix(dest_path.suffix + ".part")

        # Skip if file already complete and valid
        if dest_path.exists() and dest_path.stat().st_size > 0 and not part_path.exists():
            file_size = dest_path.stat().st_size
            if progress and task_id is not None:
                progress.update(task_id, total=file_size, completed=file_size)
            return True

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        req_headers = {"User-Agent": ua, **(headers or {})}

        resume_byte_pos = 0
        if part_path.exists():
            resume_byte_pos = part_path.stat().st_size
            if resume_byte_pos > 0:
                req_headers["Range"] = f"bytes={resume_byte_pos}-"

        try:
            with httpx.stream("GET", url, headers=req_headers, timeout=httpx.Timeout(30.0)) as resp:
                if self.stop_requested.is_set():
                    return False

                if resp.status_code == 416:
                    # Range not satisfiable, file might be complete
                    part_path.replace(dest_path)
                    return True

                if resp.status_code not in (200, 206):
                    # Direct retry without range
                    req_headers.pop("Range", None)
                    with httpx.stream(
                        "GET", url, headers=req_headers, timeout=httpx.Timeout(30.0)
                    ) as r_full:
                        if self.stop_requested.is_set():
                            return False
                        r_full.raise_for_status()
                        return self._stream_to_disk(
                            r_full, part_path, dest_path, progress, task_id, 0
                        )

                total_length = resp.headers.get("Content-Length")
                if resp.status_code == 206:
                    initial_offset = resume_byte_pos
                    total_size = int(total_length) + resume_byte_pos if total_length else None
                else:
                    # Server returned 200 (full content from start)
                    initial_offset = 0
                    resume_byte_pos = 0
                    total_size = int(total_length) if total_length else None

                progress.update(task_id, total=total_size, completed=resume_byte_pos)
                return self._stream_to_disk(
                    resp, part_path, dest_path, progress, task_id, initial_offset
                )

        except Exception as e:
            Log.error(f"Download failed for {dest_path.name}: {e}")
            return False

    def _stream_to_disk(
        self,
        resp: httpx.Response,
        part_path: Path,
        final_path: Path,
        progress: Progress,
        task_id: Any,
        initial_offset: int,
    ) -> bool:
        chunk_size = 64 * 1024  # 64KB
        mode = "ab" if initial_offset > 0 else "wb"

        with open(part_path, mode) as f:
            for chunk in resp.iter_bytes(chunk_size=chunk_size):
                if self.stop_requested.is_set():
                    return False
                if not chunk:
                    continue

                t0 = time.time()
                f.write(chunk)
                progress.update(task_id, advance=len(chunk))

                # Rate limiting
                if self.speed_limit and self.speed_limit > 0:
                    expected_time = len(chunk) / self.speed_limit
                    elapsed = time.time() - t0
                    if expected_time > elapsed:
                        time.sleep(expected_time - elapsed)

        part_path.replace(final_path)
        return True


def resolve_episode_download_url(
    api: Any,
    anime: Any,
    ep: Episode,
    preferred_quality: str = "1080p",
) -> str | None:
    """Extract direct download stream URL for an episode with multi-provider fallback."""
    target = resolve_episode_download_target(api, anime, ep, preferred_quality)
    return target[0] if target else None


def is_hls_url(url: str) -> bool:
    return url.split("?", 1)[0].lower().endswith(".m3u8")


def quality_tag(quality: str) -> str:
    """Normalize a quality label to a filename-friendly bucket (``1080p``)."""
    text = (quality or "").strip().lower()
    if text == "best":
        return "best"
    match = re.match(r"^(\d{3,4})p?$", text)
    if match:
        height = int(match.group(1))
    else:
        height = resolution_height(quality)
    for bucket in (480, 720, 1080, 2160):
        if height <= bucket:
            return f"{bucket}p"
    return "2160p"


def movie_filename(title: str, year: int | str | None = None, quality: str = "1080p") -> str:
    """Build a movie filename stem: 'Inception (2010) [1080p]'."""
    stem = sanitize_filename(title)
    if year:
        stem = f"{stem} ({year})"
    return sanitize_filename(f"{stem} [{quality_tag(quality)}]")


def episode_filename(title: str, season: int, episode: int, quality: str | None = None) -> str:
    """Build a TV episode filename stem: 'Show - S01E01 [1080p]'."""
    stem = f"{sanitize_filename(title)} - S{int(season):02d}E{int(episode):02d}"
    if quality:
        stem = f"{stem} [{quality_tag(quality)}]"
    return sanitize_filename(stem)


def season_directory(tv_dir: str | Path, title: str, season: int) -> Path:
    """Return ``{tv_dir}/{Show}/Season SS``."""
    return Path(tv_dir).expanduser() / sanitize_filename(title) / f"Season {int(season):02d}"


def find_existing_download(base: Path) -> Path | None:
    """Find a complete on-disk download for *base* (any extension).

    ``base`` is the filename stem without an extension. ``.part``/``.ytdl``
    leftovers and empty files are ignored so they can be resumed.
    """
    if not base.parent.exists():
        return None
    for path in base.parent.iterdir():
        if not path.is_file() or not path.name.startswith(base.name):
            continue
        suffix = path.name[len(base.name) :]
        if suffix and not suffix.startswith("."):
            continue
        if path.name.endswith((".part", ".ytdl", ".temp", ".json")):
            continue
        # A leftover .part means the previous attempt did not finish cleanly;
        # treat the file as resumable rather than complete.
        if path.with_suffix(path.suffix + ".part").exists():
            continue
        if path.with_name(path.name + ".part").exists():
            continue
        try:
            if path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def is_already_downloaded(dest_path: Path) -> bool:
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    return dest_path.exists() and dest_path.stat().st_size > 0 and not part_path.exists()


def _is_hls_stream(stream: StreamInfo) -> bool:
    """HLS playlists plus provider-proxied local streams need yt-dlp."""
    return is_hls_url(stream.url) or bool(getattr(stream, "local_playback", False))


def _guess_extension(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in {".mp4", ".mkv", ".webm", ".ts", ".m4v", ".mov"}:
        return suffix
    return ".mp4"


def resolve_episode_download_target(
    api: Any,
    anime: Any,
    ep: Episode,
    preferred_quality: str = "1080p",
) -> tuple[str, dict[str, str]] | None:
    """Extract (direct stream URL, required request headers) for an episode
    with multi-provider fallback."""
    try:
        ep_num = getattr(ep, "number", "1")
        anime_id = getattr(anime, "id", "")
        anime_type = getattr(anime, "type", "SERIES")
        s_data = api.get_streaming_servers(anime_id, ep_num, anime_type)
        if not s_data:
            return None

        clean_pref = preferred_quality.lower().replace("p", "")

        # 1. Try explicit Qualities list
        qualities = s_data.get("Qualities", []) if isinstance(s_data, dict) else []
        if qualities:
            target = None
            for q in qualities:
                q_name = getattr(q, "name", "").lower()
                if clean_pref in q_name:
                    target = q
                    break
            if not target and qualities:
                target = qualities[0]

            direct_url = getattr(target, "direct_url", None)
            if not direct_url and isinstance(s_data, dict):
                current_ep = s_data.get("CurrentEpisode", {})
                direct_url = current_ep.get(getattr(target, "server_key", ""))
            if direct_url and direct_url.startswith("http"):
                return direct_url, dict(getattr(target, "headers", None) or {})

        # 2. Fallback to DirectStreams dict
        if isinstance(s_data, dict) and "DirectStreams" in s_data:
            direct_streams = s_data["DirectStreams"]
            if preferred_quality in direct_streams:
                return direct_streams[preferred_quality], {}
            for k in [f"{clean_pref}p", "1080p", "720p", "480p"]:
                if k in direct_streams:
                    return direct_streams[k], {}
            if direct_streams:
                return next(iter(direct_streams.values())), {}

        # 3. Fallback to CurrentEpisode dict keys (legacy keys)
        if isinstance(s_data, dict) and "CurrentEpisode" in s_data:
            cur_ep = s_data["CurrentEpisode"]
            key_map = {"1080": "FRFhdQ", "720": "FRLink", "480": "FRLowQ"}
            target_key = key_map.get(clean_pref, "FRFhdQ")
            if target_key in cur_ep and cur_ep[target_key]:
                return cur_ep[target_key], {}
            for fallback_key in ["FRFhdQ", "FRLink", "FRLowQ"]:
                if fallback_key in cur_ep and cur_ep[fallback_key]:
                    return cur_ep[fallback_key], {}

        return None
    except Exception as e:
        title = getattr(anime, "title_en", "") or getattr(anime, "title_ar", "") or "Anime"
        Log.error(f"Error resolving link for {title} ep {getattr(ep, 'number', '?')}: {e}")
        return None


def _episode_sort_key(ep: Episode) -> float:
    try:
        return float(ep.display_num)
    except (TypeError, ValueError):
        return float("inf")


def execute_batch_download(
    provider: Any,
    media: SearchResult,
    episodes: list[Episode],
    config: DownloadConfig,
    console: Console,
    history_manager: Any | None = None,
) -> dict[str, int]:
    """Downloads episodes concurrently with a Rich progress dashboard.

    This version works with the new provider system (SearchResult + Episode).
    Episodes already on disk are skipped before any link is resolved. Links are
    resolved just before each download inside the worker thread so signed URLs
    don't expire in the queue. A failed episode never stops the batch.
    HLS (.m3u8) streams are routed through yt-dlp for proper merging.
    """
    save_dir = Path(config.save_dir).expanduser()

    def _target(ep: Episode) -> Path:
        season = getattr(ep, "season", 1) or 1
        return (
            save_dir
            / sanitize_filename(media.title)
            / f"Season {int(season):02d}"
            / episode_filename(media.title, season, ep.display_num, config.quality)
        )

    pending: list[tuple[Episode, Path]] = []
    skipped = 0
    for ep in episodes:
        dest_path = _target(ep)
        # Skip complete files before resolving any (possibly expiring) URL.
        if find_existing_download(dest_path) or is_already_downloaded(dest_path):
            skipped += 1
        else:
            pending.append((ep, dest_path))

    if skipped:
        console.print(f"\n[dim]Skipping {skipped} episode(s) already downloaded.[/dim]")
    if not pending:
        console.print("[bold green]✓ All selected episodes are already downloaded.[/bold green]")
        console.print(f"[dim]Saved to: {save_dir}[/dim]\n")
        return {"success": 0, "failed": 0, "skipped": skipped}

    total = len(pending)
    console.print(f"\n[cyan]Downloading {total} episode(s) of {media.title}...[/cyan]")

    downloader = StreamDownloader(speed_limit_bytes=config.speed_limit_bytes)
    resolve_lock = threading.Lock()
    failures: list[tuple[Episode, str]] = []
    succeeded = 0
    done = 0
    cancelled = False

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=30),
        "[progress.percentage]{task.percentage:>3.0f}%",
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=False,
    ) as progress:
        overall_task = progress.add_task(f"[bold green]Downloading 0/{total}", total=total)

        def _worker(ep: Episode, dest_path: Path) -> tuple[Episode, str | None]:
            if downloader.stop_requested.is_set():
                return ep, "cancelled"
            season = getattr(ep, "season", 1) or 1
            task_id = progress.add_task(
                f"Ep S{int(season):02d}E{ep.display_num:02d} (resolving)", total=None
            )
            stream: StreamInfo | None = None
            try:
                with resolve_lock:
                    # Just-in-time resolution inside the worker so signed/CDN
                    # URLs do not expire while queued behind other episodes.
                    stream = ProviderManager.resolve_with_fallback(
                        media.imdb_id,
                        media.media_type,
                        season=season,
                        episode=ep.display_num,
                    )

                if not stream or not stream.url:
                    return ep, "could not resolve a download link"

                # A complete file may have appeared while queued.
                if find_existing_download(dest_path):
                    return ep, None

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                progress.update(task_id, description=f"Ep S{int(season):02d}E{ep.display_num:02d}")

                if _is_hls_stream(stream):
                    # HLS/proxied streams need yt-dlp/ffmpeg for a clean merge.
                    error = _download_hls_with_ytdlp(
                        stream.url, dest_path, stream.get_headers(), config.quality
                    )
                    if error:
                        return ep, error
                    return ep, None

                target = dest_path.with_name(dest_path.name + _guess_extension(stream.url))
                if downloader.download(
                    stream.url, target, progress, task_id, headers=stream.get_headers()
                ):
                    return ep, None
                if downloader.stop_requested.is_set():
                    return ep, "cancelled"
                return ep, "download failed (see log)"
            except Exception as e:
                return ep, str(e) or e.__class__.__name__
            finally:
                if stream is not None:
                    try:
                        stream.cleanup()
                    except Exception:  # noqa: BLE001 - best effort
                        pass
                progress.remove_task(task_id)

        executor = ThreadPoolExecutor(max_workers=config.max_parallel)
        futures = {executor.submit(_worker, ep, dest_path) for ep, dest_path in pending}
        try:
            while futures:
                finished, futures = wait(futures, timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in finished:
                    ep, error = fut.result()
                    done += 1
                    if error is None:
                        succeeded += 1
                        if history_manager:
                            try:
                                history_manager.add(
                                    {
                                        "imdb_id": media.imdb_id,
                                        "title": media.title,
                                        "year": media.year,
                                        "media_type": media.media_type.value,
                                        "season": getattr(ep, "season", 1) or 1,
                                        "episode": ep.display_num,
                                    }
                                )
                            except Exception:
                                pass
                    else:
                        failures.append((ep, error))
                        Log.error(f"Batch: {media.title} ep {ep.display_num} failed: {error}")
                    progress.update(
                        overall_task,
                        advance=1,
                        description=f"[bold green]Downloading {done}/{total}",
                    )
            executor.shutdown(wait=True)
        except KeyboardInterrupt:
            cancelled = True
            downloader.stop_requested.set()
            executor.shutdown(wait=False, cancel_futures=True)

    if cancelled:
        console.print(
            "\n[yellow]Batch download cancelled by user. Partial files are kept "
            "and resume next time.[/yellow]"
        )

    failures = [(ep, err) for ep, err in failures if err != "cancelled"]
    summary = (
        f"\n[bold green]Download finished:[/bold green] {succeeded} succeeded, "
        f"{len(failures)} failed"
    )
    if skipped:
        summary += f", {skipped} skipped (already downloaded)"
    console.print(summary + ".")
    if failures:
        console.print("[bold red]Failed episodes:[/bold red]")
        for ep, err in sorted(failures, key=lambda f: _episode_sort_key(f[0])):
            console.print(f"  [red]✖ Ep {ep.display_num}[/red] [dim]— {err}[/dim]")
    console.print(f"[dim]Saved to: {save_dir}[/dim]\n")
    return {"success": succeeded, "failed": len(failures), "skipped": skipped}


def _download_hls_with_ytdlp(
    url: str, dest_path: Path, headers: dict[str, str], quality: str
) -> str | None:
    """Download an HLS/proxied stream with yt-dlp, merging into one file.

    Returns an error string on failure, ``None`` on success.
    """
    ytdlp = ensure_command("yt-dlp", "pip install yt-dlp")
    output_dir = dest_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    base = dest_path.stem if dest_path.suffix else dest_path.name
    template_base = base.replace("%", "%%")
    outtmpl = str(output_dir / f"{template_base}.%(ext)s")

    cmd = [
        ytdlp,
        "--format",
        _format_selector(quality),
        "--merge-output-format",
        "mp4",
        "--continue",
        "--no-playlist",
        "--output",
        outtmpl,
    ]

    for key, value in (headers or {}).items():
        cmd += ["--add-header", f"{key}: {value}"]

    cmd += ["--", url]

    Log.debug(f"Running yt-dlp for HLS stream: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            if detail:
                detail = detail[-800:]
            return f"yt-dlp exited with code {proc.returncode}" + (f" {detail}" if detail else "")
    except Exception as e:
        return f"yt-dlp error: {e}"

    if find_existing_download(dest_path) is None:
        return "Download finished but no file found"
    return None


# Backward compatibility functions
def _which_ytdlp() -> str:
    return ensure_command("yt-dlp", "pip install yt-dlp")


def download_stream(
    stream: StreamInfo,
    output_dir: str,
    quality: str = "1080p",
    filename: str | None = None,
    format_selector: str | None = None,
) -> Path:
    """Download a stream to output_dir using yt-dlp fallback. Returns the resulting file path.

    This is the legacy function that uses yt-dlp. Kept for backward compatibility.
    """
    import os

    from .utils import validate_stream_url

    url = validate_stream_url(stream.url)
    ytdlp = _which_ytdlp()
    output_dir_path = Path(os.path.expanduser(output_dir))
    output_dir_path.mkdir(parents=True, exist_ok=True)

    base = filename or sanitize_filename(stream.title or "download")
    # Pre-flight: a completed file with any extension means nothing to do.
    existing = find_existing_download(output_dir_path / base)
    if existing is not None:
        Log.debug(f"Already downloaded: {existing}")
        cleanup = getattr(stream, "cleanup", None)
        if callable(cleanup):
            cleanup()
        return existing

    template_base = base.replace("%", "%%")
    outtmpl = str(output_dir_path / f"{template_base}.%(ext)s")

    if format_selector is None:
        fmt = _format_selector(quality)
    else:
        fmt = format_selector
    cmd = [
        ytdlp,
        "--format",
        fmt,
        "--continue",
        "--no-playlist",
        "--output",
        outtmpl,
    ]
    if stream.referer:
        cmd += ["--referer", stream.referer]
    headers = stream.get_headers()
    if headers:
        for key, value in headers.items():
            cmd += ["--add-header", f"{key}: {value}"]
    try:
        fragments = int(get("download", "parallel_fragments", 3))
    except (TypeError, ValueError):
        fragments = 3
    fragments = max(1, min(16, fragments))
    if fragments > 1:
        cmd += ["--concurrent-fragments", str(fragments)]
    speed_limit = parse_speed_limit(get("download", "speed_limit", "unlimited"))
    if speed_limit:
        cmd += ["--limit-rate", str(speed_limit)]
    cmd += ["--", url]

    Log.debug(f"Running yt-dlp for {stream.provider or 'stream'}.")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            if detail:
                detail = detail[-800:]
            raise RuntimeError(
                f"yt-dlp exited with code {proc.returncode}." + (f" {detail}" if detail else "")
            )
    finally:
        cleanup = getattr(stream, "cleanup", None)
        if callable(cleanup):
            cleanup()

    prefix = f"{base}."
    candidates = sorted(
        path
        for path in output_dir_path.iterdir()
        if path.is_file()
        and path.name.startswith(prefix)
        and not path.name.endswith((".part", ".ytdl", ".temp", ".json"))
    )
    if not candidates:
        raise RuntimeError(f"Download finished but no file found in {output_dir_path}.")
    return candidates[0]


def _format_selector(quality: str) -> str:
    q = quality.strip().lower()
    if q == "best":
        return "bestvideo+bestaudio/best"
    if q == "480p":
        return "bestvideo[height<=480]+bestaudio/best[height<=480]"
    if q == "720p":
        return "bestvideo[height<=720]+bestaudio/best[height<=720]"
    if q == "1080p":
        return "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
    raise ValueError(f"Unknown quality {quality!r}. Use 480p, 720p, 1080p or best.")


def resolution_height(label: str) -> int:
    """Extract the pixel height from a quality label.

    Handles pixel pairs ('1920x800 (4.5 Mbps)'), shorthand ('720p') and
    '4k'/'best' labels.
    """
    match = re.search(r"\d{3,4}x(\d+)", label)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(\d{3,4})p\b", label.lower())
    if match:
        return int(match.group(1))
    if "4k" in label.lower():
        return 2160
    return 1080


def format_selector_for_height(height: int) -> str:
    """Map a resolved pixel height to a yt-dlp format selector.

    Picks the smallest standard bucket (480/720/1080/2160) that is
    greater than or equal to the requested height.
    """
    if height <= 480:
        return "bestvideo[height<=480]+bestaudio/best[height<=480]"
    if height <= 720:
        return "bestvideo[height<=720]+bestaudio/best[height<=720]"
    if height <= 1080:
        return "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
    return "bestvideo[height<=2160]+bestaudio/best[height<=2160]"
