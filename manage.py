#!/usr/bin/env python3
"""Explicit setup utilities. Installing never starts a service or browser."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parent
RUNTIME_FILES = (
    "bfs_config.py", "coordinator.py", "linux_control.py", "mac_agent.py",
    "sync_now.py", "structure.py", "structure_records.py", "bridge_client.py",
    "export_tab_records.py", "focusctl.py", "windows_control.py", "entry.py",
)
LABEL = "io.github.browser-focus-sync"
UNIT = "browser-focus-sync"
CONFIG_EXIT_STATUS = 78


def load_config(filename=None):
    if filename:
        os.environ["BROWSER_FOCUS_SYNC_CONFIG"] = str(Path(filename).expanduser().resolve())
    sys.path.insert(0, str(ROOT / "runtime"))
    import bfs_config
    return bfs_config


def systemd_quote(value, command=True):
    # systemd has its own escaping (not shell quoting). `$` starts a variable only in a command
    # line; in Environment= it is a plain character, and doubling it there would change the value.
    quoted = str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    return '"' + (quoted.replace('$', '$$') if command else quoted) + '"'


def fill(template, values):
    """One pass over the template, so a value is never read as another @NAME@."""
    return re.sub(r"@([A-Z]+)@", lambda match: values[match.group(1)], template)


def service_files(kind, data, config, home, role="coordinator", headless=False, environment=None):
    """Where this role's service definition goes, and its bytes, from templates/."""
    python = data / "venv/bin/python"
    entry = data / "runtime/entry.py"
    variables = {"BROWSER_FOCUS_SYNC_CONFIG": str(config), **(environment or {})}
    suffix = "-relay" if role == "relay" else ""
    if kind == "linux":
        template = ROOT / "templates" / (UNIT + ("-headless" if headless else "") + ".service")
        content = fill(template.read_text(), {
            "ENVIRONMENT": "\n".join("Environment=" + systemd_quote(f"{name}={value}", command=False)
                                     for name, value in variables.items()),
            "PYTHON": systemd_quote(python), "ENTRY": systemd_quote(entry),
        })
        return home / ".config/systemd/user" / (UNIT + suffix + ".service"), content.encode()
    label = LABEL + suffix
    content = fill((ROOT / "templates" / (LABEL + ".plist")).read_text(), {
        "LABEL": xml_escape(label),
        "ENVIRONMENT": "\n".join(f"    <key>{xml_escape(name)}</key>\n    <string>{xml_escape(value)}</string>"
                                 for name, value in variables.items()),
        "PYTHON": xml_escape(str(python)), "ENTRY": xml_escape(str(entry)),
        "LOG": xml_escape(str(data / "agent.log")),
    })
    return home / "Library/LaunchAgents" / (label + ".plist"), content.encode()


def service_environment(cfg):
    """Extra variables this machine's service needs, from [service] environment."""
    table = cfg.get("service", "environment", {})
    if not isinstance(table, dict) or not all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and isinstance(value, str) and "\n" not in value
        for name, value in table.items()
    ):
        raise cfg.ConfigError("[service] environment must be a table of NAME = \"one-line value\"")
    if "BROWSER_FOCUS_SYNC_CONFIG" in table:
        raise cfg.ConfigError("[service] environment cannot set BROWSER_FOCUS_SYNC_CONFIG: the service names its own file")
    return table


def browser_section(cfg, kind):
    """The configuration section that names this machine's browser."""
    return "windows" if cfg.get("windows", "profile") else kind


def service_plan(cfg, kind):
    """The role this configuration names and its service definition; refuses a wrong configuration."""
    cfg.validate_participant_config()
    role = cfg.role()
    section = None if role == "relay" else browser_section(cfg, kind)
    if section:
        cfg.profile(section)  # Fail before installing if the chosen profile is wrong.
    target, content = service_files(kind, cfg.DATA_DIR, cfg.CONFIG_FILE, Path.home(), role,
                                    role == "relay" or section == "windows", service_environment(cfg))
    return role, target, content


def inventory(cfg, kind):
    import lz4.block
    profile = cfg.profile(kind)
    payload = (profile / "zen-sessions.jsonlz4").read_bytes()
    if payload[:8] != b"mozLz40\0":
        raise ValueError("Unrecognized Zen session file")
    session = json.loads(lz4.block.decompress(payload[8:]))
    ids = sorted({t["zenSyncId"] for t in session.get("tabs", []) if t.get("zenSyncId")})
    spaces = sorted(s["uuid"] for s in session.get("spaces", []) if s.get("uuid"))
    if not ids or not spaces:
        raise ValueError("Refusing empty or incomplete session inventory")
    return {"version": 1, "tabIds": ids, "spaceIds": spaces,
            "folderIds": sorted(f["id"] for f in session.get("folders", []) if f.get("id")),
            "sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest()}


def require_alignment(own, peer):
    for key in ("tabIds", "spaceIds", "folderIds"):
        if set(own[key]) != set(peer[key]):
            raise ValueError(f"Sessions differ ({key}). Back up and reconcile first; no baseline written.")


def write_if_changed(target, content, mode):
    if target.is_file() and target.read_bytes() == content:
        return False
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_bytes(content)
    temporary.chmod(mode)
    temporary.replace(target)
    return True


def requirements_digest():
    return hashlib.sha256((ROOT / "requirements.txt").read_bytes()).hexdigest()


def environment_is_whole(venv):
    """Whether `venv` was made to the end with this checkout's requirements; the stamp is written last."""
    stamp = venv / "requirements.sha256"
    return (venv / "bin/python").exists() and stamp.is_file() and stamp.read_text() == requirements_digest()


def runtime_is_whole(runtime):
    return all((runtime / name).is_file()
               and (runtime / name).read_bytes() == (ROOT / "runtime" / name).read_bytes()
               for name in RUNTIME_FILES) and environment_is_whole(runtime / "venv")


def point(link, wanted):
    """Make `link` a symbolic link to `wanted`, in one step."""
    if link.is_symlink() and Path(os.readlink(link)) == wanted:
        return False
    if link.exists() and not link.is_symlink():
        # A plain folder written by an install before versions; kept beside them.
        link.rename(link.parent / wanted.parent / f"before-versions-{time.time_ns()}")
    temporary = link.with_name(link.name + ".tmp")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(wanted)
    temporary.replace(link)
    return True


def sync_environment(data):
    """Point data/venv at a Python environment with this checkout's pinned requirements.

    A daemon imports from the environment it started in, and runs its helper
    scripts with it, for as long as it lives. Each set of requirements keeps
    its own folder under data/venvs, so an update never changes the packages
    under a running daemon.
    """
    wanted = Path("venvs") / requirements_digest()[:16]
    venv = data / wanted
    made = not environment_is_whole(venv)
    if made:
        # Both commands keep what is already there, so one cut short is carried on.
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        subprocess.run([str(venv / "bin/python"), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
                       check=True)
        write_if_changed(venv / "requirements.sha256", requirements_digest().encode(), 0o600)
    return point(data / "venv", wanted) or made


def sync_runtime(data):
    """Point data/runtime at this checkout's runtime, written whole in a folder of its own.

    A daemon runs its helper scripts from the folder it started in, on every
    cycle. Each version keeps its own folder under data/runtimes, so a running
    daemon stays on one version, whole, until it is restarted. The folder names
    its Python environment as `venv`, which entry.py continues in. A change to
    the requirements is a version too, so the daemon that predates it is told
    apart.
    """
    digest = hashlib.sha256()
    for source in [ROOT / "runtime" / name for name in RUNTIME_FILES] + [ROOT / "requirements.txt"]:
        digest.update(source.name.encode() + b"\0" + source.read_bytes() + b"\0")
    wanted = Path("runtimes") / digest.hexdigest()[:16]
    version = data / wanted
    environment = Path("../../venvs") / requirements_digest()[:16]
    made = not version.is_dir()
    if made:
        staging = version.with_name(version.name + ".tmp")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, mode=0o700)
        for name in RUNTIME_FILES:
            write_if_changed(staging / name, (ROOT / "runtime" / name).read_bytes(), 0o600)
        (staging / "venv").symlink_to(environment)
        staging.rename(version)
    elif not runtime_is_whole(version):
        # A daemon may run from this folder, so it is never taken away: each file is put right in one step.
        made = True
        for name in RUNTIME_FILES:
            write_if_changed(version / name, (ROOT / "runtime" / name).read_bytes(), 0o600)
        point(version / "venv", environment)
    return point(data / "runtime", wanted) or made


def sync_idle_helper(data):
    """The KDE idle helper, which only the two-host Linux coordinator runs."""
    stamp = data / "idle-events.sha256"
    sources = sorted((ROOT / "native").iterdir())
    wanted = hashlib.sha256(b"\0".join(source.read_bytes() for source in sources)).hexdigest()
    if (data / "idle-events").is_file() and stamp.is_file() and stamp.read_text() == wanted:
        return False
    subprocess.run(["cmake", "-S", str(ROOT / "native"), "-B", str(data / "build")], check=True)
    subprocess.run(["cmake", "--build", str(data / "build")], check=True)
    write_if_changed(data / "idle-events", (data / "build/idle-events").read_bytes(), 0o700)
    stamp.write_text(wanted)
    return True


def install(cfg, kind, dry_run, update=False):
    role, target, content = service_plan(cfg, kind)
    data = cfg.DATA_DIR
    if dry_run:
        print(json.dumps({"data": str(data), "service": str(target), "role": role, "startsAnything": False}))
        return
    if not update and (data.exists() or target.exists()):
        raise ValueError("Destination already exists. Refusing to overwrite an existing installation; "
                         "`install --update` updates one in place.")
    for plain in (data / "runtime", data / "venv"):
        if plain.is_dir() and not plain.is_symlink() and service_state(kind, target)["state"] == "active":
            raise ValueError(f"{plain} was installed before versions and {target.name} runs from it: "
                             "stop the service, run `install --update`, then start it")
    cfg.prepare_directories()
    changed = []
    # The runtime names its environment, so the environment is there first.
    environment_changed = sync_environment(data)
    if sync_runtime(data):
        changed.append("runtime")
    if environment_changed:
        changed.append("environment")
    if kind == "linux" and role == "coordinator" and not cfg.MULTIPARTICIPANT and sync_idle_helper(data):
        changed.append("idle-helper")
    target.parent.mkdir(parents=True, exist_ok=True)
    if write_if_changed(target, content, 0o600):
        changed.append("service")
        if update and kind == "linux":
            # The manager reads the new definition; nothing is started or restarted.
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    if update:
        print(json.dumps({"role": role, "data": str(data), "service": str(target),
                          "changed": changed, "startsAnything": False}))
        return
    print(f"Installed, NOT started. Service definition: {target}")
    print("Follow README setup: back up, preferences, control bridge, matching inventories, baselines, then start.")


def service_state(kind, target):
    """What the service manager says of the service; `unknown` where it cannot be asked."""
    unknown = {"state": "unknown", "result": None, "exitStatus": None, "startsWithSession": None,
               "sessionIsUp": None}
    try:
        if kind == "linux":
            shown = subprocess.run(
                ["systemctl", "--user", "show", target.name,
                 "--property=ActiveState,Result,ExecMainStatus,UnitFileState,WantedBy"],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False)
            if shown.returncode != 0:
                return unknown
            fields = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
            status = fields.get("ExecMainStatus", "")
            # A unit of the graphical session is rightly down while nobody is logged in to one.
            wanted_by = fields.get("WantedBy", "").split()
            session_is_up = bool(wanted_by) and subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", *wanted_by],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False).returncode == 0
            return {"state": fields.get("ActiveState") or "unknown", "result": fields.get("Result") or None,
                    "exitStatus": int(status) if status.isdigit() else None,
                    "startsWithSession": fields.get("UnitFileState") == "enabled", "sessionIsUp": session_is_up}
        shown = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{target.stem}"],
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if shown.returncode != 0:  # Not loaded.
            return {"state": "inactive", "result": None, "exitStatus": None, "startsWithSession": False,
                    "sessionIsUp": False}
        state = re.search(r"^\s*state = (.+)$", shown.stdout, re.MULTILINE)
        status = re.search(r"^\s*last exit code = (\d+)", shown.stdout, re.MULTILINE)
        exit_status = int(status.group(1)) if status else None
        if state and state.group(1).strip() == "running":
            active = "active"
        else:  # launchd has no failed state: a job that is down after a failing exit is one.
            active = "failed" if exit_status else "inactive"
        return {"state": active, "result": None, "exitStatus": exit_status, "startsWithSession": True,
                "sessionIsUp": True}
    except (OSError, subprocess.TimeoutExpired):
        return unknown


def daemon_runs_installed_runtime(cfg, installed):
    """Whether the running daemon started from the runtime installed now; None when it cannot be told."""
    try:
        record = json.loads((cfg.STATE_DIR / "daemon.json").read_text())
        os.kill(record["pid"], 0)
        return Path(record["codeDir"]) == installed.resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def health(cfg, kind):
    """What is wrong with this machine's installation, if anything. Reads only; changes nothing."""
    problems = []
    report = {"ok": False, "config": str(cfg.CONFIG_FILE), "role": None, "problems": problems, "readOnly": True}
    try:
        report["role"], target, content = service_plan(cfg, kind)
        data = cfg.DATA_DIR
    except cfg.ConfigError as error:
        problems.append({"kind": "config", "detail": str(error)})
        return report
    installed = data / "runtime"
    current = runtime_is_whole(installed)
    report["runtime"] = {"path": str(installed), "installed": installed.is_dir(), "current": current}
    if not installed.is_dir():
        problems.append({"kind": "not-installed", "detail": f"no runtime at {installed}: run `manage.py install --update`"})
    elif not current:
        problems.append({"kind": "runtime-outdated", "detail": f"{installed} or its Python environment differs from {ROOT}: run `manage.py install --update`"})
    definition = target.read_bytes() if target.is_file() else None
    service = report["service"] = {"definition": str(target), "definitionCurrent": definition == content,
                                   **service_state(kind, target)}
    if definition is None:
        problems.append({"kind": "service-not-installed", "detail": f"no service definition at {target}: run `manage.py install --update`"})
    elif definition != content:
        problems.append({"kind": "service-outdated", "detail": f"{target} differs from its template: run `manage.py install --update`"})
    if service["state"] == "failed":
        why = "configuration error" if service["exitStatus"] == CONFIG_EXIT_STATUS else f"result {service['result']}"
        problems.append({"kind": "service-failed", "detail": f"{target.name} is failed ({why}, exit status {service['exitStatus']})"})
    if service["state"] == "active" and installed.is_dir():
        runs = daemon_runs_installed_runtime(cfg, installed)
        report["daemon"] = {"runsInstalledRuntime": runs}
        if runs is False:
            problems.append({"kind": "restart-needed", "detail": f"the running daemon started before the runtime at {installed} was updated: restart {target.name} at a quiet moment"})
        elif runs is None:
            problems.append({"kind": "restart-needed", "detail": f"the running daemon left no record of the runtime it started from, so it may predate the one at {installed}: restart {target.name} at a quiet moment"})
    if service["state"] == "inactive" and service["startsWithSession"] and service["sessionIsUp"]:
        problems.append({"kind": "service-stopped", "detail": f"{target.name} is set to start with the session and is not running"})
    report["ok"] = not problems
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="machine-local TOML path")
    parser.add_argument("--platform", choices=["linux", "mac"], default="mac" if platform.system() == "Darwin" else "linux")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-config")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--json", action="store_true",
                        help="the installation's health for a program: role, runtime, service and problems; exit 0 only when ok")
    setup = sub.add_parser("install")
    setup.add_argument("--dry-run", action="store_true")
    setup.add_argument("--update", action="store_true",
                       help="install, or update an installation in place: runtime, Python environment and service "
                            "definition. Baselines and state are untouched; nothing is started or restarted")
    inv = sub.add_parser("inventory")
    inv.add_argument("--out", required=True, type=Path)
    seed = sub.add_parser("baseline")
    seed.add_argument("--peer-inventory", required=True, type=Path)
    seed.add_argument("--confirm-backed-up-and-aligned", action="store_true", required=True)
    sub.add_parser("bootstrap-control")
    sub.add_parser("reinstall-bridge")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "doctor" and args.json:
        try:
            report = health(load_config(args.config), args.platform)
        except (ValueError, OSError) as error:  # The configuration file itself cannot be read.
            report = {"ok": False, "config": os.environ.get("BROWSER_FOCUS_SYNC_CONFIG"), "role": None,
                      "problems": [{"kind": "config", "detail": str(error)}], "readOnly": True}
        print(json.dumps(report))
        return 0 if report["ok"] else 1
    cfg = load_config(args.config)
    if args.command == "init-config":
        cfg.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with cfg.CONFIG_FILE.open("x") as stream:
            stream.write((ROOT / "config.example.toml").read_text())
        print(f"Edit {cfg.CONFIG_FILE}; no browser changes made.")
    elif args.command == "doctor":
        profile = cfg.profile(args.platform)
        items = inventory(cfg, args.platform)
        print(json.dumps({"config": str(cfg.CONFIG_FILE), "profile": str(profile),
            "tabs": len(items['tabIds']), "spaces": len(items['spaceIds']),
            "baselineExists": (cfg.DATA_DIR / ("active-baseline.json" if args.platform == "mac" else "linux-active-baseline.json")).exists(),
            "nativeStructureSync": bool(cfg.get("sync", "allow_native_structure_sync", False)),
            "readOnly": True}))
    elif args.command == "install":
        install(cfg, args.platform, args.dry_run, args.update)
    elif args.command == "inventory":
        items = inventory(cfg, args.platform)
        with args.out.expanduser().open("x") as stream:
            json.dump(items, stream)
        print(f"Wrote ID-only inventory ({len(items['tabIds'])} tabs); treat as private.")
    elif args.command == "baseline":
        own = inventory(cfg, args.platform)
        peer = json.loads(args.peer_inventory.expanduser().read_text())
        require_alignment(own, peer)
        name = "active-baseline.json" if args.platform == "mac" else "linux-active-baseline.json"
        if (cfg.DATA_DIR / name).exists() or (cfg.STATE_DIR / "state.json").exists():
            raise ValueError("Existing baseline/state found. Refusing to acknowledge pending changes.")
        cfg.prepare_directories()
        if args.platform == "mac":
            import mac_agent
            if not mac_agent.save_active_baseline(live=False, tab_ids_override=set(own['tabIds'])):
                raise ValueError("Browser must be running to establish baseline")
        else:
            import asyncio
            import coordinator
            if not asyncio.run(coordinator.Coordinator().save_linux_active_baseline(set(own['tabIds']))):
                raise ValueError("Browser must be running to establish baseline")
        print("Initial baseline saved. No tabs applied or deleted.")
    elif args.command == "bootstrap-control":
        cfg.prepare_directories()
        if args.platform == "mac":
            import mac_agent
            acquire, release = mac_agent.ensure_control, mac_agent.release_control
        else:
            import linux_control
            acquire, release = linux_control.bootstrap, linux_control.release
        try:
            if not acquire():
                raise ValueError("Start the selected browser with temporary control flags; see README")
        finally:
            if not release():
                raise ValueError("CONTROL DID NOT STOP: stop the agent and restart browser normally")
        print("Control bridge ready; Marionette released.")
    elif args.command == "reinstall-bridge":
        # A running browser keeps the bridge it got at startup; swap in the current script.
        cfg.prepare_directories()
        if args.platform == "mac":
            import mac_agent as control
        else:
            import linux_control as control
        try:
            control.LEASE.acquire()
        except control.bridge_client.BridgeError as error:
            raise ValueError(f"Cannot take Twilight control ({error.code}): {error}") from error
        try:
            installed = control.install_bridge()
        finally:
            released = control.LEASE.release()
        if not installed:
            raise ValueError("Bridge not reinstalled; the previous one keeps running")
        if not released:
            raise ValueError("CONTROL DID NOT STOP: stop the agent and restart browser normally")
        print("Control bridge reinstalled; Marionette released.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(CONFIG_EXIT_STATUS if type(error).__name__ in ("ConfigError", "TOMLDecodeError") else 1)
