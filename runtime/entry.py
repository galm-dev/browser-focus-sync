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
from pathlib import Path

# The installed runtime is reached through a link that an update points at a newer
# version: import everything from the version this daemon started in.
sys.path[0] = str(Path(__file__).resolve().parent)

USAGE = "usage: entry.py [role]"
CONFIG_EXIT_STATUS = 78


def refuse(error: Exception) -> int:
    print(f"browser-focus-sync: configuration error: {error}", file=sys.stderr)
    return CONFIG_EXIT_STATUS


def main() -> int:
    if sys.argv[1:] not in ([], ["role"]):
        print(USAGE, file=sys.stderr)
        return 2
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
        temporary.write_text(json.dumps({"pid": os.getpid(), "role": role,
                                         "runtimeDigest": cfg.runtime_digest()}))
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
