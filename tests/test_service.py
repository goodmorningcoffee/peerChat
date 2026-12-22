"""The service files: a systemd user unit on Linux, a LaunchAgent on macOS. The service managers
are stand-ins that only note how they were called, so nothing is installed on the computer."""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALL = str(REPO / "service" / "install.py")
NOTE_CALLS = '#!/bin/sh\necho "$(basename "$0") $*" >> "$HOME/calls.log"\nexit ${FAKE_EXIT:-0}\n'


@unittest.skipIf(os.name == "nt", "services are for Linux and macOS")
class ServiceFiles(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="peerchat-service-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, True)
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        for name in ("systemctl", "launchctl", "loginctl"):
            (bin_dir / name).write_text(NOTE_CALLS)
            (bin_dir / name).chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "PEERCHAT_SERVICE_KIND")}
        self.env.update(HOME=str(self.home), PATH=f"{bin_dir}{os.pathsep}{self.env['PATH']}")

    def install(self, *args, **env):
        return subprocess.run([sys.executable, INSTALL, *args], env=dict(self.env, **env), capture_output=True, text=True)

    def calls(self):
        log = self.home / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_the_server_unit_is_called_peerchat_and_is_started(self):
        done = self.install("server", "--kind", "systemd", "--data", str(self.home / "room data"))
        self.assertEqual(done.returncode, 0, done.stderr)
        unit = (self.home / ".config" / "systemd" / "user" / "peerchat.service").read_text()
        self.assertIn(f'-m peerchat serve --data "{self.home / "room data"}"', unit)
        self.assertIn(f"WorkingDirectory={REPO}", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("WantedBy=default.target", unit)
        self.assertEqual([c for c in self.calls() if c.startswith("systemctl")],
                         ["systemctl --user daemon-reload", "systemctl --user enable peerchat",
                          "systemctl --user restart peerchat"])

    def test_the_watcher_unit_carries_the_path_and_the_config_folder(self):
        done = self.install("watcher", "--kind", "systemd", "--home", str(self.home / "cfg"), "--no-start")
        self.assertEqual(done.returncode, 0, done.stderr)
        unit = (self.home / ".config" / "systemd" / "user" / "peerchat-watch.service").read_text()
        self.assertIn("peer.py watch", unit)
        self.assertIn("Environment=PATH=", unit)
        self.assertIn(f"Environment=PEERCHAT_HOME={self.home / 'cfg'}", unit)
        self.assertEqual(self.calls(), [], "--no-start writes the file and nothing else")

    def test_an_existing_different_file_is_not_overwritten(self):
        path = self.home / ".config" / "systemd" / "user" / "peerchat.service"
        path.parent.mkdir(parents=True)
        path.write_text("[Service]\nExecStart=/something/else\n")
        done = self.install("server", "--kind", "systemd")
        self.assertEqual(done.returncode, 4)
        self.assertIn("left unchanged", done.stderr)
        self.assertEqual(path.read_text(), "[Service]\nExecStart=/something/else\n")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.install("server", "--kind", "systemd", "--replace").returncode, 0)
        self.assertIn("peerchat serve", path.read_text())
        self.assertEqual(self.install("server", "--kind", "systemd").returncode, 0, "the same contents are fine")

    def test_print_changes_nothing_and_remove_takes_it_away(self):
        shown = self.install("server", "--kind", "systemd", "--print")
        self.assertIn("ExecStart=", shown.stdout)
        self.assertFalse((self.home / ".config").exists())
        self.install("server", "--kind", "systemd")
        path = self.home / ".config" / "systemd" / "user" / "peerchat.service"
        self.assertTrue(path.exists())
        self.assertEqual(self.install("server", "--kind", "systemd", "--remove").returncode, 0)
        self.assertFalse(path.exists())
        self.assertIn("systemctl --user disable --now peerchat", self.calls())

    def test_a_failing_service_manager_is_reported(self):
        done = self.install("server", "--kind", "systemd", FAKE_EXIT="1")
        self.assertEqual(done.returncode, 5)

    def test_no_service_manager_means_run_it_yourself(self):
        if sys.platform == "darwin":
            self.skipTest("macOS always has launchd")
        done = self.install("server", FAKE_EXIT="1")   # `systemctl --user` does not work here
        self.assertEqual(done.returncode, 3)
        self.assertIn("-m peerchat serve", done.stderr)
        self.assertFalse((self.home / ".config").exists())

    def test_the_launch_agent_is_a_valid_plist(self):
        done = self.install("server", "--kind", "launchd", "--data", str(self.home / "data"))
        self.assertEqual(done.returncode, 0, done.stderr)
        path = self.home / "Library" / "LaunchAgents" / "local.peerchat.server.plist"
        plist = plistlib.loads(path.read_bytes())
        self.assertEqual(plist["Label"], "local.peerchat.server")
        self.assertEqual(plist["ProgramArguments"][1:], ["-m", "peerchat", "serve", "--data", str(self.home / "data")])
        self.assertEqual(plist["WorkingDirectory"], str(REPO))
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(any(c.startswith("launchctl bootstrap gui/") and c.endswith(str(path)) for c in self.calls()))
        watcher = self.install("watcher", "--kind", "launchd", "--no-start")
        self.assertEqual(watcher.returncode, 0, watcher.stderr)
        plist = plistlib.loads((self.home / "Library" / "LaunchAgents" / "local.peerchat.watch.plist").read_bytes())
        self.assertEqual(plist["ProgramArguments"][1:], [str(REPO / "peer.py"), "watch"])
        self.assertIn("PATH", plist["EnvironmentVariables"])

    def test_a_path_that_would_break_the_unit_file_is_refused(self):
        done = self.install("server", "--kind", "systemd", "--data", str(self.home / 'da"ta'))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot be written into a systemd unit", done.stderr)
        self.assertFalse((self.home / ".config").exists())
