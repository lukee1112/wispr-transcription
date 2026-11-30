"""Link to keyhook.exe, the Windows side of the app.

Messages are single lines. <text> is base64, so it can contain anything.

  hook -> daemon   HOOK_READY <token> or HOOK_FAILED <token> (always first),
                   KEY_DOWN, KEY_UP, PONG, PASTE_FAILED
  daemon -> hook   PING, RECORD_START, RECORD_STOP, NOTIFY <text>, PASTE <text>

keyhook.exe exits when the connection closes. Each side also gives up on the other after LINK_TIMEOUT seconds of silence. PING and PONG
keep a healthy link from ever being that quiet.
"""
import base64
import hashlib
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
from functools import lru_cache
from pathlib import Path

from config import INSTALL_DIR

logger = logging.getLogger("hook")

CONNECT_TIMEOUT = 30
HELLO_TIMEOUT = 10  # for the first line after connecting
LINK_TIMEOUT = 20
PING_INTERVAL = 5

POWERSHELL = (shutil.which("powershell.exe")
              or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")

# WSL reaches Windows through a socket that belongs to one terminal session, and it
# disappears when that session closes. This one lasts as long as WSL is running.
PERMANENT_INTEROP = "/run/WSL/1_interop"


class HookError(Exception):
    """The Windows side couldn't be reached or started."""


def run_windows(*args: str, stdin: bytes = b"", timeout: float = 30) -> str:
    """Run a Windows program and return its output. Raises HookError."""
    environments = [None]  # None means our own
    if os.path.exists(PERMANENT_INTEROP):
        environments.append({**os.environ, "WSL_INTEROP": PERMANENT_INTEROP})

    program = Path(args[0]).name
    error = ""
    for env in environments:
        try:
            result = subprocess.run(
                args, input=stdin, capture_output=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            error = f"timed out after {timeout}s"  # str(e) would log the hook's token
        except OSError as e:
            error = str(e)
        else:
            if result.returncode == 0:
                return result.stdout.decode(errors="replace").strip()
            error = (result.stderr.decode(errors="replace").strip()
                     or f"exit code {result.returncode}")
        logger.warning(f"{program} failed: {error}")
    raise HookError(f"could not run {program}: {error}")


@lru_cache(maxsize=1)
def _windows_temp() -> Path:
    path = run_windows(POWERSHELL, "-NoProfile", "-Command", "[IO.Path]::GetTempPath()")
    return Path(subprocess.check_output(
        ["wslpath", "-u", path.rstrip("\\")], text=True).strip())


def _install_exe() -> str:
    """Copy keyhook.exe to a Windows folder and return its Windows path.

    Windows restricts programs run from \\\\wsl.localhost. The name includes a hash of
    the contents, so a new build never clashes with an old copy that's still running.
    """
    source = INSTALL_DIR / "keyhook.exe"
    if not source.exists():
        raise HookError("keyhook.exe not found, run ./build.sh")
    contents = source.read_bytes()
    name = f"wispr_keyhook_{hashlib.sha256(contents).hexdigest()[:8]}.exe"
    dest = _windows_temp() / name

    for old in dest.parent.glob("wispr_keyhook*.exe"):
        if old != dest:
            try:
                old.unlink()
            except OSError:
                pass  # still running, so the next launch will remove it

    if not dest.exists() or dest.read_bytes() != contents:
        dest.write_bytes(contents)
    return subprocess.check_output(["wslpath", "-w", str(dest)], text=True).strip()


def _wsl_ip() -> str:
    """Return the address Windows uses to reach WSL in NAT mode (the WSL default)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # picks a route, sends nothing
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class HookLink:
    def __init__(self):
        self._conn = None
        self._reader = None
        self._lock = threading.Lock()  # guards _conn and keeps sent lines whole

    def connect(self, vk_code: int):
        """Launch keyhook.exe and wait for it to connect back. Raises HookError."""
        # The port is open to the network until the hook connects. The token stops
        # anything else from posing as the hook and receiving dictated text.
        token = secrets.token_hex(16)
        try:
            exe = _install_exe().replace("'", "''")
            with socket.create_server(("", 0)) as server:
                port = server.getsockname()[1]
                # Mirrored networking mode uses 127.0.0.1 instead of the WSL address
                hosts = f"{_wsl_ip()},127.0.0.1"
                # An old hook that's still running would compete for the hotkey, so it has
                # to be gone first. Start-Process then runs the new one on the user's
                # desktop. A scheduled task would run it in session 0, where keyboard
                # hooks get no input.
                run_windows(
                    POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                    "Get-Process wispr_keyhook* -ErrorAction SilentlyContinue | "
                    "Stop-Process -Force -PassThru -ErrorAction SilentlyContinue | "
                    "Wait-Process -Timeout 5 -ErrorAction SilentlyContinue; "
                    f"Start-Process -FilePath '{exe}' -WindowStyle Hidden "
                    f"-ArgumentList '{hosts} {port} {vk_code} {token}'")
                server.settimeout(CONNECT_TIMEOUT)
                self._accept(server, token)
        except (OSError, subprocess.SubprocessError) as e:
            raise HookError(f"keyhook.exe did not connect: {e}") from e

    def _accept(self, server: socket.socket, token: str):
        while True:
            conn, (address, _) = server.accept()
            conn.settimeout(HELLO_TIMEOUT)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = conn.makefile("r", encoding="utf-8", errors="replace")
            try:
                reply = reader.readline().split()
            except OSError:
                reply = []  # something else connected, so keep waiting for the hook
            if reply == ["HOOK_READY", token]:
                conn.settimeout(LINK_TIMEOUT)
                with self._lock:
                    self._conn, self._reader = conn, reader
                return
            reader.close()
            conn.close()
            if reply == ["HOOK_FAILED", token]:
                raise HookError("Windows refused to install the keyboard hook")
            logger.warning(f"Ignored an unexpected connection from {address}")

    def events(self):
        """Yield messages from the hook until it disconnects or goes quiet."""
        try:
            for line in self._reader:
                yield line.strip()
        except OSError as e:  # includes the LINK_TIMEOUT timeout
            logger.warning(f"The keyboard hook stopped responding: {e}")

    def send(self, command: str, text: str | None = None) -> bool:
        """Send a command. Returns False if the hook isn't connected."""
        line = command
        if text is not None:
            line += " " + base64.b64encode(text.encode()).decode()
        with self._lock:
            if self._conn is None:
                return False
            try:
                self._conn.sendall(line.encode() + b"\n")
                return True
            except OSError as e:
                logger.warning(f"Could not send {command} to the keyboard hook: {e}")
                self._hang_up()
                return False

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._hang_up()
                self._reader.close()
                self._conn.close()
                self._conn = self._reader = None

    def _hang_up(self):
        """End the connection, which also ends events()."""
        try:
            self._conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already disconnected
