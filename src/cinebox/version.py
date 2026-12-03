"""Version information for cinebox."""

from __future__ import annotations

__version__ = "0.2.1"

# GitHub releases API URL for cinebox
API_RELEASES_URL = "https://api.github.com/repos/hosam00/cinebox/releases/latest"


def parse_version(version: str) -> tuple[int, ...]:
    """Parse version string into tuple of integers for comparison."""
    # Handle version strings like "0.2.1", "1.0.0-beta", etc.
    parts = version.split("-")[0].split(".")
    result = []
    for part in parts:
        try:
            result.append(int(part))
        except ValueError:
            # Handle non-numeric parts (e.g., "1.0.0beta" -> (1, 0, 0))
            num = ""
            for ch in part:
                if ch.isdigit():
                    num += ch
                else:
                    break
            if num:
                result.append(int(num))
    return tuple(result)
