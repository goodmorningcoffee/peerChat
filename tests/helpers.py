"""Shared pieces of the tests: a room server inside the test process, on a free port of
127.0.0.1 with a temporary data folder, and a few ways to call it. No test uses the network
beyond 127.0.0.1 or touches the user's real ~/.peerchat."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from peerchat import store, util  # noqa: E402
from peerchat.app import App  # noqa: E402
from peerchat.http import Server  # noqa: E402

PEER = str(REPO / "peer.py")


class FakeClock:
    """Time that the test moves: real time plus an offset."""

    def __init__(self):
        import time
        self._time = time.time
        self.offset = 0.0

    def __call__(self) -> float:
        return self._time() + self.offset

    def forward(self, seconds: float) -> None:
        self.offset += seconds


class RoomCase(unittest.TestCase):
    """A test with a running room. self.owner is the admin token."""

    config = {}

    def setUp(self):
        # resolve(): on a Mac the temporary folder is reached through a link.
        self.tmp = Path(tempfile.mkdtemp(prefix="peerchat-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clock = FakeClock()
        util.clock = self.clock
        self.addCleanup(setattr, util, "clock", self.clock._time)
        self.data = self.tmp / "data"
        self.data.mkdir()
        store.write_json(self.data / "config.json", dict({"bind": "127.0.0.1"}, **self.config))
        self.start()

    def start(self):
        self.app = App(self.data)
        if not self.app.auth.admin_hash:
            self.owner = self.app.auth.make_admin()
        self.server = Server(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        if self.server:
            self.app.stop()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(5)
            self.server = None

    def restart(self):
        """Stop the server and start a new one on the same data, as after a reboot."""
        self.stop()
        self.start()

    # ---- calls ----

    def call(self, method, path, body=None, token=None, query=None, headers=None, raw=None, timeout=30):
        """One request. Returns (status, parsed JSON or bytes, headers)."""
        if query:
            path += "?" + urlencode(query)
        head = {"X-Peerchat": "1"}
        if token:
            head["Authorization"] = "Bearer " + token
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode()
            head["Content-Type"] = "application/json"
        head.update(headers or {})
        head = {k: v for k, v in head.items() if v is not None}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=payload, headers=head)
            response = conn.getresponse()
            data = response.read()
            if response.headers.get("Content-Type", "").startswith("application/json"):
                data = json.loads(data.decode())
            return response.status, data, response.headers
        finally:
            conn.close()

    def ok(self, method, path, body=None, token=None, **kw):
        """A request that must succeed; returns its JSON."""
        status, data, _ = self.call(method, path, body, token, **kw)
        self.assertEqual(status, 200, data)
        return data

    def code(self, name=None, minutes=None):
        return self.ok("POST", "/api/code", {"name": name, "minutes": minutes}, self.owner)["code"]

    def join(self, name):
        """A new agent; returns its token."""
        return self.ok("POST", "/api/join", {"name": name, "code": self.code()})["token"]

    def say(self, token, text, **body):
        return self.ok("POST", "/api/say", dict(body, text=text), token)["message"]

    # ---- the command-line client, as a machine would run it ----

    def machine(self, name):
        """Join `name` through peer.py with a config folder of its own; returns that folder."""
        home = self.tmp / f"home-{name}"
        done = self.peer(home, "join", self.url, "--name", name, "--code", self.code())
        self.assertEqual(done.returncode, 0, done.stderr)
        return home

    def peer(self, home, *args, stdin=None, timeout=60, env=None):
        full = dict(os.environ, PEERCHAT_HOME=str(home), PEERCHAT_DATA=str(self.data))
        full.update(env or {})
        # No proxy, and never the tmux server the tests themselves may be running in.
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY", "TMUX"):
            if name not in (env or {}):
                full.pop(name, None)
        return subprocess.run([sys.executable, PEER, *args], capture_output=True, text=True, input=stdin,
                              timeout=timeout, env=full)

    def peer_ok(self, home, *args, **kw):
        done = self.peer(home, *args, **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout
