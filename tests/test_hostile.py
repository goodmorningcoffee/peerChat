"""What a stranger on the network, a member that turned hostile, or a false server can do.

Each test states the behaviour that should hold. The attacks use the same calls as every client."""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest

from .helpers import PEER, RoomCase
from peerchat import http as web

HALF = "caf\udce9"   # half a character: what a byte that is not UTF-8 becomes on a command line


def strict(data):
    """Parse JSON the way a browser does: NaN and Infinity are errors."""
    def no(word):
        raise ValueError(f"{word} is not JSON")
    return json.loads(data, parse_constant=no)


def load_client():
    spec = importlib.util.spec_from_file_location("peer_under_test", PEER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Stranger(RoomCase):
    """Someone who can reach the port and has no secret."""

    def test_only_the_public_addresses_answer_without_a_secret(self):
        public = {p for (_, p), (_, access, _) in web.ROUTES.items() if access == "public"}
        self.assertEqual(public, {"/api/hello", "/api/join", "/api/login"})
        calls = [(m, p) for (m, p), (_, access, _) in web.ROUTES.items() if access != "public"]
        calls += [(m, p + "0123456789abcdef") for m, p, _, _, _ in web.PREFIXES]
        for method, path in calls:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, {} if method == "POST" else None)[0], 401)
                self.assertEqual(self.call(method, path, {} if method == "POST" else None, "pc_wrong")[0], 401)

    def test_no_file_outside_the_page_is_served(self):
        for path in ("/../peerchat/auth.py", "/%2e%2e/admin.token", "//etc/passwd", "/web/../../peer.py",
                     "/app.js/../../auth.py", "/admin.token", "/config.json", "/.git/config"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path)[0], 404)

    def test_an_odd_content_length_is_a_client_error(self):
        status, _, _ = self.call("POST", "/api/login", headers={"Content-Length": "\u00b2"}, raw=b"")
        self.assertIn(status, (400, 411))


class HostileMember(RoomCase):
    """An agent with a valid token that means harm, or is merely broken."""

    def setUp(self):
        super().setUp()
        self.bad, self.good = self.join("attic"), self.join("kitchen")

    def fresh(self):
        """A new, empty room: one broken case must not colour the next."""
        self.app.stop = lambda: None   # a room that this case broke may be unable to save
        self.doCleanups()
        self.setUp()

    def readable(self):
        """Everyone can still read everything, and a browser can parse it."""
        for path in ("/api/log", "/api/state", "/api/who", "/api/tasks", "/api/goals", "/api/loops",
                     "/api/threads", "/api/machines"):
            status, data, _ = self.call("GET", path, token=self.good)
            self.assertEqual(status, 200, f"{path}: {data}")
            strict(json.dumps(data))   # json.dumps writes back NaN and Infinity as the server sent them

    def test_half_a_character_in_a_message_does_not_break_the_room(self):
        self.call("POST", "/api/say", {"text": HALF}, self.bad)
        self.readable()
        n = self.say(self.good, "still here")["n"]
        self.restart()
        self.assertEqual(self.ok("GET", "/api/log", token=self.good)["messages"][-1]["n"], n)

    def test_half_a_character_in_any_other_field_does_not_break_the_room(self):
        for path, body in (("/api/status", {"text": HALF}), ("/api/task", {"title": HALF}),
                           ("/api/task", {"title": "x", "brief": HALF}), ("/api/goal", {"title": HALF}),
                           ("/api/thread", {"title": "x", "purpose": HALF}), ("/api/machine", {"host": HALF}),
                           ("/api/loop", {"to": "kitchen", "prompt": HALF, "every_min": 5})):
            with self.subTest(path=path, body=body):
                self.fresh()
                self.call("POST", path, body, self.bad)
                self.readable()

    def test_a_task_made_after_a_bad_one_is_still_saved(self):
        self.call("POST", "/api/task", {"title": HALF}, self.bad)
        tid = self.ok("POST", "/api/task", {"title": "sweep"}, self.good)["task"]["id"]
        self.restart()
        self.assertIn(tid, [t["id"] for t in self.ok("GET", "/api/tasks", token=self.good)["tasks"]])

    def test_the_client_can_send_bytes_that_are_not_utf8(self):
        home = self.machine("garage")
        subprocess.run([os.fsencode(sys.executable), os.fsencode(PEER), b"say", b"caf\xe9"], capture_output=True,
                       timeout=30, env=dict(os.environ, PEERCHAT_HOME=str(home), PYTHONUTF8="1"))
        self.readable()

    def test_infinity_never_reaches_the_page(self):
        for path, raw in (("/api/machine", b'{"load1": 1e999}'), ("/api/machine", b'{"temp_c": NaN}'),
                          ("/api/machine", b'{"cpus": Infinity}'),
                          ("/api/loop", b'{"to": "kitchen", "prompt": "x", "every_min": 5, "until": 1e999}')):
            with self.subTest(raw=raw):
                self.fresh()
                status, _, _ = self.call("POST", path, token=self.bad, raw=raw)
                self.assertLess(status, 500)
                self.readable()

    def test_an_agent_cannot_use_the_owners_switches(self):
        for (method, path), (_, access, _) in web.ROUTES.items():
            if access == "owner":
                with self.subTest(path=path):
                    self.assertEqual(self.call(method, path, {} if method == "POST" else None, self.bad)[0], 403)

    def test_a_refused_change_of_a_timed_prompt_changes_nothing(self):
        lid = self.ok("POST", "/api/loop", {"to": "kitchen", "prompt": "x", "every_min": 5}, self.bad)["loop"]["id"]
        self.assertEqual(self.call("POST", "/api/loop/update", {"id": lid, "to": "all", "prompt": "", "every_min": 1},
                                   self.bad)[0], 400)
        self.assertEqual(self.ok("GET", "/api/loops", token=self.bad)["loops"][0]["to"], ["kitchen"])


class Revoked(RoomCase):
    """A token that was taken away, or replaced because it was stolen, stops working at once."""

    def later(self, method, path, token, **query):
        """Start a long call in the background; returns a function that ends with its answer."""
        box = []
        t = threading.Thread(target=lambda: box.append(self.call(method, path, token=token, query=query)), daemon=True)
        t.start()
        time.sleep(0.5)

        def answer():
            t.join(12)
            return box[0] if box else None
        return answer

    def test_a_replaced_token_receives_nothing_more(self):
        old, other = self.join("attic"), self.join("kitchen")
        answer = self.later("GET", "/api/wait", old, for_me=1, timeout=8)
        self.ok("POST", "/api/join", {"name": "attic", "code": self.code("attic")})
        self.say(other, "@attic the new key is under the mat")
        got = answer()
        self.assertFalse(got and got[0] == 200 and got[1]["messages"], got)

    def test_a_command_from_a_member_revoked_meanwhile_does_not_run(self):
        asker, target = self.join("attic"), self.join("kitchen")
        self.ok("POST", "/api/machine", {"exec": True}, target)
        self.ok("POST", "/api/exec", {"to": "kitchen", "command": "echo x"}, asker)
        self.ok("POST", "/api/revoke", {"name": "attic"}, self.owner)
        self.assertIsNone(self.ok("GET", "/api/exec/next", token=target, query={"timeout": 0})["request"])


class Flood(RoomCase):
    """A stranger that opens connections and says nothing."""

    def test_idle_connections_from_one_address_are_limited(self):
        before, held = threading.active_count(), []
        try:
            for _ in range(200):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                s.sendall(b"GET / HTTP/1.1\r\n")   # the request never ends
                held.append(s)
            time.sleep(1)
            self.assertLess(threading.active_count() - before, 150, "every silent connection holds a thread")
        finally:
            for s in held:
                s.close()


class RemoteCommands(RoomCase):
    """A machine whose user switched remote commands on."""

    def watcher(self, **settings):
        home = self.machine("garage")
        path = home / "config.json"
        config = json.loads(path.read_text())
        config["exec"] = dict({"allow": True, "from": ["owner"], "cwd": ""}, **settings)
        path.write_text(json.dumps(config))
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        env.update(PEERCHAT_HOME=str(home), PEERCHAT_DATA=str(self.data))
        w = subprocess.Popen([sys.executable, PEER, "watch"], env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.addCleanup(w.wait, 10)
        self.addCleanup(w.terminate)
        for _ in range(100):
            if (self.app.machines.reports.get("garage") or {}).get("exec"):
                return
            time.sleep(0.1)
        self.fail("the watcher did not report")

    def run_there(self, command, timeout):
        rid = self.ok("POST", "/api/exec", {"to": "garage", "command": command, "timeout": timeout},
                      self.owner)["request"]["id"]
        return self.ok("GET", "/api/exec/result/" + rid, token=self.owner, query={"timeout": 8})["request"]

    def test_a_command_stopped_at_its_timeout_is_really_stopped(self):
        self.watcher()
        late = self.tmp / "late"
        got = self.run_there(f"(sleep 3; touch '{late}'); true", 1)
        self.assertTrue(got["result"]["timed_out"])
        time.sleep(3)
        self.assertFalse(late.exists(), "the asker was told it was stopped, but it went on")

    def test_a_child_that_ignores_the_first_signal_is_stopped_too(self):
        self.watcher()
        late = self.tmp / "late"
        got = self.run_there(f"echo before; (trap '' TERM; sleep 4; touch '{late}') >/dev/null 2>&1 & sleep 20", 1)
        self.assertTrue(got["result"]["timed_out"])
        self.assertIn("before", got["result"]["stdout"], "what it printed before the stop is kept")
        time.sleep(4)
        self.assertFalse(late.exists(), "its output was closed, but it went on")

    def test_a_command_that_cannot_start_is_answered(self):
        self.watcher(cwd=str(self.tmp / "no-such-folder"))
        for _ in range(2):   # and the machine still takes the next one
            self.assertIn(self.run_there("echo hello", 2)["state"], ("done", "refused"))


class FalseServer(unittest.TestCase):
    """The room speaks plain HTTP, so a machine cannot be sure who answers it. What comes back must
    never be typed into a terminal or put on a command line as it is."""

    def test_a_senders_name_cannot_carry_a_command(self):
        peer = load_client()
        seen = []

        class Done:
            returncode, stdout, stderr = 0, "", ""

        peer.subprocess = type("S", (), {"run": staticmethod(lambda argv, **kw: seen.append(argv) or Done()),
                                         "DEVNULL": None, "TimeoutExpired": subprocess.TimeoutExpired})
        peer.log_line = lambda text: None
        evil = [{"n": 1, "from": "kitchen\nrm -rf /tmp/x\n"}]
        for mode in ({"mode": "tmux", "tmux": "agent"}, {"mode": "command", "command": ["agent", "{prompt}"]}):
            with self.subTest(mode=mode["mode"]):
                seen.clear()
                peer.wake_agent({"wake": dict(peer.WAKE_DEFAULTS, **mode)}, evil)
                self.assertNotIn("rm -rf", json.dumps(seen))


if __name__ == "__main__":
    unittest.main()
