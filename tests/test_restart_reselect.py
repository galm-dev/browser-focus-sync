import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import lz4.block
import mac_agent as m

def session(selected, tabs):
    data = json.dumps({"windows": [{"selected": selected, "tabs": tabs}]}).encode()
    return b"mozLz40\0" + lz4.block.compress(data)

class ReselectTests(unittest.TestCase):
    def test_reads_selected_tab_from_the_session_written_on_quit(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / "sessionstore.jsonlz4").write_bytes(session(2, [{"zenSyncId": "a"}, {"zenSyncId": "b"}]))
            self.assertEqual(m.selected_tab_id(profile), "b")
    def test_falls_back_to_recovery_and_tolerates_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            self.assertIsNone(m.selected_tab_id(profile))
            (profile / "sessionstore-backups").mkdir()
            (profile / "sessionstore-backups/recovery.jsonlz4").write_bytes(session(1, [{"zenSyncId": "r"}]))
            self.assertEqual(m.selected_tab_id(profile), "r")
    def test_restart_puts_the_user_back_on_their_tab(self):
        # Seen on 08/10: after the restart at 19:24 Zen sat on its empty tab, a blank page.
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'RESTART_BLOCKED', Path(tmp) / 'blocked'), \
                patch.object(m, 'reselect_tab', return_value=True) as reselect, patch('builtins.print'):
            names = dict(twilight_profile=Path(tmp) / 'profile', snapshot_session=Path(tmp) / 'backup',
                         quit_twilight=True, tab_ids={'a'}, selected_tab_id='a', open_twilight=True,
                         live_tab_ids={'a'}, install_bridge=True, request_control=None)
            mocks = [patch.object(m, n, return_value=v) for n, v in names.items()]
            for p in mocks: p.start()
            try:
                self.assertTrue(m.restart_twilight_with_control())
            finally:
                for p in mocks: p.stop()
        reselect.assert_called_once_with('a')


class SnapshotCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "base"
        self.profile = self.root / "profile"
        self.profile.mkdir(parents=True)
        (self.profile / "zen-sessions.jsonlz4").write_bytes(b"original-zen-session")
        (self.profile / "sessionstore.jsonlz4").write_bytes(session(1, [{"zenSyncId": "a"}]))
        self.backups = self.base / "restart-backups"
        self.preexisting = self.backups / "1000000000"
        self.preexisting.mkdir(parents=True)
        (self.preexisting / "marker.txt").write_text("keep-existing")

    def run_restart(self, **overrides):
        defaults = dict(
            twilight_profile=self.profile,
            quit_twilight=True,
            tab_ids={"a"},
            selected_tab_id="a",
            open_twilight=True,
            live_tab_ids={"a"},
            install_bridge=True,
            request_control=None,
            reselect_tab=True,
        )
        defaults.update(overrides)
        with patch.object(m, "BASE", self.base), \
                patch.object(m, "RESTART_BLOCKED", self.base / "restart-blocked"), \
                patch.object(m, "snapshot_session", wraps=m.snapshot_session) as snap, \
                patch.object(m, "time") as fake_time, \
                patch("builtins.print"):
            fake_time.time_ns.side_effect = [2000000001, 2000000002, 2000000003]
            mocks = []
            for name, value in defaults.items():
                if isinstance(value, list):
                    mocks.append(patch.object(m, name, side_effect=value))
                else:
                    mocks.append(patch.object(m, name, return_value=value))
            for p in mocks:
                p.start()
            try:
                ok = m.restart_twilight_with_control()
            finally:
                for p in mocks:
                    p.stop()
        return ok, snap

    def test_successful_restart_creates_one_snapshot_removes_it_and_preserves_older(self):
        for _ in range(2):
            ok, snap = self.run_restart()
            self.assertTrue(ok)
            self.assertEqual(snap.call_count, 1)
            self.assertEqual([p.name for p in self.backups.iterdir()], ["1000000000"])
            self.assertEqual((self.preexisting / "marker.txt").read_text(), "keep-existing")

    def test_failed_initial_quit_creates_no_snapshot(self):
        ok, snap = self.run_restart(quit_twilight=False)
        self.assertFalse(ok)
        self.assertEqual(snap.call_count, 0)
        self.assertEqual([p.name for p in self.backups.iterdir()], ["1000000000"])

    def test_failed_reopen_retains_single_snapshot_and_restores_profile(self):
        def corrupt_on_open(profile, *, controlled):
            if controlled:
                (profile / "zen-sessions.jsonlz4").write_bytes(b"corrupted-after-reopen")
                return False
            return True

        with patch.object(m, "BASE", self.base), \
                patch.object(m, "RESTART_BLOCKED", self.base / "restart-blocked"), \
                patch.object(m, "twilight_profile", return_value=self.profile), \
                patch.object(m, "quit_twilight", return_value=True), \
                patch.object(m, "tab_ids", return_value={"a"}), \
                patch.object(m, "selected_tab_id", return_value="a"), \
                patch.object(m, "open_twilight", side_effect=corrupt_on_open), \
                patch.object(m, "snapshot_session", wraps=m.snapshot_session) as snap, \
                patch.object(m, "time") as fake_time, \
                patch("builtins.print"):
            fake_time.time_ns.return_value = 3000000001
            self.assertFalse(m.restart_twilight_with_control())
        self.assertEqual(snap.call_count, 1)
        self.assertEqual((self.profile / "zen-sessions.jsonlz4").read_bytes(), b"original-zen-session")
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["1000000000", "3000000001"])

    def test_failed_bridge_retains_single_snapshot_and_preserves_older(self):
        ok, snap = self.run_restart(install_bridge=False)
        self.assertFalse(ok)
        self.assertEqual(snap.call_count, 1)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["1000000000", "2000000001"])

    def test_failed_rollback_quit_retains_snapshot_without_overwriting_profile(self):
        with patch.object(m, "restore_session") as restore:
            ok, snap = self.run_restart(open_twilight=False, quit_twilight=[True, False])
        self.assertFalse(ok)
        self.assertEqual(snap.call_count, 1)
        restore.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["1000000000", "2000000001"])

if __name__ == '__main__': unittest.main()
