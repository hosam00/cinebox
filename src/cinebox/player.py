"""Media player management: launch MPV, VLC, Celluloid, IINA, Syncplay, MPC-HC
with the resolved stream. Includes MPV IPC tracker for real-time playback state.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from .models import StreamInfo
from .utils import Log, ensure_command, validate_stream_url


class MpvTracker:
    """High-performance real-time MPV IPC state tracker.

    Continuously queries and observes playback position, duration, percentage,
    paused state, and completion status via MPV's Unix socket/Windows named pipe.
    """

    def __init__(self, sock_path: str):
        self.sock_path = sock_path
        self.state: dict[str, Any] = {
            "time_pos": 0.0,
            "duration": 0.0,
            "percent": 0.0,
            "paused": False,
            "completed": False,
        }
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        sock: Any = None
        is_windows = os.name == "nt"

        # Connect to MPV IPC socket (retry up to 30 times / 3 seconds)
        for _ in range(30):
            if self._stop_event.is_set():
                return
            try:
                if is_windows:
                    sock = open(self.sock_path, "r+b", buffering=0)
                    break
                else:
                    if os.path.exists(self.sock_path):
                        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        sock.settimeout(0.5)
                        sock.connect(self.sock_path)
                        break
            except Exception:
                pass
            time.sleep(0.1)

        if not sock:
            return

        def send_data(payload: dict[str, Any]) -> None:
            try:
                raw = (json.dumps(payload) + "\n").encode("utf-8")
                if is_windows:
                    sock.write(raw)
                    sock.flush()
                else:
                    sock.sendall(raw)
            except Exception:
                pass

        # Register observe_property subscriptions
        for sub_id, prop_name in [
            (1, "time-pos"),
            (2, "duration"),
            (3, "percent-pos"),
            (4, "pause"),
            (5, "eof-reached"),
        ]:
            send_data({"command": ["observe_property", sub_id, prop_name]})

        buffer = ""

        try:
            while not self._stop_event.is_set():
                # 1. Query properties via heartbeat request IDs
                send_data({"command": ["get_property", "time-pos"], "request_id": 101})
                send_data({"command": ["get_property", "duration"], "request_id": 102})
                send_data({"command": ["get_property", "percent-pos"], "request_id": 103})
                send_data({"command": ["get_property", "pause"], "request_id": 104})
                send_data({"command": ["get_property", "eof-reached"], "request_id": 105})

                # 2. Read available incoming responses
                try:
                    if is_windows:
                        chunk = sock.read(2048)
                        if not chunk:
                            break
                        chunk_str = chunk.decode("utf-8", errors="ignore")
                    else:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        chunk_str = chunk.decode("utf-8", errors="ignore")

                    buffer += chunk_str
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except Exception:
                            continue

                        req_id = msg.get("request_id")
                        name = msg.get("name")
                        val = msg.get("data")

                        if val is not None:
                            if req_id == 101 or name == "time-pos":
                                try:
                                    self.state["time_pos"] = round(float(val), 1)
                                except (ValueError, TypeError):
                                    pass
                            elif req_id == 102 or name == "duration":
                                try:
                                    self.state["duration"] = round(float(val), 1)
                                except (ValueError, TypeError):
                                    pass
                            elif req_id == 103 or name == "percent-pos":
                                try:
                                    self.state["percent"] = round(float(val), 1)
                                except (ValueError, TypeError):
                                    pass
                            elif req_id == 104 or name == "pause":
                                self.state["paused"] = bool(val)
                            elif req_id == 105 or name == "eof-reached":
                                if bool(val):
                                    self.state["completed"] = True

                        if msg.get("event") == "end-file" and msg.get("reason") == "eof":
                            self.state["completed"] = True

                except TimeoutError:
                    pass
                except Exception:
                    break

                # 3. Calculate derived percentage and completion
                t_pos = self.state["time_pos"]
                t_dur = self.state["duration"]
                t_pct = self.state["percent"]

                if t_pct <= 0 and t_dur > 0 and t_pos > 0:
                    self.state["percent"] = round((t_pos / t_dur) * 100, 1)

                if self.state["percent"] >= 85 or (t_dur > 0 and t_dur - t_pos < 35):
                    self.state["completed"] = True

                time.sleep(0.4)

        finally:
            try:
                sock.close()
            except Exception:
                pass


class PlayerManager:
    """Manages player detection, selection, and launching."""

    def __init__(self, rpc_manager: Any = None, console: Any = None):
        self.temp_mpv_path: str | None = None
        self.rpc_manager = rpc_manager
        self.console = console

    def get_mpv_path(self) -> str | None:
        """Get path to MPV executable, handling bundled and development environments."""
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            exe_name = "mpv.exe" if os.name == "nt" else "mpv"
            bundled_mpv = os.path.join(sys._MEIPASS, "mpv", exe_name)
            if os.path.exists(bundled_mpv):
                if not self.temp_mpv_path or not os.path.exists(self.temp_mpv_path):
                    temp_dir = tempfile.mkdtemp(prefix="cinebox_mpv_")
                    self.temp_mpv_path = os.path.join(temp_dir, exe_name)
                    shutil.copy2(bundled_mpv, self.temp_mpv_path)
                    if os.name != "nt":
                        st = os.stat(self.temp_mpv_path)
                        os.chmod(self.temp_mpv_path, st.st_mode | 0o111)
                return self.temp_mpv_path
        else:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            exe_name = "mpv.exe" if os.name == "nt" else "mpv"

            dev_mpv = os.path.join(base_dir, "mpv", exe_name)
            if os.path.exists(dev_mpv):
                return dev_mpv

            local_mpv = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mpv", exe_name)
            if os.path.exists(local_mpv):
                return local_mpv

            if shutil.which("mpv"):
                return "mpv"

            return "mpv"

    def cleanup_temp_mpv(self) -> None:
        if self.temp_mpv_path and os.path.exists(self.temp_mpv_path):
            try:
                temp_dir = os.path.dirname(self.temp_mpv_path)
                shutil.rmtree(temp_dir, ignore_errors=True)
            except (OSError, PermissionError):
                pass

    def get_available_players(self) -> dict[str, str]:
        """Detect available video players on the system."""
        players: dict[str, str] = {}

        # Check MPV
        mpv_path = self.get_mpv_path()
        if mpv_path == "mpv":
            if shutil.which("mpv"):
                players["MPV"] = "mpv"
        elif os.path.exists(mpv_path):
            players["MPV"] = mpv_path

        # Check Celluloid (Linux GTK MPV frontend)
        celluloid_path = shutil.which("celluloid")
        if not celluloid_path:
            celluloid_path = shutil.which("io.github.celluloid_player.Celluloid")
        if celluloid_path:
            players["Celluloid"] = celluloid_path

        # Check IINA (macOS MPV frontend)
        iina_path = shutil.which("iina-cli") or shutil.which("iina")
        if not iina_path and sys.platform == "darwin":
            mac_paths = [
                "/Applications/IINA.app/Contents/MacOS/iina-cli",
                os.path.expanduser("~/Applications/IINA.app/Contents/MacOS/iina-cli"),
            ]
            for p in mac_paths:
                if os.path.exists(p):
                    iina_path = p
                    break
        if iina_path:
            players["IINA"] = iina_path

        # Check Syncplay (Multi-user sync)
        syncplay_path = shutil.which("syncplay")
        if syncplay_path:
            players["Syncplay"] = syncplay_path

        # Check VLC
        vlc_path = shutil.which("vlc")
        if not vlc_path:
            if os.name == "nt":
                paths = [
                    r"C:\Program Files\VideoLAN\VLC\vlc.exe",
                    r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
                ]
                for p in paths:
                    if os.path.exists(p):
                        vlc_path = p
                        break
            elif sys.platform == "darwin":
                paths = [
                    "/Applications/VLC.app/Contents/MacOS/VLC",
                    os.path.expanduser("~/Applications/VLC.app/Contents/MacOS/VLC"),
                ]
                for p in paths:
                    if os.path.exists(p):
                        vlc_path = p
                        break
        if vlc_path:
            players["VLC"] = vlc_path

        # Check MPC-HC (Windows)
        mpc_path = shutil.which("mpc-hc64") or shutil.which("mpc-hc")
        if not mpc_path and os.name == "nt":
            paths = [
                r"C:\Program Files\MPC-HC\mpc-hc64.exe",
                r"C:\Program Files\MPC-HC\mpc-hc.exe",
                r"C:\Program Files (x86)\MPC-HC\mpc-hc.exe",
                r"C:\Program Files\K-Lite Codec Pack\MPC-HC64\mpc-hc64.exe",
            ]
            for p in paths:
                if os.path.exists(p):
                    mpc_path = p
                    break
        if mpc_path:
            players["MPC-HC"] = mpc_path

        return players

    def select_player(self, preferred: str = "ask") -> str | None:
        """Select a player, either by preference or interactively."""
        available = self.get_available_players()
        if not available:
            return None

        req_p = preferred.lower()
        if req_p in ("mpv", "celluloid", "iina", "syncplay", "vlc", "mpc-hc", "mpc"):
            for p_name in available:
                if req_p in p_name.lower():
                    return p_name

        # If only one player, use it
        if len(available) == 1:
            return list(available.keys())[0]

        # Interactive selection
        if self.console:
            from rich.align import Align
            from rich.panel import Panel
            from rich.prompt import Prompt
            from rich.text import Text

            player_names = list(available.keys())
            options_text = "\n".join([f"[{i + 1}] {name}" for i, name in enumerate(player_names)])
            panel = Panel(
                options_text,
                title=Text("Select Video Player", style="bold cyan"),
                border_style="cyan",
                padding=(1, 4),
            )
            self.console.print()
            self.console.print(Align.center(panel))

            choice = Prompt.ask(
                "Enter the number of the player",
                choices=[str(i + 1) for i in range(len(player_names))],
                default="1",
                console=self.console,
            )
            return player_names[int(choice) - 1]
        else:
            # Fallback: prefer MPV, then first available
            if "MPV" in available:
                return "MPV"
            return list(available.keys())[0]

    def play(
        self,
        url: str,
        title: str,
        player_type: str = "ask",
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        """Launch selected player with the stream URL and return playback info.

        ``subtitle_langs`` is a comma-separated preference list such as
        ``en,ar`` passed to the player so embedded tracks follow the saved
        subtitle defaults.
        """
        available_players = self.get_available_players()
        default_result = {"time_pos": 0.0, "duration": 0.0, "percent": 0.0, "completed": False}

        if not available_players:
            msg = (
                "No video players found on your computer. "
                "Please download and install MPV or VLC Media Player."
            )
            if self.console:
                from rich.text import Text

                self.console.print(Text(msg, style="bold red"))
                input("Press Enter to continue...")
            else:
                print(msg, file=sys.stderr)
                input("Press Enter to continue...")
            return default_result

        selected_player = self.select_player(player_type)
        if not selected_player:
            return default_result

        try:
            if selected_player == "MPV":
                return self._play_mpv(
                    url,
                    title,
                    available_players["MPV"],
                    start_time=start_time,
                    audio_lang=audio_lang,
                    subtitle_langs=subtitle_langs,
                    subtitles_enabled=subtitles_enabled,
                    headers=headers,
                    fullscreen=fullscreen,
                    subtitle_file=subtitle_file,
                )
            elif selected_player == "Celluloid":
                return self._play_celluloid(
                    url,
                    title,
                    available_players["Celluloid"],
                    start_time=start_time,
                    audio_lang=audio_lang,
                    subtitle_langs=subtitle_langs,
                    subtitles_enabled=subtitles_enabled,
                    headers=headers,
                    fullscreen=fullscreen,
                    subtitle_file=subtitle_file,
                )
            elif selected_player == "IINA":
                return self._play_iina(
                    url,
                    title,
                    available_players["IINA"],
                    start_time=start_time,
                    audio_lang=audio_lang,
                    subtitle_langs=subtitle_langs,
                    subtitles_enabled=subtitles_enabled,
                    headers=headers,
                    fullscreen=fullscreen,
                    subtitle_file=subtitle_file,
                )
            elif selected_player == "Syncplay":
                return self._play_syncplay(
                    url,
                    title,
                    available_players["Syncplay"],
                    start_time=start_time,
                    audio_lang=audio_lang,
                    subtitle_langs=subtitle_langs,
                    subtitles_enabled=subtitles_enabled,
                    headers=headers,
                    fullscreen=fullscreen,
                    subtitle_file=subtitle_file,
                )
            elif selected_player == "VLC":
                return self._play_vlc(
                    url,
                    title,
                    available_players["VLC"],
                    start_time=start_time,
                    audio_lang=audio_lang,
                    subtitle_langs=subtitle_langs,
                    subtitles_enabled=subtitles_enabled,
                    headers=headers,
                    fullscreen=fullscreen,
                    subtitle_file=subtitle_file,
                )
            elif selected_player == "MPC-HC":
                return self._play_mpc(
                    url,
                    title,
                    available_players["MPC-HC"],
                )
        except Exception as e:
            if self.console:
                from rich.text import Text

                self.console.print(Text(f"Error launching player: {str(e)}", style="bold red"))
                input("Press Enter to continue...")
            else:
                print(f"Error launching player: {str(e)}", file=sys.stderr)
                input("Press Enter to continue...")
        return default_result

    def _build_common_args(
        self,
        url: str,
        title: str,
        start_time: float,
        audio_lang: str | None,
        headers: dict[str, str] | None,
        fullscreen: bool,
        subtitle_file: str | None,
        mpv_compat: bool = False,
    ) -> list[str]:
        """Build common player arguments for MPV-compatible players."""
        args: list[str] = []

        # Determine dynamic referer
        referer = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            referer = f"{p.scheme}://{p.netloc}/"

        # Base args
        if mpv_compat:
            args.extend(
                [
                    "--fullscreen" if fullscreen else "--no-fullscreen",
                    "--force-window=yes",
                    "--keep-open=yes",
                    "--ontop",
                ]
            )
        else:
            if fullscreen:
                args.append("--fullscreen")

        if start_time and start_time > 0:
            if mpv_compat:
                args.append(f"--start={start_time}")
            else:
                args.append(f"--start-time={int(start_time)}")

        # Audio language
        if audio_lang:
            args.append(f"--alang={audio_lang}")
        elif mpv_compat:
            args.append("--alang=jpn,ja,eng,en")

        # Headers
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ref = referer
        extra_headers: list[str] = []
        for header_name, header_value in (headers or {}).items():
            if not header_value:
                continue
            lower_k = str(header_name).strip().lower()
            if lower_k == "user-agent":
                ua = str(header_value).strip()
            elif lower_k == "referer":
                ref = str(header_value).strip()
            else:
                extra_headers.append(f"{header_name}: {header_value}")

        if ua:
            args.append(f"--user-agent={ua}")
        if ref:
            args.append(f"--referrer={ref}")
        for header_field in extra_headers:
            if mpv_compat:
                args.append(f"--http-header-fields={header_field}")
            else:
                args.append(f"--http-header-fields={header_field}")

        # Subtitle file
        if subtitle_file:
            args.append(f"--sub-file={subtitle_file}")

        args.append(url)
        return args

    def _play_mpv(
        self,
        url: str,
        title: str,
        mpv_path: str,
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        if not mpv_path or (mpv_path != "mpv" and not os.path.exists(mpv_path)):
            raise FileNotFoundError(f"MPV not found at: {mpv_path}")

        # Setup IPC Socket
        is_win = os.name == "nt"
        ipc_id = f"cinebox_mpv_{os.getpid()}_{int(time.time() * 1000)}"
        if is_win:
            sock_path = f"\\\\.\\pipe\\{ipc_id}"
        else:
            sock_path = os.path.join(tempfile.gettempdir(), f"{ipc_id}.sock")
            if os.path.exists(sock_path):
                try:
                    os.remove(sock_path)
                except Exception:
                    pass

        # MPV arguments
        mpv_args = [
            mpv_path,
            "--fullscreen",
            "--force-window=yes",
            "--keep-open=yes",
            "--ontop",
            "--cache=yes",
            "--demuxer-max-bytes=300MiB",
            "--demuxer-max-back-bytes=100MiB",
            "--demuxer-readahead-secs=600",
            "--cache-secs=600",
            "--cache-pause=yes",
            "--cache-pause-wait=3",
            "--cache-pause-initial=no",
            f"--input-ipc-server={sock_path}",
            "--hr-seek=yes",
            "--hr-seek-framedrop=yes",
            "--stream-buffer-size=16MiB",
            "--network-timeout=15",
            "--tls-verify=no",
            "--hwdec=auto-safe",
            "--vo=gpu",
            "--profile=fast",
            "--sub-auto=fuzzy",
            "--really-quiet",
            "--terminal=no",
            "--msg-level=all=no",
            f"--force-media-title={title}",
        ]

        if start_time and start_time > 0:
            mpv_args.append(f"--start={start_time}")
        else:
            mpv_args.append("--start=0")

        mpv_args.append(f"--alang={audio_lang or 'jpn,ja,eng,en'}")
        if subtitles_enabled:
            mpv_args.append(f"--slang={subtitle_langs or 'ara,ar,eng,en'}")
        else:
            mpv_args.append("--sid=no")

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ref = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            ref = f"{p.scheme}://{p.netloc}/"

        extra_headers: list[str] = []
        for header_name, header_value in (headers or {}).items():
            if not header_value:
                continue
            lower_k = str(header_name).strip().lower()
            if lower_k == "user-agent":
                ua = str(header_value).strip()
            elif lower_k == "referer":
                ref = str(header_value).strip()
            else:
                extra_headers.append(f"{header_name}: {header_value}")

        if ua:
            mpv_args.append(f"--user-agent={ua}")
        if ref:
            mpv_args.append(f"--referrer={ref}")
        for header_field in extra_headers:
            mpv_args.append(f"--http-header-fields={header_field}")

        if subtitle_file:
            mpv_args.append(f"--sub-file={subtitle_file}")

        mpv_args.append(url)

        # Terminal handling
        if sys.stdin.isatty():
            import termios
            import tty

            fd = sys.stdin.fileno()
            old_settings = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

        tracker = MpvTracker(sock_path)
        tracker.start()

        Log.debug(f"Exec MPV: {' '.join(mpv_args)}")
        t_start = time.time()
        result = subprocess.run(
            mpv_args,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        _ = time.time() - t_start
        if result.returncode != 0 and result.stderr:
            Log.error(f"MPV error output: {result.stderr.strip()}")

        tracker.stop()

        if not is_win and os.path.exists(sock_path):
            try:
                os.remove(sock_path)
            except Exception:
                pass

        if result.returncode != 0:
            if self.console:
                from rich.text import Text

                self.console.print(
                    Text(
                        "⚠ Stream closed or unreachable. Select another server if playback failed.",
                        style="bold yellow",
                    )
                )
                time.sleep(1.0)

        return tracker.state

    def _play_celluloid(
        self,
        url: str,
        title: str,
        celluloid_path: str,
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        if not celluloid_path:
            raise FileNotFoundError("Celluloid not found")

        referer = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            referer = f"{p.scheme}://{p.netloc}/"

        args = [celluloid_path]
        if start_time and start_time > 0:
            args.append(f"--mpv-start={start_time}")
        if audio_lang:
            args.append(f"--mpv-alang={audio_lang}")
        if not subtitles_enabled:
            args.append("--mpv-sid=no")
        elif subtitle_langs:
            args.append(f"--mpv-slang={subtitle_langs}")

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ref = referer
        extra_headers: list[str] = []
        for header_name, header_value in (headers or {}).items():
            if not header_value:
                continue
            lower_k = str(header_name).strip().lower()
            if lower_k == "user-agent":
                ua = str(header_value).strip()
            elif lower_k == "referer":
                ref = str(header_value).strip()
            else:
                extra_headers.append(f"{header_name}: {header_value}")

        if ua:
            args.append(f"--mpv-user-agent={ua}")
        if ref:
            args.append(f"--mpv-referrer={ref}")
        for header_field in extra_headers:
            args.append(f"--mpv-http-header-fields={header_field}")

        if subtitle_file:
            args.append(f"--mpv-sub-file={subtitle_file}")

        args.append(url)

        t_start = time.time()
        subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elapsed = time.time() - t_start
        return {
            "time_pos": start_time + elapsed,
            "duration": 0.0,
            "percent": 0.0,
            "completed": False,
        }

    def _play_iina(
        self,
        url: str,
        title: str,
        iina_path: str,
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        if not iina_path:
            raise FileNotFoundError("IINA not found")

        referer = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            referer = f"{p.scheme}://{p.netloc}/"

        args = [iina_path, "--keep-running"]
        if start_time and start_time > 0:
            args.append(f"--mpv-start={start_time}")
        if audio_lang:
            args.append(f"--mpv-alang={audio_lang}")
        if not subtitles_enabled:
            args.append("--mpv-sid=no")
        elif subtitle_langs:
            args.append(f"--mpv-slang={subtitle_langs}")

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ref = referer
        extra_headers: list[str] = []
        for header_name, header_value in (headers or {}).items():
            if not header_value:
                continue
            lower_k = str(header_name).strip().lower()
            if lower_k == "user-agent":
                ua = str(header_value).strip()
            elif lower_k == "referer":
                ref = str(header_value).strip()
            else:
                extra_headers.append(f"{header_name}: {header_value}")

        if ua:
            args.append(f"--mpv-user-agent={ua}")
        if ref:
            args.append(f"--mpv-referrer={ref}")
        for header_field in extra_headers:
            args.append(f"--mpv-http-header-fields={header_field}")

        if subtitle_file:
            args.append(f"--mpv-sub-file={subtitle_file}")

        args.append(url)

        t_start = time.time()
        subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elapsed = time.time() - t_start
        return {
            "time_pos": start_time + elapsed,
            "duration": 0.0,
            "percent": 0.0,
            "completed": False,
        }

    def _play_syncplay(
        self,
        url: str,
        title: str,
        syncplay_path: str,
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        if not syncplay_path:
            raise FileNotFoundError("Syncplay not found")

        args = [syncplay_path, url]
        mpv_args: list[str] = []
        if start_time and start_time > 0:
            mpv_args.append(f"--start={start_time}")
        if audio_lang:
            mpv_args.append(f"--alang={audio_lang}")
        if not subtitles_enabled:
            mpv_args.append("--sid=no")
        elif subtitle_langs:
            mpv_args.append(f"--slang={subtitle_langs}")

        referer = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            referer = f"{p.scheme}://{p.netloc}/"

        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        ref = referer
        extra_headers: list[str] = []
        for header_name, header_value in (headers or {}).items():
            if not header_value:
                continue
            lower_k = str(header_name).strip().lower()
            if lower_k == "user-agent":
                ua = str(header_value).strip()
            elif lower_k == "referer":
                ref = str(header_value).strip()
            else:
                extra_headers.append(f"{header_name}: {header_value}")

        if ua:
            mpv_args.append(f"--user-agent={ua}")
        if ref:
            mpv_args.append(f"--referrer={ref}")
        for header_field in extra_headers:
            mpv_args.append(f"--http-header-fields={header_field}")

        if mpv_args:
            args.extend(["--"] + mpv_args)

        t_start = time.time()
        subprocess.run(args, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elapsed = time.time() - t_start
        return {
            "time_pos": start_time + elapsed,
            "duration": 0.0,
            "percent": 0.0,
            "completed": False,
        }

    def _play_vlc(
        self,
        url: str,
        title: str,
        vlc_path: str,
        start_time: float = 0.0,
        audio_lang: str | None = None,
        subtitle_langs: str | None = None,
        subtitles_enabled: bool = True,
        headers: dict[str, str] | None = None,
        fullscreen: bool = True,
        subtitle_file: str | None = None,
    ) -> dict[str, Any]:
        if not vlc_path:
            raise FileNotFoundError("VLC not found")

        referer = ""
        parsed_url = url.split("?", 1)[0]
        if "://" in parsed_url:
            from urllib.parse import urlparse

            p = urlparse(parsed_url)
            referer = f"{p.scheme}://{p.netloc}/"

        header_map = {str(k): str(v) for k, v in (headers or {}).items() if v}
        vlc_args = [
            vlc_path,
            "--fullscreen",
            "--play-and-exit",
            "--meta-title",
            title,
        ]
        if start_time and start_time > 0:
            vlc_args.append(f"--start-time={int(start_time)}")
        if audio_lang:
            vlc_args.append(f"--audio-language={audio_lang}")
        if not subtitles_enabled:
            vlc_args.append("--no-spu")
        elif subtitle_langs:
            vlc_args.append(f"--sub-language={subtitle_langs}")
        if header_map.get("Referer"):
            vlc_args.extend(["--http-referrer", header_map["Referer"]])
        elif referer:
            vlc_args.extend(["--http-referrer", referer])
        if header_map.get("User-Agent"):
            vlc_args.extend(["--http-user-agent", header_map["User-Agent"]])

        if subtitle_file:
            vlc_args.append(f"--sub-file={subtitle_file}")

        vlc_args.append(url)

        t_start = time.time()
        subprocess.run(
            vlc_args,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        elapsed = time.time() - t_start
        return {
            "time_pos": start_time + elapsed,
            "duration": 0.0,
            "percent": 0.0,
            "completed": False,
        }

    def _play_mpc(
        self,
        url: str,
        title: str,
        mpc_path: str,
    ) -> dict[str, Any]:
        if not mpc_path:
            raise FileNotFoundError("MPC-HC not found")

        mpc_args = [
            mpc_path,
            url,
            "/fullscreen",
            "/play",
            "/close",
        ]

        subprocess.run(
            mpc_args,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"time_pos": 0.0, "duration": 0.0, "percent": 0.0, "completed": False}


# Backward compatibility functions
def _player_path(player: str) -> str:
    hint = f"Install it via your package manager (e.g. sudo apt install {player})"
    return ensure_command(player, hint)


def _header(headers: dict[str, str], name: str) -> str:
    wanted = name.lower()
    return next(
        (value for key, value in headers.items() if key.lower() == wanted),
        "",
    )


def build_mpv_cmd(
    stream: StreamInfo,
    fullscreen: bool = True,
    extra_args: list[str] | None = None,
    subtitle_file: str | None = None,
    subtitle_langs: str | None = None,
) -> list[str]:
    url = validate_stream_url(stream.url)
    cmd = ["mpv"]
    cmd.append("--force-window=yes")
    if fullscreen:
        cmd.append("--fs")
    if stream.title:
        cmd.append(f"--force-media-title={stream.title}")
    headers = stream.get_headers()
    if headers:
        fields = ",".join(f"{k}: {v}" for k, v in headers.items())
        cmd.append(f"--http-header-fields={fields}")
    if subtitle_file:
        cmd.append(f"--sub-file={subtitle_file}")
    if subtitle_langs:
        cmd.append(f"--slang={subtitle_langs}")
    if extra_args:
        cmd.extend(extra_args)
    cmd += ["--", url]
    return cmd


def build_vlc_cmd(
    stream: StreamInfo,
    fullscreen: bool = True,
    extra_args: list[str] | None = None,
    subtitle_file: str | None = None,
    subtitle_langs: str | None = None,
) -> list[str]:
    url = validate_stream_url(stream.url)
    headers = stream.get_headers()
    referer = _header(headers, "Referer")
    user_agent = _header(headers, "User-Agent")
    cmd = ["vlc"]
    if fullscreen:
        cmd.append("--fullscreen")
    cmd.append("--network-caching=3000")
    if referer:
        cmd.append(f"--http-referrer={referer}")
    if user_agent:
        cmd.append(f"--http-user-agent={user_agent}")
    if subtitle_file:
        cmd.append(f"--sub-file={subtitle_file}")
    if subtitle_langs:
        cmd.append(f"--sub-language={subtitle_langs}")
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(url)
    return cmd


def play(
    stream: StreamInfo,
    player: str = "mpv",
    subtitle_file: str | None = None,
    fullscreen: bool = True,
    extra_args: list[str] | None = None,
) -> int:
    """Launch the selected player in its own window and block until it exits.

    Stdout is detached so it never interferes with the TUI. Stderr is captured
    so VLC's exit-code-0 input failures can be reported instead of silently
    falling through to the post-watch menu.
    """
    player_path = _player_path(player)
    if player == "vlc":
        cmd = build_vlc_cmd(
            stream,
            fullscreen=fullscreen,
            extra_args=extra_args,
            subtitle_file=subtitle_file,
        )
    else:
        cmd = build_mpv_cmd(
            stream,
            fullscreen=fullscreen,
            extra_args=extra_args,
            subtitle_file=subtitle_file,
        )

    Log.debug(f"Exec {player_path}.")
    try:
        proc = subprocess.run(
            [player_path, *cmd[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if player == "vlc" and "input can't be opened" in (proc.stderr or ""):
            raise RuntimeError("VLC could not open the stream.")
        return proc.returncode
    finally:
        cleanup = getattr(stream, "cleanup", None)
        if callable(cleanup):
            cleanup()


def player_exists(player: str) -> bool:
    return shutil.which(player) is not None
