"""Watch history persistence (relaunch list).

Stores recently played or downloaded titles so the user can jump back
into them from the main menu. A plain JSON file under the config dir.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .config import cache_dir, config_dir, get, write_private

HISTORY_FILE = "history.json"


def _default_path() -> Path:
    path = config_dir() / HISTORY_FILE
    if not path.exists():
        old = cache_dir() / HISTORY_FILE
        if old.exists():
            try:
                write_private(path, old.read_text())
            except OSError:
                pass
    return path


def _as_float(value) -> float:
    """Coerce a stored JSON value to float, defaulting to 0.0."""
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


class HistoryManager:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or _default_path()

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, OSError):
            return []

    def _save(self, entries: list[dict]) -> None:
        write_private(self.path, json.dumps(entries, indent=2))

    def add(self, item: dict) -> None:
        """Record a watched/downloaded item (keyed by imdb_id + season/ep)."""
        if not get("history", "enabled", True):
            return
        key = (item.get("imdb_id"), item.get("season"), item.get("episode"))
        previous = next(
            (
                e
                for e in self._load()
                if (e.get("imdb_id"), e.get("season"), e.get("episode")) == key
            ),
            {},
        )
        entries = [
            e for e in self._load() if (e.get("imdb_id"), e.get("season"), e.get("episode")) != key
        ]
        entry = dict(item)
        # Re-adding a title (for example when playback starts) must not wipe
        # the resume position saved by the previous session.
        for field in ("time_pos", "percent", "duration"):
            if field not in entry and previous.get(field) is not None:
                entry[field] = previous[field]
        entry["last_watched"] = time.time()
        entries.insert(0, entry)
        try:
            max_entries = int(get("history", "max_entries", 50))
        except (TypeError, ValueError):
            max_entries = 50
        self._save(entries[: max(1, max_entries)])

    def list(self) -> list[dict]:
        entries = self._load()
        entries.sort(key=lambda e: e.get("last_watched", 0), reverse=True)
        return entries

    def clear(self) -> None:
        self._save([])

    def remove(self, imdb_id: str, season=None, episode=None) -> None:
        entries = [
            e
            for e in self._load()
            if not (
                e.get("imdb_id") == imdb_id
                and e.get("season") == season
                and e.get("episode") == episode
            )
        ]
        self._save(entries)

    def get_progress(
        self, imdb_id: str, season: int | None = None, episode: int | None = None
    ) -> dict:
        """Find the saved time_pos and percentage for an item."""
        for e in self._load():
            if (
                e.get("imdb_id") == imdb_id
                and e.get("season") == season
                and e.get("episode") == episode
            ):
                return {
                    "time_pos": e.get("time_pos", 0.0),
                    "percent": e.get("percent", 0.0),
                    "duration": e.get("duration", 0.0),
                }
        return {"time_pos": 0.0, "percent": 0.0, "duration": 0.0}

    def progress_for_show(self, imdb_id: str, season: int) -> dict[int, dict]:
        """Return per-episode progress for one season, keyed by episode number."""
        progress: dict[int, dict] = {}
        for e in self._load():
            if e.get("imdb_id") != imdb_id or e.get("season") != season:
                continue
            try:
                episode = int(e.get("episode"))
            except (TypeError, ValueError):
                continue
            progress[episode] = {
                "time_pos": _as_float(e.get("time_pos")),
                "percent": _as_float(e.get("percent")),
                "duration": _as_float(e.get("duration")),
                "last_watched": _as_float(e.get("last_watched")),
            }
        return progress

    def update_progress(
        self, imdb_id: str, season: int | None, episode: int | None, state: dict
    ) -> None:
        """Update playback state for an item in history."""
        entries = self._load()
        found = False
        for e in entries:
            if (
                e.get("imdb_id") == imdb_id
                and e.get("season") == season
                and e.get("episode") == episode
            ):
                e["time_pos"] = state.get("time_pos", 0.0)
                e["percent"] = state.get("percent", 0.0)
                e["duration"] = state.get("duration", 0.0)
                e["last_watched"] = time.time()
                found = True
                break
        if found:
            self._save(entries)
