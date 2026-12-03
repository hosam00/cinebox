# How to Make `cinebox` Work Like `ani-cli-arabic` (Execution & Behavior Blueprint)

Instead of focusing on UI/screen layouts, this guide details the **exact behavioral workflows, execution pipelines, state machines, and CLI mechanics** of `ani-cli-arabic` and how to wire them directly into your existing `cinebox` modules (`ProviderManager`, `PlayerManager`, `StreamDownloader`, `HistoryManager`, `updater.py`).

---

## 1. Core Execution Model: How `ani-cli-arabic` Works

`ani-cli-arabic` is built around **zero-friction pipelines** where every command resolves straight to a stream or download without forcing the user through unnecessary prompts:

1. **Startup Pipeline**: Check updates silently/automatically → Load config → Initialize active provider → Sync Discord RPC.
2. **Direct-to-Action CLI**:
   - `cinebox` → Interactive loop (Search / History / Favorites / Settings).
   - `cinebox "Inception"` → Immediately searches `"Inception"`, picks best/selected match, resolves stream, and plays.
   - `cinebox -i "Breaking Bad"` → Fast `fzf` pipeline (Title → Episode → Action).
   - `cinebox -p vidsrc "Dune"` → Overrides active provider for that run.
3. **Continuous Playback State Machine (Binge Loop)**:
   - Play episode → Attach `MpvTracker` IPC socket → Monitor watch percentage → Save progress to `HistoryManager` → On exit, automatically queue next episode (or prompt Next/Replay/Previous/Back) → Update Discord RPC seamlessly.
4. **Resilient Provider Fallback & Resolution**:
   - Try primary provider (`imdb_su`) → Decrypt WASM / rewrite HLS tokens (`vaplayer`) → If resolution fails or returns dead link, automatically fail over to `vidsrc` without crashing.
5. **Concurrent Batch Download Pipeline**:
   - Parse range (`1-5, 8, all`) → Skip already-downloaded files → Resolve stream URLs **just-in-time per worker** (preventing signed HLS/CDN URL expiration) → Download with HTTP Range resume & speed throttling (`StreamDownloader`).

---

## 2. Exact CLI Entry & Routing (`src/cinebox/__init__.py`)

In `ani-cli-arabic`, the CLI accepts flags and positional queries directly so users rarely need subcommands, while still supporting explicit commands.

### Behavioral Routing Table

| Invocation | Exact Behavior | `cinebox` Module Wired |
| :--- | :--- | :--- |
| `cinebox` | Runs `perform_auto_update()` (unless `--no-update`), then enters main interactive loop. | `updater.py` → `CineApp.run()` |
| `cinebox "query"` | Skips home menu, searches IMDb immediately, opens selection → stream/episode flow. | `search.py` → `ProviderManager` |
| `cinebox -i ["query"]` | Uses `fzf` (with mouse + RTL/Unicode support) for rapid selection → Play/Download/Batch. | `fzf_mode.py` |
| `cinebox -p <provider> ...` | Temporarily overrides `config.provider.primary` for the session. | `ProviderManager.set_active_provider()` |
| `cinebox -q <quality> ...` | Overrides default quality (`1080p`, `720p`, `480p`, `best`) without prompting. | `StreamInfo` quality matcher |
| `cinebox --update` | Forces immediate update check & binary/package replacement, then `os.execv` restart. | `updater.check_for_updates(force=True)` |

### Implementation Pattern for `main()` in `src/cinebox/__init__.py`

```python
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 1. Auto-update behavior (runs before anything else, just like ani-cli-arabic)
    if args.update:
        check_for_updates(interactive=True, force=True)
        return 0
    if not args.no_update and get("updater", "auto_update", True):
        if perform_auto_update():
            return 0  # Process restarted via os.execv

    # 2. Provider override (-p)
    if args.provider:
        ProviderManager.set_active_provider(args.provider)

    # 3. Fast fzf pipeline (-i)
    if args.interactive_fzf:
        run_fzf_mode(
            initial_query=args.query,
            provider_id=args.provider,
            quality=args.quality,
        )
        return 0

    # 4. Direct query or interactive app
    app = CineApp(quality_override=args.quality, media_type_filter=args.type)
    if args.query:
        return app.run_direct_query(args.query)
    return app.run()
```

---

## 3. Continuous Playback & Auto-Next Engine (`src/cinebox/player.py` + `CineApp`)

One of the defining behaviors of `ani-cli-arabic` is **hands-free episode progression** and **accurate resume tracking**.

### How the Binge Loop Works

```
[Select Movie/Episode]
        │
        ▼
[Resolve Stream + Auto-Fetch Subtitles] ──(fail)──► [Fallback Provider]
        │
        ▼
[Check HistoryManager for saved time_pos] ──(if 5% < pos < 85%)──► [Pass --start=+SECONDS]
        │
        ▼
[Launch PlayerManager.play() + MpvTracker IPC] + [Update Discord RPC]
        │
        ▼
[Player Exits] ──► [Read MpvTracker.state: time_pos, duration, percent, completed]
        │
        ├──► Save progress to HistoryManager (~/.local/share/cinebox/history.json)
        │
        ▼
[Is TV Series & Has Next Episode?]
   ├── YES & completed (>= 85%) & auto_next=True ──► [3s Countdown] ──► [Loop to Next Episode]
   └── NO or interrupted ──► [Action Prompt: Next / Replay / Previous / Download / Back]
```

### Key Behavioral Details to Wire in `CineApp._play_episode_loop()`

1. **Resume Calculation**:
   - Before calling `PlayerManager.play()`, query `HistoryManager.get_progress(imdb_id, season, episode)`.
   - If `percent` is between `5%` and `85%`, automatically pass `start_time=saved_seconds` to `PlayerManager.play()`.
   - If `percent >= 85%`, start from `0.0` (user is rewatching).
2. **Subtitle Auto-Injection**:
   - When `subtitle.enabled = true`, fetch matching `.srt`/`.vtt` for `subtitle.default_lang` (`ar` or `en`) in parallel while resolving the video stream, and pass `subtitle_file` directly into `PlayerManager.play()`.
3. **Graceful Cleanup**:
   - Always call `stream.cleanup()` inside a `finally:` block after playback finishes so local HLS proxy servers (`vaplayer.py`) and temporary `.m3u8` segments never leak ports or disk space.

---

## 4. Provider Resolution & Fallback Mechanics (`src/cinebox/providers/`)

To work like `ani-cli-arabic`, provider switching and fallback must be **transparent and stateful**:

1. **Ordered Fallback Chain**:
   - Read `primary = get("provider", "primary", "imdb_su")` and `fallback_enabled = get("provider", "fallback_enabled", True)`.
   - Build candidate list: `[primary] + [p for p in ["imdb_su", "vidsrc"] if p != primary]` (if `fallback_enabled` is `True`).
2. **Stream Health Validation**:
   - After `provider.resolve(...)` returns a `StreamInfo`, verify `stream.url` is non-empty and reachable (quick `HEAD`/`GET` check with `stream.get_headers()`). If it returns `403`/`404`/timeout, immediately catch and try the next provider in the chain.
3. **Season/Episode Mapping Consistency**:
   - Ensure `provider.get_episodes(imdb_id)` normalizes episodes into `Episode(number=..., display_num=..., season=..., title=...)` so switching providers mid-series keeps episode numbers aligned.

---

## 5. Just-in-Time Batch Download Engine (`src/cinebox/downloader.py`)

`ani-cli-arabic` avoids expired CDN tokens during multi-episode downloads by **resolving each episode inside the worker thread right before downloading**, rather than resolving all 24 episodes up front.

### Required Behavior in `execute_batch_download()`

1. **File Naming Convention**:
   - Movies: `{movies_dir}/{Title} ({Year}) [{Quality}].{ext}`
   - TV Shows: `{tv_dir}/{Show Title}/Season {SS}/{Show Title} - S{SS}E{EE} [{Quality}].{ext}`
2. **Pre-Flight Skip Check**:
   - Before resolving any stream URL, check if the target file exists and is non-empty (and no `.part` file remains). If complete, mark as `skipped` immediately.
3. **Resumable Chunked Streaming**:
   - Download into `{filename}.part` using HTTP `Range: bytes={existing_size}-` headers.
   - Rename `.part` → final filename **only** when HTTP transfer finishes cleanly.
   - On `KeyboardInterrupt` (`Ctrl+C`), stop workers cleanly and keep `.part` files intact so the next run resumes from the exact byte offset.
4. **HLS (`.m3u8`) Handling**:
   - If `stream.url` is an `.m3u8` playlist (or `stream.local_playback` is `True`), hand off to `yt-dlp` / `ffmpeg` (`download_stream()`) automatically inside the worker so HLS streams merge into a clean `.mp4` with embedded subtitles.

---

## 6. Fast `fzf` Pipeline (`src/cinebox/fzf_mode.py`)

This gives terminal power-users the exact `ani-cli-arabic -i` workflow:

```python
import shutil
import subprocess
from cinebox.config import get
from cinebox.downloader import DownloadConfig, download_stream, execute_batch_download, parse_batch_ranges
from cinebox.models import Episode, MediaType
from cinebox.player import PlayerManager
from cinebox.providers.manager import ProviderManager
from cinebox.search import search_all


def _fzf_select(items: list[str], prompt: str, header: str = "") -> str | None:
    if not shutil.which("fzf"):
        for i, item in enumerate(items, 1):
            print(f"{i}. {item}")
        raw = input(prompt).strip()
        return items[int(raw) - 1] if raw.isdigit() and 1 <= int(raw) <= len(items) else None

    cmd = ["fzf", "--reverse", "--border", "--mouse", "--ansi", f"--prompt={prompt}"]
    if header:
        cmd.append(f"--header={header}")
    res = subprocess.run(cmd, input="\n".join(items), text=True, capture_output=True)
    return res.stdout.strip() if res.returncode == 0 else None


def run_fzf_mode(
    initial_query: str | None = None,
    provider_id: str | None = None,
    quality: str | None = None,
) -> None:
    if provider_id:
        ProviderManager.set_active_provider(provider_id)
    provider = ProviderManager.get_provider()

    query = initial_query or input("Search: ").strip()
    if not query:
        return

    results = search_all(query)
    if not results:
        print(f"No matches for '{query}'.")
        return

    choices = {
        f"[{r.media_type.value.upper()}] {r.title} ({r.year or 'N/A'}) [{r.imdb_id}]": r
        for r in results
    }
    picked = _fzf_select(list(choices.keys()), "Title > ", f"Provider: {provider.name}")
    if not picked:
        return
    media = choices[picked]

    season, ep_num, episodes = None, None, []
    if media.media_type == MediaType.TV:
        episodes = provider.get_episodes(media.imdb_id)
        if episodes:
            ep_choices = {f"Ep {e.display_num:02d}: {e.title or 'Episode'}": e for e in episodes}
            ep_picked = _fzf_select(list(ep_choices.keys()), "Episode > ", media.title)
            if not ep_picked:
                return
            selected_ep: Episode = ep_choices[ep_picked]
            ep_num = selected_ep.display_num
            season = 1

    action = _fzf_select(
        ["Play", "Download", "Batch Download", "Select Quality"],
        "Action > ",
        f"{media.title}" + (f" - Ep {ep_num}" if ep_num else ""),
    )
    if not action:
        return

    target_quality = quality or get("download", "quality", "1080p")
    if action == "Select Quality":
        q = _fzf_select(["best", "1080p", "720p", "480p"], "Quality > ")
        if q:
            target_quality = q
        action = "Play"

    if action == "Play":
        stream = provider.resolve(media.imdb_id, media.media_type, season=season, episode=ep_num)
        try:
            PlayerManager().play(
                url=stream.url,
                title=stream.title or media.title,
                player_type=get("player", "default", "mpv"),
                headers=stream.get_headers(),
                fullscreen=get("player", "fullscreen", True),
            )
        finally:
            stream.cleanup()

    elif action == "Download":
        stream = provider.resolve(media.imdb_id, media.media_type, season=season, episode=ep_num)
        try:
            download_stream(
                stream,
                output_dir=get("download", "movies_dir", "~/Movies"),
                quality=target_quality,
            )
        finally:
            stream.cleanup()

    elif action == "Batch Download" and episodes:
        spec = input("Range (e.g. 1-5, 8, all): ").strip()
        nums = set(parse_batch_ranges(spec, max_ep=len(episodes)))
        batch_eps = [e for e in episodes if e.display_num in nums]
        cfg = DownloadConfig(
            save_dir=get("download", "tv_dir", "~/Movies/TV"),
            max_parallel=get("download", "parallel_downloads", 2),
            quality=target_quality,
        )
        execute_batch_download(provider, media, batch_eps, cfg)
```

---

## 7. Summary of Behavioral Changes to Apply

| File | Behavioral Change |
| :--- | :--- |
| `src/cinebox/__init__.py` | Support positional `cinebox "query"`, `-i` fzf mode, `-p` provider override, `-q` quality override, and startup auto-update + `os.execv` restart. |
| `src/cinebox/fzf_mode.py` | Implement the 3-step `fzf` pipeline (`Title → Episode → Action`) with fallback when `fzf` isn't installed. |
| `src/cinebox/player.py` & `CineApp` | Wire `MpvTracker` progress (`5%–85%`) into `HistoryManager` for automatic `--start` resume and `>= 85%` auto-next episode looping. |
| `src/cinebox/providers/manager.py` | Enforce automatic provider failover (`imdb_su` → `vidsrc`) with stream header/URL reachability verification before launching the player. |
| `src/cinebox/downloader.py` | Resolve URLs just-in-time inside batch worker threads, write to `.part` files with HTTP `Range` resume, and auto-route `.m3u8` streams through `yt-dlp`. |