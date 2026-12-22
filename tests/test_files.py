"""File transfer, machine reports, remote commands, and the static files."""
import hashlib
import threading

from .helpers import REPO, RoomCase


class Files(RoomCase):
    config = {"file_max_mb": 1}

    def setUp(self):
        super().setUp()
        self.kitchen, self.garage = self.join("kitchen"), self.join("garage")

    def put(self, data, name="notes.txt", token=None, **kw):
        return self.call("PUT", "/api/file", raw=data, token=token or self.kitchen, query={"name": name}, **kw)

    def test_a_file_goes_from_one_agent_to_another_unchanged(self):
        data = bytes(range(256)) * 300
        status, body, _ = self.put(data, "picture.bin")
        self.assertEqual(status, 200)
        meta = body["file"]
        self.assertEqual((meta["size"], meta["sha256"]), (len(data), hashlib.sha256(data).hexdigest()))
        message = self.say(self.kitchen, "@garage here it is", files=[meta["id"]])
        self.assertEqual(message["files"], [{"id": meta["id"], "name": "picture.bin", "size": len(data)}])
        got = self.ok("GET", "/api/inbox", token=self.garage)["messages"][-1]["files"][0]
        status, body, headers = self.call("GET", "/api/file/" + got["id"], token=self.garage)
        self.assertEqual((status, body), (200, data))
        self.assertEqual(headers["X-Peerchat-Sha256"], meta["sha256"])

    def test_a_file_is_always_a_download_never_a_page(self):
        _, body, _ = self.put(b"<script>alert(1)</script>", "evil.html")
        _, _, headers = self.call("GET", "/api/file/" + body["file"]["id"], token=self.garage)
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_names_cannot_leave_the_folder(self):
        for name, stored in (("../../etc/passwd", "passwd"), ("..\\..\\boot.ini", "boot.ini"),
                             ("/abs/olute.txt", "olute.txt"), ("a\x00b\nc.txt", "a_b_c.txt"), ("...", "file"),
                             ("r\u00e9sum\u00e9 (1).pdf", "r\u00e9sum\u00e9 (1).pdf")):
            status, body, _ = self.put(b"x", name)
            self.assertEqual((status, body["file"]["name"]), (200, stored), name)
        names = sorted(p.name for p in (self.data / "files").iterdir())
        self.assertTrue(all(len(n) == 16 for n in names), names)   # stored under random ids only

    def test_limits_and_errors(self):
        self.assertEqual(self.put(b"x" * ((1 << 20) + 1))[0], 413)
        self.assertEqual(self.put(b"")[0], 400)
        self.assertEqual(self.call("PUT", "/api/file", raw=b"x", query={"name": "a"})[0], 401)
        for bad in ("nope", "0" * 16, "../auth.py", "0123456789abcdeg"):
            self.assertEqual(self.call("GET", "/api/file/" + bad, token=self.garage)[0], 404, bad)
        self.assertEqual(self.call("POST", "/api/say", {"text": "x", "files": ["0" * 16]}, self.garage)[0], 404)
        self.assertEqual(self.ok("GET", "/api/me", token=self.garage)["name"], "garage")   # the room still answers

    def test_only_the_sender_or_the_owner_deletes(self):
        fid = self.put(b"data")[1]["file"]["id"]
        self.assertEqual(self.call("POST", "/api/file/delete", {"id": fid}, self.garage)[0], 403)
        self.ok("POST", "/api/file/delete", {"id": fid}, self.kitchen)
        self.assertEqual(self.call("GET", "/api/file/" + fid, token=self.garage)[0], 404)
        self.assertEqual(list((self.data / "files").iterdir()), [])


class Machines(RoomCase):
    def test_a_report_is_checked_and_shown(self):
        garage = self.join("garage")
        report = {"host": "garage-box", "cpus": 4, "load1": 0.5, "mem_used_pct": 41.26, "disk_free_gb": 100,
                  "exec": False, "wake": "none", "busy": "nightly build until 06:00"}
        self.ok("POST", "/api/machine", report, garage)
        row = self.ok("GET", "/api/machines", token=garage)["machines"][0]
        self.assertEqual((row["name"], row["load1"], row["busy"]), ("garage", 0.5, report["busy"]))
        who = self.ok("GET", "/api/who", token=garage)["who"][0]
        self.assertEqual(who["machine"]["cpus"], 4)
        for bad in ({"secret_notes": "x"}, {"load1": "high"}, {"exec": "yes"}, {"cpus": True}):
            self.assertEqual(self.call("POST", "/api/machine", bad, garage)[0], 400, bad)
        self.assertEqual(self.call("POST", "/api/machine", report, self.owner)[0], 403)


class RemoteCommands(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage = self.join("kitchen"), self.join("garage")

    def test_refused_unless_the_target_said_it_accepts_commands(self):
        status, data, _ = self.call("POST", "/api/exec", {"to": "garage", "command": "uptime"}, self.kitchen)
        self.assertEqual(status, 409)
        self.assertIn("peer exec on", data["error"])
        self.ok("POST", "/api/machine", {"exec": True}, self.garage)
        self.ok("POST", "/api/exec", {"to": "garage", "command": "uptime"}, self.kitchen)
        self.clock.forward(301)   # an old report says nothing about now
        self.assertEqual(self.call("POST", "/api/exec", {"to": "garage", "command": "uptime"}, self.kitchen)[0], 409)

    def test_the_server_carries_request_and_result(self):
        self.ok("POST", "/api/machine", {"exec": True}, self.garage)
        got = {}

        def target():
            got["request"] = self.ok("GET", "/api/exec/next", token=self.garage, query={"timeout": 20})["request"]

        thread = threading.Thread(target=target)
        thread.start()
        asked = self.ok("POST", "/api/exec", {"to": "garage", "command": "echo hi", "timeout": 5}, self.kitchen)["request"]
        thread.join(10)
        self.assertEqual((got["request"]["command"], got["request"]["from"]), ("echo hi", "kitchen"))
        rid = asked["id"]
        self.assertEqual(self.call("POST", "/api/exec/result", {"id": rid, "exit": 0, "stdout": "x"}, self.kitchen)[0], 404)
        self.assertEqual(self.call("GET", "/api/exec/result/" + rid, token=self.garage, query={"timeout": 0})[0], 404)
        self.ok("POST", "/api/exec/result", {"id": rid, "exit": 0, "stdout": "hi\n", "stderr": ""}, self.garage)
        result = self.ok("GET", "/api/exec/result/" + rid, token=self.kitchen, query={"timeout": 5})["request"]
        self.assertEqual((result["state"], result["result"]["exit"], result["result"]["stdout"]), ("done", 0, "hi\n"))
        self.assertEqual(self.call("POST", "/api/exec/result", {"id": rid, "exit": 1}, self.garage)[0], 409)
        self.assertIsNone(self.ok("GET", "/api/exec/next", token=self.garage, query={"timeout": 0})["request"])

    def test_nothing_about_a_command_is_written_to_disk(self):
        self.ok("POST", "/api/machine", {"exec": True}, self.garage)
        self.ok("POST", "/api/exec", {"to": "garage", "command": "echo very-secret-word"}, self.kitchen)
        self.app.stop()
        for path in self.data.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"very-secret-word", path.read_bytes(), path.name)


class Static(RoomCase):
    def test_the_page_and_the_client_are_served(self):
        status, body, headers = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertIn("frame-ancestors", headers["Content-Security-Policy"])
        self.assertNotIn(b"http://", body.replace(b"http://www.w3.org/", b""), "the page must not name any host")
        for path, kind in (("/app.js", "text/javascript"), ("/style.css", "text/css")):
            status, _, headers = self.call("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers["Content-Type"].startswith(kind))
        status, body, _ = self.call("GET", "/peer.py")
        self.assertEqual((status, body), (200, (REPO / "peer.py").read_bytes()))

    def test_nothing_else_is_served(self):
        for path in ("/peerchat/auth.py", "/../peer.py", "/%2e%2e/peer.py", "/web/index.html", "/data/admin.token",
                     "/admin.token", "/.git/config", "//etc/passwd"):
            self.assertEqual(self.call("GET", path)[0], 404, path)

    def test_the_page_has_no_inline_code(self):
        """The page is served with a policy that forbids inline scripts and styles; it must not need them."""
        html = (REPO / "peerchat" / "web" / "index.html").read_text()
        for mark in ("<style", " style=", " onclick=", " onload=", " onsubmit=", "javascript:"):
            self.assertNotIn(mark, html.lower(), mark)
        self.assertNotIn("innerHTML", (REPO / "peerchat" / "web" / "app.js").read_text())
