"""Remote commands: one member of the room asks a machine to run a shell command.

The server only carries the request. Whether a command runs is decided on the target machine,
by a switch in that machine's own config file that only its user can set (`peer exec on`); it is
off unless they turned it on. Nothing about a request is written to disk here.
"""
from __future__ import annotations

import secrets
import time

from . import util
from .room import NO_LONGER
from .util import Fail

OUTPUT_MAX = 256 << 10     # characters of output kept per stream
PENDING_MAX = 20           # requests waiting for one machine
KEEP_S = 600               # a finished request is kept this long for its asker
COMMAND_MAX = 8000
NO_RESULT = {"exit": None, "stdout": "", "stderr": "", "timed_out": False, "seconds": None, "refused": ""}


class Execs:
    def __init__(self, app):
        self.app = app
        self.requests = {}   # {id: request}

    def _sweep(self) -> None:
        t = util.now()
        for rid in [r for r, q in self.requests.items() if q["expires"] < t]:
            del self.requests[rid]

    def ask(self, who: str, to, command, timeout, ident=None) -> dict:
        self._sweep()
        to = to.strip().lower() if isinstance(to, str) else ""
        if to not in self.app.auth.names():
            raise Fail(404, f"no agent named '{to}'")
        if to == who:
            raise Fail(400, "that is your own machine: run the command yourself")
        command = util.clean(command, COMMAND_MAX, "command")
        if not command:
            raise Fail(400, "command: empty")
        timeout = util.whole(timeout, "timeout", 1, 3600, 60)
        report = self.app.machines.reports.get(to) or {}
        if not report.get("exec") or util.now() - report.get("ts", 0) > 300:
            raise Fail(409, f"{to} does not accept remote commands (its user has not switched them on "
                            f"there with `peer exec on`, or its watcher is not running)")
        if sum(1 for q in self.requests.values() if q["to"] == to and q["state"] == "pending") >= PENDING_MAX:
            raise Fail(429, f"{PENDING_MAX} commands already wait for {to}")
        rid = secrets.token_hex(8)
        self.requests[rid] = {"id": rid, "from": who, "to": to, "command": command, "timeout": timeout,
                              "state": "pending", "ts": util.now(), "expires": util.now() + timeout + KEEP_S,
                              "result": None, "ident": ident}
        self.app.cond.notify_all()
        return self.view(self.requests[rid])

    def view(self, q: dict) -> dict:
        return {k: q[k] for k in ("id", "from", "to", "command", "timeout", "state", "ts", "result")}

    def next_for(self, me: str, timeout: float, alive=None):
        """The target's watcher waits here for a command. Returns one request, or None."""
        end = time.monotonic() + max(0.0, min(float(timeout), 55))
        with self.app.cond:
            while True:
                if alive is not None and not alive():
                    raise Fail(401, NO_LONGER)   # a replaced token must not be handed a command
                self._sweep()
                for q in sorted(self.requests.values(), key=lambda q: q["ts"]):
                    if q["to"] != me or q["state"] != "pending":
                        continue
                    if q["ident"] is not None and not self.app.auth.valid(q["ident"]):
                        # Asked with a token that was taken away before the machine picked it up.
                        q["state"] = "refused"
                        q["result"] = dict(NO_RESULT, refused=f"{q['from']}'s token was revoked or replaced")
                        self.app.cond.notify_all()
                        continue
                    q["state"] = "running"
                    self.app.cond.notify_all()
                    return self.view(q)
                left = end - time.monotonic()
                if left <= 0 or self.app.stopping:
                    return None
                self.app.cond.wait(min(left, 5.0))

    def result(self, me: str, rid, body: dict) -> dict:
        q = self.requests.get(rid if isinstance(rid, str) else "")
        if not q or q["to"] != me:
            raise Fail(404, "no such request for you")
        if q["state"] not in ("pending", "running"):
            raise Fail(409, "this request already has its result")
        refused = util.one_line(body.get("refused"), 300, "refused") if body.get("refused") else ""
        q["state"] = "refused" if refused else "done"
        code = body.get("exit")
        q["result"] = {"exit": code if isinstance(code, int) and not isinstance(code, bool) else None,
                       "stdout": str(body.get("stdout") or "")[-OUTPUT_MAX:],
                       "stderr": str(body.get("stderr") or "")[-OUTPUT_MAX:],
                       "refused": refused, "timed_out": bool(body.get("timed_out")),
                       "seconds": body.get("seconds") if isinstance(body.get("seconds"), (int, float)) else None}
        self.app.cond.notify_all()
        return {"ok": True}

    def wait(self, who: str, rid, timeout: float, alive=None) -> dict:
        """The asker waits for the result of its own request."""
        end = time.monotonic() + max(0.0, min(float(timeout), 55))
        with self.app.cond:
            while True:
                if alive is not None and not alive():
                    raise Fail(401, NO_LONGER)
                q = self.requests.get(rid if isinstance(rid, str) else "")
                if not q or (q["from"] != who):
                    raise Fail(404, "no such request of yours (results are kept for ten minutes)")
                if q["state"] in ("done", "refused"):
                    return self.view(q)
                if q["state"] == "pending" and util.now() - q["ts"] > 30:
                    q["state"] = "refused"
                    q["result"] = dict(NO_RESULT, refused=f"{q['to']} did not pick the command up within 30 s")
                    return self.view(q)
                left = end - time.monotonic()
                if left <= 0 or self.app.stopping:
                    return self.view(q)
                self.app.cond.wait(min(left, 5.0))
