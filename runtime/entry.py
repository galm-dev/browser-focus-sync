#!/usr/bin/env python3
"""Start the daemon this machine's configuration names.

One service definition fits every role, because the role comes from the
configuration: a service and its configuration cannot name different roles.
A configuration error exits 78 (EX_CONFIG), which the service definitions do
not restart, since starting again cannot fix it.
"""
from __future__ import annotations

import json
import os
import sys

USAGE = "usage: entry.py [role]"
CONFIG_EXIT_STATUS = 78
CONTINUED_IN = "BROWSER_FOCUS_SYNC_CONTINUED_IN"


def continue_in_own_environment() -> None:
    """Run in the Python environment this code was installed with.

    An installed runtime folder names its environment as `venv`. The service
    starts whichever environment is current, through a link that an update
    moves; the daemon, and the helper scripts it runs with its own interpreter,
    stay on the one this folder names. A source checkout names none.
    """
    code_dir = os.path.dirname(os.path.realpath(__file__))
    environment = os.path.realpath(os.path.join(code_dir, "venv"))
    python = os.path.join(environment, "bin", "python")
    running_in = os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    # The variable keeps an interpreter that reports another path of its own from starting itself over.
    if running_in == environment or not os.path.isfile(python) or os.environ.get(CONTINUED_IN) == python:
        return
    os.execve(python, [python, os.path.join(code_dir, "entry.py"), *sys.argv[1:]],
              {**os.environ, CONTINUED_IN: python})


def refuse(error: Exception) -> int:
    print(f"browser-focus-sync: configuration error: {error}", file=sys.stderr)
    return CONFIG_EXIT_STATUS


def main() -> int:
    if sys.argv[1:] not in ([], ["role"]):
        print(USAGE, file=sys.stderr)
        return 2
    continue_in_own_environment()
    try:
        # Importing reads only this machine's configuration file.
        import bfs_config as cfg
    except (ValueError, OSError) as error:
        return refuse(error)
    try:
        cfg.validate_participant_config()
        role = cfg.role()
        if sys.argv[1:] == ["role"]:
            print(role)
            return 0
        cfg.prepare_directories()
        # Which code this daemon runs, for `manage.py doctor --json` after an update.
        record = cfg.STATE_DIR / "daemon.json"
        temporary = record.with_suffix(".tmp")
        temporary.write_text(json.dumps({"pid": os.getpid(), "role": role, "codeDir": str(cfg.CODE_DIR)}))
        temporary.replace(record)
        if role in ("relay", "coordinator"):
            import asyncio
            import coordinator
            asyncio.run(coordinator.main())
            return 0
        import mac_agent
        return mac_agent.participant_main() if role == "participant" else mac_agent.main()
    except cfg.ConfigError as error:
        return refuse(error)


if __name__ == "__main__":
    sys.exit(main())
