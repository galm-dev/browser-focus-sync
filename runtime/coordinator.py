#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import NamedTuple

import bfs_config as cfg

import linux_control
import structure


BASE = cfg.DATA_DIR
STATE_DIR = cfg.STATE_DIR
STATE_FILE = STATE_DIR / "state.json"
SOCKET = cfg.SOCKET
SYNC = cfg.PYTHON
SYNC_SCRIPT = cfg.CODE_DIR / "sync_now.py"
STRUCTURE_RECORDS = cfg.CODE_DIR / "structure_records.py"
EXPORT_TAB_RECORDS = cfg.CODE_DIR / "export_tab_records.py"
LINUX_ACTIVE_BASELINE = BASE / "linux-active-baseline.json"
AUTHORIZED_TOMBSTONES = BASE / "authorized-linux-tombstones.json"
IDLE_EVENTS = BASE / "idle-events"
IDLE_THRESHOLD_MS = 30000
TOOL_TIMEOUT_SECONDS = 120.0
INSPECT_TIMEOUT_SECONDS = 20.0
TERMINATE_GRACE_SECONDS = 5.0


class Outgoing:
    """What one side changed since its baseline, ready to send."""

    def __init__(self) -> None:
        self.closed: set[str] = set()
        self.tab_records: list[dict[str, object]] = []
        self.structure_records: list[dict[str, object]] = []
        self.deleted_structure: list[str] = []
        self.native_changed = False
        self.tab_ids: set[str] = set()
        self.records: dict[str, list[str]] | None = None
        self.fingerprint: str | None = None

    def message(self) -> dict[str, object]:
        return {
            "closedTabIds": sorted(self.closed),
            "openedTabRecords": self.tab_records,
            "structureRecords": self.structure_records,
            "deletedStructureIds": self.deleted_structure,
            "nativeSyncRequired": self.native_changed,
        }


class Coordinator:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.linux_idle: bool | None = None
        self.owner = "linux"
        self.linux_flushed_at = 0.0
        self.last_mac_idle_at = 0.0
        self.pending_linux_task: asyncio.Task[None] | None = None
        self.authorized_linux_tombstones: set[str] = set()
        self.mac_handoff_id: str | None = None
        self.mac_handoff_linux_tab_ids: set[str] | None = None
        self.mac_handoff_linux_records: dict[str, list[str]] | None = None
        self.mac_handoff_linux_fingerprint: str | None = None
        self.linux_ack_tab_ids: set[str] | None = None
        self.linux_ack_records: dict[str, list[str]] | None = None
        self.linux_ack_fingerprint: str | None = None
        self.control_held = False
        self.control_scope = 0
        self.load_state()

    def load_state(self) -> None:
        try:
            state = json.loads(STATE_FILE.read_text())
            if state.get("owner") in {"linux", "mac"}:
                self.owner = state["owner"]
            self.linux_flushed_at = float(state.get("linux_flushed_at", 0))
            self.last_mac_idle_at = float(state.get("last_mac_idle_at", 0))
            self.authorized_linux_tombstones = set(state.get("authorized_linux_tombstones", []))
            handoff_id = state.get("mac_handoff_id")
            self.mac_handoff_id = handoff_id if isinstance(handoff_id, str) else None
            handed_off = state.get("mac_handoff_linux_tab_ids")
            self.mac_handoff_linux_tab_ids = set(handed_off) if isinstance(handed_off, list) else None
            self.mac_handoff_linux_records = structure.valid_digests(state.get("mac_handoff_linux_records"))
            self.mac_handoff_linux_fingerprint = state.get("mac_handoff_linux_fingerprint")
            acknowledged = state.get("linux_ack_tab_ids")
            self.linux_ack_tab_ids = set(acknowledged) if isinstance(acknowledged, list) else None
            self.linux_ack_records = structure.valid_digests(state.get("linux_ack_records"))
            self.linux_ack_fingerprint = state.get("linux_ack_fingerprint")
        except (FileNotFoundError, ValueError, TypeError):
            pass

    def save_state(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = STATE_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "owner": self.owner,
                    "linux_idle": self.linux_idle,
                    "linux_flushed_at": self.linux_flushed_at,
                    "last_mac_idle_at": self.last_mac_idle_at,
                    "authorized_linux_tombstones": sorted(self.authorized_linux_tombstones),
                    "mac_handoff_id": self.mac_handoff_id,
                    "mac_handoff_linux_tab_ids": (
                        sorted(self.mac_handoff_linux_tab_ids)
                        if self.mac_handoff_linux_tab_ids is not None
                        else None
                    ),
                    "mac_handoff_linux_records": self.mac_handoff_linux_records,
                    "mac_handoff_linux_fingerprint": self.mac_handoff_linux_fingerprint,
                    "linux_ack_tab_ids": (
                        sorted(self.linux_ack_tab_ids)
                        if self.linux_ack_tab_ids is not None
                        else None
                    ),
                    "linux_ack_records": self.linux_ack_records,
                    "linux_ack_fingerprint": self.linux_ack_fingerprint,
                    "updated_at": time.time(),
                },
                separators=(",", ":"),
            )
        )
        temporary.replace(STATE_FILE)

    def linux_twilight_identity(self) -> str | None:
        return linux_control.twilight_identity()

    async def _terminate_and_reap(
        self, process: asyncio.subprocess.Process,
    ) -> tuple[bytes, bytes]:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                output, errors = await asyncio.wait_for(
                    process.communicate(), timeout=TERMINATE_GRACE_SECONDS,
                )
                return output, errors or b""
            except TimeoutError:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                try:
                    output, errors = await asyncio.wait_for(
                        process.communicate(), timeout=TERMINATE_GRACE_SECONDS,
                    )
                    return output, errors or b""
                except TimeoutError:
                    await process.wait()
                    return b"", b""
        await process.wait()
        return b"", b""

    async def run_subprocess(
        self,
        *command: str,
        timeout: float | None = None,
        combine_stderr: bool = False,
    ) -> tuple[int | None, bytes, bytes, bool]:
        limit = TOOL_TIMEOUT_SECONDS if timeout is None else timeout
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if combine_stderr else asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(process.communicate(), timeout=limit)
            return process.returncode, output, errors or b"", False
        except TimeoutError:
            output, errors = await self._terminate_and_reap(process)
            return None, output, errors, True
        except BaseException:
            await self._terminate_and_reap(process)
            raise

    async def run_tool(
        self, *args: str, timeout: float | None = None,
    ) -> tuple[int | None, dict[str, object] | None, str]:
        limit = TOOL_TIMEOUT_SECONDS if timeout is None else timeout
        code, output, errors, timed_out = await self.run_subprocess(
            str(SYNC), *args, timeout=limit,
        )
        detail = (
            f"stdout={output.decode(errors='replace').strip()[:2000]!r} "
            f"stderr={errors.decode(errors='replace').strip()[:2000]!r}"
        )
        if timed_out:
            return None, None, f"timed out after {limit:g}s {detail}"
        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            payload = None
        return code, payload if isinstance(payload, dict) else None, detail

    async def live_tab_ids(self) -> set[str] | None:
        code, payload, detail = await self.run_tool(
            str(SYNC_SCRIPT), "--inspect", timeout=INSPECT_TIMEOUT_SECONDS,
        )
        if code == 0 and payload and payload.get("ok") and isinstance(payload.get("tabIds"), list):
            return set(payload["tabIds"])
        print(f"Twilight tab inspection failed: exit={code} {detail}", flush=True)
        return None

    def read_linux_baseline(self) -> dict[str, object] | None:
        try:
            baseline = json.loads(LINUX_ACTIVE_BASELINE.read_text())
            return baseline if isinstance(baseline, dict) else None
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            return None

    async def save_linux_active_baseline(
        self,
        tab_ids: set[str] | None = None,
        records: dict[str, list[str]] | None = None,
        fingerprint: str | None = None,
    ) -> bool:
        identity = self.linux_twilight_identity()
        try:
            ids = linux_control.stored_tab_ids() if tab_ids is None else tab_ids
        except (OSError, ValueError, json.JSONDecodeError):
            return False
        if identity is None:
            return False
        if records is None:
            records = structure.valid_digests((self.read_linux_baseline() or {}).get("records"))
        temporary = LINUX_ACTIVE_BASELINE.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "identity": identity,
            "tabIds": sorted(ids),
            "structureHash": linux_control.stored_structure_hash(),
            "records": records,
            "fingerprint": fingerprint,
        }))
        temporary.replace(LINUX_ACTIVE_BASELINE)
        return True

    def rebind_linux_active_baseline(self) -> None:
        try:
            baseline = json.loads(LINUX_ACTIVE_BASELINE.read_text())
            identity = self.linux_twilight_identity()
            if identity is None:
                return
            baseline["identity"] = identity
            temporary = LINUX_ACTIVE_BASELINE.with_suffix(".tmp")
            temporary.write_text(json.dumps(baseline))
            temporary.replace(LINUX_ACTIVE_BASELINE)
        except (FileNotFoundError, ValueError, TypeError, json.JSONDecodeError):
            pass

    async def acquire_linux_control(self) -> bool:
        if self.control_held:
            return True
        self.control_held = await asyncio.to_thread(linux_control.acquire)
        return self.control_held

    async def release_linux_control(self) -> bool:
        # Inside a handoff the lease lasts until the whole event is answered.
        if self.control_scope or not self.control_held:
            return True
        self.control_held = False
        return await asyncio.to_thread(linux_control.release)

    async def handoff_scope(self, handler) -> dict[str, object]:
        """Hold Linux control, once taken, until the handoff event is answered."""
        self.control_scope += 1
        try:
            response = await handler()
        finally:
            self.control_scope -= 1
            clean = await self.release_linux_control()
        if not clean:
            print("Linux control was not released cleanly after the handoff", flush=True)
            return {"ok": False, "error": "failed to release Linux browser control"}
        return response

    async def linux_changes(self) -> tuple[set[str], set[str], bool, set[str] | None]:
        try:
            baseline = json.loads(LINUX_ACTIVE_BASELINE.read_text())
            identity = self.linux_twilight_identity()
            if identity is None:
                return set(), set(), False, None
            current = linux_control.stored_tab_ids()
            previous = set(baseline["tabIds"])
            if baseline.get("identity") != identity:
                # A restored browser is not evidence of deletions. Keep the
                # acknowledged IDs until a successful handoff commits anew.
                return set(), current - previous, False, current
            old_structure = baseline.get("structureHash")
            structure_changed = bool(cfg.get("sync", "allow_native_structure_sync", False)) and old_structure is not None and old_structure != linux_control.stored_structure_hash()
            return previous - current, current - previous, structure_changed, current
        except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return set(), set(), False, None

    async def linux_outgoing(self, skip_ids: set[str] = frozenset()) -> Outgoing | None:
        """Linux changes since its baseline. ``skip_ids`` were decided by the Mac."""
        closed, opened, native_changed, snapshot = await self.linux_changes()
        if snapshot is None:
            return None
        baseline = self.read_linux_baseline() or {}
        base_records = structure.valid_digests(baseline.get("records"))
        same_browser = baseline.get("identity") == self.linux_twilight_identity()
        out = Outgoing()
        out.closed, out.native_changed, out.tab_ids = closed, native_changed, snapshot
        out.records = base_records
        try:
            out.fingerprint = linux_control.stored_fingerprint()
        except (OSError, ValueError):
            return None
        structure_dirty = base_records is None or baseline.get("fingerprint") != out.fingerprint
        if not opened and not structure_dirty:
            return out
        if not await self.acquire_linux_control():
            return None
        if opened:
            records = await self.export_linux_tab_records(opened)
            if records is None:
                return None
            out.tab_records = records
        if structure_dirty:
            code, state, detail = await self.run_tool(str(STRUCTURE_RECORDS), "state")
            records = structure.valid_digests((state or {}).get("records"))
            if code != 0 or records is None:
                print(f"linux structure state failed: exit={code} {detail}", flush=True)
                return None
            present = set((state or {}).get("presentIds") or [])
            changed, deleted = structure.plan(
                base_records, records, present, same_browser=same_browser, skip_ids=opened | skip_ids,
            )
            exported = await self.export_structure(changed)
            if exported is None:
                return None
            out.structure_records = structure.outgoing(exported, base_records)
            out.deleted_structure = deleted
            out.records = records
        return out

    async def export_structure(self, ids: list[str]) -> list[dict[str, object]] | None:
        if not ids:
            return []
        code, payload, detail = await self.run_tool(
            str(STRUCTURE_RECORDS), "export", "--ids-json", json.dumps(ids, separators=(",", ":")),
        )
        if code != 0 or not payload or not isinstance(payload.get("records"), list):
            print(f"export-linux-structure exit={code} {detail}", flush=True)
            return None
        return payload["records"]

    async def export_linux_tab_records(self, ids: set[str]) -> list[dict[str, object]] | None:
        if not ids:
            return []
        if not await self.acquire_linux_control():
            return None
        try:
            code, payload, detail = await self.run_tool(
                str(EXPORT_TAB_RECORDS), "--ids-json", json.dumps(sorted(ids), separators=(",", ":")),
            )
        finally:
            clean = await self.release_linux_control()
        if not clean:
            return None
        if code != 0 or not payload or not payload.get("ok"):
            print(f"export-linux-tab-records exit={code} {detail}", flush=True)
            return None
        return payload.get("records")

    async def sync_linux(
        self,
        reason: str,
        *,
        only_if_pending: bool = False,
        allowed_tombstone_ids: set[str] | None = None,
    ) -> bool:
        if not await self.acquire_linux_control():
            print(f"linux-sync reason={reason} skipped: temporary control unavailable", flush=True)
            return False
        command = [str(SYNC), str(SYNC_SCRIPT), "--reason", reason]
        if only_if_pending:
            command.append("--if-spaces-pending")
        authorization = (
            self.authorized_linux_tombstones
            if allowed_tombstone_ids is None
            else allowed_tombstone_ids
        )
        if authorization:
            AUTHORIZED_TOMBSTONES.write_text(json.dumps(sorted(authorization)))
            command.extend(["--allow-tombstones-file", str(AUTHORIZED_TOMBSTONES)])
        code: int | None = None
        output = b""
        timed_out = False
        try:
            code, output, _, timed_out = await self.run_subprocess(
                *command, timeout=TOOL_TIMEOUT_SECONDS, combine_stderr=True,
            )
        finally:
            AUTHORIZED_TOMBSTONES.unlink(missing_ok=True)
            clean = await self.release_linux_control()
        message = output.decode(errors="replace").strip()
        if timed_out:
            print(
                f"linux-sync reason={reason} exit=timeout timed out after {TOOL_TIMEOUT_SECONDS:g}s {message}",
                flush=True,
            )
            return False
        if not clean:
            return False
        print(f"linux-sync reason={reason} exit={code} {message}", flush=True)
        if code == 0:
            self.linux_flushed_at = time.time()
            self.save_state()
            return True
        return False

    async def apply_mac_changes(
        self,
        closed_tab_ids: list[str],
        tab_records: list[dict[str, object]],
        structure_records: list[dict[str, object]],
        deleted_structure_ids: list[str],
    ) -> dict[str, object] | None:
        """Apply the Mac's handoff in one batch; return the browser's report."""
        if not (closed_tab_ids or tab_records or structure_records or deleted_structure_ids):
            return {"ok": True, "records": None, "deleted": []}
        if not await self.acquire_linux_control():
            return None
        incoming = BASE / "incoming-mac-changes.json"
        temporary = incoming.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "tabRecords": tab_records,
            "records": structure_records,
            "deletedIds": deleted_structure_ids,
            "closingTabIds": closed_tab_ids,
        }, separators=(",", ":")))
        temporary.replace(incoming)
        try:
            code, payload, detail = await self.run_tool(
                str(STRUCTURE_RECORDS), "apply", "--payload-file", str(incoming),
            )
        finally:
            incoming.unlink(missing_ok=True)
            clean = await self.release_linux_control()
        print(f"apply-mac-changes exit={code} {structure.summary(payload) if payload else detail}", flush=True)
        if not clean or code != 0 or not payload or not payload.get("ok"):
            return None
        return payload

    async def on_linux_idle(self) -> None:
        if self.linux_idle is True:
            return
        self.linux_idle = True
        print("linux-state idle", flush=True)
        self.save_state()

    async def on_linux_active(self) -> None:
        if self.linux_idle is False:
            return
        self.linux_idle = False
        print("linux-state active", flush=True)
        self.save_state()
        if self.owner == "mac":
            if self.pending_linux_task and not self.pending_linux_task.done():
                self.pending_linux_task.cancel()
            self.pending_linux_task = asyncio.create_task(self.wait_for_mac_flush())

    async def wait_for_mac_flush(self) -> None:
        observed = self.last_mac_idle_at
        for _ in range(15):
            await asyncio.sleep(1)
            if self.last_mac_idle_at > observed or self.owner != "mac":
                return
        async with self.lock:
            if self.owner == "mac" and self.linux_idle is False:
                print("mac-idle timeout; waiting without enabling browser control", flush=True)

    async def handle_event(
        self,
        event: str,
        closed_tab_ids: list[str] | None = None,
        opened_tab_records: list[dict[str, object]] | None = None,
        native_sync_required: bool = False,
        handoff_id: str | None = None,
        structure_records: list[dict[str, object]] | None = None,
        deleted_structure_ids: list[str] | None = None,
    ) -> dict[str, object]:
        async with self.lock:
            print(f"remote-event {event}", flush=True)
            if event == "mac-active":
                return await self.handoff_scope(self.on_mac_active)

            if event == "mac-synced":
                if (
                    not handoff_id
                    or handoff_id != self.mac_handoff_id
                    or self.mac_handoff_linux_tab_ids is None
                ):
                    return {"ok": True, "owner": self.owner, "ignored": "stale-handoff"}
                if not await self.save_linux_active_baseline(
                    self.mac_handoff_linux_tab_ids,
                    self.mac_handoff_linux_records,
                    self.mac_handoff_linux_fingerprint,
                ):
                    return {"ok": False, "owner": self.owner, "error": "failed to commit Linux handoff baseline"}
                self.owner = "mac"
                self.save_state()
                return {"ok": True, "owner": self.owner}

            if event == "linux-synced":
                if (
                    self.owner != "mac"
                    or not handoff_id
                    or handoff_id != self.mac_handoff_id
                    or self.linux_ack_tab_ids is None
                ):
                    return {"ok": True, "owner": self.owner, "ignored": "stale-handoff"}
                self.owner = "linux"
                if not await self.save_linux_active_baseline(
                    self.linux_ack_tab_ids, self.linux_ack_records, self.linux_ack_fingerprint,
                ):
                    self.owner = "mac"
                    return {"ok": False, "owner": self.owner, "error": "failed to commit Linux return baseline"}
                self.mac_handoff_id = None
                self.mac_handoff_linux_tab_ids = None
                self.mac_handoff_linux_records = None
                self.mac_handoff_linux_fingerprint = None
                self.linux_ack_tab_ids = None
                self.linux_ack_records = None
                self.linux_ack_fingerprint = None
                self.save_state()
                return {"ok": True, "owner": self.owner}

            if event == "mac-idle":
                if self.owner != "mac" or not handoff_id or handoff_id != self.mac_handoff_id:
                    return {"ok": True, "owner": self.owner, "ignored": "stale-handoff"}
                self.last_mac_idle_at = time.time()
                self.save_state()
                if self.linux_idle is False:
                    return await self.handoff_scope(lambda: self.on_mac_idle(
                        closed_tab_ids or [],
                        opened_tab_records or [],
                        native_sync_required,
                        structure_records or [],
                        deleted_structure_ids or [],
                    ))
                return {"ok": True, "owner": self.owner, "deferred": True}

            if event == "status":
                return {
                    "ok": True,
                    "owner": self.owner,
                    "linux_idle": self.linux_idle,
                    "linux_flushed_at": self.linux_flushed_at,
                    "last_mac_idle_at": self.last_mac_idle_at,
                }

            return {"ok": False, "error": f"unknown event: {event}"}

    async def on_mac_active(self) -> dict[str, object]:
        out = Outgoing()
        if self.owner == "linux":
            self.mac_handoff_id = secrets.token_hex(16)
            changes = await self.linux_outgoing()
            if changes is None:
                return {"ok": False, "error": "failed to read Linux changes"}
            out = changes
            self.mac_handoff_linux_tab_ids = out.tab_ids
            self.mac_handoff_linux_records = out.records
            self.mac_handoff_linux_fingerprint = out.fingerprint
            self.linux_ack_tab_ids = None
            self.linux_ack_records = None
            self.linux_ack_fingerprint = None
            self.authorized_linux_tombstones.update(out.closed)
            self.save_state()
            if out.native_changed:
                if not await self.sync_linux(
                    "before-mac",
                    allowed_tombstone_ids=self.authorized_linux_tombstones,
                ):
                    return {"ok": False, "error": "linux sync failed"}
        return {
            "ok": True,
            "owner": self.owner,
            **out.message(),
            "nativeSyncRequired": out.native_changed if self.owner == "linux" else False,
            "handoffId": self.mac_handoff_id,
        }

    async def on_mac_idle(
        self,
        closed_tab_ids: list[str],
        opened_tab_records: list[dict[str, object]],
        native_sync_required: bool,
        structure_records: list[dict[str, object]],
        deleted_structure_ids: list[str],
    ) -> dict[str, object]:
        # On a conflict the Mac's version wins: it is applied here and not echoed.
        decided = structure.record_ids(structure_records) | set(deleted_structure_ids)
        linux = await self.linux_outgoing(skip_ids=decided)
        if linux is None:
            return {"ok": False, "error": "failed to read concurrent Linux changes"}
        applied = await self.apply_mac_changes(
            closed_tab_ids, opened_tab_records, structure_records, deleted_structure_ids,
        )
        if applied is None:
            return {"ok": False, "error": "failed to apply Mac changes"}
        if native_sync_required and not await self.sync_linux("after-mac"):
            return {"ok": False, "error": "linux sync failed"}
        if linux.native_changed:
            if not await self.sync_linux(
                "before-linux-return",
                allowed_tombstone_ids=self.authorized_linux_tombstones | linux.closed,
            ):
                return {"ok": False, "error": "concurrent Linux sync failed"}
        opened_ids = structure.record_ids(opened_tab_records)
        self.linux_ack_tab_ids = (linux.tab_ids - set(closed_tab_ids)) | opened_ids
        self.linux_ack_records = structure.received(
            linux.records, applied, opened_tab_records + structure_records, closed_tab_ids,
        )
        try:
            self.linux_ack_fingerprint = linux_control.stored_fingerprint()
        except (OSError, ValueError):
            self.linux_ack_fingerprint = None
        self.save_state()
        return {
            "ok": True,
            "owner": self.owner,
            **linux.message(),
            "handoffId": self.mac_handoff_id,
        }


class DeliveryBatch(NamedTuple):
    deliveries: list[dict[str, object]]
    remaining: list[dict[str, object]]
    reply: dict[str, object]


def delivery_has_changes(delivery: dict[str, object]) -> bool:
    return any(
        delivery.get(key)
        for key in ("closedTabIds", "openedTabRecords", "structureRecords", "deletedStructureIds")
    )


def filter_delivery(queued: dict[str, object], decided: set[str]) -> dict[str, object]:
    return {
        "closedTabIds": [x for x in queued.get("closedTabIds", []) if x not in decided],
        "openedTabRecords": [x for x in queued.get("openedTabRecords", []) if not structure.record_ids([x]) & decided],
        "structureRecords": [x for x in queued.get("structureRecords", []) if not structure.record_ids([x]) & decided],
        "deletedStructureIds": [x for x in queued.get("deletedStructureIds", []) if x not in decided],
    }


def wire_json_size(payload: dict[str, object]) -> int:
    return len((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))


def plan_delivery_batch(
    queue: list[dict[str, object]],
    decided: set[str],
    request_id: str,
    max_bytes: int,
) -> DeliveryBatch | str:
    """Select the longest queue prefix whose serialized wire reply fits in ``max_bytes``.

    Filters the full queue against ``decided`` so later batches cannot replay
    older edits superseded by this exchange. Returns an error string when even
    the first queued delivery (or an empty reply) exceeds ``max_bytes``.
    """
    filtered = [filter_delivery(queued, decided) for queued in queue]
    if not filtered:
        reply: dict[str, object] = {
            "ok": True, "requestId": request_id, "deliveries": [], "count": 0, "hasMore": False,
        }
        size = wire_json_size(reply)
        if size > max_bytes:
            return f"exchange reply exceeds response limit ({size} > {max_bytes} bytes); queue preserved"
        return DeliveryBatch([], [], reply)

    has_non_empty_after = [False] * len(filtered)
    seen_non_empty = False
    for index in range(len(filtered) - 1, -1, -1):
        has_non_empty_after[index] = seen_non_empty
        if delivery_has_changes(filtered[index]):
            seen_non_empty = True

    count = 0
    items_bytes = 0
    for index, item in enumerate(filtered):
        item_size = len(json.dumps(item, separators=(",", ":")).encode("utf-8"))
        candidate_count = index + 1
        candidate_items_bytes = items_bytes + item_size + (1 if index > 0 else 0)
        candidate_has_more = has_non_empty_after[index]
        envelope_bytes = wire_json_size({
            "ok": True,
            "requestId": request_id,
            "deliveries": [],
            "count": candidate_count,
            "hasMore": candidate_has_more,
        })
        if envelope_bytes + candidate_items_bytes > max_bytes:
            if count == 0:
                needed = envelope_bytes + candidate_items_bytes
                return (
                    f"single queued delivery exceeds response limit "
                    f"({needed} > {max_bytes} bytes); queue preserved for offline reconciliation"
                )
            break
        count = candidate_count
        items_bytes = candidate_items_bytes

    deliveries = filtered[:count]
    remaining = [item for item in filtered[count:] if delivery_has_changes(item)]
    reply = {
        "ok": True,
        "requestId": request_id,
        "deliveries": deliveries,
        "count": count,
        "hasMore": bool(remaining),
    }
    return DeliveryBatch(deliveries, remaining, reply)


def peer_status(peer: dict) -> dict:
    """Read-only view of what the hub committed for one participant."""
    return {"ok": True, "last": peer["last"], "awaitingAck": bool(peer["reply"]) and not peer.get("acked"),
            "tabIds": sorted(peer["tabIds"]), "records": peer["records"]}


class ParticipantCoordinator(Coordinator):
    """One serialized browser writer, durable fanout and explicit peer ACKs."""

    def __init__(self) -> None:
        super().__init__()
        self.replica_file = STATE_DIR / "participants.json"
        self.intent_file = STATE_DIR / "participant-apply-intent.json"
        self.replicas = json.loads(self.replica_file.read_text()) if self.replica_file.exists() else {}

    def persist_replicas(self) -> None:
        temporary = self.replica_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.replicas))
        temporary.replace(self.replica_file)

    def fanout(self, source: str, message: dict) -> None:
        if not any(message.get(key) for key in (
            "closedTabIds", "openedTabRecords", "structureRecords", "deletedStructureIds"
        )):
            return
        for participant, peer in self.replicas.items():
            if participant != source:
                peer["queue"].append(message)

    async def participant_event(self, message: dict) -> dict:
        async with self.lock:
            async def operation():
                return await self.exchange(message)
            return await self.handoff_scope(operation)

    async def exchange(self, message: dict) -> dict:
        participant = message.get("participantId")
        allowed = set(cfg.PARTICIPANTS) - {cfg.COORDINATOR_ID}
        if participant not in allowed or message.get("protocol") != 2:
            return {"ok": False, "error": "unknown participant or protocol"}
        if self.intent_file.exists():
            return {"ok": False, "error": "uncertain application: reconcile intent and baselines offline"}
        if message.get("nativeSyncRequired"):
            return {"ok": False, "error": "native sync is disabled in protocol 2"}
        peer = self.replicas.get(participant)
        event = message.get("event")
        if event in {"participant-enroll", "participant-reenroll"}:
            baseline = self.read_linux_baseline()
            replacing = event == "participant-reenroll"
            if (peer is not None) != replacing or baseline is None:
                return {"ok": False, "error": "participant existence mismatch or missing hub baseline"}
            if sorted(message.get("tabIds", [])) != sorted(baseline["tabIds"]) or message.get("records") != baseline.get("records"):
                return {"ok": False, "error": "inventories and record digests must be aligned"}
            if replacing:
                # Explicit recovery of a formatted host, only after exact alignment.
                # Preserve the old queue/reply before acknowledging the new baseline.
                archive = STATE_DIR / f"{participant}-before-reenroll-{time.time_ns()}.json"
                archive.write_text(json.dumps(peer))
            self.replicas[participant] = {"queue": [], "last": None, "reply": None,
                                          "tabIds": baseline["tabIds"], "records": baseline["records"]}
            try:
                self.persist_replicas()
            except OSError:
                if peer is None:
                    self.replicas.pop(participant, None)
                else:
                    self.replicas[participant] = peer
                raise
            return {"ok": True}
        if peer is None:
            return {"ok": False, "error": "explicit enrollment required"}
        if event == "participant-status":
            return peer_status(peer)
        if event == "participant-ack":
            if peer["reply"] is None or message.get("requestId") != peer["last"]:
                return {"ok": False, "error": "stale ACK"}
            if peer.get("acked"):
                return {"ok": True}
            acknowledged = structure.valid_digests(message.get("baselineRecords"))
            if acknowledged is None or sorted(message.get("tabIds", [])) != peer["tabIds"]:
                return {"ok": False, "error": "ACK inventory mismatch"}
            peer["records"] = acknowledged
            peer["acked"] = True
            peer["queue"] = peer["queue"][peer["reply"]["count"]:]
            peer["reply"]["count"] = 0
            self.persist_replicas()
            return {"ok": True}
        request_id = message.get("requestId")
        if event != "participant-exchange" or not isinstance(request_id, str) or not request_id:
            return {"ok": False, "error": "invalid exchange"}
        if request_id == peer["last"]:
            if message != peer["request"]:
                return {"ok": False, "error": "request ID reused with different content"}
            if wire_json_size(peer["reply"]) > cfg.MAX_MESSAGE_BYTES:
                return {"ok": False, "error": "cached reply exceeds response limit; reconcile offline"}
            return peer["reply"]
        if peer["reply"] and not peer.get("acked"):
            return {"ok": False, "error": "ACK required before next exchange"}
        closed = string_list(message, "closedTabIds")
        opened = object_list(message, "openedTabRecords")
        records = object_list(message, "structureRecords")
        deleted = string_list(message, "deletedStructureIds")
        deletable = {key for key, value in peer["records"].items()
                     if value[0] in structure.DELETABLE_KINDS}
        if not set(closed) <= set(peer["tabIds"]) or not set(deleted) <= deletable:
            return {"ok": False, "error": "deletion outside participant baseline"}
        if not message.get("sameBrowser", False) and (closed or deleted):
            return {"ok": False, "error": "identity change cannot authorize deletions"}
        hub_identity = self.linux_twilight_identity()
        local = await self.linux_outgoing()
        if local is None or hub_identity is None:
            return {"ok": False, "error": "hub baseline/export unavailable"}
        # Later serialized edits win over queued older edits of the same record.
        decided = set(closed) | structure.record_ids(opened + records) | set(deleted)
        local_message = local.message()
        candidate_queue = list(peer["queue"])
        if delivery_has_changes(local_message):
            candidate_queue.append(local_message)
        batch = plan_delivery_batch(candidate_queue, decided, request_id, cfg.MAX_MESSAGE_BYTES)
        if isinstance(batch, str):
            return {"ok": False, "error": batch}
        # Persist intent BEFORE touching the browser. Interrupted/failed applies
        # require explicit reconciliation, rather than replaying inferred closes.
        self.intent_file.write_text(json.dumps(message))
        changing = bool(closed or opened or records or deleted)
        report = (await self.apply_mac_changes(closed, opened, records, deleted)) if changing else {
            "ok": True, "before": local.records, "records": local.records,
        }
        if report is None or report.get("failed") or report.get("remaining"):
            return {"ok": False, "error": "apply failed; intent retained"}
        if self.control_held:
            self.control_held = False
            if not await asyncio.to_thread(linux_control.release):
                return {"ok": False, "error": "control cleanup failed; intent retained"}
        self.fanout(cfg.COORDINATOR_ID, local_message)
        self.fanout(participant, {"closedTabIds": closed, "openedTabRecords": opened,
                                  "structureRecords": records, "deletedStructureIds": deleted})
        if hub_identity != self.linux_twilight_identity():
            return {"ok": False, "error": "hub identity changed; intent retained"}
        hub_records = structure.received(local.records, report, opened + records, closed)
        hub_ids = (local.tab_ids - set(closed)) | structure.record_ids(opened)
        if not await self.save_linux_active_baseline(hub_ids, hub_records, None if changing else local.fingerprint):
            return {"ok": False, "error": "baseline commit failed; intent retained"}
        ids = (set(peer["tabIds"]) - set(closed)) | structure.record_ids(opened)
        digests = dict(peer["records"])
        for delivery in batch.deliveries:
            ids = (ids - set(delivery["closedTabIds"])) | structure.record_ids(delivery["openedTabRecords"])
        # The peer sends the exact acknowledged digests on its next request;
        # structure deletion authority is limited to IDs it explicitly observed.
        observed = structure.valid_digests(message.get("baselineRecords"))
        if observed is not None:
            digests = observed
        peer.update(queue=batch.deliveries + batch.remaining, tabIds=sorted(ids), records=digests,
                    last=request_id, request=message, acked=False, reply=batch.reply)
        self.persist_replicas()
        self.intent_file.unlink()
        return peer["reply"]


class RelayCoordinator:
    """Browser-less protocol-2 hub: durable fanout, conflict resolution, and explicit ACKs."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.replica_file = STATE_DIR / "participants.json"
        self.baseline_file = STATE_DIR / "relay-baseline.json"
        self.replicas = json.loads(self.replica_file.read_text()) if self.replica_file.exists() else {}

    def persist_replicas(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = self.replica_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.replicas))
        temporary.replace(self.replica_file)

    def read_relay_baseline(self) -> dict[str, object] | None:
        try:
            data = json.loads(self.baseline_file.read_text())
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        tab_ids = data.get("tabIds")
        records = structure.valid_digests(data.get("records"))
        if not isinstance(tab_ids, list) or not all(isinstance(x, str) for x in tab_ids) or records is None:
            return None
        return {"tabIds": sorted(tab_ids), "records": records}

    def persist_relay_baseline(self, tab_ids: list[str], records: dict[str, list[str]]) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = self.baseline_file.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "tabIds": sorted(tab_ids),
            "records": records,
            "updatedAt": time.time(),
        }))
        temporary.replace(self.baseline_file)

    def init_relay_baseline(self, snapshot_path: Path) -> None:
        if self.baseline_file.exists() or self.replica_file.exists():
            raise ValueError("existing relay baseline/state: explicit reconciliation required")
        data = json.loads(snapshot_path.read_text())
        if not isinstance(data, dict):
            raise ValueError("snapshot must be a JSON object")
        tab_ids = data.get("tabIds")
        records = structure.valid_digests(data.get("records"))
        if not isinstance(tab_ids, list) or not tab_ids or not all(isinstance(x, str) for x in tab_ids):
            raise ValueError("snapshot requires non-empty tabIds list")
        if records is None:
            raise ValueError("snapshot requires valid record digests")
        self.persist_relay_baseline(tab_ids, records)

    def fanout(self, source: str, message: dict) -> None:
        if not any(message.get(key) for key in (
            "closedTabIds", "openedTabRecords", "structureRecords", "deletedStructureIds"
        )):
            return
        for participant, peer in self.replicas.items():
            if participant != source:
                peer["queue"].append(message)

    def save_state(self) -> None:
        pass

    async def participant_event(self, message: dict) -> dict:
        async with self.lock:
            return self.exchange(message)

    def exchange(self, message: dict) -> dict:
        participant = message.get("participantId")
        if participant not in cfg.PARTICIPANTS or message.get("protocol") != 2:
            return {"ok": False, "error": "unknown participant or protocol"}
        if message.get("nativeSyncRequired"):
            return {"ok": False, "error": "native sync is disabled in protocol 2"}
        peer = self.replicas.get(participant)
        event = message.get("event")
        if event in {"participant-enroll", "participant-reenroll"}:
            baseline = self.read_relay_baseline()
            replacing = event == "participant-reenroll"
            if (peer is not None) != replacing or baseline is None:
                return {"ok": False, "error": "participant existence mismatch or missing hub baseline"}
            if any(p.get("reply") and not p.get("acked") for name, p in self.replicas.items() if name != participant):
                return {"ok": False, "error": "another participant has an unacknowledged exchange; retry"}
            if sorted(message.get("tabIds", [])) != sorted(baseline["tabIds"]) or message.get("records") != baseline["records"]:
                return {"ok": False, "error": "inventories and record digests must be aligned"}
            if replacing:
                archive = STATE_DIR / f"{participant}-before-reenroll-{time.time_ns()}.json"
                archive.write_text(json.dumps(peer))
            self.replicas[participant] = {
                "queue": [], "last": None, "reply": None,
                "tabIds": list(baseline["tabIds"]), "records": dict(baseline["records"]),
            }
            try:
                self.persist_replicas()
            except OSError:
                if peer is None:
                    self.replicas.pop(participant, None)
                else:
                    self.replicas[participant] = peer
                raise
            return {"ok": True}
        if peer is None:
            return {"ok": False, "error": "explicit enrollment required"}
        if event == "participant-status":
            return peer_status(peer)
        if event == "participant-ack":
            if peer["reply"] is None or message.get("requestId") != peer["last"]:
                return {"ok": False, "error": "stale ACK"}
            if peer.get("acked"):
                return {"ok": True}
            acknowledged = structure.valid_digests(message.get("baselineRecords"))
            if acknowledged is None or sorted(message.get("tabIds", [])) != peer["tabIds"]:
                return {"ok": False, "error": "ACK inventory mismatch"}
            peer["records"] = acknowledged
            peer["acked"] = True
            peer["queue"] = peer["queue"][peer["reply"]["count"]:]
            peer["reply"]["count"] = 0
            self.persist_replicas()
            if not peer["queue"]:
                self.persist_relay_baseline(peer["tabIds"], acknowledged)
            return {"ok": True}
        request_id = message.get("requestId")
        if event != "participant-exchange" or not isinstance(request_id, str) or not request_id:
            return {"ok": False, "error": "invalid exchange"}
        if request_id == peer["last"]:
            if message != peer["request"]:
                return {"ok": False, "error": "request ID reused with different content"}
            if wire_json_size(peer["reply"]) > cfg.MAX_MESSAGE_BYTES:
                return {"ok": False, "error": "cached reply exceeds response limit; reconcile offline"}
            return peer["reply"]
        if peer["reply"] and not peer.get("acked"):
            return {"ok": False, "error": "ACK required before next exchange"}
        closed = string_list(message, "closedTabIds")
        opened = object_list(message, "openedTabRecords")
        records = object_list(message, "structureRecords")
        deleted = string_list(message, "deletedStructureIds")
        deletable = {key for key, value in peer["records"].items()
                     if value[0] in structure.DELETABLE_KINDS}
        if not set(closed) <= set(peer["tabIds"]) or not set(deleted) <= deletable:
            return {"ok": False, "error": "deletion outside participant baseline"}
        if not message.get("sameBrowser", False) and (closed or deleted):
            return {"ok": False, "error": "identity change cannot authorize deletions"}
        decided = set(closed) | structure.record_ids(opened + records) | set(deleted)
        batch = plan_delivery_batch(peer["queue"], decided, request_id, cfg.MAX_MESSAGE_BYTES)
        if isinstance(batch, str):
            return {"ok": False, "error": batch}
        self.fanout(participant, {
            "closedTabIds": closed, "openedTabRecords": opened,
            "structureRecords": records, "deletedStructureIds": deleted,
        })
        ids = (set(peer["tabIds"]) - set(closed)) | structure.record_ids(opened)
        digests = dict(peer["records"])
        for delivery in batch.deliveries:
            ids = (ids - set(delivery["closedTabIds"])) | structure.record_ids(delivery["openedTabRecords"])
        observed = structure.valid_digests(message.get("baselineRecords"))
        if observed is not None:
            digests = observed
        peer.update(
            queue=batch.deliveries + batch.remaining, tabIds=sorted(ids), records=digests,
            last=request_id, request=message, acked=False, reply=batch.reply,
        )
        self.persist_replicas()
        return peer["reply"]


async def idle_loop(coordinator: Coordinator) -> None:
    while True:
        process = await asyncio.create_subprocess_exec(
            str(IDLE_EVENTS),
            str(IDLE_THRESHOLD_MS),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert process.stdout
        async for raw_line in process.stdout:
            event = raw_line.decode(errors="replace").strip()
            if event == "idle":
                await coordinator.on_linux_idle()
            elif event == "active":
                await coordinator.on_linux_active()
        print(f"idle detector exited with {await process.wait()}; restarting", flush=True)
        await asyncio.sleep(2)


def string_list(message: dict[str, object], key: str) -> list[str]:
    value = message.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of strings")
    return value


def object_list(message: dict[str, object], key: str) -> list[dict[str, object]]:
    value = message.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{key} must be a list of objects")
    return value


async def client_handler(
    coordinator: Coordinator,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        payload = (await asyncio.wait_for(reader.readline(), timeout=5)).decode().strip()
        if payload.startswith("{"):
            message = json.loads(payload)
            event = message.get("event", "")
            closed_tab_ids = string_list(message, "closedTabIds")
            opened_tab_records = object_list(message, "openedTabRecords")
            structure_records = object_list(message, "structureRecords")
            deleted_structure_ids = string_list(message, "deletedStructureIds")
            native_sync_required = message.get("nativeSyncRequired", False)
            handoff_id = message.get("handoffId")
            if not isinstance(native_sync_required, bool):
                raise ValueError("nativeSyncRequired must be a boolean")
            if handoff_id is not None and not isinstance(handoff_id, str):
                raise ValueError("handoffId must be a string")
        else:
            event = payload
            closed_tab_ids = []
            opened_tab_records = []
            structure_records = []
            deleted_structure_ids = []
            native_sync_required = False
            handoff_id = None
        if isinstance(coordinator, (ParticipantCoordinator, RelayCoordinator)):
            if not payload.startswith("{"):
                message = {"event": event}
            if event == "status":
                if isinstance(coordinator, RelayCoordinator):
                    response = {
                        "ok": True, "protocol": 2, "relay": True,
                        "participants": list(coordinator.replicas),
                        "blocked": False,
                        "initialized": coordinator.read_relay_baseline() is not None,
                    }
                else:
                    response = {"ok": True, "protocol": 2, "participants": list(coordinator.replicas),
                                "blocked": coordinator.intent_file.exists()}
            else:
                response = await coordinator.participant_event(message)
        else:
            response = await coordinator.handle_event(
                event,
                closed_tab_ids,
                opened_tab_records,
                native_sync_required,
                handoff_id,
                structure_records,
                deleted_structure_ids,
            )
    except Exception as error:
        response = {"ok": False, "error": str(error)}
    writer.write((json.dumps(response, separators=(",", ":")) + "\n").encode())
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def start_server(coordinator: Coordinator, path: Path) -> asyncio.AbstractServer:
    # The asyncio default (64 KiB) rejected ordinary multi-tab handoffs.
    server = await asyncio.start_unix_server(
        lambda reader, writer: client_handler(coordinator, reader, writer),
        path=path,
        limit=cfg.MAX_MESSAGE_BYTES + 1,
    )
    os.chmod(path, 0o600)
    return server


async def main() -> None:
    cfg.validate_participant_config()
    if cfg.role() not in ("relay", "coordinator"):
        raise cfg.ConfigError(
            f"this configuration names the {cfg.role()} role: the coordinator runs where "
            "sync.participant_id is sync.coordinator_id, or where sync.relay is true"
        )
    cfg.prepare_directories()
    if cfg.RELAY and len(sys.argv) >= 2:
        if len(sys.argv) != 3 or sys.argv[1] != "init-relay":
            raise ValueError("use no arguments or init-relay SNAPSHOT_FILE")
        RelayCoordinator().init_relay_baseline(Path(sys.argv[2]))
        print(json.dumps({"ok": True, "relayBaseline": str(STATE_DIR / "relay-baseline.json")}))
        return
    if cfg.RELAY:
        coordinator: Coordinator | RelayCoordinator = RelayCoordinator()
    else:
        profile_lock = cfg.lock_profile_daemon("linux")
        coordinator = ParticipantCoordinator() if cfg.MULTIPARTICIPANT else Coordinator()
    import fcntl
    daemon_lock = (STATE_DIR / "coordinator-daemon.lock").open("a")
    fcntl.flock(daemon_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if SOCKET.exists():
        SOCKET.unlink()
    server = await start_server(coordinator, SOCKET)
    # Never acknowledge untransferred changes just because the service or
    # browser restarted. Existing baselines survive process identity changes.
    coordinator.save_state()
    async with server:
        if cfg.MULTIPARTICIPANT:
            await server.serve_forever()
        else:
            await asyncio.gather(server.serve_forever(), idle_loop(coordinator))


if __name__ == "__main__":
    asyncio.run(main())
