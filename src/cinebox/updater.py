"""Auto-updater for cinebox across platforms and package managers.
Supports PyPI (pip/uv tool/pipx), GitHub releases, and direct uv tool upgrade.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console

from .version import API_RELEASES_URL, __version__, parse_version

console = Console()


def get_latest_pypi_version(timeout: float = 4.0) -> str | None:
    """Fetches the latest version published on PyPI."""
    try:
        resp = httpx.get(
            "https://pypi.org/pypi/cinebox/json",
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code == 200:
            return resp.json().get("info", {}).get("version")
    except Exception:
        pass
    return None


def get_latest_github_release(timeout: float = 4.0) -> dict[str, Any] | None:
    """Fetches the latest release payload from GitHub Releases API."""
    try:
        resp = httpx.get(
            API_RELEASES_URL,
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def detect_install_method() -> str:
    """
    Detects how the application was installed on the user's system:
    - 'uv_tool': Installed via `uv tool install cinebox`
    - 'pipx': Isolated pipx installation
    - 'pip': Standard pip installation
    - 'executable': Bundled standalone binary (PyInstaller)
    - 'source': Running from local git/source checkout
    - 'uv_run': Running via `uv run cinebox` from source
    """
    # Check if running as bundled executable
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return "executable"

    try:
        path_str = Path(__file__).resolve().as_posix()

        # Check if running via `uv run` from source
        if "cinebox" in path_str and "src" in path_str:
            # Check if we're in a git repo
            git_dir = Path(__file__).resolve().parent.parent.parent / ".git"
            if git_dir.exists():
                return "source"

        # Check uv tool install (uv creates isolated environments)
        if "uv" in path_str or "uv-" in sys.prefix:
            # Check if it's a uv tool environment
            if "tool" in path_str or "uv-tool" in path_str:
                return "uv_tool"

        # Check pipx
        if "pipx" in path_str or "pipx" in sys.prefix:
            return "pipx"

        # Check standard pip / uv pip
        if "site-packages" in path_str or "dist-packages" in path_str:
            return "pip"

        # Check local source tree
        if Path(__file__).resolve().parent.name == "cinebox":
            if (Path(__file__).resolve().parent.parent / "pyproject.toml").exists():
                return "source"

    except Exception:
        pass

    return "pip"


def update_uv_tool(latest_ver: str, interactive: bool = False, force: bool = False) -> bool:
    """Handles uv tool updates."""
    console.print(f"\n[cyan]Update available: v{__version__} → v{latest_ver}[/cyan]")
    console.print("[dim]Detected uv tool installation.[/dim]\n")

    if force:
        console.print("[dim]Updating via uv tool...[/dim]\n")
        res = subprocess.run(["uv", "tool", "upgrade", "cinebox"])
        if res.returncode == 0:
            console.print("[green]✓ Updated successfully via uv tool.[/green]")
            return True
        return False

    if interactive:
        try:
            choice = input("Run 'uv tool upgrade cinebox' now? [Y/n]: ").strip().lower()
            if choice in ("", "y", "yes"):
                console.print("[dim]Updating via uv tool...[/dim]\n")
                res = subprocess.run(["uv", "tool", "upgrade", "cinebox"])
                if res.returncode == 0:
                    console.print("[green]✓ Updated successfully via uv tool.[/green]")
                    console.print("Please restart the application.")
                    sys.exit(0)
                else:
                    console.print(f"[yellow]uv tool exited with status {res.returncode}.[/yellow]")
            else:
                console.print("[dim]Update skipped.[/dim]")
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Update cancelled.[/dim]")
    else:
        console.print(
            "[yellow]To update, please run:[/yellow] [bold]uv tool upgrade cinebox[/bold]\n"
        )

    return False


def update_pipx(latest_ver: str, interactive: bool = False, force: bool = False) -> bool:
    """Handles pipx updates."""
    console.print(f"\n[cyan]Update available: v{__version__} → v{latest_ver}[/cyan]")
    console.print("[dim]Detected pipx installation.[/dim]\n")

    if force:
        console.print("[dim]Updating via pipx...[/dim]\n")
        res = subprocess.run(["pipx", "upgrade", "cinebox"])
        if res.returncode == 0:
            console.print("[green]✓ Updated successfully via pipx.[/green]")
            return True
        return False

    if interactive:
        try:
            choice = input("Run 'pipx upgrade cinebox' now? [Y/n]: ").strip().lower()
            if choice in ("", "y", "yes"):
                console.print("[dim]Updating via pipx...[/dim]\n")
                res = subprocess.run(["pipx", "upgrade", "cinebox"])
                if res.returncode == 0:
                    console.print("[green]✓ Updated successfully via pipx.[/green]")
                    console.print("Please restart the application.")
                    sys.exit(0)
            else:
                console.print("[dim]Update skipped.[/dim]")
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Update cancelled.[/dim]")
    else:
        console.print("[yellow]To update, please run:[/yellow] [bold]pipx upgrade cinebox[/bold]\n")

    return False


def update_pip(latest_ver: str, interactive: bool = False, force: bool = False) -> bool:
    """Handles standard pip updates."""
    console.print(f"\n[cyan]Update available: v{__version__} → v{latest_ver}[/cyan]")

    if force or interactive:
        if interactive and not force:
            try:
                choice = input(f"Update to v{latest_ver} via pip now? [Y/n]: ").strip().lower()
                if choice not in ("", "y", "yes"):
                    console.print("[dim]Update skipped.[/dim]")
                    return False
            except (KeyboardInterrupt, EOFError):
                console.print("\n[dim]Update cancelled.[/dim]")
                return False

        console.print("[dim]Downloading update from PyPI...[/dim]\n")
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir", "cinebox"]
        is_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
        if platform.system() != "Windows" and not is_venv:
            cmd.append("--user")

        res = subprocess.run(cmd, capture_output=True, text=True)

        # Handle PEP 668 (externally-managed-environment on Arch/Debian/Ubuntu)
        if res.returncode != 0 and "externally-managed-environment" in res.stderr:
            console.print(
                "[dim]System-managed Python environment detected; "
                "retrying with user override...[/dim]"
            )
            if "--user" not in cmd and not is_venv:
                cmd.append("--user")
            if "--break-system-packages" not in cmd:
                cmd.append("--break-system-packages")
            res = subprocess.run(cmd, capture_output=True, text=True)

        if res.returncode == 0:
            console.print(f"[green]✓ Successfully updated to v{latest_ver}.[/green]")
            if interactive and not force:
                console.print("Please restart the application.")
                sys.exit(0)
            return True

        console.print(f"[red]Update failed: {res.stderr.strip() or 'Unknown error'}[/red]")
        return False
    else:
        console.print(
            "[yellow]To update, please run:[/yellow] [bold]pip install --upgrade cinebox[/bold]\n"
        )

    return False


def update_source(latest_ver: str, interactive: bool = False, force: bool = False) -> bool:
    """Handles source/git updates."""
    console.print(f"\n[cyan]Update available: v{__version__} → v{latest_ver}[/cyan]")
    console.print("[dim]Detected source/git installation.[/dim]\n")

    if force:
        console.print("[dim]Running git pull...[/dim]\n")
        try:
            # Find git root
            git_root = Path(__file__).resolve().parent.parent.parent
            res = subprocess.run(["git", "pull"], cwd=git_root)
            if res.returncode == 0:
                console.print("[green]✓ Updated successfully via git pull.[/green]")
                console.print("Please restart the application.")
                return True
        except Exception:
            pass
        return False

    if interactive:
        try:
            choice = input("Run 'git pull' now? [Y/n]: ").strip().lower()
            if choice in ("", "y", "yes"):
                console.print("[dim]Running git pull...[/dim]\n")
                try:
                    git_root = Path(__file__).resolve().parent.parent.parent
                    res = subprocess.run(["git", "pull"], cwd=git_root)
                    if res.returncode == 0:
                        console.print("[green]✓ Updated successfully via git pull.[/green]")
                        console.print("Please restart the application.")
                        sys.exit(0)
                except Exception:
                    pass
            else:
                console.print("[dim]Update skipped.[/dim]")
        except (KeyboardInterrupt, EOFError):
            console.print("\n[dim]Update cancelled.[/dim]")
    else:
        console.print(
            "[yellow]To update, please run:[/yellow] "
            "[bold]git pull[/bold] in the cinebox source directory\n"
        )

    return False


def update_binary(
    latest_ver: str,
    release_data: dict[str, Any],
    interactive: bool = False,
    force: bool = False,
) -> bool:
    """Downloads and replaces bundled standalone binary."""
    console.print(f"\n[cyan]Update available: v{__version__} → v{latest_ver}[/cyan]")
    console.print("[dim]Downloading executable update from GitHub...[/dim]\n")

    sys_name = platform.system()
    target_name = "windows" if sys_name == "Windows" else "linux"
    download_url = None

    for asset in release_data.get("assets", []):
        name = asset.get("name", "").lower()
        if target_name in name and name.endswith(".exe" if sys_name == "Windows" else ""):
            download_url = asset.get("browser_download_url")
            break

    if not download_url:
        console.print("[yellow]Please download the latest release manually from:[/yellow]")
        console.print(
            f"  {release_data.get('html_url', 'https://github.com/hosam00/cinebox/releases')}"
        )
        return False

    try:
        current_exe = Path(sys.executable).resolve()
        temp_exe = current_exe.with_suffix(".new")
        old_exe = current_exe.with_suffix(".old")

        with httpx.stream("GET", download_url, timeout=60, follow_redirects=True) as resp:
            resp.raise_for_status()
            with open(temp_exe, "wb") as f:
                for chunk in resp.iter_bytes(32768):
                    f.write(chunk)

        if sys_name != "Windows":
            temp_exe.chmod(0o755)

        # In-place executable replacement
        if old_exe.exists():
            old_exe.unlink(missing_ok=True)
        current_exe.rename(old_exe)
        temp_exe.rename(current_exe)

        console.print(f"[green]✓ Successfully replaced binary with v{latest_ver}.[/green]")
        if interactive and not force:
            console.print("Please restart the application.")
            sys.exit(0)
        return True
    except Exception as e:
        console.print(f"[red]Binary update failed: {e}[/red]")
        console.print(f"Download manually: {download_url}")
    return False


def check_for_updates(
    auto_update: bool = False,
    interactive: bool = False,
    force: bool = False,
) -> bool:
    """Checks for newer releases and updates via the appropriate platform package manager."""
    try:
        method = detect_install_method()

        # For source installs, we can check GitHub releases
        if method == "source":
            latest_version = get_latest_github_release()
            if latest_version:
                latest_version = latest_version.get("tag_name", "").lstrip("v")
        else:
            # For package installs, check PyPI
            latest_version = get_latest_pypi_version()

        release_data = None
        if not latest_version:
            release_data = get_latest_github_release()
            if release_data:
                latest_version = release_data.get("tag_name", "").lstrip("v")

        if not latest_version:
            if interactive:
                console.print(
                    "[dim]Unable to fetch latest release version "
                    "(network timeout or offline).[/dim]"
                )
            return False

        if parse_version(latest_version) <= parse_version(__version__):
            if interactive:
                console.print(f"[green]✓ cinebox is up to date (v{__version__}).[/green]")
            return False

        if not auto_update and not interactive and not force:
            return True

        if method == "uv_tool":
            return update_uv_tool(latest_version, interactive=interactive, force=force)
        elif method == "pipx":
            return update_pipx(latest_version, interactive=interactive, force=force)
        elif method == "pip":
            return update_pip(latest_version, interactive=interactive, force=force)
        elif method == "source":
            return update_source(latest_version, interactive=interactive, force=force)
        elif method == "executable":
            if not release_data:
                release_data = get_latest_github_release()
            if release_data:
                return update_binary(
                    latest_version, release_data, interactive=interactive, force=force
                )
        else:
            # Fallback to pip
            return update_pip(latest_version, interactive=interactive, force=force)
    except Exception:
        pass

    return False


def perform_auto_update(timeout: float = 3.0) -> bool:
    """
    Forced automatic updater invoked at launch before the TUI initializes.
    Returns True if an update was applied and the application should restart.
    """
    try:
        method = detect_install_method()
        if method == "source":
            return False

        if method == "uv_tool":
            # For uv tool, check PyPI
            latest_version = get_latest_pypi_version(timeout=timeout)
        else:
            latest_version = get_latest_pypi_version(timeout=timeout)

        release_data = None
        if not latest_version:
            release_data = get_latest_github_release(timeout=timeout)
            if release_data:
                latest_version = release_data.get("tag_name", "").lstrip("v")

        if not latest_version:
            return False

        if parse_version(latest_version) <= parse_version(__version__):
            return False

        console.print(
            f"\n[bold cyan]⚡ New update detected: v{__version__} → v{latest_version}[/bold cyan]"
        )
        console.print("[dim]Performing automatic update...[/dim]")

        if method == "uv_tool":
            return update_uv_tool(latest_version, interactive=False, force=True)
        elif method == "pipx":
            return update_pipx(latest_version, interactive=False, force=True)
        elif method == "pip":
            return update_pip(latest_version, interactive=False, force=True)
        elif method == "executable":
            if not release_data:
                release_data = get_latest_github_release(timeout=6.0)
            if release_data:
                return update_binary(latest_version, release_data, interactive=False, force=True)
        else:
            return update_pip(latest_version, interactive=False, force=True)
    except Exception as e:
        console.print(f"[yellow]Auto-update check encountered error: {e}[/yellow]")
        return False

    return False


def restart_application() -> None:
    """Restarts the application after an update."""
    try:
        console.print("[cyan]Restarting cinebox...[/cyan]\n")
        sys.stdout.flush()
        sys.stderr.flush()

        if getattr(sys, "frozen", False):
            os.execv(sys.executable, sys.argv)
        elif sys.argv[0] and Path(sys.argv[0]).exists() and os.access(sys.argv[0], os.X_OK):
            os.execv(sys.argv[0], sys.argv)
        else:
            os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception:
        console.print("[green]Please restart cinebox to launch the new version.[/green]")
        sys.exit(0)


def get_version_status() -> dict[str, Any] | None:
    """Returns structured version and update status for the active installation method."""
    try:
        method = detect_install_method()
        if method == "source":
            latest_ver = get_latest_github_release()
            if latest_ver:
                latest_ver = latest_ver.get("tag_name", "").lstrip("v")
            else:
                latest_ver = "N/A"
        else:
            latest_ver = get_latest_pypi_version() or "N/A"

        is_outdated = False
        if latest_ver != "N/A" and parse_version(latest_ver) > parse_version(__version__):
            is_outdated = True

        return {
            "current": __version__,
            "latest": latest_ver,
            "is_outdated": is_outdated,
            "install_method": method,
        }
    except Exception:
        return None
