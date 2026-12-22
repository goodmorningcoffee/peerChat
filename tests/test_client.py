"""The `peer` command and its watcher, run as separate processes the way machines run them."""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest

from .helpers import PEER, RoomCase

STUB = """\
import os, sys
with open(sys.argv[1], "a") as f:
    f.write("woken count=%s from=%s numbers=%s args=%r\\n" % (
        os.environ.get("PEERCHAT_COUNT"), os.environ.get("PEERCHAT_FROM"),
        os.environ.get("PEERCHAT_NUMBERS"), sys.argv[2:]))
"""


class ClientCase(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage, self.attic = self.machine("kitchen"), self.machine("garage"), self.machine("attic")
        self.procs = []
        self.addCleanup(self.kill_all)

    def kill_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()

    def spawn(self, home, *args):
        env = dict(os.environ, PEERCHAT_HOME=str(home), PEERCHAT_DATA=str(self.data), PYTHONUNBUFFERED="1")
        env.pop("TMUX", None)
        proc = subprocess.Popen([sys.executable, PEER, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, env=env)
        self.procs.append(proc)
        return proc

    def set_config(self, home, **sections):
        path = home / "config.json"
        config = json.loads(path.read_text())
        for key, value in sections.items():
            config[key] = dict(config.get(key) or {}, **value)
        path.write_text(json.dumps(config))

    def stub_wake(self, home, burst=1):
        """Make this machine's wake command a script that only notes that it ran."""
        stub, marker = self.tmp / "stub.py", home / "woken.txt"
        stub.write_text(STUB)
        self.set_config(home, wake={"mode": "command", "burst_s": burst,
                                    "command": [sys.executable, str(stub), str(marker), "{prompt}"]})
        return marker

    def until(self, check, seconds=15, what="the expected thing"):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail(f"{what} did not happen within {seconds} s")

    def watching(self, name):
        self.until(lambda: self.app.room.watching.get(name), what=f"{name}'s watcher connecting")


class Talking(ClientCase):
    def test_say_inbox_log(self):
        out = self.peer_ok(self.kitchen, "say", "@garage", "the", "paint", "is", "dry")
        self.assertIn("wakes: garage", out)
        self.assertIn("wakes: nobody", self.peer_ok(self.kitchen, "say", "just talking"))
        inbox = self.peer_ok(self.garage, "inbox")
        self.assertIn("kitchen -> @garage", inbox)
        self.assertIn("@garage the paint is dry", inbox)
        self.assertNotIn("just talking", inbox)
        self.assertIn("nothing addressed to you", self.peer_ok(self.garage, "inbox"))
        self.assertIn("just talking", self.peer_ok(self.garage, "log", "-n", "5"))
        self.assertIn("the paint is dry", self.peer_ok(self.attic, "search", "PAINT", "dry"))

    def test_text_from_standard_input_and_a_thread(self):
        self.peer_ok(self.kitchen, "thread", "new", "Shed plans")
        self.peer_ok(self.kitchen, "say", "-", "--thread", "shed-plans", "--to", "attic", stdin="line one\nline two\n")
        inbox = self.peer_ok(self.attic, "inbox")
        self.assertIn("line one\nline two", inbox)
        self.assertIn("[shed-plans]", inbox)

    def test_wait_blocks_until_a_line_for_me_arrives(self):
        self.peer_ok(self.garage, "inbox", "--catch-up")
        waiter = self.spawn(self.garage, "wait")
        self.until(lambda: self.app.room.listening.get("garage"), what="garage waiting")
        self.peer_ok(self.kitchen, "say", "@attic not for the garage")
        time.sleep(0.3)
        self.assertIsNone(waiter.poll(), "a line for someone else must not end the wait")
        self.peer_ok(self.kitchen, "say", "@garage now you")
        out, _ = waiter.communicate(timeout=10)
        self.assertEqual(waiter.returncode, 0)
        self.assertIn("@garage now you", out)
        self.assertNotIn("not for the garage", out)
        self.assertIn("nothing addressed", self.peer_ok(self.garage, "inbox"), "wait marks its lines read")

    def test_wait_gives_up_at_its_timeout(self):
        self.peer_ok(self.garage, "inbox", "--catch-up")
        self.assertIn("(nothing new)", self.peer_ok(self.garage, "wait", "--timeout", "1"))

    def test_who_status_unread(self):
        self.peer_ok(self.garage, "status", "sorting screws")
        self.peer_ok(self.kitchen, "say", "@attic hello")
        who = self.peer_ok(self.kitchen, "who")
        self.assertIn("kitchen (you)", who)
        self.assertIn("doing: sorting screws", who)
        self.assertRegex(self.peer_ok(self.kitchen, "unread"), r"attic\s+\d+ unread, oldest #")

    def test_a_proxy_in_the_environment_is_not_used(self):
        dead = "http://127.0.0.1:9"
        done = self.peer(self.kitchen, "who", env={"http_proxy": dead, "HTTP_PROXY": dead, "all_proxy": dead})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_errors_are_one_plain_line(self):
        done = self.peer(self.kitchen, "say", "--to", "cellar", "hello")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1)
        self.assertIn("cellar", done.stderr)
        self.stop()
        done = self.peer(self.kitchen, "who")
        self.assertEqual(done.returncode, 1)
        self.assertIn("cannot reach the room", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


class Joining(ClientCase):
    def test_the_config_is_private_and_a_second_join_needs_force(self):
        config = self.garage / "config.json"
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.garage.stat().st_mode & 0o777, 0o700)
        done = self.peer(self.garage, "join", self.url, "--name", "cellar", "--code", self.code())
        self.assertEqual(done.returncode, 1)
        self.assertIn("already joined", done.stderr)
        self.assertEqual(self.peer_ok(self.garage, "whoami").strip(), "garage")

    def test_a_used_code_is_refused_and_leaves_no_config(self):
        code = self.code()
        fresh = self.tmp / "home-cellar"
        self.peer_ok(fresh, "join", self.url, "--name", "cellar", "--code", code)
        other = self.tmp / "home-shed"
        done = self.peer(other, "join", self.url, "--name", "shed", "--code", code)
        self.assertEqual(done.returncode, 1)
        self.assertIn("already used", done.stderr)
        self.assertFalse((other / "config.json").exists())

    def test_a_machine_that_has_not_joined_is_told_how(self):
        done = self.peer(self.tmp / "home-nobody", "who")
        self.assertEqual(done.returncode, 1)
        self.assertIn("join.sh", done.stderr)

    def test_admin_commands_on_the_server_machine(self):
        code = self.peer_ok(self.kitchen, "admin", "code", "--quiet").strip()
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}$")
        line = self.peer_ok(self.kitchen, "admin", "code", "--name", "garage", "--url", "http://kitchen.example:8090")
        self.assertIn("./join.sh http://kitchen.example:8090 --name garage --code ", line)
        self.assertIn("garage", self.peer_ok(self.kitchen, "admin", "agents"))
        self.peer_ok(self.kitchen, "admin", "password", "--stdin", stdin="a new password\n")
        self.assertTrue(self.app.auth.check_password("a new password"))
        self.assertIn("5", self.peer_ok(self.kitchen, "admin", "budget", "5"))
        self.peer_ok(self.kitchen, "admin", "revoke", "--name", "attic")
        done = self.peer(self.attic, "who")
        self.assertEqual(done.returncode, 1)
        self.assertIn("revoked", done.stderr)
        elsewhere = self.peer(self.kitchen, "admin", "agents", env={"PEERCHAT_DATA": str(self.tmp / "no-data")})
        self.assertEqual(elsewhere.returncode, 1)
        self.assertIn("machine that runs the server", elsewhere.stderr)

    def test_the_admin_token_goes_only_to_the_server_it_belongs_to(self):
        """`peer admin` finds the server through the file that server wrote, and checks who answers."""
        import json as _json
        path = self.data / "server.json"
        running = _json.loads(path.read_text())
        self.assertEqual(running["port"], self.port)
        path.write_text(_json.dumps(dict(running, instance="0" * 16)))   # as if another server ran there
        done = self.peer(self.kitchen, "admin", "agents")
        self.assertEqual(done.returncode, 1)
        self.assertIn("nothing was sent", done.stderr)
        path.unlink()                                                     # as if the server had stopped
        done = self.peer(self.kitchen, "admin", "agents")
        self.assertEqual(done.returncode, 1)
        self.assertIn("is not running", done.stderr)

    def test_the_instruction_section_is_added_once_and_removed_cleanly(self):
        path = self.tmp / "agent" / "AGENTS.md"
        path.parent.mkdir()
        path.write_text("# My rules\n\nBe careful.\n")
        self.peer_ok(self.garage, "instructions", str(path))
        self.peer_ok(self.garage, "instructions", str(path))   # a second run updates, it does not append
        text = path.read_text()
        self.assertEqual(text.count("peerChat:begin"), 1)
        self.assertIn("This machine is `garage`", text)
        self.assertTrue(text.startswith("# My rules\n\nBe careful.\n"))
        self.peer_ok(self.garage, "instructions", str(path), "--remove")
        self.assertEqual(path.read_text(), "# My rules\n\nBe careful.\n\n")
        new = self.tmp / "agent" / "sub" / "CLAUDE.md"
        self.peer_ok(self.garage, "instructions", str(new))
        self.assertIn("peer inbox", new.read_text())

    def test_wake_settings(self):
        config = self.garage / "config.json"
        self.peer_ok(self.garage, "wake", "--cwd", str(self.tmp), "--burst", "5", "set", "claude", "--continue")
        wake = json.loads(config.read_text())["wake"]
        self.assertEqual((wake["mode"], wake["command"], wake["burst_s"]),
                         ("command", ["claude", "-p", "{prompt}", "--continue"], 5))
        self.assertEqual(wake["cwd"], str(self.tmp.resolve()))
        self.peer_ok(self.garage, "wake", "set", "codex")
        self.assertEqual(json.loads(config.read_text())["wake"]["command"], ["codex", "exec", "{prompt}"])
        self.peer_ok(self.garage, "wake", "set", "tmux", "agent")
        self.assertEqual(json.loads(config.read_text())["wake"]["mode"], "tmux")
        marker = self.tmp / "ran.txt"
        self.peer_ok(self.garage, "wake", "set", "command", sys.executable, "-c",
                     "import sys; open(sys.argv[1], 'w').write(sys.argv[2])", str(marker), "{prompt}")
        self.peer_ok(self.garage, "wake", "test")
        self.assertIn("peer inbox", marker.read_text())
        self.peer_ok(self.garage, "wake", "set", "none")
        self.assertEqual(json.loads(config.read_text())["wake"]["mode"], "none")
        self.assertEqual(self.peer(self.garage, "wake", "set", "telepathy").returncode, 1)
        self.assertEqual(config.stat().st_mode & 0o777, 0o600, "the config stays private after a change")

    def test_howto_and_doctor(self):
        self.assertIn("Your name here: garage", self.peer_ok(self.garage, "howto"))
        done = self.peer(self.garage, "doctor")
        self.assertIn("token is valid", done.stdout)
        self.assertIn("note  the watcher is not running", done.stdout)
        self.assertNotIn("FAIL", done.stdout)
        self.assertEqual(done.returncode, 0, "a machine without a watcher is set up correctly all the same")


class Work(ClientCase):
    def test_two_machines_ask_for_the_next_task_at_once_one_gets_it(self):
        for round_ in range(5):
            self.peer_ok(self.kitchen, "task", "new", f"rake the leaves {round_}")
            a, b = self.spawn(self.garage, "task", "next"), self.spawn(self.attic, "task", "next")
            outs = [a.communicate(timeout=20)[0], b.communicate(timeout=20)[0]]
            self.assertEqual(sorted("is yours" in o for o in outs), [False, True], outs)
            self.assertEqual(sum("(no task to take)" in o for o in outs), 1, outs)

    def test_task_and_goal_commands(self):
        self.peer_ok(self.kitchen, "goal", "new", "garden ready for winter")
        self.assertIn("T-1 made", self.peer_ok(self.kitchen, "task", "new", "rake the leaves", "--goal", "G-1",
                                               "--brief", "front and back", "--for", "garage"))
        self.assertIn("is for garage", self.peer(self.attic, "task", "claim", "T-1").stderr)
        self.assertIn("claimed by garage", self.peer_ok(self.garage, "task", "claim", "t-1"))
        self.assertIn("blocked (garage): rain", self.peer_ok(self.garage, "task", "block", "T-1", "rain"))
        self.peer_ok(self.garage, "task", "claim", "T-1")
        self.assertIn("done by garage", self.peer_ok(self.garage, "task", "done", "T-1", "raked, 6 bags"))
        self.assertIn("raked, 6 bags", self.peer_ok(self.kitchen, "task", "show", "T-1"))
        self.assertIn("(no tasks)", self.peer_ok(self.kitchen, "tasks"))
        self.assertIn("T-1", self.peer_ok(self.kitchen, "tasks", "--all"))
        self.assertIn("1 done", self.peer_ok(self.kitchen, "goals"))
        self.peer_ok(self.kitchen, "goal", "finish", "G-1", "all tidy")
        self.assertIn("(no goals)", self.peer_ok(self.kitchen, "goals"))

    def test_loop_commands(self):
        out = self.peer_ok(self.kitchen, "loop", "new", "anything to report?", "--to", "garage,attic",
                           "--every", "30", "--when", "idle>=20", "--until", "+2h", "--max", "5")
        self.assertIn("L-1", out)
        self.assertIn("every 30 min to garage,attic (idle>=20", out)
        self.assertIn("[paused]", self.peer_ok(self.garage, "loop", "pause", "L-1"))
        self.assertIn("daily budget", self.peer_ok(self.garage, "loops"))
        self.peer_ok(self.kitchen, "loop", "set", "L-1", "--every", "45")
        self.assertIn("every 45 min", self.peer_ok(self.garage, "loop", "resume", "L-1"))
        self.assertIn("removed", self.peer_ok(self.kitchen, "loop", "rm", "L-1"))

    def test_a_file_is_sent_and_fetched(self):
        source = self.tmp / "plan drawing.bin"
        source.write_bytes(os.urandom(300000))
        self.assertIn("wakes: attic", self.peer_ok(self.kitchen, "send", str(source), "--to", "attic", "-m", "the plan"))
        inbox = self.peer_ok(self.attic, "inbox")
        self.assertIn("the plan", inbox)
        fid = inbox.split("peer fetch ")[1].split()[0]
        dest = self.tmp / "downloads"
        dest.mkdir()
        self.assertIn("saved", self.peer_ok(self.attic, "fetch", fid, str(dest)))
        self.assertEqual((dest / "plan drawing.bin").read_bytes(), source.read_bytes())
        again = self.peer(self.attic, "fetch", fid, str(dest))
        self.assertEqual(again.returncode, 1)
        self.assertIn("exists", again.stderr)
        self.peer_ok(self.attic, "fetch", fid, str(dest), "--force")
        self.assertIn("plan drawing.bin", self.peer_ok(self.garage, "files"))
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["plan drawing.bin"], "no partial file is left")

    def test_a_file_that_is_too_large_is_refused_before_it_is_sent(self):
        self.app.config["file_max_mb"] = 1
        big = self.tmp / "big.bin"
        big.write_bytes(b"x" * ((1 << 20) + 1))
        done = self.peer(self.kitchen, "send", str(big), "--to", "attic")
        self.assertEqual(done.returncode, 1)
        self.assertIn("up to 1 MB", done.stderr)
        self.assertEqual(self.ok("GET", "/api/files", token=self.owner)["files"], [])


class Watcher(ClientCase):
    def test_a_message_wakes_the_right_machine_and_only_it(self):
        g_marker, a_marker = self.stub_wake(self.garage), self.stub_wake(self.attic)
        self.peer_ok(self.garage, "inbox", "--catch-up")
        self.peer_ok(self.attic, "inbox", "--catch-up")
        self.spawn(self.garage, "watch")
        self.spawn(self.attic, "watch")
        self.watching("garage")
        self.watching("attic")
        self.peer_ok(self.kitchen, "say", "room talk that wakes nobody")
        # A burst: one wake for both. Sent without starting `peer`, which on a busy computer takes
        # longer than the burst lasts.
        token = json.loads((self.kitchen / "config.json").read_text())["token"]
        self.say(token, "@garage please look at the door")
        self.say(token, "@garage and the window")
        self.until(g_marker.exists, what="garage's agent being woken")
        time.sleep(2.5)
        lines = g_marker.read_text().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("count=2 from=kitchen", lines[0])
        self.assertIn("peer inbox", lines[0], "the agent is told to read its inbox")
        self.assertNotIn("door", lines[0], "another machine's words are never put on a command line")
        self.assertFalse(a_marker.exists(), "attic was not addressed and must not be woken")
        self.peer_ok(self.kitchen, "say", "@all meeting")
        self.until(a_marker.exists, what="attic's agent being woken by @all")
        row = next(m for m in self.ok("GET", "/api/machines", token=self.owner)["machines"] if m["name"] == "garage")
        self.assertIn("load1", row, "the watcher also reports the machine")
        self.assertEqual(row["wake"], "command")

    def test_no_wake_when_the_agent_already_read_the_line(self):
        marker = self.stub_wake(self.garage, burst=3)
        self.peer_ok(self.garage, "inbox", "--catch-up")
        watcher = self.spawn(self.garage, "watch", "--once")
        self.watching("garage")
        self.peer_ok(self.kitchen, "say", "@garage quick question")
        self.peer_ok(self.garage, "inbox")          # the agent is awake and reads it within the burst time
        out, _ = watcher.communicate(timeout=20)
        self.assertIn("no wake needed", out)
        self.assertFalse(marker.exists())

    def test_what_waited_while_the_watcher_was_down_wakes_when_it_starts(self):
        marker = self.stub_wake(self.garage)
        self.peer_ok(self.garage, "inbox", "--catch-up")
        self.peer_ok(self.kitchen, "say", "@garage sent while you were off")
        watcher = self.spawn(self.garage, "watch", "--once")
        watcher.communicate(timeout=20)
        self.assertIn("count=1", marker.read_text())

    def test_wakes_per_hour_are_limited(self):
        marker = self.stub_wake(self.garage, burst=0)
        self.set_config(self.garage, wake={"max_per_hour": 2})
        self.peer_ok(self.garage, "inbox", "--catch-up")
        watcher = self.spawn(self.garage, "watch")
        self.watching("garage")
        for i in range(4):
            self.say(self.owner, f"@garage {i}")
            time.sleep(0.6)
        self.until(lambda: marker.exists() and len(marker.read_text().splitlines()) >= 2, what="two wakes")
        time.sleep(1)
        watcher.terminate()
        out = watcher.communicate(timeout=10)[0]
        self.assertEqual(len(marker.read_text().splitlines()), 2)
        self.assertIn("wake skipped", out)

    def test_a_revoked_machines_watcher_stops(self):
        watcher = self.spawn(self.garage, "watch")
        self.watching("garage")
        self.ok("POST", "/api/revoke", {"name": "garage"}, self.owner)
        out, _ = watcher.communicate(timeout=20)
        self.assertEqual(watcher.returncode, 1)
        self.assertIn("revoked", out)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
    def test_tmux_mode_types_the_prompt_into_the_session(self):
        sockets = self.tmp / "tmux"
        sockets.mkdir(mode=0o700)
        env = dict(os.environ, TMUX_TMPDIR=str(sockets))
        env.pop("TMUX", None)
        typed = self.tmp / "typed.txt"
        other = self.tmp / "other.txt"
        subprocess.run(["tmux", "new-session", "-d", "-s", "agent-2", f"cat > '{other}'"], env=env, check=True)
        subprocess.run(["tmux", "new-session", "-d", "-s", "agent", f"cat > '{typed}'"], env=env, check=True)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=env, capture_output=True)
        self.set_config(self.garage, wake={"mode": "tmux", "tmux": "agent", "burst_s": 0})
        self.peer_ok(self.garage, "inbox", "--catch-up")
        self.peer_ok(self.kitchen, "say", "@garage $(touch should-not-exist) `id`")
        done = self.peer(self.garage, "watch", "--once", env={"TMUX_TMPDIR": str(sockets)})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.until(lambda: typed.exists() and "peer inbox" in typed.read_text(), what="the prompt being typed")
        self.assertNotIn("should-not-exist", typed.read_text())
        self.assertEqual(other.read_text(), "", "a session with a similar name gets nothing")
        self.set_config(self.garage, wake={"tmux": "no-such-session"})
        self.peer_ok(self.kitchen, "say", "@garage again")
        done = self.peer(self.garage, "watch", "--once", env={"TMUX_TMPDIR": str(sockets)})
        self.assertIn("is not running", done.stdout)


class StoppingACommand(unittest.TestCase):
    """What `peer sh` runs on a machine is stopped at its timeout: all of it."""

    def setUp(self):
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location("peer_client", PEER)
        self.peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.peer)
        self.tmp = tempfile.mkdtemp(prefix="peerchat-stop-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_child_that_ignores_the_first_signal_and_closed_its_output_is_stopped_too(self):
        late = os.path.join(self.tmp, "late")
        command = f"(trap '' TERM; sleep 4; touch '{late}') >/dev/null 2>&1 & echo started; sleep 30"
        started = time.time()
        got = self.peer.run_shell(command, self.tmp, 1)
        self.assertTrue(got["timed_out"])
        self.assertIsNone(got["exit"])
        self.assertIn("started", got["stdout"], "what was printed before the stop is kept")
        self.assertLess(time.time() - started, 10)
        time.sleep(5)
        self.assertFalse(os.path.exists(late), "the asker was told it was stopped, but a part of it went on")

    def test_a_child_that_keeps_the_output_open_does_not_hold_the_machine(self):
        """It left the group (a daemon does), so no signal reaches it; the answer must come all the same."""
        command = ("python3 -c \"import os, time; os.setsid(); time.sleep(8)\" & echo started; sleep 30"
                   .replace("python3", sys.executable))
        started = time.time()
        got = self.peer.run_shell(command, self.tmp, 1)
        self.assertTrue(got["timed_out"])
        self.assertIn("started", got["stdout"])
        self.assertLess(time.time() - started, 12)

    def test_a_command_within_its_time_gives_its_exit_code_and_output(self):
        got = self.peer.run_shell("echo out; echo err >&2; exit 3", self.tmp, 10)
        self.assertEqual((got["exit"], got["stdout"], got["stderr"]), (3, "out\n", "err\n"))
        self.assertNotIn("timed_out", got)
        self.assertIn("refused", self.peer.run_shell("true", os.path.join(self.tmp, "no-such-folder"), 5))


class RemoteShell(ClientCase):
    def test_off_by_default_and_only_this_machines_user_switches_it_on(self):
        self.assertIn("off", self.peer_ok(self.garage, "exec", "status"))
        self.spawn(self.garage, "watch")
        self.watching("garage")
        self.until(lambda: "garage" in self.app.machines.reports, what="garage's machine report")
        refused = self.peer(self.kitchen, "sh", "garage", "echo hi")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("does not accept remote commands", refused.stderr)
        scripted = self.peer(self.garage, "exec", "on", stdin="yes\n")   # not a terminal: refused
        self.assertEqual(scripted.returncode, 1)
        self.assertIn("in a terminal", scripted.stderr)
        self.assertFalse(json.loads((self.garage / "config.json").read_text())["exec"]["allow"])

    def test_switched_on_it_runs_commands_only_from_those_it_names(self):
        work = self.tmp / "garage-work"
        work.mkdir()
        self.set_config(self.garage, exec={"allow": True, "from": ["kitchen"], "cwd": str(work)})
        self.spawn(self.garage, "watch")
        self.watching("garage")
        self.until(lambda: self.app.machines.reports.get("garage", {}).get("exec"), what="garage reporting exec on")
        done = self.peer(self.kitchen, "sh", "garage", "echo out; echo err >&2; pwd; exit 3")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(done.stdout.splitlines(), ["out", str(work)])
        self.assertEqual(done.stderr.strip(), "err")
        other = self.peer(self.attic, "sh", "garage", "echo hi")
        self.assertEqual(other.returncode, 1)
        self.assertIn("not allowed here", other.stderr)
        slow = self.peer(self.kitchen, "sh", "garage", "--timeout", "1", "sleep 30")
        self.assertEqual(slow.returncode, 1)
        self.assertIn("stopped", slow.stderr)
        self.peer_ok(self.garage, "exec", "off")
        self.assertIn("off", self.peer_ok(self.garage, "exec", "status"))
