<div align="center">

# cinebox

**Search, stream, and download movies & TV shows in high definition with subtitles directly from your terminal.**

[![Donate with PayPal](https://img.shields.io/badge/Donate-PayPal-00457C?logo=paypal&logoColor=white)](https://paypal.me/HossamGP?locale.x=en_US&country.x=EG)
[![GitHub Release](https://img.shields.io/github/v/release/hosam00/cinebox?logo=github&label=Release)](https://github.com/hosam00/cinebox/releases)
[![PyPI Version](https://img.shields.io/pypi/v/cinebox?logo=pypi&logoColor=white)](https://pypi.org/project/cinebox/)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/hosam00/cinebox/blob/main/LICENSE)

[![CI Status](https://github.com/hosam00/cinebox/actions/workflows/ci.yml/badge.svg)](https://github.com/hosam00/cinebox/actions/workflows/ci.yml)
[![PyPI Workflow](https://img.shields.io/github/actions/workflow/status/hosam00/cinebox/release.yml?label=PyPI%20Publish&logo=pypi)](https://github.com/hosam00/cinebox/actions/workflows/release.yml)
[![GitHub Stars](https://img.shields.io/github/stars/hosam00/cinebox?style=social)](https://github.com/hosam00/cinebox/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/hosam00/cinebox?style=social)](https://github.com/hosam00/cinebox/network)

</div>

<div align="center">

[What's New](#whats-new) • [Providers](#providers--ecosystem) • [Installation](#installation) • [Usage](#usage--cli-guide) • [Shortcuts](#keyboard-shortcuts) • [Configuration](#configuration) • [Contributors](#contributors)

</div>

---

## What's New

cinebox is a zero-friction terminal streamer/downloader for movies and TV shows. It resolves IMDb IDs through a provider chain, validates stream health, and hands off to your player of choice (mpv/VLC) or to yt-dlp for downloads.

| Feature | Highlights |
| --- | --- |
| **Provider Fallback Chain** | `imdb_su` (primary) → `vidsrc` (fallback) with automatic stream health validation (HEAD/Range requests). |
| **Catalog Browsing** | Cinemeta-backed browse: Latest series, Popular movies, Featured, Genres — with pagination (`L` to load more). |
| **Episode Picker** | Per-episode progress bars, `✓` watched at ≥85%, `●` last watched, `g` jump, `r` range (`1-12`, `3,5`), `a`/`n` all/none, `Space` toggle, `d` download marked. |
| **History & Favorites** | Resume exact timestamp (`↵`), reopen episode list (`e`), remove (`r`), add/remove favorites (`f`). |
| **Subtitles** | Keyless YIFY/SubSource + optional OpenSubtitles; auto-download by configured language order; tracks sorted by preference. |
| **Playback Polish** | Persisted quality (`1080p/720p/480p/best/ask`), audio language (`--alang`), subtitle language (`--slang`/`--sub-language`), player probe with automatic fallback. |
| **fzf Pipeline** | `cinebox -i "query"` → Title → Episode → Action (Play/Download/Quality) without full TUI. |
| **Configurable** | 17 themes, download concurrency/speed limits, Discord Rich Presence, donation toggle, poster scale, Discord client ID. |
| **Auto-Update** | `--update` flag + background auto-update on startup (configurable). |

---

## Providers & Ecosystem

Switch providers in Settings (`S` / `c` / `O`) or via the `-p` CLI flag:

| Provider | CLI Key | Role | Notes |
| --- | --- | --- | --- |
| **imdb_su** | `imdb_su` | Primary | Follows embed chain → vaplayer stream API; returns multi-quality HLS + subtitles. |
| **vidsrc** | `vidsrc` | Fallback | Best-effort embed source; browser-gated results skipped; health-checked before use. |

> Providers are tried in priority order. New providers can be dropped into `src/cinebox/providers/` and are auto-discovered.

---

## Installation

### Prerequisites

- **Python 3.11+**
- **mpv** (recommended) or **VLC** — for playback
- **yt-dlp** + **ffmpeg** on `PATH` — for downloads
- **fzf** (optional) — for `cinebox -i` pipeline

### Option 1: PyPI via pip (Linux, macOS, Windows)

```bash
# Install latest stable
pipx install cinebox
# or
uv tool install cinebox

# Run
cinebox
```

### Option 2: Run without installing

```bash
uvx cinebox
```

### Option 3: Build from Source

```bash
git clone https://github.com/hosam00/cinebox
cd cinebox
uv sync --group dev
uv run cinebox
```

---

## Usage & CLI Guide

### 1. Full Terminal UI (Default)

Launch the interactive home screen with catalog browsing, search, history, favorites, and settings:

```bash
cinebox
```

### 2. Direct Query — Search & Play

```bash
cinebox "the matrix"        # search → pick → play
cinebox "breaking bad" -t tv
```

### 3. Fast fzf Pipeline (`-i`)

```bash
cinebox -i "dune"           # Title → Episode → Action (Play/Download/Quality)
cinebox -i "game of thrones"
```

### 4. Provider Override (`-p`)

```bash
cinebox -p vidsrc "dune"
cinebox -p imdb_su "inception"
```

### 5. Quality Override (`-q`)

```bash
cinebox -q 720p "the matrix"
cinebox -q best "breaking bad" -t tv
```

### 6. Direct Play by IMDb ID

```bash
cinebox play tt0133093
cinebox play tt0944947 -t tv -s 1 -e 1
```

### 7. Download

```bash
cinebox download "the matrix" -q 720p
cinebox download "breaking bad" -t tv
```

### 8. Update

```bash
cinebox --update            # check & install now
cinebox --no-update         # skip auto-update this run
```

---

## Keyboard Shortcuts

### Main TUI Navigation

| Key | Action |
| --- | --- |
| `↑` / `↓` | Navigate lists and menus |
| `Enter` / `↵` | Select / Play / Search |
| `e` | Latest episodes (TV) |
| `m` | Popular movies |
| `p` | Popular (mixed) |
| `r` | Featured (high IMDb rating) |
| `g` | Browse genres |
| `L` | Load more results (pagination) |
| `f` | Toggle favorite (in results) |
| `h` / `l` | History / Favorites |
| `s` / `c` / `o` | Open Settings |
| `p` | Switch provider |
| `n` | Changelog |
| `d` | Donate (toggleable via `ui.show_donation`) |
| `b` / `ESC` | Back |
| `q` / `Q` / `Ctrl+C` | Quit |

### Episode Picker

| Key | Action |
| --- | --- |
| `Space` | Toggle episode mark |
| `a` / `A` | Select all episodes |
| `n` / `N` | Clear all marks |
| `g` / `G` | Jump to episode number |
| `r` / `R` | Mark range (`1-12`, `3,5`, `all`) |
| `Enter` | Play highlighted (or marked if any) |
| `d` | Download marked / highlighted |
| `b` | Back to season list |

### History Menu

| Key | Action |
| --- | --- |
| `↵` / `Enter` | Resume from saved position |
| `e` / `E` | Reopen show's episode list |
| `r` / `R` | Remove entry |
| `b` | Back |

### Quality Menu

| Key | Action |
| --- | --- |
| `Enter` | Watch at highlighted quality |
| `d` | Download at highlighted quality |
| `b` | Back |

### Video Player (mpv)

| Key | Action |
| --- | --- |
| `Space` | Pause / Resume |
| `←` / `→` | Seek -5s / +5s |
| `[` / `]` | Decrease / Increase speed |
| `F` | Toggle fullscreen |
| `9` / `0` | Volume down / up |
| `Q` | Quit (saves exact resume timestamp) |

---

## Configuration

First run creates `~/.config/cinebox/config.toml` (permissions `0600`). Edit from TUI with `S` or manually:

```toml
[player]
default = "mpv"            # mpv | vlc | ask | celluloid | iina | syncplay | mpc-hc
quality = "1080p"          # 1080p | 720p | 480p | best | ask
audio_lang = "jpn,ja,eng,en"
fullscreen = true
auto_next = true
extra_args = []

[download]
movies_dir = "~/Movies"
tv_dir = "~/Movies/TV"
quality = "1080p"
parallel_fragments = 3     # yt-dlp --concurrent-fragments
parallel_downloads = 2     # batch/fzf concurrency
speed_limit = "unlimited"  # e.g. "2M", "500K", "1.5MB"

[provider]
primary = "imdb_su"
fallback_enabled = true

[subtitle]
enabled = true
source = "auto"            # auto | provider | yifysubtitles | subsource | opensubtitles
default_lang = "en"
auto_download = false
languages = ["en", "ar"]   # priority order for auto-pick & player --slang

[opensubtitles]
enabled = true
api_key = ""               # app key from opensubtitles.com
username = ""
password = ""

[cache]
enabled = true
ttl_hours = 24

[ui]
theme = "blue"             # blue, red, green, purple, cyan, yellow, pink, orange, teal, magenta, lime, coral, lavender, gold, mint, rose, sunset
poster_scale = 1.0
show_donation = true

[discord]
enabled = false
client_id = ""

[history]
enabled = true
max_entries = 50

[updater]
auto_update = true

[stardima]
language = "dub"
include_unknown = false
```

> **Security**: OpenSubtitles credentials are stored in plaintext. Never commit or share `config.toml`. Rotate exposed credentials.

---

## How It Works

```text
 IMDb suggestions + keyword providers
       │
       ▼
  ┌─────────┐    resolve     ┌─────────────────────────┐
  │ cinebox │ ─────────────▶ │ provider chain          │
  └─────────┘                │ imdb_su → vidsrc → ...  │
       │                     └────────────┬────────────┘
       │ download                         │ play
       ▼                                  ▼
    yt-dlp                            mpv / VLC
```

1. **Search** — IMDb public suggestions + keyword providers (merged, deduped).
2. **Resolve** — Provider turns IMDb ID into HLS/MP4 URL + required headers.
3. **Play** — mpv/VLC receives URL + `Referer`, `Origin`, `User-Agent`. VLC 3 lacks custom `Origin` support.
4. **Download** — yt-dlp with configured `parallel_fragments`, `speed_limit`, quality selector. Subtitles passed to player, not muxed.

---

## Project Structure

```text
src/cinebox/
├── __init__.py       CLI, TUI orchestration, playback loop
├── config.py         configuration, paths, defaults, helpers
├── models.py         SearchResult, StreamInfo, SubtitleTrack, Episode
├── search.py         IMDb suggestions + keyword provider merge
├── metadata.py       cached IMDb metadata enrichment
├── player.py         PlayerManager (mpv, vlc, celluloid, iina, syncplay, mpc-hc) + MpvTracker
├── downloader.py     yt-dlp wrapper, chunked HTTP, batch download, progress dashboard
├── subtitles.py      YIFY, SubSource, OpenSubtitles fetchers + pick_track
├── settings.py       tabbed settings catalog + editor
├── history.py        watch history with progress persistence
├── favorites.py      saved titles
├── discord_rpc.py    optional Rich Presence
├── catalog.py        Cinemeta browse (latest/popular/featured/genres)
├── fzf_mode.py       fast fzf pipeline (Title → Episode → Action)
├── providers/        legacy provider chain
├── providers_new/    new manager: fallback chain + health checks
├── ui/               themes, posters, components, terminal handling
└── utils.py          http client, logging, retries, stream validation
```

---

## Development

```bash
uv sync --group dev
uv run pytest --cov=src/cinebox
uv run ruff check src tests
uv run ruff format --check src tests
uv build
```

Test suite is hermetic (no network). CI runs on Python 3.11–3.14.

<details>
<summary><strong>Adding a provider</strong></summary>

```python
from cinebox.models import MediaType, StreamInfo
from cinebox.providers.base import BaseProvider


class ExampleProvider(BaseProvider):
    name = "example"
    priority = 40  # lower = first; imdb_su=10, vidsrc=20

    def resolve(
        self,
        imdb_id: str,
        media_type: MediaType,
        season: int | None = None,
        episode: int | None = None,
    ) -> StreamInfo:
        ...
```
No registry edits — subclasses auto-discovered.
</details>

---

## Troubleshooting

| Issue | Fix |
| --- | --- |
| No stream found | Providers fluctuate. Retry, try another title, `cinebox -v` for logs. |
| VLC won't open stream | VLC 3 cannot send custom `Origin`. Use mpv. |
| Downloads fail | Ensure `yt-dlp` and `ffmpeg` are on `PATH`. |
| Subtitles missing | Keyless sources incomplete. Configure OpenSubtitles. |
| Terminal rendering broken | Need ≥80 columns. Non-TTY falls back to numbered menus. |

---

## Contributors

| | |
| --- | --- |
| **@hosam00** | Creator & Lead Developer |

Want to contribute? Issues and PRs welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

---

## License

[MIT](https://github.com/hosam00/cinebox/blob/main/LICENSE)

<div align="center">

**For content you have the right to consume.** `cinebox` indexes publicly accessible streams and hosts no media. Providers and their CDNs may change or break at any time. Use at your own risk and respect copyright.

<br><br>

[![Donate with PayPal](https://img.shields.io/badge/Support%20this%20project-PayPal-00457C?logo=paypal&logoColor=white)](https://paypal.me/HossamGP?locale.x=en_US&country.x=EG)

<br><br>

**Star** • **Report Bug** • **Discussions**

</div>