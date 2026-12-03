"""ASCII art banners for cinebox."""

from __future__ import annotations

from rich.text import Text

from . import themes

HEADER_ART = r"""
 ██████╗██╗███╗   ██╗███████╗██████╗  ██████╗ ██╗  ██╗
██╔════╝██║████╗  ██║██╔════╝██╔══██╗██╔═══██╗╚██╗██╔╝
██║     ██║██╔██╗ ██║█████╗  ██████╔╝██║   ██║ ╚███╔╝
██║     ██║██║╚██╗██║██╔══╝  ██╔══██╗██║   ██║ ██╔██╗
╚██████╗██║██║ ╚████║███████╗██████╔╝╚██████╔╝██╔╝ ██╗
 ╚═════╝╚═╝╚═╝  ╚═══╝╚══════╝╚═════╝  ╚═════╝ ╚═╝  ╚═╝
              Stream · Watch · Download
"""

GOODBYE_ART = r"""
 ██████╗██╗███╗   ██╗███████╗██████╗  ██████╗ ██╗  ██╗
██╔════╝██║████╗  ██║██╔════╝██╔══██╗██╔═══██╗╚██╗██╔╝
██║     ██║██╔██╗ ██║█████╗  ██████╔╝██║   ██║ ╚███╔╝
██║     ██║██║╚██╗██║██╔══╝  ██╔══██╗██║   ██║ ██╔██╗
╚██████╗██║██║ ╚████║███████╗██████╔╝╚██████╔╝██╔╝ ██╗
 ╚═════╝╚═╝╚═╝  ╚═══╝╚══════╝╚═════╝  ╚═════╝ ╚═╝  ╚═╝
"""

# Compact fallback for narrower terminals where the full banner wraps.
COMPACT_HEADER = r"""
  ___ ___ _  _ ___ ___  _____  __
 / __|_ _| \| | __| _ )/ _ \ \/ /
| (__ | || .` | _|| _ \ (_) >  <
 \___|___|_|\_|___|___/\___/_/\_\
"""


def get_header_renderable() -> Text:
    """Render the cinebox banner with the active theme's ascii color.

    Uses the full block-art banner when the terminal is wide enough to
    avoid wrapping, otherwise a compact wordmark that never exceeds ~72
    columns.
    """
    import shutil

    if shutil.get_terminal_size().columns >= 80:
        body = HEADER_ART.rstrip()
    else:
        body = COMPACT_HEADER.rstrip()
    return Text.from_markup(f"[bold {themes.COLOR_ASCII}]{body}[/]", justify="center")


def get_goodbye_renderable() -> Text:
    return Text.from_markup(
        f"[bold {themes.COLOR_TITLE}]{GOODBYE_ART.rstrip()}[/]",
        justify="center",
    )
