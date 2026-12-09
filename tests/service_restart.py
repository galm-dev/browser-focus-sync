#!/usr/bin/env python3
"""Opt-in: what the systemd service definition does when the daemon cannot start.

Runs on this machine's systemd user manager, under throwaway unit names in the
manager's runtime folder, with a throwaway data folder. It touches no installed
service, browser or baseline. Not part of `unittest discover`: run it by hand.

    python3 tests/service_restart.py
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("manage", ROOT / "manage.py")
manage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manage)


def systemctl(*arguments: str) -> str:
    return subprocess.run(["systemctl", "--user", *arguments], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, check=False).stdout


def shown(unit: str) -> dict[str, str]:
    lines = systemctl("show", unit, "--property=ActiveState,SubState,Result,ExecMainStatus,NRestarts").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def settled(unit: str, seconds: int) -> dict[str, str]:
    """The unit's state once it stays failed or inactive, with no restart pending."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = shown(unit)
        if state["ActiveState"] in ("failed", "inactive") and state["SubState"] != "auto-restart":
            return state
        time.sleep(1)
    return shown(unit)


def main() -> int:
    units = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="browser-focus-sync-service-"))
    names = []
    failures = []
    try:
        cases = {
            # The configuration names a relay without protocol 2: entry.py exits 78.
            "config": ("[sync]\nrelay = true\n", None),
            # The program itself fails for another reason, every time it starts.
            "crash": ("", "#!/bin/sh\nexit 1\n"),
        }
        for case, (settings, program) in cases.items():
            data = root / case / "data"
            (data / "runtime").mkdir(parents=True)
            (data / "venv/bin").mkdir(parents=True)
            for name in ("entry.py", "bfs_config.py"):
                shutil.copy2(ROOT / "runtime" / name, data / "runtime" / name)
            python = data / "venv/bin/python"
            if program is None:
                python.symlink_to(sys.executable)
            else:
                python.write_text(program)
                python.chmod(0o700)
            config = root / case / "config.toml"
            config.write_text(f'[paths]\ndata_dir = "{data}"\nstate_dir = "{root / case / "state"}"\n' + settings)
            _, content = manage.service_files("linux", data, config, root, "relay", True)
            name = f"browser-focus-sync-proof-{os.getpid()}-{case}.service"
            (units / name).write_bytes(content)
            names.append(name)
        systemctl("daemon-reload")
        for name in names:
            systemctl("start", name)
        config_state = settled(names[0], 30)
        print("configuration error:", config_state)
        if (config_state["ActiveState"], config_state["ExecMainStatus"], config_state["NRestarts"]) != ("failed", "78", "0"):
            failures.append("a configuration error must end the unit failed with status 78 and no restart")
        crash_state = settled(names[1], 90)
        print("failing start:", crash_state)
        if (crash_state["ActiveState"], crash_state["Result"]) != ("failed", "start-limit-hit"):
            failures.append("a start that keeps failing must end the unit failed at its start limit")
        time.sleep(8)  # Longer than RestartSec: a unit that ended failed is not started again.
        if shown(names[1]) != crash_state or shown(names[0]) != config_state:
            failures.append("a unit that ended failed must stay so")
    finally:
        for name in names:
            systemctl("stop", name)
            systemctl("reset-failed", name)
            (units / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        shutil.rmtree(root, ignore_errors=True)
    for failure in failures:
        print("FAIL:", failure)
    print("OK" if not failures else "FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
