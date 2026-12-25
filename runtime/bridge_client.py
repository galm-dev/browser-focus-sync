"""The one client of the in-process Marionette control bridge.

Every user of the bridge goes through this module: the focus-sync daemons, the
fleet's route applier and the Twilight MCP. Standard library only and Python
3.9 compatible, because the Mac side may run it with /usr/bin/python3 over SSH.

A ``Lease`` holds an exclusive ``flock`` on ``<data_dir>/<platform>-control.lock``
from acquire to release, so two users never switch Marionette under each other.
The bridge itself (installed by ``linux_control``/``mac_agent``) only turns the
listener on while ``<platform>-control-request`` says ``on``. A lease turns it
on only when it was off, and turns it back off on release only if the request
is still the one it wrote. Nothing here restarts the browser or installs a
bridge.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional

try:  # Python 3.11+
    import tomllib  # type: ignore
except ImportError:  # pragma: no cover - exercised on Python 3.9
    tomllib = None  # type: ignore

DEFAULT_PORT = 2828
MOST_RECENT_WINDOW_JS = """
const {NavigableManager} = ChromeUtils.importESModule(
  "chrome://remote/content/shared/NavigableManager.sys.mjs");
return NavigableManager.getIdForBrowsingContext(
  Services.wm.getMostRecentBrowserWindow().browsingContext);
"""
STATUS_MAX_AGE_MS = 180_000  # the bridge rewrites its status at least every 60 s
DEFAULT_EXECUTABLES = {
    "mac": "/Applications/Twilight.app/Contents/MacOS/zen",
    "linux": "",
    "windows": "",
}


class BridgeError(RuntimeError):
    """A bridge failure with a stable ``code`` for callers and tools."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class MarionetteError(RuntimeError):
    def __init__(self, error: str, message: str):
        super().__init__(f"{error}: {message}")
        self.error = error
        self.message = message


class Paths(NamedTuple):
    directory: Path
    request: Path
    status: Path
    lock: Path
    holder: Path


# --- configuration ---------------------------------------------------------

def config_file() -> Path:
    return Path(os.environ.get(
        "BROWSER_FOCUS_SYNC_CONFIG", "~/.config/browser-focus-sync/config.toml"
    )).expanduser()


def _parse_toml_subset(text: str) -> Dict[str, Dict[str, Any]]:
    """Enough TOML for config.toml on Python 3.9: tables, strings, booleans, ints."""
    data: Dict[str, Dict[str, Any]] = {}
    section = data.setdefault("", {})
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        table = re.fullmatch(r"\[([A-Za-z0-9_.-]+)\]", line)
        if table:
            section = data.setdefault(table.group(1), {})
            continue
        pair = re.fullmatch(r'([A-Za-z0-9_-]+)\s*=\s*(.+?)\s*(?:#.*)?', line)
        if not pair:
            continue
        key, value = pair.groups()
        if value.startswith('"') and value.endswith('"'):
            section[key] = json.loads(value)
        elif value in ("true", "false"):
            section[key] = value == "true"
        elif re.fullmatch(r"-?\d+", value):
            section[key] = int(value)
    return data


def load_settings(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or config_file()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return {}
    return _parse_toml_subset(text)


def platform_prefix(system: Optional[str] = None) -> str:
    resolved = system or platform.system()
    if resolved == "Darwin":
        return "mac"
    if resolved == "Windows":
        return "windows"
    return "linux"


def _normalize_windows_path(value: str) -> str:
    return value.strip().strip('"').replace("/", "\\").lower()


def _windows_processes(executable_path: str) -> List[Dict[str, Any]]:
    image = executable_path.replace("/", "\\").rsplit("\\", 1)[-1]
    if not image or not re.fullmatch(r"[A-Za-z0-9._ -]+", image):
        return []
    script = (
        f"$p = @(Get-CimInstance Win32_Process -Filter \"Name='{image}'\" | ForEach-Object {{"
        " @{ pid = [int]$_.ProcessId; exe = [string]$_.ExecutablePath; cmd = [string]$_.CommandLine;"
        " started = if ($_.CreationDate) { ([DateTimeOffset]$_.CreationDate).ToUnixTimeMilliseconds() } else { 0 } }"
        " }); ConvertTo-Json -InputObject $p -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0 or not result.stdout.strip():
        return []
    try:
        parsed = json.loads(result.stdout)
    except ValueError:
        return []
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return []
    expected = _normalize_windows_path(executable_path)
    return [
        item for item in parsed
        if isinstance(item, dict)
        and _normalize_windows_path(str(item.get("exe", ""))) == expected
        and "-contentproc" not in str(item.get("cmd", ""))
    ]


def _windows_identity(executable_path: str, profile: Optional[Path] = None) -> Optional[str]:
    newest = None
    for proc in _windows_processes(executable_path):
        if windows_command_runs_other_profile(str(proc.get("cmd", "")), profile):
            continue
        pid = proc.get("pid")
        started = proc.get("started")
        if not isinstance(pid, int) or not isinstance(started, int) or started <= 0:
            continue
        if newest is None or started > newest[0]:
            newest = (started, pid)
    return f"{newest[1]}:{newest[0]}" if newest else None


def data_dir(settings: Optional[Dict[str, Any]] = None) -> Path:
    settings = load_settings() if settings is None else settings
    value = settings.get("paths", {}).get("data_dir", "~/.local/share/browser-focus-sync")
    return Path(value).expanduser()


def executable(settings: Optional[Dict[str, Any]] = None, prefix: Optional[str] = None) -> str:
    settings = load_settings() if settings is None else settings
    prefix = prefix or platform_prefix()
    return str(settings.get(prefix, {}).get("executable", DEFAULT_EXECUTABLES[prefix]))


def bridge_paths(directory: Path, prefix: Optional[str] = None) -> Paths:
    prefix = prefix or platform_prefix()
    return Paths(
        directory,
        directory / f"{prefix}-control-request",
        directory / f"{prefix}-control-bridge.json",
        directory / f"{prefix}-control.lock",
        directory / f"{prefix}-control.holder.json",
    )


# --- browser identity ------------------------------------------------------

_UNSET: Any = object()


def configured_profile(settings: Optional[Dict[str, Any]] = None, prefix: Optional[str] = None) -> Optional[Path]:
    settings = load_settings() if settings is None else settings
    table = settings.get(prefix or platform_prefix(), {})
    value = table.get("profile") if isinstance(table, dict) else None
    return Path(value).expanduser() if isinstance(value, str) and value else None


def runs_other_profile(arguments: List[str], configured: Optional[Path]) -> bool:
    """Whether a browser command line explicitly names a profile other than ours.

    A second Twilight (a disposable test profile, another channel) shares the
    executable; taking it for ours hid the real bridge. A browser started
    without --profile (the macOS Dock) is still ours.
    """
    if configured is None:
        return False
    named = None
    for index, argument in enumerate(arguments):
        if argument in ("--profile", "-profile") and index + 1 < len(arguments):
            named = arguments[index + 1]
        elif argument.startswith(("--profile=", "-profile=")):
            named = argument.split("=", 1)[1]
    if named is None:
        return False
    return Path(named).expanduser().resolve() != configured.expanduser().resolve()


def mac_command_runs_profile(command: str, profile: Path) -> bool:
    """ps joins arguments with spaces and profile paths contain spaces: compare text."""
    if not re.search(r"(?:^|\s)--?profile(?:=|\s)", command):
        return True  # opened from the Dock: the default profile, ours
    expected = str(profile.expanduser()).rstrip("/") or "/"
    pattern = r"(?:^|\s)--?profile(?:=|\s+)" + re.escape(expected) + r"/?(?:\s|$)"
    return re.search(pattern, command) is not None


def _windows_profile_path(configured: Path) -> Optional[str]:
    parts = configured.expanduser().parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "mnt" and len(parts[2]) == 1 and parts[2].isalpha():
        tail = "\\".join(parts[3:])
        win = f"{parts[2].upper()}:\\{tail}" if tail else f"{parts[2].upper()}:\\"
        return win.rstrip("\\").lower()
    raw = str(configured).strip().strip('"')
    if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/"):
        return _normalize_windows_path(raw).rstrip("\\")
    return None


def windows_command_runs_other_profile(command_line: str, configured: Optional[Path]) -> bool:
    """Whether a Windows browser command line explicitly names a profile other than ours."""
    if configured is None:
        return False
    match = re.search(r'(?:^|\s)(?:--?profile)(?:=|\s+)(?:"([^"]+)"|(\S+))', command_line, re.IGNORECASE)
    if not match:
        return False
    expected_win = _windows_profile_path(configured)
    if expected_win is None:
        return False
    named = match.group(1) or match.group(2) or ""
    actual_win = _normalize_windows_path(named).rstrip("\\")
    return actual_win != expected_win


def _linux_identity(executable_path: str, profile: Optional[Path] = None) -> Optional[str]:
    # A quick restart briefly leaves the exiting browser alive; prefer the newest.
    newest = None
    try:
        processes = list(Path("/proc").iterdir())
    except OSError:
        return None
    for proc in processes:
        if not proc.name.isdigit():
            continue
        try:
            command = (proc / "cmdline").read_bytes().split(b"\0")
            if not command or command[0].decode() != executable_path or b"-contentproc" in command:
                continue
            if runs_other_profile([part.decode() for part in command if part], profile):
                continue
            started = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, UnicodeDecodeError, IndexError, ValueError):
            continue
        if newest is None or int(started) > int(newest[0]):
            newest = (started, proc.name)
    return f"{newest[1]}:{newest[0]}" if newest else None


def _mac_identity(executable_path: str, profile: Optional[Path] = None) -> Optional[str]:
    try:
        listing = subprocess.run(["/bin/ps", "-axo", "pid=,command="], capture_output=True,
                                 text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in listing.splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) == 2 and fields[1].split(maxsplit=1)[0] == executable_path:
            if profile is not None and not mac_command_runs_profile(fields[1], profile):
                continue
            try:
                started = subprocess.run(["/bin/ps", "-p", fields[0], "-o", "lstart="],
                                         capture_output=True, text=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if started.returncode or not started.stdout.strip():
                return None
            return f"{fields[0]}:{started.stdout.strip()}"
    return None


def browser_identity(executable_path: str, system: Optional[str] = None, profile: Any = _UNSET) -> Optional[str]:
    """``pid:start`` of the running browser, in the format the bridge records.

    A process of the same executable that names another --profile is not ours;
    ``profile`` defaults to the one in config.toml (None: any profile)."""
    if not executable_path:
        return None
    resolved = system or platform.system()
    if profile is _UNSET:
        profile = configured_profile(prefix=platform_prefix(resolved))
    if resolved == "Darwin":
        return _mac_identity(executable_path, profile)
    if resolved == "Windows":
        return _windows_identity(executable_path, profile)
    return _linux_identity(executable_path, profile)


def identity_is_current(identity: str, executable_path: str, system: Optional[str] = None) -> bool:
    """Whether ``identity`` still names a live process of ``executable_path``."""
    pid, separator, started = identity.partition(":")
    if not separator or not pid.isdecimal() or not started or not executable_path:
        return False
    resolved = system or platform.system()
    if resolved == "Darwin":
        try:
            result = subprocess.run(["/bin/ps", "-p", pid, "-o", "lstart=", "-o", "command="],
                                    capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False
        line = result.stdout.strip()
        if result.returncode or not line.startswith(started + " "):
            return False
        return line[len(started):].strip().split()[0] == executable_path
    if resolved == "Windows":
        for proc in _windows_processes(executable_path):
            if str(proc.get("pid")) == pid and str(proc.get("started")) == started:
                return True
        return False
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode()
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return command == executable_path and stat[19] == started
    except (OSError, UnicodeDecodeError, IndexError, ValueError):
        return False


# --- bridge state ----------------------------------------------------------

def listening(port: int = DEFAULT_PORT, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def read_status(paths: Paths) -> Optional[Dict[str, Any]]:
    try:
        if paths.status.stat().st_size > 4096:
            return None
        state = json.loads(paths.status.read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def read_request(paths: Paths) -> Optional[str]:
    try:
        value = paths.request.read_text().strip()
    except OSError:
        return None
    return value if value in ("on", "off") else None


def private_directory(directory: Path) -> bool:
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        return False
    metadata = directory.stat()
    return metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077


def current_bridge(paths: Paths, executable_path: str, system: Optional[str] = None) -> Optional[str]:
    """Identity of a fresh bridge that belongs to the running browser, else None."""
    if not private_directory(paths.directory) or read_request(paths) is None:
        return None
    state = read_status(paths)
    if not state:
        return None
    identity, updated_at = state.get("identity"), state.get("updatedAt")
    if not isinstance(identity, str) or not isinstance(updated_at, (int, float)):
        return None
    if abs(time.time() * 1000 - updated_at) > STATUS_MAX_AGE_MS:
        return None
    return identity if identity_is_current(identity, executable_path, system) else None


def write_request(paths: Paths, value: str) -> int:
    """Atomically write ``on``/``off``; return the new request mtime."""
    descriptor, temporary = tempfile.mkstemp(prefix=".control-request-", dir=str(paths.directory))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(value)
        os.chmod(temporary, 0o600)
        for attempt in range(5):
            try:
                os.replace(temporary, paths.request)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return paths.request.stat().st_mtime_ns


def wait_listening(port: int, expected: bool, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if listening(port) is expected:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def start_failure_detail(paths: Paths, port: int, waited: float) -> str:
    """One line of evidence for a ``start_failed``: what the bridge last reported.

    A past failure cannot be reproduced on the user's browser, so the message itself
    carries the request seen, the status age and the bridge's own init error."""
    state = read_status(paths) or {}
    updated = state.get("updatedAt")
    age = (f"{int(time.time() * 1000 - updated)}ms"
           if isinstance(updated, (int, float)) else "absent")
    fields = [
        f"at={time.strftime('%Y-%m-%dT%H:%M:%S%z')}",
        f"waited={waited:g}s",
        f"port={port}",
        f"listening={listening(port)}",
        f"request={read_request(paths)}",
        f"status_age={age}",
        f"running={state.get('running')}",
        f"webdriver={state.get('webdriverActive')}",
    ]
    error = state.get("lastError")
    if isinstance(error, dict):
        message = " ".join(str(error.get("message", "")).split())[:300]
        fields.append(f"bridge_error={error.get('op')}@{error.get('at')}: {message}")
    else:
        fields.append("bridge_error=none")
    return " ".join(fields)


def wait_clean(paths: Paths, identity: str, timeout: float) -> bool:
    """Wait until the bridge reports Marionette and webdriver both off."""
    deadline = time.monotonic() + timeout
    while True:
        state = read_status(paths) or {}
        if (state.get("identity") == identity and state.get("running") is False
                and state.get("webdriverActive") is False):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


# --- lease -----------------------------------------------------------------

def holder(paths: Paths) -> Optional[Dict[str, Any]]:
    """Who holds the lock and since when (ms), for diagnostics; None when free.

    A holder killed mid-lease leaves its file behind; ``alive`` says whether its pid
    still runs (the kernel already dropped its lock)."""
    try:
        state = json.loads(paths.holder.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    try:
        os.kill(int(state.get("pid", 0)), 0)
        state["alive"] = True
    except (OSError, ValueError):
        state["alive"] = False
    return state


class Lease:
    """Exclusive use of Marionette through the bridge, from acquire to release.

    Long-lived users (the coordinator, the Mac agent) keep one Lease across a
    whole handoff; short users wrap a single call in ``controlled()``. The
    subprocesses a holder starts connect to the port without taking the lock.
    """

    def __init__(self, port: int = DEFAULT_PORT, directory: Optional[Path] = None,
                 executable_path: Optional[str] = None, prefix: Optional[str] = None,
                 lock_timeout: float = 30.0, start_timeout: float = 15.0,
                 stop_timeout: float = 15.0, system: Optional[str] = None, label: str = ""):
        settings = load_settings() if directory is None or executable_path is None else {}
        self.system = system or platform.system()
        self.prefix = prefix or platform_prefix(self.system)
        self.paths = bridge_paths(directory or data_dir(settings), self.prefix)
        self.executable = executable_path if executable_path is not None else executable(settings, self.prefix)
        self.port = port
        self.lock_timeout = lock_timeout
        self.start_timeout = start_timeout
        self.stop_timeout = stop_timeout
        self.label = label or Path(os.environ.get("_", "") or "python").name
        self.identity: Optional[str] = None
        self.inherited = False
        self._lock_fd: Optional[int] = None
        self._owned_mtime: Optional[int] = None

    @property
    def held(self) -> bool:
        return self._lock_fd is not None

    def _lock(self) -> None:
        if not private_directory(self.paths.directory):
            raise BridgeError("bridge_unavailable", "Twilight control directory is missing or not private")
        descriptor = os.open(str(self.paths.lock), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._lock_fd = descriptor
                self._write_holder()
                return
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(descriptor)
                    raise
            if time.monotonic() >= deadline:
                os.close(descriptor)
                current = holder(self.paths) or {}
                who = f" ({current.get('label')}, pid {current.get('pid')})" if current else ""
                raise BridgeError("bridge_busy", f"Another user holds Twilight control{who}")
            time.sleep(0.1)

    def _write_holder(self) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix=".control-holder-", dir=str(self.paths.directory))
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "label": self.label, "since": int(time.time() * 1000)}, stream)
            os.replace(temporary, self.paths.holder)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _unlock(self) -> None:
        if self._lock_fd is not None:
            current = holder(self.paths)
            if current and current.get("pid") == os.getpid():
                try:
                    self.paths.holder.unlink()
                except OSError:
                    pass
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def acquire(self) -> "Lease":
        if self.held:
            raise BridgeError("bridge_busy", "This lease is already held")
        self._lock()
        try:
            if listening(self.port):
                # Someone outside the lock (startup listener, an older client) left
                # it on. Use it, and leave the decision to turn it off to that owner.
                self.inherited = True
                self.identity = browser_identity(self.executable, self.system)
                return self
            identity = self._fresh_bridge()
            if identity is None:
                raise BridgeError("bridge_unavailable",
                                  "Twilight control bridge is unavailable or stale; refusing to restart the browser")
            self.identity = identity
            if read_request(self.paths) == "off":
                self._owned_mtime = write_request(self.paths, "on")
            if not wait_listening(self.port, True, self.start_timeout):
                # Read the evidence before _turn_off rewrites the request.
                try:
                    detail = start_failure_detail(self.paths, self.port, self.start_timeout)
                except Exception as error:  # evidence must never skip the cleanup below
                    detail = f"detail_error={type(error).__name__}"
                self._turn_off()
                raise BridgeError("start_failed",
                                  f"Twilight control bridge did not start Marionette ({detail})")
            return self
        except BaseException:
            self._unlock()
            raise

    def _fresh_bridge(self) -> Optional[str]:
        """``current_bridge`` with retries: the bridge rewrites its status file in
        place, so one read can catch it half written."""
        for attempt in range(8):
            identity = current_bridge(self.paths, self.executable, self.system)
            if identity is not None or attempt == 7:
                return identity
            time.sleep(0.125)
        return None

    def _turn_off(self) -> bool:
        if self._owned_mtime is None:
            return True
        try:
            if self.paths.request.stat().st_mtime_ns != self._owned_mtime:
                return True  # someone else rewrote the request; theirs to release
        except OSError:
            return False
        write_request(self.paths, "off")
        self._owned_mtime = None
        return (wait_listening(self.port, False, self.stop_timeout)
                and (self.identity is None or wait_clean(self.paths, self.identity, self.stop_timeout)))

    def release(self, force_off: bool = False) -> bool:
        """Turn Marionette off if this lease turned it on; ``force_off`` also
        stops a listener it inherited (the launcher's startup listener)."""
        if not self.held:
            return True
        try:
            if force_off and self._owned_mtime is None and listening(self.port):
                identity = self._fresh_bridge()
                if identity is None:
                    return False
                self.identity = identity
                write_request(self.paths, "off")
                return (wait_listening(self.port, False, self.stop_timeout)
                        and wait_clean(self.paths, identity, self.stop_timeout))
            return self._turn_off()
        finally:
            self._unlock()
            self.inherited = False

    def __enter__(self) -> "Lease":
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        clean = self.release()
        if not clean and exc[0] is None:
            raise BridgeError("release_failed", "Twilight control bridge did not release Marionette")


@contextmanager
def controlled(**options: Any) -> Iterator[Lease]:
    with Lease(**options) as lease:
        yield lease


# --- minimal Marionette client ---------------------------------------------

def session_event(event: str, port: int) -> None:
    """Bounded diagnostic metadata; never record scripts, URLs or arguments."""
    try:
        directory = Path.home() / ".local/state/browser-focus-sync"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "control-sessions.jsonl"
        if path.exists() and path.stat().st_size > 1_000_000:
            path.replace(path.with_suffix(".jsonl.1"))
        record = {"time": time.time(), "event": event, "pid": os.getpid(),
                  "caller": Path(sys.argv[0]).name, "port": port,
                  "system": platform.system()}
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(record) + "\n")
    except OSError:
        pass  # diagnostics must not interrupt a handoff


def session_capabilities() -> Dict[str, Any]:
    # Gecko's ordinary NewSession calls window.focus(). On macOS windowless
    # skips that initialization; explicitly attach without focusing afterwards.
    # Gecko rejects this capability on Linux.
    return {"moz:windowless": True} if platform.system() == "Darwin" else {}


def start_chrome_session(client: Any) -> None:
    """Start the marionette_driver client with the same background policy."""
    session_event("driver-start", client.port)
    capabilities = session_capabilities()
    offered = client.start_session(capabilities)
    client.set_context(client.CONTEXT_CHROME)
    if capabilities:
        if not offered.get("moz:windowless"):
            raise BridgeError("background_session_unavailable", "Gecko did not accept windowless control")
        handles = client.window_handles
        if not handles:
            raise BridgeError("bridge_unavailable", "No chrome window available for control")
        client.switch_to_window(handles[-1], focus=False)
        recent = client.execute_script(MOST_RECENT_WINDOW_JS)
        client.switch_to_window(recent, focus=False)


class Marionette:
    """Marionette wire protocol: ``<length>:<json>``, commands ``[0, id, name, params]``."""

    def __init__(self, port: int = DEFAULT_PORT, timeout: float = 30.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.last_id = 0
        self._read()  # greeting

    def _read(self) -> Any:
        header = b""
        while not header.endswith(b":"):
            byte = self.sock.recv(1)
            if not byte or len(header) > 20:
                raise MarionetteError("connection", "Marionette closed the connection")
            header += byte
        missing, body = int(header[:-1]), b""
        while len(body) < missing:
            part = self.sock.recv(missing - len(body))
            if not part:
                raise MarionetteError("connection", "Marionette closed the connection")
            body += part
        return json.loads(body)

    def command(self, name: str, params: Optional[Dict[str, Any]] = None) -> Any:
        self.last_id += 1
        body = json.dumps([0, self.last_id, name, params or {}]).encode()
        self.sock.sendall(str(len(body)).encode() + b":" + body)
        _, _, error, result = self._read()
        if error:
            raise MarionetteError(str(error.get("error")), str(error.get("message")))
        return result

    def execute(self, script: str, args: Optional[List[Any]] = None, asynchronous: bool = False,
                timeout_ms: int = 20_000) -> Any:
        self.command("WebDriver:SetTimeouts", {"script": timeout_ms})
        name = "WebDriver:ExecuteAsyncScript" if asynchronous else "WebDriver:ExecuteScript"
        return self.command(name, {"script": script, "args": args or []})["value"]

    def close(self) -> None:
        self.sock.close()


@contextmanager
def chrome_session(port: int = DEFAULT_PORT, timeout: float = 30.0) -> Iterator[Marionette]:
    """A Marionette session in the browser's chrome context, always deleted."""
    client = Marionette(port, timeout)
    started = False
    try:
        session_event("start", port)
        capabilities = session_capabilities()
        offered = client.command("WebDriver:NewSession", capabilities)
        started = True
        client.command("Marionette:SetContext", {"value": "chrome"})
        if capabilities:
            if not offered["capabilities"].get("moz:windowless"):
                raise BridgeError("background_session_unavailable", "Gecko did not accept windowless control")
            handles = client.command("WebDriver:GetWindowHandles")
            if not handles:
                raise BridgeError("bridge_unavailable", "No chrome window available for control")
            client.command("WebDriver:SwitchToWindow", {"handle": handles[-1], "focus": False})
            recent = client.execute(MOST_RECENT_WINDOW_JS)
            client.command("WebDriver:SwitchToWindow", {"handle": recent, "focus": False})
        yield client
    finally:
        try:
            if started:
                client.command("WebDriver:DeleteSession")
        except (OSError, MarionetteError):
            pass
        client.close()
        session_event("end", port)


def run_chrome_script(script: str, args: Optional[List[Any]] = None, *, asynchronous: bool = False,
                      timeout_ms: int = 20_000, **lease_options: Any) -> Any:
    """Acquire, run one chrome-context script, release."""
    port = lease_options.get("port", DEFAULT_PORT)
    with controlled(**lease_options):
        with chrome_session(port) as client:
            return client.execute(script, args, asynchronous, timeout_ms)
