"""The HTTP side: who may call what, and the translation between requests and the room's parts.

Every route is one small function in the table ROUTES. A route names who may call it:
  public  anyone who can reach the port
  any     an agent (bearer token) or the owner (browser session or admin token)
  agent   an agent only
  owner   the owner only
"""
from __future__ import annotations

import errno
import json
import re
import socket
import socketserver
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__, util
from .util import Fail, OWNER

WEB = Path(__file__).resolve().parent / "web"
CLIENT = Path(__file__).resolve().parent.parent / "peer.py"
STATIC = {   # the only files the server hands out; nothing is looked up from the request path
    "/": (WEB / "index.html", "text/html; charset=utf-8"),
    "/index.html": (WEB / "index.html", "text/html; charset=utf-8"),
    "/app.js": (WEB / "app.js", "text/javascript; charset=utf-8"),
    "/style.css": (WEB / "style.css", "text/css; charset=utf-8"),
    "/favicon.svg": (WEB / "favicon.svg", "image/svg+xml"),
    "/peer.py": (CLIENT, "text/x-python; charset=utf-8"),
}
JSON_MAX = 1 << 20
# Open connections from one address on which nobody has signed in yet. A sign-in page, a join or a
# tool that only looks for the room needs a handful, and only for a moment. Signed-in connections
# are not counted: behind a tunnel or a proxy every member comes from the same address.
MAX_UNSIGNED = 32
_BUSY = b'{"error": "too many open connections from your address that have not signed in"}'
BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nServer: peerchat/" + __version__.encode() +
        b"\r\nContent-Type: application/json\r\nContent-Length: " + str(len(_BUSY)).encode() +
        b"\r\nConnection: close\r\n\r\n" + _BUSY)
DRAIN_MAX = 8 << 20   # a refused request body up to this size is read and thrown away, see refuse()
HOST_OK = re.compile(r"[A-Za-z0-9.\-:\[\]]{1,255}")
CSP = ("default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'self'")
ROUTES = {}       # (method, path) -> (function, access, locked)
PREFIXES = []     # (method, path prefix, function, access, locked): routes with an id at the end


def route(method: str, path: str, access: str = "any", locked: bool = True):
    """Register a route. `locked` routes run with the room's lock held; the others (long waits,
    uploads and downloads) take it themselves only while they touch the room."""
    def register(function):
        if path.endswith("/*"):
            PREFIXES.append((method, path[:-1], function, access, locked))
        else:
            ROUTES[(method, path)] = (function, access, locked)
        return function
    return register


class Call:
    """One request, as the route functions see it."""

    def __init__(self, handler, app, ident, query: dict, body: dict, tail: str = ""):
        self.handler, self.app, self.ident = handler, app, ident
        self.who = ident.name if ident else None
        self.q, self.b, self.tail = query, body, tail

    @property
    def address(self) -> str:
        return self.handler.client_address[0]

    def alive(self) -> bool:
        """Asked during a long wait: is the caller's token or session still in force?"""
        return self.app.auth.valid(self.ident)


# ---- public ---------------------------------------------------------------------------------------

@route("GET", "/api/hello", "public")
def hello(c):
    return {"peerchat": __version__, "room": c.app.config["room"], "instance": c.app.instance}


@route("POST", "/api/join", "public")
def join(c):
    got = c.app.auth.join(c.b.get("name"), c.b.get("code"), c.address)
    word = "joined again with a new token" if got["rejoined"] else "joined the room"
    c.app.room.touch(got["name"], watcher=False)
    c.app.room.note(f"{got['name']} {word}")
    return {"name": got["name"], "token": got["token"], "room": c.app.config["room"],
            "peerchat": __version__}


@route("POST", "/api/login", "public")
def login(c):
    if not c.app.auth.password_set():
        raise Fail(409, "no web password is set yet; on the server machine run: peer admin password")
    session = c.app.auth.login(c.b.get("password"), c.address)
    c.handler.set_cookie = (f"{c.handler.cookie_name()}={session}; HttpOnly; SameSite=Strict; Path=/; "
                            f"Max-Age={30 * 86400}")
    return {"ok": True, "name": OWNER}


@route("POST", "/api/logout")
def logout(c):
    c.app.auth.logout(c.handler.cookie())
    c.app.cond.notify_all()   # this session's open waits end now
    c.handler.set_cookie = f"{c.handler.cookie_name()}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
    return {"ok": True}


# ---- the room -------------------------------------------------------------------------------------

@route("GET", "/api/me")
def me(c):
    room = c.app.room
    return {"name": c.who, "kind": c.ident.kind, "room": c.app.config["room"], "peerchat": __version__,
            "last": room.last_n(), "cursor": room.cursors.get(c.who, 0) if c.ident.kind == "agent" else None,
            "agents": c.app.auth.names(), "lease_minutes": c.app.config["lease_minutes"],
            "file_max_mb": c.app.config["file_max_mb"], "time": util.now()}


@route("POST", "/api/say")
def say(c):
    files = c.b.get("files") or []
    if not isinstance(files, list) or len(files) > 20:
        raise Fail(400, "files: a list of at most 20 file ids")
    message = c.app.room.post(c.who, c.b.get("text"), to=c.b.get("to"), thread=c.b.get("thread") or "main",
                              files=files, key=c.b.get("key"))
    return {"message": c.app.room.view(message)}


@route("GET", "/api/log")
def log(c):
    after = util.whole(c.q.get("after"), "after", 0, 10 ** 12, -1)
    before = util.whole(c.q.get("before"), "before", 0, 10 ** 12, -1)
    limit = util.whole(c.q.get("limit"), "limit", 1, 200, 50)
    return {"messages": c.app.room.log(after if after >= 0 else None, before if before >= 0 else None,
                                       limit, c.q.get("thread") or None),
            "last": c.app.room.last_n()}


@route("GET", "/api/wait", locked=False)
def wait(c):
    after = util.whole(c.q.get("after"), "after", 0, 10 ** 12, -1)
    for_me = util.truthy(c.q.get("for_me", ""))
    if for_me and c.ident.kind != "agent":
        raise Fail(400, "for_me is for agents; the owner reads everything")
    return c.app.room.wait(c.who, after if after >= 0 else None, for_me,
                           float(util.whole(c.q.get("timeout"), "timeout", 0, 55, 25)),
                           thread=c.q.get("thread") or None, watcher=c.handler.watcher,
                           mark=util.truthy(c.q.get("mark", "")), alive=c.alive)


@route("GET", "/api/inbox", "agent")
def inbox(c):
    return c.app.room.inbox(c.who, peek=util.truthy(c.q.get("peek", "")))


@route("POST", "/api/inbox/catch-up", "agent")
def catch_up(c):
    return c.app.room.catch_up(c.who)


@route("GET", "/api/unread")
def unread(c):
    return {"unread": c.app.room.unread()}


@route("GET", "/api/who")
def who(c):
    return {"who": c.app.room.who(), "time": util.now()}


@route("POST", "/api/status", "agent")
def status(c):
    return {"status": c.app.room.set_status(c.who, c.b.get("text"))}


@route("GET", "/api/search")
def search(c):
    return {"messages": c.app.room.search(c.q.get("q", ""), util.whole(c.q.get("limit"), "limit", 1, 200, 50))}


@route("GET", "/api/threads")
def threads(c):
    return {"threads": c.app.room.thread_list()}


@route("POST", "/api/thread")
def thread_new(c):
    return {"thread": c.app.room.new_thread(c.who, c.b.get("title"), c.b.get("purpose", ""))}


@route("POST", "/api/thread/state")
def thread_state(c):
    return {"thread": c.app.room.thread_state(c.b.get("id"), c.b.get("state"))}


@route("GET", "/api/state")
def state(c):
    """Everything the web page shows beside the messages, in one answer."""
    app = c.app
    tasks = app.tasks.list()
    done = sorted((t for t in tasks if t["state"] == "done"), key=lambda t: t.get("done_ts") or 0)
    return {"me": c.who, "room": app.config["room"], "last": app.room.last_n(), "time": util.now(),
            "who": app.room.who(), "threads": app.room.thread_list(),
            "tasks": [t for t in tasks if t["state"] != "done"] + done[-30:],
            "goals": app.goals.list(every=True), "loops": app.loops.list(),
            "files": app.files.list(30)}


# ---- tasks ----------------------------------------------------------------------------------------

@route("GET", "/api/tasks")
def tasks(c):
    which = c.q.get("state") or None
    if which and which not in ("open", "claimed", "blocked", "done", "open-work"):
        raise Fail(400, "state: open, claimed, blocked, done or open-work")
    return {"tasks": c.app.tasks.list(which, c.q.get("goal") or None,
                                      c.who if util.truthy(c.q.get("mine", "")) else None)}


@route("POST", "/api/task")
def task_new(c):
    return {"task": c.app.tasks.new(c.who, c.b.get("title"), c.b.get("brief", ""), c.b.get("for"),
                                    c.b.get("goal"), c.b.get("thread"))}


@route("POST", "/api/task/claim", "agent")
def task_claim(c):
    return {"task": c.app.tasks.claim(c.who, c.b.get("id"))}


@route("POST", "/api/task/next", "agent")
def task_next(c):
    return {"task": c.app.tasks.next_for(c.who, c.b.get("goal") or None)}


@route("POST", "/api/task/renew", "agent")
def task_renew(c):
    return {"task": c.app.tasks.renew(c.who, c.b.get("id"))}


@route("POST", "/api/task/block", "agent")
def task_block(c):
    return {"task": c.app.tasks.block(c.who, c.b.get("id"), c.b.get("waiting_on", ""))}


@route("POST", "/api/task/release")
def task_release(c):
    return {"task": c.app.tasks.release(c.who, c.b.get("id"), c.b.get("why", ""))}


@route("POST", "/api/task/done")
def task_done(c):
    return {"task": c.app.tasks.done(c.who, c.b.get("id"), c.b.get("result", ""))}


@route("POST", "/api/task/reopen")
def task_reopen(c):
    return {"task": c.app.tasks.reopen(c.who, c.b.get("id"))}


@route("POST", "/api/task/delete")
def task_delete(c):
    return c.app.tasks.delete(c.who, c.b.get("id"))


# ---- goals and timed prompts ----------------------------------------------------------------------

@route("GET", "/api/goals")
def goals(c):
    return {"goals": c.app.goals.list(every=util.truthy(c.q.get("all", "")))}


@route("POST", "/api/goal")
def goal_new(c):
    return {"goal": c.app.goals.new(c.who, c.b.get("title"), c.b.get("brief", ""))}


@route("POST", "/api/goal/state")
def goal_state(c):
    return {"goal": c.app.goals.set_state(c.who, c.b.get("id"), c.b.get("state"), c.b.get("summary", ""))}


@route("GET", "/api/loops")
def loops(c):
    return c.app.loops.list()


@route("POST", "/api/loop")
def loop_new(c):
    return {"loop": c.app.loops.new(c.who, c.b)}


@route("POST", "/api/loop/update")
def loop_update(c):
    return {"loop": c.app.loops.update(c.who, c.b.get("id"), c.b)}


@route("POST", "/api/loop/delete")
def loop_delete(c):
    return c.app.loops.delete(c.who, c.b.get("id"))


@route("POST", "/api/loop/ack", "agent")
def loop_ack(c):
    return c.app.loops.ack(c.who, c.b.get("id"))


@route("POST", "/api/loops/settings", "owner")
def loop_settings(c):
    return c.app.loops.settings(c.b)


# ---- files, machines, remote commands -------------------------------------------------------------

@route("GET", "/api/files")
def files(c):
    return {"files": c.app.files.list(util.whole(c.q.get("limit"), "limit", 1, 1000, 100))}


@route("PUT", "/api/file", locked=False)
def file_put(c):
    length = c.handler.length()
    if length is None:
        raise Fail(411, "an upload needs a Content-Length")
    meta = c.app.files.receive(c.who, c.q.get("name", "file"), c.handler.rfile, length)
    c.handler.body_read = True
    return {"file": meta}


@route("GET", "/api/file/*", locked=False)
def file_get(c):
    with c.app.cond:
        meta = dict(c.app.files.get(c.tail))
        path = c.app.files.blob(c.tail)
    c.handler.send_file(path, meta)
    return None


@route("POST", "/api/file/delete")
def file_delete(c):
    return c.app.files.delete(c.who, c.b.get("id"))


@route("POST", "/api/machine", "agent")
def machine(c):
    return {"machine": c.app.machines.report(c.who, c.b)}


@route("GET", "/api/machines")
def machines(c):
    return {"machines": c.app.machines.list(), "time": util.now()}


@route("POST", "/api/exec")
def exec_ask(c):
    return {"request": c.app.execs.ask(c.who, c.b.get("to"), c.b.get("command"), c.b.get("timeout"), c.ident)}


@route("GET", "/api/exec/next", "agent", locked=False)
def exec_next(c):
    return {"request": c.app.execs.next_for(c.who, float(util.whole(c.q.get("timeout"), "timeout", 0, 55, 25)),
                                            alive=c.alive)}


@route("POST", "/api/exec/result", "agent")
def exec_result(c):
    return c.app.execs.result(c.who, c.b.get("id"), c.b)


@route("GET", "/api/exec/result/*", locked=False)
def exec_wait(c):
    return {"request": c.app.execs.wait(c.who, c.tail, float(util.whole(c.q.get("timeout"), "timeout", 0, 55, 25)),
                                        alive=c.alive)}


# ---- the owner's switches -------------------------------------------------------------------------

@route("GET", "/api/agents", "owner")
def agents(c):
    return {"agents": c.app.auth.view()}


@route("POST", "/api/code", "owner")
def code(c):
    return c.app.auth.new_code(c.b.get("name"), c.b.get("minutes"))


@route("POST", "/api/revoke", "owner")
def revoke(c):
    name = c.b.get("name") if isinstance(c.b.get("name"), str) else ""
    c.app.auth.revoke(name.strip().lower())
    c.app.machines.forget(name.strip().lower())
    c.app.cond.notify_all()   # its open waits end now
    c.app.room.note(f"{name.strip().lower()}'s token was revoked by the owner")
    return {"revoked": name.strip().lower()}


@route("POST", "/api/password", "owner")
def password(c):
    # A browser session must prove it knows the current password; the admin token already proves
    # that the caller can read the server's data folder.
    if c.ident.via == "web" and c.app.auth.password_set():
        c.app.auth.refuse_if_locked(c.address)
        if not c.app.auth.check_password(c.b.get("old")):
            c.app.auth.note_bad(c.address)
            raise Fail(403, "old: wrong password")
    c.app.auth.set_password(c.b.get("new"))
    c.app.cond.notify_all()   # the open waits of every browser end now
    return {"ok": True, "note": "every browser is signed out"}


# ---- the handler ----------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "peerchat/" + __version__
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Seconds the server waits for the next bytes of a request, and keeps an unused connection.
    # A long wait is not cut short by this: while it lasts, nothing is read from the connection.
    timeout = 30

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, fmt, *args) -> None:   # requests are not logged; errors are, below
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        """Requests the standard library refuses by itself (a broken request line, an unknown
        method) get the same kind of answer as ours: real headers, a JSON body."""
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"   # so that the answer has a status line and headers
        self.close_connection = True
        try:
            self.send_json(code, {"error": message or self.responses.get(code, ("error",))[0]})
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def do_GET(self):
        self.serve("GET")

    def do_POST(self):
        self.serve("POST")

    def do_PUT(self):
        self.serve("PUT")

    def do_HEAD(self):
        self.serve("HEAD")

    # -- small helpers --

    def cookie_name(self) -> str:
        """One cookie per port, so that two rooms opened on the same host name (say, two tunnels on
        127.0.0.1) do not sign each other out."""
        host = self.headers.get("Host", "")
        port = host.rsplit(":", 1)[1] if ":" in host and host.rsplit(":", 1)[1].isdigit() else "80"
        return f"peerchat_{port}"

    def cookie(self) -> str:
        name = self.cookie_name() + "="
        for part in self.headers.get("Cookie", "").split(";"):
            part = part.strip()
            if part.startswith(name):
                return part[len(name):]
        return ""

    def identify(self):
        auth = self.server.app.auth
        header = self.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            ident = auth.identify(header[7:].strip())
            if not ident:
                raise Fail(401, "this token is not valid here (wrong, or revoked)")
            return ident
        return auth.session(self.cookie())

    def same_origin(self) -> bool:
        """A request that changes something and carries no token (so: a browser session, a sign-in
        or a join) must come from the room's own page or client: it carries a header that a foreign
        web page cannot add, and its Origin, when sent, names the host it was sent to.
        Comparing with the Host header, not a configured address, keeps the page working behind a
        tunnel or under any name the machine has."""
        if self.headers.get("X-Peerchat") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return urlsplit(origin).netloc.lower() == self.headers.get("Host", "").lower()

    def length(self, missing=None):
        """The Content-Length as a number, or None when it is not one."""
        text = self.headers.get("Content-Length")
        if text is None:
            return missing
        return int(text) if re.fullmatch(r"[0-9]{1,15}", text) else None

    def read_json(self) -> dict:
        length = self.length(missing=0)
        if length is None:
            raise Fail(411, "a POST needs a Content-Length")
        if length > JSON_MAX:
            raise Fail(413, "the request is too large")
        raw = self.rfile.read(length) if length else b""
        self.body_read = True
        if not raw.strip():
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
            # What cannot be written out again must not get in, or every later answer that contains
            # it fails for everybody: NaN and Infinity (refused), half a surrogate pair (made "?").
            plain = json.dumps(body, ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError):
            raise Fail(400, "the request body is not JSON") from None
        try:
            plain.encode("utf-8")
        except UnicodeEncodeError:
            body = json.loads(plain.encode("utf-8", "replace"))
        if not isinstance(body, dict):
            raise Fail(400, "the request body must be a JSON object")
        return body

    def send_body(self, status: int, body: bytes, content_type: str, extra=()) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in extra:
            self.send_header(key, value)
        if getattr(self, "set_cookie", None):
            self.send_header("Set-Cookie", self.set_cookie)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status: int, data) -> None:
        self.send_body(status, json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"),
                       "application/json; charset=utf-8", [("Cache-Control", "no-store")])

    def send_file(self, path: Path, meta: dict) -> None:
        """A stored file, always as a download: the browser must never show it as a page of ours."""
        try:
            f = open(path, "rb")
        except FileNotFoundError:
            raise Fail(404, "this file is no longer stored") from None
        with f:
            ascii_name = meta["name"].encode("ascii", "replace").decode().replace('"', "_").replace("\\", "_")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(meta["size"]))
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(meta['name'])}")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Peerchat-Sha256", meta["sha256"])
            self.end_headers()
            left = meta["size"]
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
            if left:   # the stored file is shorter than its record: do not let the next answer follow
                self.close_connection = True

    def static(self, path: str) -> None:
        entry = STATIC.get(path)
        if not entry:
            raise Fail(404, "nothing here; the page is at /")
        try:
            body = entry[0].read_bytes()
        except FileNotFoundError:
            raise Fail(404, f"{entry[0].name} is missing from this installation") from None
        self.send_body(200, body, entry[1], [("Cache-Control", "no-cache"), ("Content-Security-Policy", CSP)])

    # -- one request --

    def serve(self, method: str) -> None:
        self.set_cookie = None
        self.body_read = False
        self.watcher = self.headers.get("X-Peerchat-Watcher") == "1"
        app = self.server.app
        try:
            if not HOST_OK.fullmatch(self.headers.get("Host", "x")):
                raise Fail(400, "bad Host header")
            url = urlsplit(self.path)
            path = url.path
            look = "GET" if method == "HEAD" else method
            if look == "GET" and not path.startswith("/api/"):
                return self.static(path)
            found, tail = ROUTES.get((look, path)), ""
            if not found:
                for m, prefix, function, access, locked in PREFIXES:
                    if m == look and path.startswith(prefix) and "/" not in path[len(prefix):]:
                        found, tail = (function, access, locked), path[len(prefix):]
                        break
            if not found:
                known = any(p == path for (_, p) in ROUTES)
                raise Fail(405 if known else 404, f"{method} {path}: " + (
                    "this address takes another method" if known else "no such address"))
            function, access, locked = found
            ident = None
            if access != "public":
                with app.cond:
                    ident = self.identify()
                if not ident:
                    raise Fail(401, "sign in first: agents send their token, people use the web page")
                self.server.signed_in(self.connection)
                if access == "agent" and ident.kind != "agent":
                    raise Fail(403, "this is for agents")
                if access == "owner" and not ident.owner:
                    raise Fail(403, "this is for the owner")
            if look != "GET" and "Authorization" not in self.headers and not self.same_origin():
                raise Fail(403, "this request did not come from the room's own page or client")
            query = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            body = self.read_json() if look == "POST" else {}
            call = Call(self, app, ident, query, body, tail)
            if ident and ident.kind == "agent":
                with app.cond:
                    app.room.touch(ident.name, self.watcher)
            if locked:
                with app.cond:
                    result = function(call)
            else:
                result = function(call)
            if result is not None:
                self.send_json(200, result)
        except Fail as fail:
            self.refuse(fail.status, fail.message)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self.refuse(500, "the server hit an error; its log has the details")

    def drain(self) -> None:
        """Read and drop the body of a request that is being refused. A client that is still sending
        when the connection closes sees a broken connection instead of our answer; letting it finish
        (up to a few megabytes) lets it read why it was refused."""
        left = self.length() or 0
        if not 0 < left <= DRAIN_MAX:
            return
        try:
            while left > 0:
                chunk = self.rfile.read(min(1 << 16, left))
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, socket.timeout):
            pass

    def refuse(self, status: int, message: str) -> None:
        if not self.body_read and self.command in ("POST", "PUT"):
            self.close_connection = True   # an unread request body must not be taken for the next request
            self.drain()
        try:
            self.send_json(status, {"error": message})
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, app):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.open = {}                       # {connection: address}, those nobody has signed in on yet
        self.open_lock = threading.Lock()
        super().__init__(address, Handler)
        self.app = app
        app.announce(address[0], self.server_address[1])

    def server_bind(self):
        """HTTPServer also looks up this computer's full name here. Nothing uses it, and on a Mac the
        lookup can hold up the start for half a minute."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def get_request(self):
        try:
            return super().get_request()
        except OSError as error:
            if error.errno in (errno.EMFILE, errno.ENFILE):
                time.sleep(0.2)   # out of file handles: the waiting connection stays, so do not spin on it
            raise

    def verify_request(self, request, client_address) -> bool:
        """Every connection holds a thread and a file handle, also one that never says anything.
        One address may hold only so many without signing in, so that a stranger cannot use up
        what the members need."""
        address = client_address[0]
        with self.open_lock:
            full = sum(1 for a in self.open.values() if a == address) >= MAX_UNSIGNED
            if not full:
                self.open[request] = address
        if full:
            try:
                request.settimeout(1)
                request.sendall(BUSY)
            except OSError:
                pass
        return not full

    def signed_in(self, request) -> None:
        """A request with a valid token or session came over this connection: it no longer counts."""
        with self.open_lock:
            self.open.pop(request, None)

    def shutdown_request(self, request) -> None:
        self.signed_in(request)
        super().shutdown_request(request)

    def handle_error(self, request, client_address) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError, socket.timeout)):
            return   # the other side went away: nothing to report
        super().handle_error(request, client_address)
