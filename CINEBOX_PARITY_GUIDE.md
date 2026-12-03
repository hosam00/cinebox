# cinebox Behavioral Execution Parity — Complete Implementation Log

This document records every change made to bring `cinebox` to parity with `ani-cli-arabic`'s zero-friction execution model.

---

## Overview

**Goal**: Transform `cinebox` from a menu-heavy TUI into a command-first, pipeline-driven tool where every invocation resolves straight to a stream or download without unnecessary prompts.

**Reference**: `cinebox_behavioral_execution_parity_guide.md`

---

## Phase 1 — CLI Infrastructure & Routing (`src/cinebox/__init__.py`)

### Changes
- **Positional query support**: `cinebox "Interstellar"` now bypasses the home menu entirely, searches immediately, and enters the play/download flow.
- **Provider override flag**: `-p` / `--provider` temporarily overrides `config.provider.primary` for a single run.
- **Quality override flag**: `-q` / `--quality` overrides default quality (`1080p`, `720p`, `480p`, `best`) without prompting.
- **Auto-update pipeline**: `perform_auto_update()` runs at startup before any CLI logic (silent, non-blocking). Uses `os.execv` restart on success.
- **Subcommand flag inheritance**: All subcommands (`search`, `play`, `download`) now read global flags via `ctx.parent.params`.
- **FZF mode flag**: `-i` / `--interactive-fzf` launches the new rapid-selection pipeline.

### Key Code
```python
class CineboxCLI(click.Group):
    def parse_args(self, ctx, args):
        rest = super().parse_args(ctx, args)
        # Unknown first token is a direct query, not a bad subcommand.
        if ctx._protected_args and ctx._protected_args[0] not in self.commands:
            ctx.args = [*ctx._protected_args, *ctx.args]
            ctx._protected_args = []
        return rest


@click.group(cls=CineboxCLI, invoke_without_command=True, ...)
def main(...):
    # 1. Auto-update
    if update:
        if check_for_updates(interactive=True, force=True):
            restart_application()  # os.execv
        return
    if not no_update and get("updater", "auto_update", True):
        if perform_auto_update():
            restart_application()  # os.execv

    # 2. FZF mode
    if interactive_fzf:
        run_fzf_mode(initial_query=query, provider_id=provider, quality=quality)
        return

    # 3. Direct query
    app = CineApp(verbose=verbose, provider_id=provider, quality_override=quality,
                  media_type_filter=_parse_media_type(media_type))
    if ctx.args:
        app.run_direct_query(" ".join(ctx.args))
        return

    # 4. Interactive menu
    app.run_menu()
```

---

## Phase 2 — Fast `fzf` Pipeline (`src/cinebox/fzf_mode.py` — **New File**)

### Behavior
Three-step rapid selection, mirroring `ani-cli-arabic -i`:
```
Search Query → fzf Title Selection → fzf Episode Selection → Action Picker (Play/Download/Batch/Quality)
```

### Features
- **Smart fallback**: If `fzf` binary missing, falls back to numbered list with `input()`.
- **Mouse + RTL/Unicode support**: Uses `fzf --reverse --border --mouse --ansi`.
- **Provider/quality overrides**: Respects `-p` and `-q` flags passed from CLI.

### Usage
```bash
cinebox -i "Breaking Bad"        # Search → pick title → pick episode → action
cinebox -i -p vidsrc "Dune"      # Override provider for this session
cinebox -i -q 720p "Inception"   # Override quality
```

---

## Phase 3 — Binge Loop & Resume Tracking (`src/cinebox/__init__.py`, `src/cinebox/history.py`, `src/cinebox/player.py`)

### Resume Calculation
- Before playback, queries `HistoryManager.get_progress(imdb_id, season, episode)`.
- If saved progress is **5%–85%**, automatically passes `--start=SECONDS` to player.
- If **≥85%**, starts from `0.0` (rewatch).

### Real-time Progress Persistence
- `MpvTracker` (IPC socket) captures `time_pos`, `duration`, `percent`, `completed` every 400ms.
- On player exit, `HistoryManager.update_progress()` saves final state.

### Auto-Next Episode (Binge Loop)
```python
auto_next = bool(get("player", "auto_next", True))
if auto_next and (completed or percent >= 85):
    if idx + 1 < len(episodes):
        _auto_next_countdown(title, season, next_ep)  # 3s countdown UI
        idx += 1
        continue
```

### Post-Watch Menu Fallback
Only shown when the episode was **not** auto-completed:
- Next Episode / Replay / Previous Episode / Download / Back to List

`q` quits from the menu. The `Download` action downloads the episode that
just finished and then returns to the menu.

---

## Phase 4 — Resilient Provider Failover (`src/cinebox/providers_new/manager.py`, `src/cinebox/utils.py`)

### Fallback Chain
```python
chain = [primary] + [p for p in providers if p != primary]  # if fallback_enabled
```

### Stream Health Validation
- After `provider.resolve()`, performs a synchronous `HEAD` request via
  `check_stream_reachable_sync(url, headers)`.
- If a CDN rejects `HEAD` with `405`/`501`, retries with
  `GET` + `Range: bytes=0-0`; a `416` counts as reachable.
- Rejects 403/404/timeout immediately, calls `stream.cleanup()` on the failed
  candidate, and tries the next provider.
- Only launches player when URL is verified reachable.

### Configuration
```toml
[provider]
primary = "imdb_su"
fallback_enabled = true
```

### New API
```python
ProviderManager.resolve_with_fallback(
    imdb_id, media_type, season=None, episode=None, active_provider_id=None
) -> StreamInfo
# Raises ResolutionError(errors=list[str]) if all providers fail
```

---

## Phase 5 — JIT Downloader & Persistence (`src/cinebox/downloader.py`)

### Just-in-Time Resolution
- **Before**: Resolved all episode URLs upfront → tokens expired mid-queue.
- **After**: Resolution happens **inside each worker thread** right before download.

```python
def _worker(ep, dest_path):
    with resolve_lock:
        stream = ProviderManager.resolve_with_fallback(
            imdb_id,
            media_type,
            season=getattr(ep, "season", 1) or 1,
            episode=ep.display_num,
        )
    # download immediately, then stream.cleanup() in finally
```

### File Naming
- Movies: `{movies_dir}/{Title} ({Year}) [{Quality}].{ext}`
- TV: `{tv_dir}/{Show Title}/Season {SS}/{Show Title} - S{SS}E{EE} [{Quality}].{ext}`
- Extension is inferred from the resolved URL / yt-dlp output.
- A completed file with any extension counts as downloaded; stale `.part`
  files force a resume instead of a skip.

### Atomic Resumable Downloads
- Writes to `{filename}.part` with `Range: bytes={existing}-` header.
- Renames `.part` → final filename **only on clean completion**.
- `Ctrl+C` stops workers cleanly; `.part` files preserved for resume.

### HLS (`.m3u8`) Handling
- Detected via `is_hls_url()`.
- Auto-routes through `yt-dlp` with format selector for proper `.mp4` merge + embedded subtitles.

### Batch Download Signature (New)
```python
execute_batch_download(
    provider,           # active provider (resolution goes through fallback)
    media: SearchResult,
    episodes: list[Episode],   # season carried per episode
    config: DownloadConfig,
    console: Console,
    history_manager=None
) -> dict[str, int]
```

Skipped episodes are counted before any URL is resolved. Workers release
resolved streams with `stream.cleanup()` in a `finally` block.

---

## Supporting Changes

### `src/cinebox/history.py`
```python
def get_progress(self, imdb_id, season, episode) -> dict:
    # Returns {"time_pos": float, "percent": float, "duration": float}

def update_progress(self, imdb_id, season, episode, state: dict):
    # Persists time_pos, percent, duration, last_watched
```

### `src/cinebox/ui/art.py`
- Header and goodbye banners both spell **CINEBOX** (ANSI Shadow).
- Compact fallback spells **CINEBOX** for narrow terminals.

### `src/cinebox/ui/components.py` — Home Screen
The home screen now mirrors ani-cli-arabic instead of printing a plain
two-column list:

- Centered wordmark + tagline.
- Metadata badges: version, active provider, update notice.
- Live search box (`> Search movies or TV...█`), typed text is searched on Enter.
- Four-column keybind grid `[key] label`:
  - `[↵] search`, `[e] latest`, `[m] movies`, `[p] popular`
  - `[r] featured`, `[g] genres`
  - `[l] history`, `[f] favorites`, `[c] settings`, `[q] quit`
  - `[n] changelog`, `[d] donate`
- Typing a shortcut key or label then Enter runs it; ESC clears the query,
  ESC again quits. Unsupported provider features are hidden.
- `get_key()` now decodes full UTF-8 sequences so Arabic/non-ASCII search
  input is not dropped.

### `src/cinebox/catalog.py` — Catalog Browsing
Cinemeta (Stremio's public IMDb catalog) backs the browse actions, so every
item is already an IMDb id the providers can resolve:

- `latest` → `year` catalog (new series)
- `movies` → `top` catalog (popular movies)
- `popular` → `top` catalog (movies + series interleaved)
- `featured` → `imdbRating` catalog (movies + series interleaved)
- `genres` → genre picker, then `top` filtered by genre
- `L` in the results pane loads the next 50-item page (`skip` extra).
- Pages are cached for 30 minutes under `cache.enabled`.
- Cinemeta has no trending/studio endpoints, so `[t] trending` and
  `[s] studios` are no longer advertised instead of showing dead buttons.

### Episode / History / Favorites / Settings Screens
The P1 interactive surfaces now match ani-cli-arabic's list handling:

- **Episode picker** shows per-episode progress (`▰▰▱▱▱▱ 42%`), `✓ watched`
  at ≥85%, and `● last` for the most recently played episode.
  - `g` jumps to an episode number (nearest match), `r` marks a range
    (`1-12`, `3,5`, `all`), `a` selects all, `n` clears marks.
  - `space` toggles one episode, `d` downloads marked episodes, ENTER plays.
- **History** lists resume progress with actions: `↵` resume the saved
  episode/movie, `e` reopen the show's episode list, `r` remove the entry,
  `b` back, `q` quit.
- **Favorites** lists saved titles: `↵` open, `r` remove, `b` back, `q` quit.
- **Settings** is tabbed (`General / Playback / Downloads / Subtitles /
  Stardima / System`), `←→` or `1-6` switch tabs, the cursor survives edits,
  and System adds "Clear watch history" and "Clear cache".

### Playback & Settings Polish (P2)

- **Playback quality is persisted**: `[player] quality` (`1080p` / `720p` /
  `480p` / `best` / `ask`) is used automatically for playback; downloads use
  `[download] quality`. `-q/--quality` still overrides both for one run, and
  `ask` keeps the interactive quality picker.
- **Audio/subtitle language defaults reach the player**: `player.audio_lang`
  is forwarded as `--alang` (`--audio-language` for VLC), while
  `subtitle.default_lang` + `subtitle.languages` become the player's
  `--slang` / `--sub-language` preference list. External subtitle fetching
  already honours `subtitle.enabled`, `auto_download`, `source` and the same
  language order.
- **Player probing and fallback**: the configured player is checked against
  detected players (MPV, VLC, Celluloid, IINA, Syncplay, MPC-HC); a missing
  player falls back to an installed one with a warning, and `ask` defers to
  the interactive player picker. Playback settings show whether the selected
  player is currently detected.
- **Donation toggle works**: `ui.show_donation = false` removes `[d] donate`
  from the home screen and its shortcut map.
- **Download settings take effect**: `parallel_fragments` maps to yt-dlp
  `--concurrent-fragments` and `download.speed_limit` maps to `--limit-rate`
  for single downloads; `parallel_downloads` drives batch/fzf concurrency.

### `src/cinebox/utils.py`
```python
def check_stream_reachable_sync(url, headers, timeout=5.0) -> bool:
    # HEAD; on 405/501 retries GET with Range: bytes=0-0
    # True for 2xx/3xx and 416, False for 403/404/timeouts

async def check_stream_reachable(url, headers, timeout=5.0) -> bool:
    # Async version with the same HEAD -> Range GET fallback
```

---

## Test Results

All **247 tests pass** (`uv run pytest -q`) and `uv run ruff check src tests`
is clean, including:
- `test_cli.py` — CLI routing, flag inheritance, subcommands
- `test_download_flow.py` — Positional arg contracts, playback failure handling
- `test_downloader.py` — Range resume, HLS routing, JIT resolution
- `test_parity.py` — Resume window, cleanup, provider fallback, naming,
  auto-next, `--update` restart, positional/fzf CLI routing
- `test_providers.py` — Fallback chain, reachability validation
- `test_player.py` — MpvTracker, PlayerManager
- `test_ui.py` — Menus, banners, fzf fallback
- ...and 8 more test modules

---

## Quick Reference — New User Workflows

| Command | Behavior |
|---------|----------|
| `cinebox` | Home menu (auto-update check) |
| `cinebox "query"` | Search → pick → play (no menu) |
| `cinebox -i "query"` | FZF pipeline: Title → Episode → Action |
| `cinebox -p vidsrc "Dune"` | Override provider for this run |
| `cinebox -q 720p "Movie"` | Override quality |
| `cinebox play tt1234567 -t tv -s 1 -e 5` | Direct play by IMDb ID |
| `cinebox download "Show" -q 1080p` | Search → pick → download |

---

## Files Modified / Created

| File | Status |
|------|--------|
| `src/cinebox/__init__.py` | **Heavily modified** — CLI, routing, playback loop, resume, fallback wiring |
| `src/cinebox/fzf_mode.py` | **Created** — Fast fzf pipeline |
| `src/cinebox/history.py` | **Extended** — `get_progress`, `update_progress` |
| `src/cinebox/providers_new/manager.py` | **Extended** — `resolve_with_fallback`, fallback chain, health check |
| `src/cinebox/utils.py` | **Extended** — `check_stream_reachable_sync` |
| `src/cinebox/downloader.py` | **Reworked** — JIT resolution, HLS via yt-dlp, new `execute_batch_download` |
| `src/cinebox/ui/art.py` | **Rewritten** — Readable CINEBOX banner |
| `src/cinebox/ui/components.py` | **Reworked** — ani-cli-style home screen, catalog grid, load-more results |
| `src/cinebox/catalog.py` | **Created** — Cinemeta browse catalogs (latest/popular/featured/genres) |
| `src/cinebox/settings.py` | **Extended** — P2 playback, subtitle, player-probe and download rows |
| `src/cinebox/config.py` | **Extended** — quality/audio/language preference helpers |

---

## Behavioral Parity Checklist (vs `ani-cli-arabic`)

| Feature | Status |
|---------|--------|
| Startup auto-update | ✅ |
| `cinebox "query"` direct play | ✅ |
| `cinebox -i` fzf pipeline | ✅ |
| `-p` provider override | ✅ |
| `-q` quality override | ✅ |
| Resume 5–85% | ✅ |
| Auto-next (≥85%, 3s countdown) | ✅ |
| Provider fallback chain | ✅ |
| Stream health validation (HEAD) | ✅ |
| JIT batch resolution | ✅ |
| `.part` + Range resume | ✅ |
| HLS → yt-dlp merge | ✅ |
| Readable "cinebox" banner | ✅ |
| Home catalog browse (latest/movies/popular/featured) | ✅ |
| Genre browser with pagination | ✅ |
| Results "L" load more | ✅ |
| Episode jump/range/select-all + progress badges | ✅ |
| History remove/resume + progress | ✅ |
| Favorites remove | ✅ |
| Tabbed settings + clear history/cache | ✅ |
| Persisted playback quality + `ask` picker | ✅ |
| Audio/subtitle language defaults in player | ✅ |
| Player probe + automatic fallback | ✅ |
| Donation link toggle | ✅ |
| Download speed/fragment settings applied | ✅ |

---

**P0–P2 complete. Playback, settings and download preferences now mirror `ani-cli-arabic`'s zero-friction execution model.**