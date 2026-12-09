"""The one entry point, run as the service runs it; no browser, no daemon left behind."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENTRY = Path(__file__).resolve().parents[1] / "runtime" / "entry.py"


class EntryPoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def entry(self, text, *arguments):
        config = self.root / "config.toml"
        config.write_text(f'[paths]\ndata_dir = "{self.root}/data"\nstate_dir = "{self.root}/state"\n' + text)
        return subprocess.run([sys.executable, str(ENTRY), *arguments], text=True, capture_output=True, timeout=60,
                              env={**os.environ, "BROWSER_FOCUS_SYNC_CONFIG": str(config)})

    def test_role_is_printed_from_the_configuration(self):
        run = self.entry('[sync]\nmultiparticipant = true\nrelay = true\nparticipants = ["host-a"]\n', "role")
        self.assertEqual((run.returncode, run.stdout), (0, "relay\n"))

    def test_a_configuration_error_exits_78_and_says_why(self):
        for text, message in (
            ("[sync]\nrelay = true\n", "sync.relay requires sync.multiparticipant"),
            ("[sync\n", "not valid TOML"),
            ('[sync]\nmultiparticipant = true\ncoordinator_id = "host-a"\nparticipant_id = "host-a"\n', "participants"),
            ('[sync]\nmultiparticipant = true\nparticipant_id = "host-a"\n', "profile"),
        ):
            run = self.entry(text)
            self.assertEqual(run.returncode, 78, run.stderr)
            self.assertIn("configuration error", run.stderr)
            self.assertIn(message, run.stderr)

    def test_a_relative_path_exits_78_before_anything_is_created(self):
        config = self.root / "config.toml"
        config.write_text('[paths]\ndata_dir = "relative"\n')
        run = subprocess.run([sys.executable, str(ENTRY)], text=True, capture_output=True, timeout=60,
                             env={**os.environ, "BROWSER_FOCUS_SYNC_CONFIG": str(config)})
        self.assertEqual(run.returncode, 78, run.stderr)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["config.toml"])

    def test_an_argument_it_does_not_know_is_a_usage_error(self):
        self.assertEqual(self.entry("", "coordinator").returncode, 2)

    def test_an_installed_runtime_continues_in_the_environment_it_names(self):
        # As installed: the service starts the current environment through a link an update has moved on.
        data = self.root / "data"
        probe = self.root / "started-in"
        for name in ("older", "current"):
            environment = data / "venvs" / name
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)], check=True)
            packages = subprocess.run(
                [str(environment / "bin/python"), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                text=True, capture_output=True, check=True).stdout.strip()
            Path(packages, "probe.pth").write_text(
                f"import sys; open({str(probe)!r}, 'a').write(sys.prefix + chr(10))\n")
        version = data / "runtimes" / "version"
        version.mkdir(parents=True)
        for name in ("entry.py", "bfs_config.py"):
            shutil.copy2(ENTRY.parent / name, version / name)
        (version / "venv").symlink_to("../../venvs/older")
        (data / "venv").symlink_to("venvs/current")
        (data / "runtime").symlink_to("runtimes/version")
        config = self.root / "config.toml"
        config.write_text(f'[paths]\ndata_dir = "{data}"\nstate_dir = "{self.root}/state"\n'
                          '[sync]\nmultiparticipant = true\nrelay = true\nparticipants = ["host-a"]\n')
        run = subprocess.run([str(data / "venv/bin/python"), str(data / "runtime/entry.py"), "role"],
                             text=True, capture_output=True, timeout=60,
                             env={**os.environ, "BROWSER_FOCUS_SYNC_CONFIG": str(config)})
        self.assertEqual((run.returncode, run.stdout), (0, "relay\n"), run.stderr)
        # Each start writes its environment, some interpreters more than once, and some through the link:
        # started in the current one, continued in the one the folder names, under that one's own path.
        started_in = list(dict.fromkeys(probe.read_text().splitlines()))
        older = os.path.realpath(data / "venvs/older")
        self.assertEqual([os.path.realpath(prefix) for prefix in started_in],
                         [os.path.realpath(data / "venvs/current"), older])
        self.assertEqual(started_in[-1], older)


if __name__ == "__main__":
    unittest.main()
