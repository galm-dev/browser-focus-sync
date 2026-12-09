"""Machine-local configuration. Never load settings from browser profiles."""
from __future__ import annotations

import hashlib
import os
import socket
import sys
import tomllib
from pathlib import Path


class ConfigError(ValueError):
    """This machine's configuration is wrong: starting again cannot fix it."""


# EX_CONFIG. entry.py exits with it, and the service definitions do not restart it.
CONFIG_EXIT_STATUS = 78

CONFIG_FILE = Path(os.environ.get(
    "BROWSER_FOCUS_SYNC_CONFIG",
    str(Path.home() / ".config/browser-focus-sync/config.toml"),
)).expanduser()
if CONFIG_FILE.exists():
    with CONFIG_FILE.open("rb") as stream:
        try:
            SETTINGS = tomllib.load(stream)
        except tomllib.TOMLDecodeError as error:
            raise ConfigError(f"{CONFIG_FILE} is not valid TOML: {error}") from error
else:
    SETTINGS = {}


def get(section: str, key: str, default=None):
    table = SETTINGS.get(section, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{section}] must be a table in {CONFIG_FILE}")
    return table.get(key, default)


def path(section: str, key: str, default=None) -> Path:
    value = get(section, key, default)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"Set [{section}] {key} in {CONFIG_FILE}")
    result = Path(value).expanduser()
    if not result.is_absolute():
        raise ConfigError(f"[{section}] {key} must be absolute (or start with ~)")
    return result


def profile(platform: str) -> Path:
    result = path(platform, "profile")
    if not (result / "zen-sessions.jsonlz4").is_file():
        raise ConfigError(f"[{platform}] profile has no Zen session file: {result}")
    return result


def runs_other_profile(arguments: list[str], configured: Path | None) -> bool:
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
        elif argument.startswith("--profile="):
            named = argument.split("=", 1)[1]
    if named is None:
        return False
    return Path(named).expanduser().resolve() != configured.expanduser().resolve()


def configured_profile(platform: str) -> Path | None:
    try:
        return path(platform, "profile")
    except ValueError:
        return None


CODE_DIR = Path(__file__).resolve().parent
DATA_DIR = path("paths", "data_dir", "~/.local/share/browser-focus-sync")
STATE_DIR = path("paths", "state_dir", "~/.local/state/browser-focus-sync")
SOCKET = path("paths", "socket_path", str(STATE_DIR / "coordinator.sock"))
PYTHON = Path(sys.executable)
# One newline-delimited coordinator request or response; handoffs carry tab records.
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


def prepare_directories() -> None:
    os.umask(0o077)
    for directory in (DATA_DIR, STATE_DIR):
        if directory in (Path.home(), Path('/')):
            raise ConfigError("Use a dedicated private state directory, not a home or filesystem root")
        if directory.is_symlink():
            raise ConfigError(f"Refusing symlinked state directory: {directory}")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        metadata = directory.stat()
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise ConfigError(
                f"State directory is not private after chmod 0700: {directory} "
                "(on WSL2 /mnt/<drive>, set [automount] options=\"metadata\" in /etc/wsl.conf)"
            )


# Explicit opt-in: legacy two-host deployments keep their existing protocol/state.
MULTIPARTICIPANT = bool(get("sync", "multiparticipant", False))
RELAY = bool(get("sync", "relay", False))
PARTICIPANT_ID = get("sync", "participant_id", socket.gethostname())
# The participant that runs the browser-owning coordinator of protocol 2. A relay
# deployment has none: every host with a browser is a participant there.
COORDINATOR_ID = get("sync", "coordinator_id", None)
_configured_participants = get("sync", "participants", None)
PARTICIPANTS = (
    tuple(_configured_participants)
    if isinstance(_configured_participants, list)
    and all(isinstance(item, str) and item for item in _configured_participants)
    else ()
)


def participant_platform() -> str:
    """Browser platform managed by this host: 'windows' (via WSL), 'linux', or 'mac'."""
    if get("windows", "profile"):
        return "windows"
    return "linux" if sys.platform == "linux" else "mac"


def wsl_to_windows_path(value: Path | str) -> str:
    """Translate a WSL /mnt/<drive>/... path to a Windows <DRIVE>:\\... path."""
    parts = Path(value).expanduser().parts
    if len(parts) < 3 or parts[0] != "/" or parts[1] != "mnt" or len(parts[2]) != 1 or not parts[2].isalpha():
        raise ConfigError(f"Path must be under /mnt/<drive> for Windows browser access: {value}")
    drive = parts[2].upper()
    tail = "\\".join(parts[3:])
    return f"{drive}:\\{tail}" if tail else f"{drive}:\\"


def windows_to_wsl_path(value: str) -> Path | None:
    """Translate a Windows <DRIVE>:\\... path to a WSL /mnt/<drive>/... path."""
    cleaned = value.strip().strip('"')
    if len(cleaned) < 3 or not cleaned[0].isalpha() or cleaned[1] != ":" or cleaned[2] not in ("\\", "/"):
        return None
    drive = cleaned[0].lower()
    tail = cleaned[3:].replace("\\", "/")
    return Path(f"/mnt/{drive}") / tail


def role() -> str:
    """The one role this configuration names: relay, coordinator, participant or agent.

    relay and coordinator run coordinator.py; participant and agent run mac_agent.py.
    """
    if RELAY:
        return "relay"
    if MULTIPARTICIPANT:
        return "coordinator" if PARTICIPANT_ID == COORDINATOR_ID else "participant"
    return "coordinator" if participant_platform() == "linux" else "agent"


def validate_participant_config() -> None:
    if RELAY and not MULTIPARTICIPANT:
        raise ConfigError("sync.relay requires sync.multiparticipant = true")
    if not MULTIPARTICIPANT:
        return
    if not isinstance(PARTICIPANT_ID, str) or not PARTICIPANT_ID:
        raise ConfigError("sync.participant_id must be a non-empty string")
    if COORDINATOR_ID is not None and (not isinstance(COORDINATOR_ID, str) or not COORDINATOR_ID):
        raise ConfigError("sync.coordinator_id must be a non-empty string")
    if _configured_participants is not None and not PARTICIPANTS:
        raise ConfigError("sync.participants must be a non-empty list of participant ids")
    if get("sync", "allow_native_structure_sync", False):
        raise ConfigError("multiparticipant requires native Spaces Sync disabled")
    named = role()
    if named in ("relay", "coordinator") and not PARTICIPANTS:
        raise ConfigError(f"Set [sync] participants in {CONFIG_FILE}: the {named} accepts only the ids it lists")
    if named != "relay" and PARTICIPANTS and PARTICIPANT_ID not in PARTICIPANTS:
        raise ConfigError("sync.participant_id must be one of " + ", ".join(PARTICIPANTS))
    if named == "coordinator" and get("mac", "linux_host"):
        raise ConfigError("sync.coordinator_id names this host, which also sets [mac] linux_host: "
                          "the coordinator host reaches no other coordinator")


def runtime_digest(directory: Path | None = None) -> str:
    """Digest of the runtime sources in a directory: which code an installation or a daemon holds."""
    digest = hashlib.sha256()
    for source in sorted((directory or CODE_DIR).glob("*.py")):
        digest.update(source.name.encode() + b"\0" + source.read_bytes() + b"\0")
    return digest.hexdigest()


def lock_profile_daemon(platform: str):
    """Lifetime lock shared by coordinator and participant roles for this profile."""
    import fcntl
    lock = (profile(platform) / ".browser-focus-sync-daemon.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock
