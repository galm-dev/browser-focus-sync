import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import bridge_client as bc


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeBridge(threading.Thread):
    """Plays the in-process bridge: listens on the port while the request says on."""

    def __init__(self, paths, port, identity="123:456", updated_at=None):
        super().__init__(daemon=True)
        self.paths, self.port, self.identity = paths, port, identity
        self.updated_at = updated_at
        self.server = None
        self.stop = threading.Event()
        self.write_status()

    def write_status(self):
        running = self.server is not None
        self.paths.status.write_text(json.dumps({
            "identity": self.identity, "running": running, "webdriverActive": running,
            "updatedAt": self.updated_at if self.updated_at is not None else time.time() * 1000,
        }))

    def run(self):
        while not self.stop.is_set():
            wanted = bc.read_request(self.paths) == "on"
            if wanted and self.server is None:
                self.server = socket.socket()
                self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.server.bind(("127.0.0.1", self.port))
                self.server.listen(8)
            elif not wanted and self.server is not None:
                self.server.close()
                self.server = None
            self.write_status()
            time.sleep(0.05)
        if self.server is not None:
            self.server.close()


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name) / "data"
        self.directory.mkdir(mode=0o700)
        self.port = free_port()
        self.paths = bc.bridge_paths(self.directory, "linux")
        self.paths.request.write_text("off")
        self.current = patch.object(bc, "identity_is_current", return_value=True)
        self.current.start()
        self.identity = patch.object(bc, "browser_identity", return_value="123:456")
        self.identity.start()
        self.bridges = []

    def tearDown(self):
        for bridge in self.bridges:
            bridge.stop.set()
            bridge.join(2)
        self.current.stop()
        self.identity.stop()
        self.tmp.cleanup()

    def bridge(self, **options):
        bridge = FakeBridge(self.paths, self.port, **options)
        bridge.start()
        self.bridges.append(bridge)
        return bridge

    def lease(self, **options):
        values = dict(port=self.port, directory=self.directory, executable_path="/x/zen",
                      prefix="linux", system="Linux", lock_timeout=0.3,
                      start_timeout=3, stop_timeout=3)
        values.update(options)
        return bc.Lease(**values)

    def test_lease_turns_on_and_back_off(self):
        self.bridge()
        with self.lease() as lease:
            self.assertTrue(bc.listening(self.port))
            self.assertEqual(lease.identity, "123:456")
            self.assertFalse(lease.inherited)
        self.assertFalse(bc.listening(self.port))
        self.assertEqual(bc.read_request(self.paths), "off")

    def test_inherited_listener_stays_on_unless_forced(self):
        self.paths.request.write_text("on")
        self.bridge()
        self.assertTrue(bc.wait_listening(self.port, True, 3))
        with self.lease() as lease:
            self.assertTrue(lease.inherited)
        self.assertTrue(bc.listening(self.port))
        lease = self.lease().acquire()
        self.assertTrue(lease.release(force_off=True))
        self.assertFalse(bc.listening(self.port))

    def test_force_off_survives_a_torn_status_read(self):
        self.paths.request.write_text("on")
        self.bridge()
        self.assertTrue(bc.wait_listening(self.port, True, 3))
        lease = self.lease().acquire()
        real = bc.current_bridge
        reads = []

        def torn_once(*args, **kwargs):
            reads.append(1)
            return None if len(reads) == 1 else real(*args, **kwargs)
        with patch.object(bc, "current_bridge", side_effect=torn_once):
            self.assertTrue(lease.release(force_off=True))
        self.assertGreater(len(reads), 1)
        self.assertFalse(bc.listening(self.port))

    def test_lock_is_exclusive_across_leases(self):
        self.bridge()
        first = self.lease().acquire()
        try:
            with self.assertRaises(bc.BridgeError) as caught:
                self.lease().acquire()
            self.assertEqual(caught.exception.code, "bridge_busy")
        finally:
            first.release()
        with self.lease():
            pass

    def test_start_failed_carries_the_bridge_evidence(self):
        # A fresh bridge that never listens and reports its own init error.
        self.paths.status.write_text(json.dumps({
            "identity": "123:456", "running": False, "webdriverActive": False,
            "updatedAt": time.time() * 1000,
            "lastError": {"op": "init", "at": 1792700000000, "message": "NS_ERROR_FAILURE"},
        }))
        with self.assertRaises(bc.BridgeError) as caught:
            self.lease(start_timeout=0.3).acquire()
        self.assertEqual(caught.exception.code, "start_failed")
        message = str(caught.exception)
        self.assertTrue(message.startswith("Twilight control bridge did not start Marionette ("))
        for field in ("waited=0.3s", "listening=False", "request=on", "running=False",
                      "bridge_error=init@1792700000000: NS_ERROR_FAILURE"):
            self.assertIn(field, message)
        self.assertEqual(bc.read_request(self.paths), "off")
        with self.assertRaises(bc.BridgeError) as again:  # lock released, not bridge_busy
            self.lease(start_timeout=0.1).acquire()
        self.assertEqual(again.exception.code, "start_failed")

    def test_start_failed_cleans_up_even_if_the_detail_fails(self):
        self.paths.status.write_text(json.dumps({
            "identity": "123:456", "running": False, "webdriverActive": False,
            "updatedAt": time.time() * 1000}))
        with patch.object(bc, "start_failure_detail", side_effect=ValueError("nan")):
            with self.assertRaises(bc.BridgeError) as caught:
                self.lease(start_timeout=0.1).acquire()
        self.assertIn("detail_error=ValueError", str(caught.exception))
        self.assertEqual(bc.read_request(self.paths), "off")

    def test_start_failed_without_bridge_error(self):
        self.paths.status.write_text(json.dumps({
            "identity": "123:456", "running": False, "webdriverActive": False,
            "updatedAt": time.time() * 1000}))
        detail = bc.start_failure_detail(self.paths, self.port, 1)
        self.assertIn("bridge_error=none", detail)
        self.assertIn("request=off", detail)

    def test_holder_file_names_who_holds_the_lock(self):
        self.bridge()
        first = self.lease(label="coordinator").acquire()
        try:
            state = bc.holder(self.paths)
            self.assertEqual((state["label"], state["pid"], state["alive"]), ("coordinator", os.getpid(), True))
            self.assertLessEqual(state["since"], time.time() * 1000)
            with self.assertRaises(bc.BridgeError) as caught:
                self.lease(label="mcp").acquire()
            self.assertIn("coordinator", str(caught.exception))
        finally:
            first.release()
        self.assertIsNone(bc.holder(self.paths))

    def test_no_bridge_never_restarts_anything(self):
        with patch.object(bc.subprocess, "run") as run, patch.object(bc.subprocess, "Popen") as popen:
            with self.assertRaises(bc.BridgeError) as caught:
                self.lease(system="Linux").acquire()
        self.assertEqual(caught.exception.code, "bridge_unavailable")
        popen.assert_not_called()
        run.assert_not_called()

    def test_stale_bridge_is_refused_without_touching_request(self):
        bridge = self.bridge(updated_at=(time.time() - 600) * 1000)
        with self.assertRaises(bc.BridgeError) as caught:
            self.lease().acquire()
        self.assertEqual(caught.exception.code, "bridge_unavailable")
        self.assertEqual(bc.read_request(self.paths), "off")
        bridge.updated_at = None
        time.sleep(0.2)
        with self.lease():  # the lock was released after the failure
            pass

    def test_bridge_of_another_process_is_refused(self):
        self.bridge()
        with patch.object(bc, "identity_is_current", return_value=False):
            with self.assertRaises(bc.BridgeError) as caught:
                self.lease().acquire()
        self.assertEqual(caught.exception.code, "bridge_unavailable")

    def test_request_rewritten_by_someone_else_is_not_released(self):
        self.bridge()
        lease = self.lease().acquire()
        time.sleep(0.01)
        bc.write_request(self.paths, "on")
        self.assertTrue(lease.release())
        self.assertEqual(bc.read_request(self.paths), "on")

    def test_public_directory_is_refused(self):
        self.directory.chmod(0o755)
        with self.assertRaises(bc.BridgeError) as caught:
            self.lease().acquire()
        self.assertEqual(caught.exception.code, "bridge_unavailable")


class IdentityTests(unittest.TestCase):
    def test_linux_skips_a_second_browser_with_another_profile(self):
        # 08/10: a disposable Twilight on /tmp became "the browser" and hid the real bridge.
        if not Path("/proc/self/stat").exists():
            self.skipTest("Linux /proc only")
        with tempfile.TemporaryDirectory() as tmp:
            fake = str(Path(tmp) / "zen-bin")  # argv[0] the fake browsers share
            profile = Path(tmp) / "ours"

            def browser(*args):
                # /bin/sh stays alive in the foreground with argv[0] set to the fake path.
                return subprocess.Popen([fake, "-c", "sleep 30; :", "sh", *args], executable="/bin/sh")
            other = browser("--profile", str(Path(tmp) / "other"))
            try:
                time.sleep(0.3)
                self.assertIsNone(bc.browser_identity(fake, "Linux", profile))
                self.assertEqual(bc.browser_identity(fake, "Linux", None).split(":")[0], str(other.pid))
                ours = browser("--profile", str(profile))
                try:
                    time.sleep(0.3)
                    self.assertEqual(bc.browser_identity(fake, "Linux", profile).split(":")[0], str(ours.pid))
                finally:
                    ours.kill()
                    ours.wait(timeout=5)
            finally:
                other.kill()
                other.wait(timeout=5)

    def test_profile_rules(self):
        profile = Path("/Users/u/Profiles/x.Default (twilight)")
        self.assertTrue(bc.runs_other_profile(["zen", "--profile", "/tmp/lab/a"], profile))
        self.assertTrue(bc.runs_other_profile(["zen", "-profile=/tmp/lab/a"], profile))
        self.assertFalse(bc.runs_other_profile(["zen", f"--profile={profile}"], profile))
        self.assertFalse(bc.runs_other_profile(["zen"], profile))
        self.assertTrue(bc.mac_command_runs_profile("/A/zen --marionette", profile))
        self.assertTrue(bc.mac_command_runs_profile(f"/A/zen --profile {profile} --marionette", profile))
        self.assertTrue(bc.mac_command_runs_profile(f"/A/zen --profile={profile} --marionette", profile))
        self.assertFalse(bc.mac_command_runs_profile("/A/zen --profile /tmp/lab/a", profile))
        self.assertFalse(bc.mac_command_runs_profile("/A/zen --profile=/tmp/lab/a", profile))
        self.assertFalse(bc.mac_command_runs_profile(f"/A/zen --profile {profile}2 --marionette", profile))
        win_profile = Path("/mnt/c/Users/u/AppData/Roaming/zen/Profiles/x.Default (twilight)")
        self.assertFalse(bc.windows_command_runs_other_profile(r'"C:\Program Files\Zen\zen.exe"', win_profile))
        self.assertFalse(bc.windows_command_runs_other_profile(
            r'"C:\Program Files\Zen\zen.exe" --profile "c:\users\u\appdata\roaming\zen\profiles\x.default (twilight)"',
            win_profile,
        ))
        self.assertTrue(bc.windows_command_runs_other_profile(
            r'"C:\Program Files\Zen\zen.exe" --profile "C:\Temp\other"',
            win_profile,
        ))
        self.assertTrue(bc.windows_command_runs_other_profile(
            r'"C:\Program Files\Zen\zen.exe" --profile=C:\Temp\other',
            Path(r"C:\Users\u\AppData\Roaming\zen\Profiles\x.Default (twilight)"),
        ))

    def test_mac_and_windows_identity_skip_other_profiles(self):
        mac_exe = "/Applications/Twilight.app/Contents/MacOS/zen"
        mac_profile = Path("/Users/u/Profiles/x.Default (twilight)")
        ps_list = subprocess.CompletedProcess(
            ["/bin/ps"], 0,
            stdout=(
                f" 101 {mac_exe} --profile /tmp/disposable --marionette\n"
                f" 202 {mac_exe} --profile {mac_profile} --marionette\n"
            ),
            stderr="",
        )
        ps_start = subprocess.CompletedProcess(["/bin/ps"], 0, stdout="Sat Dec 19 10:00:00 2026\n", stderr="")
        with patch.object(bc.subprocess, "run", side_effect=[ps_list, ps_start]):
            self.assertEqual(
                bc.browser_identity(mac_exe, "Darwin", mac_profile),
                "202:Sat Dec 19 10:00:00 2026",
            )

        win_exe = r"C:\Program Files\Zen Twilight\zen.exe"
        win_profile = Path("/mnt/c/Users/u/AppData/Roaming/zen/Profiles/x.Default (twilight)")
        sample = json.dumps([
            {
                "pid": 300,
                "exe": win_exe,
                "cmd": f'"{win_exe}" --profile "C:\\Temp\\disposable"',
                "started": 9000,
            },
            {
                "pid": 200,
                "exe": win_exe,
                "cmd": f'"{win_exe}" --profile "C:\\Users\\u\\AppData\\Roaming\\zen\\Profiles\\x.Default (twilight)"',
                "started": 5000,
            },
        ])
        ps_win = subprocess.CompletedProcess(["powershell.exe"], 0, stdout=sample, stderr="")
        with patch.object(bc.subprocess, "run", return_value=ps_win):
            self.assertEqual(bc.browser_identity(win_exe, "Windows", win_profile), "200:5000")
            self.assertEqual(bc.browser_identity(win_exe, "Windows", None), "300:9000")

    def test_profile_defaults_to_config(self):
        settings = {
            "linux": {"profile": "/p/linux"},
            "mac": {"profile": "/p/mac"},
            "windows": {"profile": "/mnt/c/p/win"},
        }
        with patch.object(bc, "load_settings", return_value=settings), \
                patch.object(bc, "_linux_identity", return_value="1:2") as linux, \
                patch.object(bc, "_mac_identity", return_value="3:4") as mac, \
                patch.object(bc, "_windows_identity", return_value="5:6") as windows:
            self.assertEqual(bc.browser_identity("/x/zen", "Linux"), "1:2")
            self.assertEqual(bc.browser_identity("/x/zen", "Darwin"), "3:4")
            self.assertEqual(bc.browser_identity(r"C:\x\zen.exe", "Windows"), "5:6")
        self.assertEqual(linux.call_args.args[1], Path("/p/linux"))
        self.assertEqual(mac.call_args.args[1], Path("/p/mac"))
        self.assertEqual(windows.call_args.args[1], Path("/mnt/c/p/win"))


class ConfigTests(unittest.TestCase):
    def test_subset_parser_matches_tomllib_on_example(self):
        text = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text()
        if bc.tomllib is None:
            self.skipTest("tomllib unavailable")
        expected = bc.tomllib.loads(text)
        parsed = bc._parse_toml_subset(text)
        for section, values in expected.items():
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if isinstance(value, (str, bool, int)):
                    self.assertEqual(parsed[section][key], value, f"{section}.{key}")

    def test_data_dir_and_executable(self):
        settings = {"paths": {"data_dir": "~/d"}, "linux": {"executable": "/opt/zen"}}
        self.assertEqual(bc.data_dir(settings), Path("~/d").expanduser())
        self.assertEqual(bc.executable(settings, "linux"), "/opt/zen")
        self.assertEqual(bc.executable({}, "mac"), bc.DEFAULT_EXECUTABLES["mac"])


class FakeMarionette(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.commands = []
        self.parameters = []

    def send(self, conn, payload):
        body = json.dumps(payload).encode()
        conn.sendall(str(len(body)).encode() + b":" + body)

    def run(self):
        conn, _ = self.server.accept()
        with conn:
            self.send(conn, {"applicationType": "gecko", "marionetteProtocol": 3})
            stream = conn.makefile("rb")
            while True:
                header = b""
                while not header.endswith(b":"):
                    byte = stream.read(1)
                    if not byte:
                        return
                    header += byte
                _, message_id, name, params = json.loads(stream.read(int(header[:-1])))
                self.commands.append(name)
                self.parameters.append(params)
                if name == "WebDriver:ExecuteScript" and params["script"] == "boom":
                    self.send(conn, [1, message_id, {"error": "javascript error", "message": "boom"}, None])
                elif name == "WebDriver:ExecuteScript" and params["script"] == bc.MOST_RECENT_WINDOW_JS:
                    self.send(conn, [1, message_id, None, {"value": "recent-browser"}])
                elif name == "WebDriver:ExecuteScript":
                    self.send(conn, [1, message_id, None, {"value": params["args"][0] * 2 if params["args"] else None}])
                elif name == "WebDriver:NewSession":
                    self.send(conn, [1, message_id, None, {"capabilities": params}])
                elif name == "WebDriver:GetWindowHandles":
                    self.send(conn, [1, message_id, None, ["browser"]])
                else:
                    self.send(conn, [1, message_id, None, {}])


class MarionetteClientTests(unittest.TestCase):
    def setUp(self):
        self.log = patch.object(bc, "session_event")
        self.log.start()
        self.addCleanup(self.log.stop)

    def test_chrome_session_runs_script_and_deletes_session(self):
        fake = FakeMarionette()
        fake.start()
        with bc.chrome_session(fake.port) as client:
            self.assertEqual(client.execute("return arguments[0] * 2", [21]), 42)
            with self.assertRaises(bc.MarionetteError) as caught:
                client.execute("boom")
            self.assertEqual(caught.exception.error, "javascript error")
        fake.join(2)
        self.assertEqual(fake.commands[:2], ["WebDriver:NewSession", "Marionette:SetContext"])
        self.assertEqual(fake.commands[-1], "WebDriver:DeleteSession")

    def test_mac_session_skips_native_focus_and_attaches_without_focus(self):
        fake = FakeMarionette()
        fake.start()
        with patch.object(bc.platform, "system", return_value="Darwin"):
            with self.assertRaises(ValueError):
                with bc.chrome_session(fake.port):
                    raise ValueError("caller failed")
        fake.join(2)
        self.assertEqual(fake.parameters[0], {"moz:windowless": True})
        self.assertEqual(fake.commands[2:4], ["WebDriver:GetWindowHandles", "WebDriver:SwitchToWindow"])
        self.assertEqual(fake.parameters[3], {"handle": "browser", "focus": False})
        self.assertEqual(fake.parameters[6], {"handle": "recent-browser", "focus": False})
        self.assertEqual(fake.commands[-1], "WebDriver:DeleteSession")

    def test_driver_uses_same_policy_and_refuses_unsupported_background(self):
        client = Mock(port=2901, CONTEXT_CHROME="chrome", window_handles=["browser"])
        client.start_session.return_value = {"moz:windowless": True}
        client.execute_script.return_value = "recent-browser"
        with patch.object(bc.platform, "system", return_value="Darwin"):
            bc.start_chrome_session(client)
            client.start_session.assert_called_once_with({"moz:windowless": True})
            self.assertEqual(client.switch_to_window.call_count, 2)
            client.switch_to_window.assert_called_with("recent-browser", focus=False)
            client.start_session.return_value = {"moz:windowless": False}
            with self.assertRaises(bc.BridgeError):
                bc.start_chrome_session(client)

    def test_linux_does_not_send_mac_only_capability(self):
        with patch.object(bc.platform, "system", return_value="Linux"):
            self.assertEqual(bc.session_capabilities(), {})


if __name__ == "__main__":
    unittest.main()
