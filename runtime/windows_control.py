#!/usr/bin/env python3
"""Control a Windows Twilight instance from WSL2 over mirrored localhost Marionette."""
from __future__ import annotations

import hashlib
import json
import re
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
EXECUTABLE = str(cfg.get("windows", "executable", ""))
CONTROL_REQUEST = BASE / "windows-control-request"
BRIDGE_STATUS = BASE / "windows-control-bridge.json"
LEASE = bridge_client.Lease(
    directory=BASE,
    executable_path=EXECUTABLE,
    prefix="windows",
    system="Windows",
    label="focus-sync windows",
)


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
    return cfg.profile_dir("windows")


def _command_runs_other_profile(command_line: str, configured: Path | None) -> bool:
    if configured is None:
        return False
    match = re.search(r'(?:^|\s)(?:--?profile)(?:=|\s+)(?:"([^"]+)"|(\S+))', command_line, re.IGNORECASE)
    if not match:
        return False
    named = match.group(1) or match.group(2) or ""
    expected_win = cfg.wsl_to_windows_path(configured).rstrip("\\").lower()
    actual_win = named.strip().strip('"').replace("/", "\\").rstrip("\\").lower()
    return actual_win != expected_win


def _matching_process() -> dict[str, object] | None:
    if not EXECUTABLE:
        return None
    configured = cfg.configured_profile("windows")
    newest: tuple[int, dict[str, object]] | None = None
    for proc in bridge_client._windows_processes(EXECUTABLE):
        if _command_runs_other_profile(str(proc.get("cmd", "")), configured):
            continue
        started = proc.get("started")
        if not isinstance(started, int) or started <= 0:
            continue
        if newest is None or started > newest[0]:
            newest = (started, proc)
    return newest[1] if newest else None


def twilight_pid() -> int | None:
    proc = _matching_process()
    pid = proc.get("pid") if proc else None
    return pid if isinstance(pid, int) else None


def twilight_identity() -> str | None:
    proc = _matching_process()
    if not proc:
        return None
    pid, started = proc.get("pid"), proc.get("started")
    if not isinstance(pid, int) or not isinstance(started, int) or started <= 0:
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
    """Only a fresh status matching the running Windows browser counts as installed."""
    try:
        status = json.loads(BRIDGE_STATUS.read_text())
        updated = status.get("updatedAt")
        return (
            status.get("identity") == twilight_identity()
            and isinstance(updated, (int, float))
            and abs(time.time() * 1000 - updated) <= bridge_client.STATUS_MAX_AGE_MS
        )
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False


def request_control(enabled: bool) -> None:
    bridge_client.write_request(LEASE.paths, "on" if enabled else "off")


def install_bridge(port: int = 2828) -> bool:
    identity = twilight_identity()
    if identity is None or not marionette_ready():
        return False
    try:
        win_request = cfg.wsl_to_windows_path(CONTROL_REQUEST)
        win_status = cfg.wsl_to_windows_path(BRIDGE_STATUS)
    except ValueError as error:
        print(f"Invalid Windows bridge path: {error}", flush=True)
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
                    win.__twilightControlTimer = win.setTimeout(update, 250);
                  }
                }
              };
              update().then(() => done(true), () => done(false));
            """,
            script_args=[win_request, win_status, identity],
        )
        return bool(installed)
    except (OSError, MarionetteException, bridge_client.BridgeError):
        return False
    finally:
        try:
            client.delete_session()
        except Exception:
            pass


def acquire() -> bool:
    if marionette_ready() and not bridge_ready():
        request_control(True)
        if not install_bridge():
            print("Windows Marionette is listening but the control bridge could not be installed", flush=True)
            return False
    try:
        LEASE.acquire()
    except bridge_client.BridgeError as error:
        print(f"Windows Twilight control unavailable ({error.code}): {error}; refusing to restart it", flush=True)
        return False
    return True


def release() -> bool:
    """End this process's lease and leave Marionette off, whoever turned it on."""
    if not LEASE.held:
        if not marionette_ready():
            return True
        try:
            LEASE.acquire()
        except bridge_client.BridgeError as error:
            print(f"Cannot take Windows Twilight control to stop it ({error.code}): {error}", flush=True)
            return False
    clean = LEASE.release(force_off=True)
    print("Windows Twilight control disabled in place" if clean else "Windows Marionette did not stop in place", flush=True)
    return clean


def adopt_startup_listener() -> bool:
    """If Windows Twilight started with Marionette (autoconfig/flag), install the bridge and turn it off."""
    identity = twilight_identity()
    if identity is None or bridge_ready() or not marionette_ready():
        return False
    request_control(True)
    if not install_bridge():
        request_control(False)
        return False
    ok = release()
    if not ok:
        request_control(False)
    if ok:
        print(f"Control bridge installed in place for Windows Twilight {identity}", flush=True)
    return ok


def bootstrap() -> bool:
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


def status() -> dict[str, object]:
    ids = stored_tab_ids()
    proc = _matching_process()
    pid = proc.get("pid") if proc else None
    command = str(proc.get("cmd", "")) if proc else ""
    try:
        bridge = json.loads(BRIDGE_STATUS.read_text()) if bridge_ready() else {}
    except (json.JSONDecodeError, OSError):
        bridge = {}
    return {
        "running": pid is not None,
        "pid": pid,
        "identity": twilight_identity(),
        "marionette": marionette_ready(),
        "marionetteFlag": "--marionette" in command.lower(),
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
