#!/usr/bin/env python3
from __future__ import annotations

import configparser
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import bfs_config as cfg

import bridge_client
import lz4.block
import structure
from marionette_driver.errors import MarionetteException
from marionette_driver.marionette import Marionette


BASE = cfg.DATA_DIR
PYTHON = cfg.PYTHON
SYNC = cfg.CODE_DIR / "sync_now.py"
EXECUTABLE = str(cfg.get("linux", "executable", ""))
RESTART_BLOCKED = BASE / "linux-restart-blocked"
CONTROL_REQUEST = BASE / "linux-control-request"
BRIDGE_STATUS = BASE / "linux-control-bridge.json"
# One lease per process, held from the first need of control to the end of the
# handoff, so the Twilight MCP and route applier wait instead of interleaving.
LEASE = bridge_client.Lease(directory=BASE, executable_path=EXECUTABLE, prefix="linux", label="focus-sync coordinator")


def run(command: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def profile_path() -> Path:
    return cfg.profile_dir("linux")


def twilight_pid() -> int | None:
    # A quick restart briefly leaves the exiting browser alive; prefer the newest.
    newest: tuple[int, int] | None = None
    profile = cfg.configured_profile("linux")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            command = (proc / "cmdline").read_bytes().split(b"\0")
            if not command or command[0].decode() != EXECUTABLE or b"-contentproc" in command:
                continue
            if cfg.runs_other_profile([part.decode() for part in command], profile):
                continue
            started = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
        except (OSError, UnicodeDecodeError, IndexError, ValueError):
            continue
        if newest is None or started > newest[0]:
            newest = (started, int(proc.name))
    return newest[1] if newest else None


def twilight_identity() -> str | None:
    pid = twilight_pid()
    if pid is None:
        return None
    try:
        started = Path(f"/proc/{pid}/stat").read_text().split()[21]
    except (OSError, IndexError):
        return None
    return f"{pid}:{started}"


def marionette_ready() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 2828), timeout=1):
            return True
    except OSError:
        return False


def stored_tab_ids(profile: Path | None = None) -> set[str]:
    profile = profile or profile_path()
    payload = (profile / "zen-sessions.jsonlz4").read_bytes()
    data = json.loads(lz4.block.decompress(payload[8:]))
    if cfg.MULTIPARTICIPANT:
        return structure.shared_tab_ids(data)
    return {tab["zenSyncId"] for tab in data.get("tabs", []) if tab.get("zenSyncId")}


def stored_fingerprint(profile: Path | None = None) -> str:
    return structure.stored_fingerprint(profile or profile_path())


def stored_structure_hash(profile: Path | None = None) -> str:
    profile = profile or profile_path()
    payload = (profile / "zen-sessions.jsonlz4").read_bytes()
    data = json.loads(lz4.block.decompress(payload[8:]))
    structure = {key: data.get(key, []) for key in ("spaces", "folders", "groups", "splitViewData")}
    encoded = json.dumps(structure, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def live_tab_ids() -> set[str] | None:
    result = run([str(PYTHON), str(SYNC), "--inspect"], timeout=20)
    try:
        payload = json.loads(result.stdout)
        if result.returncode == 0 and payload.get("ok"):
            return set(payload["tabIds"])
    except (json.JSONDecodeError, KeyError, TypeError):
        pass
    print(
        f"Twilight tab inspection failed: exit={result.returncode} "
        f"stdout={(result.stdout or '').strip()!r} stderr={(result.stderr or '').strip()!r}",
        flush=True,
    )
    return None


def bridge_ready() -> bool:
    """A bridge that stopped leaves its last status behind, identity included; only a
    status rewritten within the bridge's own refresh window counts as installed."""
    try:
        status = json.loads(BRIDGE_STATUS.read_text())
        updated = status.get("updatedAt")
        return (status.get("identity") == twilight_identity() and isinstance(updated, (int, float))
                and abs(time.time() * 1000 - updated) <= bridge_client.STATUS_MAX_AGE_MS)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False


def request_control(enabled: bool) -> None:
    temporary = CONTROL_REQUEST.with_suffix(".tmp")
    temporary.write_text("on" if enabled else "off")
    temporary.replace(CONTROL_REQUEST)


def install_bridge(port: int = 2828) -> bool:
    identity = twilight_identity()
    if identity is None or not marionette_ready():
        return False
    client = Marionette(host="127.0.0.1", port=port, socket_timeout=30)
    try:
        bridge_client.start_chrome_session(client)
        installed = client.execute_async_script(
            """
              const done = arguments[arguments.length - 1];
              const [requestPath, statusPath, identity] = arguments;
              const { Marionette } = ChromeUtils.importESModule(
                "chrome://remote/content/components/Marionette.sys.mjs"
              );
              const win = Services.wm.getMostRecentBrowserWindow();
              if (!win) {
                done(false);
                return;
              }
              if (win.__twilightControlInterval) win.clearInterval(win.__twilightControlInterval);
              if (win.__twilightControlTimer) win.clearTimeout(win.__twilightControlTimer);
              const generation = (win.__twilightControlGeneration || 0) + 1;
              win.__twilightControlGeneration = generation;
              let busy = false;
              let lastStatusKey = "";
              let lastError = null;
              let lastWriteAt = 0;
              const update = async () => {
                if (busy) return;
                busy = true;
                let desired = "off";
                try {
                  desired = (await IOUtils.readUTF8(requestPath).catch(() => "off")).trim();
                  const op = desired === "on" && !Marionette.running ? "init"
                    : desired !== "on" && Marionette.running ? "uninit" : null;
                  let opError = null;
                  if (op) {
                    try {
                      await (op === "init" ? Marionette.init() : Marionette.uninit());
                    } catch (error) {
                      // Kept in the status file (short: the client ignores files over 4 KiB)
                      // and quoted by the client on start_failed.
                      lastError = { op, at: Date.now(), message: String(error && error.message || error).slice(0, 300) };
                      opError = error;
                    }
                  }
                  const now = Date.now();
                  const statusKey = `${Marionette.running}:${Marionette.isBrowserAutomationRunning}:${lastError ? lastError.op + lastError.message : ""}`;
                  if (statusKey !== lastStatusKey || now - lastWriteAt >= 60000) {
                    await IOUtils.writeUTF8(statusPath, JSON.stringify({
                      identity,
                      running: Marionette.running,
                      webdriverActive: Marionette.isBrowserAutomationRunning,
                      updatedAt: now,
                      lastError,
                    }));
                    lastStatusKey = statusKey;
                    lastWriteAt = now;
                  }
                  if (opError) throw opError;
                } finally {
                  busy = false;
                  if (win.__twilightControlGeneration === generation) {
                    // Read the request every 250 ms even while off: a short user (dictation
                    // pausing media at the start of a recording) waits for this read.
                    win.__twilightControlTimer = win.setTimeout(update, 250);
                  }
                }
              };
              update().then(() => done(true), () => done(false));
            """,
            script_args=[str(CONTROL_REQUEST), str(BRIDGE_STATUS), identity],
        )
        return bool(installed)
    except (OSError, MarionetteException, bridge_client.BridgeError):
        return False
    finally:
        try:
            client.delete_session()
        except Exception:
            pass


def snapshot_session(profile: Path) -> Path:
    backup = BASE / "linux-restart-backups" / str(time.time_ns())
    backup.mkdir(parents=True)
    files = [
        profile / "zen-sessions.jsonlz4",
        profile / "sessionstore.jsonlz4",
        profile / "sessionstore-backups/recovery.jsonlz4",
        profile / "sessionstore-backups/recovery.baklz4",
        profile / "sessionstore-backups/previous.jsonlz4",
    ]
    for source in files:
        if source.exists():
            destination = backup / source.relative_to(profile)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    return backup


def restore_session(profile: Path, backup: Path) -> None:
    for source in backup.rglob("*"):
        if source.is_file():
            destination = profile / source.relative_to(backup)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def stop_twilight() -> bool:
    pid = twilight_pid()
    if pid is None:
        return True
    os.kill(pid, signal.SIGTERM)
    for _ in range(120):
        if twilight_pid() is None:
            return True
        time.sleep(0.25)
    return False


def start_twilight(*, controlled: bool) -> bool:
    unit = f"twilight-focus-browser-{time.time_ns()}"
    command = [
        "/usr/bin/systemd-run",
        "--user",
        f"--unit={unit}",
        "--collect",
        "--property=Type=exec",
        "--quiet",
        "--setenv=LANG=C.UTF-8",
        "--setenv=LC_ALL=C.UTF-8",
        "--setenv=MOZ_DISABLE_AUTO_SAFE_MODE=1",
        EXECUTABLE,
        "--profile",
        str(profile_path()),
        "--restore-last-session",
    ]
    if controlled:
        command.extend(["--marionette", "--remote-allow-system-access"])
    if run(command, timeout=15).returncode != 0:
        return False
    for _ in range(120):
        ready = twilight_pid() is not None and marionette_ready() == controlled
        if ready:
            return True
        time.sleep(0.25)
    return False


def acquire() -> bool:
    if marionette_ready() and not bridge_ready():
        # The launcher's startup listener, before bootstrap installed the bridge.
        request_control(True)
        if not install_bridge():
            print("Linux Marionette is listening but the control bridge could not be installed", flush=True)
            return False
    try:
        LEASE.acquire()
    except bridge_client.BridgeError as error:
        print(f"Linux Twilight control unavailable ({error.code}): {error}; refusing to restart it", flush=True)
        return False
    return True


ADOPTION_RETRY_SECONDS = 30.0
ADOPTION_FAILED: dict[str, float] = {}


def adopt_startup_listener() -> bool:
    """If Linux Twilight restarted itself (update/about:restart) with Marionette on and no bridge,
    install the bridge and turn Marionette off right away instead of leaving webdriver active."""
    if LEASE.held or not marionette_ready() or bridge_ready():
        return False
    identity = twilight_identity()
    if identity is None:
        return False
    now = time.monotonic()
    last_failed = ADOPTION_FAILED.get(identity)
    if last_failed is not None and now - last_failed < ADOPTION_RETRY_SECONDS:
        return False
    request_control(True)
    if install_bridge() and release():
        ADOPTION_FAILED.pop(identity, None)
        print(f"Control bridge installed in place for Linux Twilight {identity}", flush=True)
        return True
    request_control(False)
    ADOPTION_FAILED[identity] = now
    return False


def bootstrap() -> bool:
    # The launcher starts Twilight with Marionette on. Wait for that listener
    # before trusting a bridge status, which may belong to the exiting browser.
    for _ in range(120):
        if marionette_ready():
            break
        time.sleep(0.25)
    else:
        return bridge_ready()
    request_control(True)
    if not install_bridge():
        return False
    return release()


def release() -> bool:
    """End this process's lease and leave Marionette off, whoever turned it on."""
    if not LEASE.held:
        if not marionette_ready():
            return True
        try:
            LEASE.acquire()
        except bridge_client.BridgeError as error:
            print(f"Cannot take Linux Twilight control to stop it ({error.code}): {error}", flush=True)
            return False
    clean = LEASE.release(force_off=True)
    print("Linux Twilight control disabled in place" if clean else "Linux Marionette did not stop in place", flush=True)
    return clean


def status() -> dict[str, object]:
    ids = stored_tab_ids()
    pid = twilight_pid()
    command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode() if pid else ""
    try:
        bridge = json.loads(BRIDGE_STATUS.read_text()) if bridge_ready() else {}
    except (json.JSONDecodeError, OSError):
        bridge = {}
    return {
        "running": pid is not None,
        "pid": pid,
        "marionette": marionette_ready(),
        "marionetteFlag": "--marionette" in command,
        "bridge": bridge_ready(),
        "webdriverActive": bridge.get("webdriverActive"),
        "tabs": len(ids),
        "hash": hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest(),
    }


def main() -> int:
    action = sys.argv[1] if len(sys.argv) == 2 else "status"
    if action == "acquire":
        ok = acquire()
        print(json.dumps({"ok": ok, **status()}, separators=(",", ":")))
        return 0 if ok else 1
    if action == "release":
        ok = release()
        print(json.dumps({"ok": ok, **status()}, separators=(",", ":")))
        return 0 if ok else 1
    if action == "bootstrap":
        ok = bootstrap()
        print(json.dumps({"ok": ok, **status()}, separators=(",", ":")))
        return 0 if ok else 1
    if action == "status":
        print(json.dumps({"ok": True, **status()}, separators=(",", ":")))
        return 0
    print(f"unknown action: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
