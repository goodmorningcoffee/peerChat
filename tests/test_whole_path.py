"""The whole path a stranger takes, with the real scripts: copy the repository, ./setup.sh on one
"machine", ./join.sh on two more, then use the room.

Each machine is a HOME folder of its own. A stand-in for `systemctl` (below) starts and stops the
services the scripts install, by running the ExecStart line of the unit file they wrote, so the
unit files are tested too, without touching the real service manager of the computer the tests
run on. Ports are free ones on 127.0.0.1.
"""
import http.client
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

FAKE_SYSTEMCTL = r'''#!{python}
"""A stand-in for `systemctl --user`: enough to start and stop the units the scripts install."""
import os, shlex, signal, subprocess, sys, time
from pathlib import Path

home = Path(os.environ["HOME"])
units = home / ".config" / "systemd" / "user"
state = home / "fake-systemd"
state.mkdir(exist_ok=True)
args = [a for a in sys.argv[1:] if a != "--user"]
with open(state / "calls.log", "a") as log:
    log.write(" ".join(args) + "\n")


def stop(unit):
    """Ask the unit's process to end and, like systemd, wait until it has."""
    pid_file = state / (unit + ".pid")
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text())
            os.kill(pid, signal.SIGTERM)
            for _ in range(100):
                os.kill(pid, 0)
                time.sleep(0.1)
        except (OSError, ValueError):
            pass
        pid_file.unlink()


def start(unit):
    stop(unit)
    env, command, cwd = dict(os.environ), None, None
    for line in (units / (unit + ".service")).read_text().splitlines():
        key, _, value = line.partition("=")
        value = value.replace("%%", "%")
        if key == "ExecStart":
            command = shlex.split(value.replace("$$", "$"))
        elif key == "WorkingDirectory":
            cwd = value
        elif key == "Environment":
            name, _, content = shlex.split(value)[0].partition("=")
            env[name] = content
    with open(state / (unit + ".log"), "ab") as out:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    (state / (unit + ".pid")).write_text(str(proc.pid))


if not args or args[0] in ("show-environment", "daemon-reload", "enable"):
    sys.exit(0)
if args[0] in ("restart", "start"):
    start(args[1])
elif args[0] in ("stop", "disable"):
    stop(args[-1])
else:
    sys.exit(1)
'''

WAKE_STUB = """\
import os, sys
with open(sys.argv[1], "a") as f:
    f.write("woken count=%s from=%s\\n" % (os.environ.get("PEERCHAT_COUNT"), os.environ.get("PEERCHAT_FROM")))
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def snapshot(path: Path):
    """Size and change time of a file (None if it is missing): to show that the tests left it alone."""
    try:
        stat = path.lstat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


@unittest.skipIf(os.name == "nt", "the scripts need a Unix shell")
class WholePath(unittest.TestCase):
    def setUp(self):
        # The real user's own peerChat config and service files, to show at the end that they were left alone.
        self.real = [Path.home() / ".peerchat" / "config.json", Path.home() / ".local" / "bin" / "peer",
                     Path.home() / ".config" / "systemd" / "user" / "peerchat.service",
                     Path.home() / ".config" / "systemd" / "user" / "peerchat-watch.service"]
        self.before = [snapshot(p) for p in self.real]
        self.tmp = Path(tempfile.mkdtemp(prefix="peerchat-path-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # A fresh copy of the repository, as `git clone` would give: no caches, no git folder.
        self.clone = self.tmp / "clone with space" / "peerChat"
        shutil.copytree(REPO, self.clone, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "node_modules"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "systemctl"
        fake.write_text(FAKE_SYSTEMCTL.replace("{python}", sys.executable))
        fake.chmod(0o755)
        (self.bin / "loginctl").write_text("#!/bin/sh\necho yes\n")
        (self.bin / "loginctl").chmod(0o755)
        self.homes = []
        self.addCleanup(self.stop_services)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"

    def home(self, name) -> Path:
        home = self.tmp / f"home-{name}"
        home.mkdir()
        self.homes.append(home)
        return home

    def env(self, home) -> dict:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PEERCHAT_") and k not in ("TMUX", "XDG_CONFIG_HOME", "PYTHONPATH",
                                                              "http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")}
        # The stand-in systemctl is used on every system, so that the tests never reach a real
        # service manager (launchd on macOS included).
        env.update(HOME=str(home), PATH=f"{self.bin}{os.pathsep}{home / '.local' / 'bin'}{os.pathsep}{env['PATH']}",
                   PYTHON=sys.executable, PEERCHAT_SERVICE_KIND="systemd")
        return env

    def run_in(self, home, *command, stdin=None, check=True, timeout=120):
        done = subprocess.run(list(command), cwd=self.clone, env=self.env(home), input=stdin, capture_output=True,
                              text=True, timeout=timeout)
        if check:
            self.assertEqual(done.returncode, 0, f"{command}\n{done.stdout}\n{done.stderr}")
        return done

    def stop_services(self):
        """End every service the scripts started, and wait for them: a server writes its last
        state while it stops, and that must happen before the temporary folder is removed."""
        pids = []
        for home in self.homes:
            for pid_file in (home / "fake-systemd").glob("*.pid"):
                try:
                    pids.append(int(pid_file.read_text()))
                    os.kill(pids[-1], signal.SIGTERM)
                except (OSError, ValueError):
                    pass
        end = time.time() + 15
        while pids and time.time() < end:
            pids = [pid for pid in pids if self.alive(pid)]
            time.sleep(0.05)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def until(self, check, seconds=20, what="the expected thing"):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.1)
        self.fail(f"{what} did not happen within {seconds} s")

    def peer(self, home, *args, **kw):
        """The `peer` command that join.sh put on that machine's PATH."""
        return self.run_in(home, str(home / ".local" / "bin" / "peer"), *args, **kw)

    def test_setup_join_and_use(self):
        kitchen, garage, attic = self.home("kitchen"), self.home("garage"), self.home("attic")

        # --- machine 1: ./setup.sh ---------------------------------------------------------------
        setup = self.run_in(kitchen, "./setup.sh", "--name", "kitchen", "--port", str(self.port), "--bind", "127.0.0.1",
                            "--password-stdin", "--yes", stdin="web password 1\n")
        unit = (kitchen / ".config" / "systemd" / "user" / "peerchat.service").read_text()
        self.assertIn("-m peerchat serve", unit)
        self.assertIn("restart peerchat", (kitchen / "fake-systemd" / "calls.log").read_text())
        join_lines = [line.strip() for line in setup.stdout.splitlines() if line.strip().startswith("./join.sh ")]
        self.assertEqual(len(join_lines), 1, setup.stdout)
        words = join_lines[0].split()
        self.assertEqual(words[:3], ["./join.sh", self.url, "--code"], "no placeholder that could be pasted")
        first_code = words[3]
        self.assertEqual(self.peer(kitchen, "whoami").stdout.strip(), "kitchen")
        data = kitchen / ".peerchat" / "server"
        self.assertEqual(data.stat().st_mode & 0o077, 0)
        self.assertEqual((kitchen / ".peerchat" / "config.json").stat().st_mode & 0o777, 0o600)

        # the answer other tools look for, and the page behind the password
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/")
        page = conn.getresponse()
        self.assertEqual(page.status, 200)
        self.assertTrue(page.headers["Server"].lower().startswith("peerchat/"))
        page.read()
        conn.request("POST", "/api/login", body='{"password": "web password 1"}',
                     headers={"Content-Type": "application/json", "X-Peerchat": "1"})
        login = conn.getresponse()
        login.read()
        self.assertEqual(login.status, 200)
        conn.close()

        # --- machines 2 and 3: the line setup printed, and a second code for the third ------------
        self.run_in(garage, "./join.sh", self.url, "--name", "garage", "--code", first_code, "--yes")
        second_code = self.peer(kitchen, "admin", "code", "--quiet").stdout.strip()
        self.run_in(attic, "./join.sh", self.url, "--name", "attic", "--code", second_code, "--yes",
                    "--instructions", str(attic / "AGENTS.md"))
        self.assertIn("This machine is `attic`", (attic / "AGENTS.md").read_text())
        self.assertFalse((garage / "AGENTS.md").exists(), "--yes alone must not write an instruction file")
        watch_unit = (garage / ".config" / "systemd" / "user" / "peerchat-watch.service").read_text()
        self.assertIn("peer.py", watch_unit)

        # a used code is refused, and that machine is left without a config
        cellar = self.home("cellar")
        refused = self.run_in(cellar, "./join.sh", self.url, "--name", "cellar", "--code", first_code, "--yes", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already used", refused.stderr)
        self.assertFalse((cellar / ".peerchat" / "config.json").exists())
        self.assertFalse((cellar / ".local" / "bin" / "peer").exists())

        # --- a message wakes the right machine --------------------------------------------------
        stub = self.tmp / "wake_stub.py"
        stub.write_text(WAKE_STUB)
        for home in (garage, attic):
            self.peer(home, "wake", "--burst", "1", "set", "command", sys.executable, str(stub), str(home / "woken.txt"))
            self.run_in(home, "systemctl", "--user", "restart", "peerchat-watch")   # pick up the new wake command
        self.until(lambda: all(w["watcher"] for w in self.who(kitchen) if w["name"] in ("garage", "attic")),
                   what="both watchers connecting")
        self.peer(garage, "inbox", "--catch-up")
        self.peer(attic, "inbox", "--catch-up")
        self.peer(kitchen, "say", "@garage please check the door")
        self.until((garage / "woken.txt").exists, what="garage being woken")
        self.assertIn("count=1 from=kitchen", (garage / "woken.txt").read_text())
        time.sleep(2.5)
        self.assertFalse((attic / "woken.txt").exists(), "attic was not addressed")
        self.assertIn("please check the door", self.peer(garage, "inbox").stdout)

        # --- one task, two agents asking at the same moment --------------------------------------
        self.peer(kitchen, "task", "new", "sweep the yard")
        both = [subprocess.Popen([str(home / ".local" / "bin" / "peer"), "task", "next"], cwd=self.clone,
                                 env=self.env(home), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                for home in (garage, attic)]
        outs = [p.communicate(timeout=30)[0] for p in both]
        self.assertEqual(sum("is yours" in o for o in outs), 1, outs)
        self.assertEqual(sum("(no task to take)" in o for o in outs), 1, outs)

        # --- a file goes from one machine to another ---------------------------------------------
        source = kitchen / "measurements.bin"
        source.write_bytes(os.urandom(200000))
        self.peer(kitchen, "send", str(source), "--to", "attic", "-m", "the measurements")
        inbox = self.peer(attic, "inbox").stdout
        fid = inbox.split("peer fetch ")[1].split()[0]
        self.peer(attic, "fetch", fid, str(attic))
        self.assertEqual((attic / "measurements.bin").read_bytes(), source.read_bytes())

        # --- a revoked token is refused -----------------------------------------------------------
        self.peer(kitchen, "admin", "revoke", "--name", "attic")
        refused = self.peer(attic, "who", check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("revoked", refused.stderr)
        self.assertEqual(self.peer(garage, "whoami").stdout.strip(), "garage")

        # --- running setup again keeps the room ---------------------------------------------------
        again = self.run_in(kitchen, "./setup.sh", "--name", "kitchen", "--port", str(self.port), "--bind", "127.0.0.1",
                            "--yes")
        self.assertIn("already set up", again.stdout)
        self.assertIn("already in the room", again.stdout)
        self.assertIn("please check the door", self.peer(kitchen, "log", "-n", "50").stdout)

        self.assertEqual([snapshot(p) for p in self.real], self.before,
                         "the tests changed the real user's own peerChat files")

    def who(self, home):
        import json
        config = json.loads((home / ".peerchat" / "config.json").read_text())
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/api/who", headers={"Authorization": "Bearer " + config["token"],
                                                     "X-Peerchat-Watcher": "1"})
            return json.loads(conn.getresponse().read())["who"]
        finally:
            conn.close()

    def test_setup_without_a_service_manager(self):
        """--service no: the server is started with nohup and its pid is kept."""
        kitchen = self.home("kitchen")
        setup = self.run_in(kitchen, "./setup.sh", "--name", "kitchen", "--port", str(self.port), "--bind", "127.0.0.1",
                            "--password-stdin", "--yes", "--service", "no", stdin="web password 1\n")
        pid = int((kitchen / ".peerchat" / "server" / "server.pid").read_text())
        self.addCleanup(lambda: os.kill(pid, signal.SIGTERM) if self.alive(pid) else None)
        self.assertTrue(self.alive(pid))
        self.assertFalse((kitchen / ".config").exists(), "no service file without a service")
        self.assertIn("./join.sh " + self.url, setup.stdout)
        self.assertEqual(self.peer(kitchen, "whoami").stdout.strip(), "kitchen")
        os.kill(pid, signal.SIGTERM)
        self.until(lambda: not self.alive(pid), what="the server stopping on SIGTERM")

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:   # a stopped child of the test itself stays in the table until it is collected
            return os.waitpid(pid, os.WNOHANG) == (0, 0)
        except ChildProcessError:
            return True

    def test_setup_refuses_a_port_that_is_in_use(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            kitchen = self.home("kitchen")
            done = self.run_in(kitchen, "./setup.sh", "--name", "kitchen", "--port", str(taken.getsockname()[1]),
                               "--password-stdin", "--yes", stdin="web password 1\n", check=False)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("already listens", done.stderr)
            self.assertFalse((kitchen / ".peerchat").exists(), "nothing is written before the port is known free")

    def test_a_bad_name_ends_setup_before_anything_is_written(self):
        kitchen = self.home("kitchen")
        for name in ("Kitchen Pi", "NAME", "9lives"):
            done = self.run_in(kitchen, "./setup.sh", "--name", name, "--port", str(self.port), "--password-stdin",
                               "--yes", "--service", "no", stdin="web password 1\n", check=False)
            self.assertNotEqual(done.returncode, 0, name)
            self.assertIn("name:", done.stderr)
            self.assertFalse((kitchen / ".peerchat").exists(), "nothing is written before the name is known good")

    def test_setup_and_join_ask_again_when_an_answer_cannot_be_used(self):
        """Typed answers, as a person gives them: a bad name, a bad port and a wrong menu choice are
        asked again instead of ending the setup or being taken for something else."""
        kitchen, garage = self.home("kitchen"), self.home("garage")
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            answers = ["Kitchen Pi", "kitchen",                      # name: refused, then good
                       "eighty", str(taken.getsockname()[1]), str(self.port),   # port: no number, busy, free
                       "no",                                         # no background service
                       "short", "short", "web password 1", "web password 1",   # password: too short, then good
                       "yes",                                        # go ahead
                       "yes",                                        # join.sh: the peer command
                       "yes", "1",                                   # how to wake: not in the menu, then 1
                       "7", "1"]                                     # instructions: not in the menu, then 1
            setup = self.run_in(kitchen, "./setup.sh", stdin="\n".join(answers) + "\n")
        pid = int((kitchen / ".peerchat" / "server" / "server.pid").read_text())
        self.addCleanup(lambda: os.kill(pid, signal.SIGTERM) if self.alive(pid) else None)
        for said in ("name: use a-z", "the port must be a number", "something already listens",
                     "At least 8 characters", "Please answer 1, 2, 3 or 4."):
            self.assertIn(said, setup.stderr)
        self.assertEqual(self.peer(kitchen, "whoami").stdout.strip(), "kitchen")
        self.assertNotIn("FAIL", setup.stdout, "a setup without a service is a good setup")
        self.assertIn("note  the watcher is not running", setup.stdout)

        # The second machine pastes the printed line, which has no name in it, and is asked.
        line = [x.strip() for x in setup.stdout.splitlines() if x.strip().startswith("./join.sh ")][0].split()
        joined = self.run_in(garage, *line, "--path", "yes", "--wake", "none", "--service", "no", "--instructions", "no",
                             stdin="name\n", check=False)
        self.assertNotEqual(joined.returncode, 0)
        self.assertIn("'name' is reserved", joined.stderr)
        self.assertIn("the code was not used", joined.stderr)
        self.run_in(garage, *line, "--path", "yes", "--wake", "none", "--service", "no", "--instructions", "no",
                    stdin="Garage\n")
        self.assertEqual(self.peer(garage, "whoami").stdout.strip(), "garage")
        os.kill(pid, signal.SIGTERM)
        self.until(lambda: not self.alive(pid), what="the server stopping")

    def test_help_shows_the_options_and_no_script_lines(self):
        for script in ("./setup.sh", "./join.sh"):
            text = self.run_in(self.home(script.strip("./")), script, "--help").stdout
            self.assertIn("--yes", text)
            self.assertNotIn("set -eu", text)
            self.assertNotIn("dirname", text)

    def test_setup_needs_a_real_password(self):
        kitchen = self.home("kitchen")
        done = self.run_in(kitchen, "./setup.sh", "--name", "kitchen", "--port", str(self.port), "--password-stdin",
                           "--yes", stdin="short\n", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("at least 8", done.stderr)
        self.assertFalse((kitchen / ".peerchat").exists())
