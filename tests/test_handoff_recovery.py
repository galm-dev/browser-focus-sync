import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from subprocess import CompletedProcess
import coordinator as c
import linux_control as lc
import mac_agent as m

class RecoveryTests(unittest.TestCase):
    def test_remote_sends_large_handoff_over_stdin(self):
        records=[{'url':'https://example.com/' + str(i)} for i in range(6000)]
        with patch.object(m,'run',return_value=CompletedProcess([],0,'{"ok":true}')) as run:
            self.assertEqual(m.remote('mac-idle',opened_tab_records=records),{'ok':True})
            self.assertEqual(run.call_args.args[0][-1],'-')
            self.assertGreater(len(run.call_args.kwargs['input_data']),100000)
    def test_coordinator_accepts_handoff_larger_than_asyncio_default(self):
        records=[{'id':str(i),'cleartext':{'kind':'tab','data':{'url':'https://example.com/'+'x'*200}}} for i in range(600)]
        line=json.dumps({'event':'mac-idle','openedTabRecords':records,'handoffId':'h'})+'\n'
        self.assertGreater(len(line),2**16)
        async def exchange(path):
            coordinator=c.Coordinator.__new__(c.Coordinator)
            coordinator.handle_event=AsyncMock(return_value={'ok':True})
            server=await c.start_server(coordinator,path)
            async with server:
                reader,writer=await asyncio.open_unix_connection(str(path))
                writer.write(line.encode());await writer.drain()
                response=json.loads(await reader.readline())
                writer.close();await writer.wait_closed()
            return response,coordinator.handle_event.call_args.args
        response,args=asyncio.run(exchange(Path(self.tmp.name)/'s.sock'))
        self.assertEqual(response,{'ok':True});self.assertEqual(len(args[2]),600)
    def test_mac_reports_unusable_marionette_listener(self):
        with patch.object(m,'marionette_ready',return_value=True),patch.object(m,'request_control'),patch.object(m,'bridge_ready',return_value=False),patch.object(m,'install_bridge',return_value=False),patch.object(m,'BRIDGE_NOTICE',Path(self.tmp.name)/'notice'),patch.object(m,'run'),patch('builtins.print') as log:
            self.assertFalse(m.ensure_control());self.assertIn('could not be installed',log.call_args.args[0])
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'baseline.json'
        self.path.write_text(json.dumps({'identity':'old','tabIds':['keep','closed'],'structureHash':'hash','handoffId':'handoff'}))
    def tearDown(self): self.tmp.cleanup()
    def linux_changes(self, identity):
        with patch.object(c,'LINUX_ACTIVE_BASELINE',self.path), patch.object(c.Coordinator,'load_state'), patch.object(c.linux_control,'twilight_identity',return_value=identity), patch.object(c.linux_control,'stored_tab_ids',return_value={'keep','new'}), patch.object(c.linux_control,'stored_structure_hash',return_value='hash'):
            return asyncio.run(c.Coordinator().linux_changes())
    def test_restart_keeps_additions_but_does_not_infer_deletions(self):
        self.assertEqual(self.linux_changes('new'),(set(),{'new'},False,{'keep','new'}))
    def test_normal_handoff_propagates_user_closures(self):
        self.assertEqual(self.linux_changes('old'),({'closed'},{'new'},False,{'keep','new'}))
    def test_closed_browser_is_not_empty_session(self):
        self.assertIsNone(self.linux_changes(None)[3])
    def test_mac_baseline_survives_browser_restart(self):
        with patch.object(m,'ACTIVE_BASELINE',self.path),patch.object(m,'twilight_identity',return_value='new'):
            self.assertEqual(m.active_baseline_ids(),{'keep','closed'})
    def test_mac_refocus_does_not_acknowledge_untransferred_edits(self):
        with patch.object(m,'remote',return_value={'ok':True,'owner':'mac'}),patch.object(m,'active_baseline_ids',return_value={'keep'}),patch.object(m,'save_active_baseline') as save:
            self.assertTrue(m.enter_mac());save.assert_not_called()
    def test_mac_enter_retains_pending_edits_from_before_handoff(self):
        response={'ok':True,'owner':'linux','handoffId':'h','openedTabRecords':[],'closedTabIds':[]}
        with patch.object(m,'remote',side_effect=[response,{'ok':True,'owner':'mac'}]),patch.object(m,'active_baseline_ids',return_value={'keep'}),patch.object(m,'twilight_profile'),patch.object(m,'tab_ids',return_value={'keep','unsent'}),patch.object(m,'fingerprint',return_value='fp'),patch.object(m,'save_active_baseline',return_value=True) as save:
            self.assertTrue(m.enter_mac());self.assertEqual(save.call_args.kwargs['tab_ids_override'],{'keep'})
    def test_mac_restart_does_not_send_deletions(self):
        calls=[]
        def remote(event,**kwargs):
            calls.append((event,kwargs))
            return {'ok':True,'linux_idle':False,'owner':'linux' if event=='linux-synced' else 'mac'}
        with patch.object(m,'ACTIVE_BASELINE',self.path),patch.object(m,'remote',side_effect=remote),patch.object(m,'twilight_identity',return_value='new'),patch.object(m,'twilight_profile'),patch.object(m,'tab_ids',return_value={'keep','new'}),patch.object(m,'ensure_control',return_value=True),patch.object(m,'release_control',return_value=True),patch.object(m,'live_tab_ids',return_value={'keep','new'}),patch.object(m,'export_tab_records',return_value=[]),patch.object(m,'save_active_baseline',return_value=True),patch.object(m,'sync_mac') as native,patch.object(m,'fingerprint',return_value='fp'),patch.object(m,'structure_changes',return_value=([],[],{})) as structure:
            self.assertTrue(m.leave_mac_for_linux())
            sent=next(args for event,args in calls if event=='mac-idle')
            self.assertEqual(sent['closed_tab_ids'],set());native.assert_not_called()
            self.assertFalse(structure.call_args.kwargs['same_browser'])
    def test_linux_bootstrap_ignores_bridge_of_exiting_browser(self):
        with patch.object(lc,'marionette_ready',side_effect=[False,True]),patch.object(lc,'time'),patch.object(lc,'bridge_ready',return_value=True),patch.object(lc,'request_control'),patch.object(lc,'install_bridge',return_value=True) as install,patch.object(lc,'release',return_value=True):
            self.assertTrue(lc.bootstrap());install.assert_called_once()
    def test_linux_bootstrap_without_listener_reports_existing_bridge(self):
        with patch.object(lc,'marionette_ready',return_value=False),patch.object(lc,'time'),patch.object(lc,'bridge_ready',return_value=False),patch.object(lc,'install_bridge') as install:
            self.assertFalse(lc.bootstrap());install.assert_not_called()


class CoordinatorTimeoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _coordinator(self):
        with patch.object(c.Coordinator, "load_state"):
            coord = c.Coordinator()
        coord.save_state = lambda: None
        return coord

    def _hang_script(self, name: str, *, ignore_sigterm: bool = False) -> tuple[Path, Path]:
        pid_file = self.root / f"{name}.pid"
        script = self.root / f"{name}.py"
        body = [
            "import os, signal, sys, time",
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))",
        ]
        if ignore_sigterm:
            body.append("signal.signal(signal.SIGTERM, signal.SIG_IGN)")
        body.append("time.sleep(5)")
        script.write_text("\n".join(body) + "\n")
        return script, pid_file

    def _pid_alive(self, pid: int) -> bool:
        import os
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    async def test_run_tool_times_out_terminates_and_reaps_child(self):
        import sys, time
        script, pid_file = self._hang_script("hang_term")
        coord = self._coordinator()
        started = time.monotonic()
        with patch.object(c, "SYNC", Path(sys.executable)), \
                patch.object(c, "TOOL_TIMEOUT_SECONDS", 0.2), \
                patch.object(c, "TERMINATE_GRACE_SECONDS", 0.5):
            code, payload, detail = await coord.run_tool(str(script))
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsNone(code)
        self.assertIsNone(payload)
        self.assertIn("timed out", detail)
        pid = int(pid_file.read_text())
        self.assertFalse(self._pid_alive(pid))

    async def test_run_tool_escalates_to_sigkill_when_child_ignores_sigterm(self):
        import sys, time
        script, pid_file = self._hang_script("hang_kill", ignore_sigterm=True)
        coord = self._coordinator()
        started = time.monotonic()
        with patch.object(c, "SYNC", Path(sys.executable)), \
                patch.object(c, "TOOL_TIMEOUT_SECONDS", 0.2), \
                patch.object(c, "TERMINATE_GRACE_SECONDS", 0.2):
            code, payload, detail = await coord.run_tool(str(script))
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsNone(code)
        self.assertIsNone(payload)
        self.assertIn("timed out", detail)
        pid = int(pid_file.read_text())
        self.assertFalse(self._pid_alive(pid))

    async def test_apply_mac_changes_reaps_child_before_releasing_lease(self):
        import sys, time
        script, pid_file = self._hang_script("hang_apply")
        coord = self._coordinator()
        alive_at_release: list[bool] = []

        def release():
            alive_at_release.append(self._pid_alive(int(pid_file.read_text())))
            return True

        started = time.monotonic()
        with patch.object(c, "BASE", self.root), \
                patch.object(c, "SYNC", Path(sys.executable)), \
                patch.object(c, "STRUCTURE_RECORDS", script), \
                patch.object(c, "TOOL_TIMEOUT_SECONDS", 0.2), \
                patch.object(c, "TERMINATE_GRACE_SECONDS", 0.5), \
                patch.object(c.linux_control, "acquire", return_value=True), \
                patch.object(c.linux_control, "release", side_effect=release) as rel, \
                patch("builtins.print"):
            report = await coord.apply_mac_changes(["t1"], [], [], [])
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsNone(report)
        self.assertEqual(rel.call_count, 1)
        self.assertEqual(alive_at_release, [False])
        self.assertFalse((self.root / "incoming-mac-changes.json").exists())

    async def test_sync_linux_times_out_reaps_before_release_and_cleans_tombstones(self):
        import sys, time
        script, pid_file = self._hang_script("hang_sync")
        coord = self._coordinator()
        tombstones = self.root / "tombstones.json"
        alive_at_release: list[bool] = []

        def release():
            alive_at_release.append(self._pid_alive(int(pid_file.read_text())))
            return True

        started = time.monotonic()
        with patch.object(c, "SYNC", Path(sys.executable)), \
                patch.object(c, "SYNC_SCRIPT", script), \
                patch.object(c, "AUTHORIZED_TOMBSTONES", tombstones), \
                patch.object(c, "TOOL_TIMEOUT_SECONDS", 0.2), \
                patch.object(c, "TERMINATE_GRACE_SECONDS", 0.5), \
                patch.object(c.linux_control, "acquire", return_value=True), \
                patch.object(c.linux_control, "release", side_effect=release) as rel, \
                patch("builtins.print"):
            ok = await coord.sync_linux("before-mac", allowed_tombstone_ids={"t1"})
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(ok)
        self.assertEqual(coord.linux_flushed_at, 0.0)
        self.assertEqual(rel.call_count, 1)
        self.assertEqual(alive_at_release, [False])
        self.assertFalse(tombstones.exists())

if __name__=='__main__': unittest.main()
