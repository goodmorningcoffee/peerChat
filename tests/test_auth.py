"""Who gets in: join codes, tokens, the web password, browser sessions, and what is on disk."""
import os
import socket
import threading

from peerchat import auth

from .helpers import RoomCase


class JoinCodes(RoomCase):
    def test_a_code_admits_one_machine_once(self):
        code = self.code()
        first = self.ok("POST", "/api/join", {"name": "garage", "code": code})
        self.assertTrue(first["token"].startswith("pc_"))
        status, data, _ = self.call("POST", "/api/join", {"name": "attic", "code": code})
        self.assertEqual(status, 403)
        self.assertIn("already used", data["error"])
        self.assertEqual(self.ok("GET", "/api/me", token=first["token"])["name"], "garage")

    def test_code_is_accepted_with_or_without_the_hyphen_and_in_lower_case(self):
        code = self.code()
        self.ok("POST", "/api/join", {"name": "garage", "code": code.replace("-", "").lower()})

    def test_an_expired_code_is_refused(self):
        code = self.code(minutes=5)
        self.clock.forward(5 * 60 + 1)
        status, _, _ = self.call("POST", "/api/join", {"name": "garage", "code": code})
        self.assertEqual(status, 403)

    def test_a_taken_name_is_refused_and_the_code_is_spent(self):
        self.join("garage")
        code = self.code()
        status, data, _ = self.call("POST", "/api/join", {"name": "garage", "code": code})
        self.assertEqual(status, 409)
        self.assertIn("taken", data["error"])
        status, _, _ = self.call("POST", "/api/join", {"name": "attic", "code": code})
        self.assertEqual(status, 403)

    def test_a_code_made_for_a_name_replaces_that_agents_token(self):
        old = self.join("garage")
        code = self.code(name="garage")
        status, _, _ = self.call("POST", "/api/join", {"name": "attic", "code": code})
        self.assertEqual(status, 403)   # made for another name; and now spent
        new = self.ok("POST", "/api/join", {"name": "garage", "code": self.code(name="garage")})["token"]
        self.assertEqual(self.call("GET", "/api/me", token=old)[0], 401)
        self.assertEqual(self.ok("GET", "/api/me", token=new)["name"], "garage")

    def test_names_must_be_simple_and_not_reserved(self):
        for bad in ("Owner", "owner", "room", "all", "9lives", "a b", "x" * 25, "", "../etc", "kitchen!"):
            status, data, _ = self.call("POST", "/api/join", {"name": bad, "code": self.code()})
            self.assertEqual(status, 400, (bad, data))
        self.ok("POST", "/api/join", {"name": "Kitchen-2", "code": self.code()})   # stored lower case
        self.assertIn("kitchen-2", self.ok("GET", "/api/me", token=self.owner)["agents"])

    def test_only_the_owner_makes_codes_and_revokes(self):
        garage = self.join("garage")
        self.assertEqual(self.call("POST", "/api/code", {}, garage)[0], 403)
        self.assertEqual(self.call("POST", "/api/revoke", {"name": "garage"}, garage)[0], 403)
        self.assertEqual(self.call("GET", "/api/agents", token=garage)[0], 403)
        self.assertEqual(self.call("POST", "/api/code", {})[0], 401)

    def test_wrong_codes_lock_the_address_out(self):
        for _ in range(auth.BAD_TRIES):
            self.assertEqual(self.call("POST", "/api/join", {"name": "garage", "code": "AAAA-AAAA"})[0], 403)
        good = self.code()
        self.assertEqual(self.call("POST", "/api/join", {"name": "garage", "code": good})[0], 429)
        self.clock.forward(auth.BAD_LOCK_S + auth.BAD_WINDOW_S + 1)
        self.ok("POST", "/api/join", {"name": "garage", "code": good})


class Tokens(RoomCase):
    def test_a_revoked_token_is_refused(self):
        garage = self.join("garage")
        self.ok("GET", "/api/who", token=garage)
        self.ok("POST", "/api/revoke", {"name": "garage"}, self.owner)
        status, data, _ = self.call("GET", "/api/who", token=garage)
        self.assertEqual(status, 401)
        self.assertIn("revoked", data["error"])
        self.assertEqual(self.call("POST", "/api/say", {"text": "hello"}, garage)[0], 401)
        row = next(w for w in self.ok("GET", "/api/who", token=self.owner)["who"] if w["name"] == "garage")
        self.assertEqual(row["state"], "revoked")

    def test_revoking_ends_the_agents_open_wait(self):
        garage = self.join("garage")
        result = {}

        def wait():
            result["answer"] = self.call("GET", "/api/wait", token=garage, query={"for_me": 1, "timeout": 30})

        thread = threading.Thread(target=wait)
        thread.start()
        for _ in range(100):
            if self.app.room.listening.get("garage"):
                break
            threading.Event().wait(0.02)
        self.ok("POST", "/api/revoke", {"name": "garage"}, self.owner)
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the wait should end when the token is revoked")
        self.assertEqual(result["answer"][0], 401)

    def test_a_revoked_agent_no_longer_wakes_and_rejoins_only_with_a_code_for_its_name(self):
        garage, attic = self.join("garage"), self.join("attic")
        self.ok("POST", "/api/revoke", {"name": "garage"}, self.owner)
        message = self.say(attic, "@all anyone there?")
        self.assertEqual(message["wake"], [])
        self.assertEqual(self.call("POST", "/api/join", {"name": "garage", "code": self.code()})[0], 409)
        again = self.ok("POST", "/api/join", {"name": "garage", "code": self.code(name="garage")})["token"]
        self.assertNotEqual(again, garage)
        self.assertEqual(self.say(attic, "@garage welcome back")["wake"], ["garage"])

    def test_an_unknown_or_missing_token_is_refused(self):
        self.assertEqual(self.call("GET", "/api/me")[0], 401)
        self.assertEqual(self.call("GET", "/api/me", token="pc_wrong")[0], 401)
        self.assertEqual(self.call("GET", "/api/me", headers={"Authorization": "Basic abc"})[0], 401)

    def test_no_raw_secret_is_stored_and_data_files_are_private(self):
        token = self.join("garage")
        code = self.code()
        self.app.auth.set_password("a long password")
        status, _, headers = self.call("POST", "/api/login", {"password": "a long password"})
        self.assertEqual(status, 200)
        session = headers["Set-Cookie"].split("=", 1)[1].split(";")[0]
        self.say(token, "hello")
        for path in self.data.rglob("*"):
            if not path.is_file():
                continue
            self.assertEqual(path.stat().st_mode & 0o077, 0, f"{path.name} is readable by others")
            if path.name == "admin.token":
                continue
            text = path.read_text(errors="replace")
            for secret in (token, code, code.replace("-", ""), session, "a long password"):
                self.assertNotIn(secret, text, f"a raw secret is in {path.name}")
        self.assertEqual(self.data.stat().st_mode & 0o077, 0)


class WebSession(RoomCase):
    def setUp(self):
        super().setUp()
        self.app.auth.set_password("correct horse 42")

    def login(self, password="correct horse 42", **headers):
        status, data, head = self.call("POST", "/api/login", {"password": password}, headers=headers)
        cookie = head.get("Set-Cookie", "").split(";")[0] if status == 200 else ""
        return status, data, cookie

    def test_signing_out_ends_that_browsers_open_wait(self):
        """Also after a password change: a session that is over receives nothing more."""
        for end in ("logout", "password"):
            with self.subTest(end=end):
                cookie = self.login()[2]
                other = self.login()[2]
                answer = []
                thread = threading.Thread(target=lambda c=cookie, got=answer: got.append(
                    self.call("GET", "/api/wait", headers={"Cookie": c}, query={"timeout": 30})))
                thread.start()
                threading.Event().wait(0.5)
                if end == "logout":
                    self.ok("POST", "/api/logout", {}, headers={"Cookie": cookie})
                    self.ok("GET", "/api/me", headers={"Cookie": other})   # the other browser stays signed in
                else:
                    self.ok("POST", "/api/password", {"old": "correct horse 42", "new": "correct horse 42"},
                            headers={"Cookie": other})
                self.say(self.owner, "said after the session ended")
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(answer[0][0], 401)

    def test_sign_in_sign_out(self):
        self.assertEqual(self.login("wrong password")[0], 403)
        status, _, cookie = self.login()
        self.assertEqual(status, 200)
        self.assertTrue(cookie.startswith(f"peerchat_{self.port}="))
        state = self.ok("GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(state["me"], "owner")
        self.ok("POST", "/api/logout", {}, headers={"Cookie": cookie})
        self.assertEqual(self.call("GET", "/api/state", headers={"Cookie": cookie})[0], 401)

    def test_the_cookie_is_httponly_and_samesite_strict(self):
        _, _, head = self.call("POST", "/api/login", {"password": "correct horse 42"})
        cookie = head["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_a_request_from_another_web_page_is_refused(self):
        _, _, cookie = self.login()
        body = {"text": "@all do something"}
        # no X-Peerchat header: what a plain form on a foreign page can send
        status, _, _ = self.call("POST", "/api/say", body, headers={"Cookie": cookie, "X-Peerchat": None})
        self.assertEqual(status, 403)
        # a foreign Origin
        status, _, _ = self.call("POST", "/api/say", body, headers={"Cookie": cookie, "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.login(Origin="http://evil.example")[0], 403)
        # the page's own origin, whatever host name and port it was opened under
        own = f"http://127.0.0.1:{self.port}"
        self.ok("POST", "/api/say", body, headers={"Cookie": cookie, "Origin": own})
        self.assertEqual(len(self.ok("GET", "/api/log", headers={"Cookie": cookie})["messages"]), 1)

    def test_the_page_works_under_any_host_name_and_port(self):
        """As through an SSH tunnel: the browser's Host and Origin name the tunnel, not the server."""
        tunnel = {"Host": "127.0.0.1:54321", "Origin": "http://127.0.0.1:54321"}
        status, _, head = self.call("POST", "/api/login", {"password": "correct horse 42"}, headers=tunnel)
        self.assertEqual(status, 200)
        cookie = head["Set-Cookie"].split(";")[0]
        self.assertTrue(cookie.startswith("peerchat_54321="))
        self.ok("POST", "/api/say", {"text": "through the tunnel"}, headers=dict(tunnel, Cookie=cookie))

    def test_wrong_passwords_lock_the_address_out(self):
        for _ in range(auth.BAD_TRIES):
            self.assertEqual(self.login("wrong")[0], 403)
        self.assertEqual(self.login()[0], 429)

    def test_changing_the_password_needs_the_old_one_and_signs_browsers_out(self):
        _, _, cookie = self.login()
        head = {"Cookie": cookie}
        self.assertEqual(self.call("POST", "/api/password", {"old": "nope", "new": "another pass 9"}, headers=head)[0], 403)
        self.assertEqual(self.call("POST", "/api/password", {"old": "correct horse 42", "new": "short"}, headers=head)[0], 400)
        self.ok("POST", "/api/password", {"old": "correct horse 42", "new": "another pass 9"}, headers=head)
        self.assertEqual(self.call("GET", "/api/state", headers=head)[0], 401)
        self.assertEqual(self.login()[0], 403)
        self.assertEqual(self.login("another pass 9")[0], 200)

    def test_the_owner_is_not_an_agent(self):
        _, _, cookie = self.login()
        for path in ("/api/inbox", "/api/exec/next"):
            self.assertEqual(self.call("GET", path, headers={"Cookie": cookie})[0], 403)
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": "T-1"}, headers={"Cookie": cookie})[0], 403)

    def test_login_is_refused_until_a_password_exists(self):
        os.unlink(self.data / "password.json")
        status, data, _ = self.login()
        self.assertEqual(status, 409)
        self.assertIn("peer admin password", data["error"])

    def test_both_password_schemes_verify(self):
        for scheme in ("pbkdf2", "scrypt"):
            if scheme == "scrypt" and auth.best_scheme() != "scrypt":
                continue   # this Python has no scrypt
            original, auth.best_scheme = auth.best_scheme, lambda scheme=scheme: scheme
            try:
                self.app.auth.set_password("pass for " + scheme)
            finally:
                auth.best_scheme = original
            self.assertTrue(self.app.auth.check_password("pass for " + scheme))
            self.assertFalse(self.app.auth.check_password("something else"))


class ServerHeader(RoomCase):
    """Other tools find the room by this header, so every answer must carry it, refusals too."""

    def assert_header(self, answer):
        self.assertTrue(answer[2]["Server"].lower().startswith("peerchat/"), answer[2].items())

    def test_every_answer_names_the_server(self):
        garage = self.join("garage")
        answers = [
            self.call("GET", "/api/hello"), self.call("GET", "/"), self.call("GET", "/api/me"),
            self.call("GET", "/api/nothing"), self.call("GET", "/nothing.html"),
            self.call("POST", "/api/hello", {}), self.call("POST", "/api/say", raw=b"not json", token=garage),
            self.call("POST", "/api/say", {"text": ""}, garage), self.call("PUT", "/api/file", token=garage),
            self.call("DELETE", "/api/me"), self.call("GET", "/api/file/zz", token=garage),
            self.call("POST", "/api/login", {"password": "x"}), self.call("HEAD", "/"),
        ]
        statuses = [a[0] for a in answers]
        self.assertEqual(statuses[:5], [200, 200, 401, 404, 404])
        self.assertTrue(all(s != 500 for s in statuses), statuses)
        for answer in answers:
            self.assert_header(answer)

    def test_one_address_too_many_connections_is_told_so_with_the_header(self):
        """Only connections nobody has signed in on are counted: members behind one address (a
        tunnel, a proxy) are never shut out by each other or by a stranger there."""
        from peerchat import http as web
        import http.client
        garage, members = self.join("garage"), []
        for _ in range(web.MAX_UNSIGNED + 5):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", "/api/me", headers={"Authorization": "Bearer " + garage})
            answer = conn.getresponse()
            answer.read()
            self.assertEqual(answer.status, 200)
            members.append(conn)        # kept open, as a browser or a client keeps them
        self.addCleanup(lambda: [c.close() for c in members])
        held = []
        try:
            for _ in range(web.MAX_UNSIGNED):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
                s.sendall(b"GET / HTTP/1.1\r\n")   # a request that never ends
                held.append(s)
            threading.Event().wait(0.3)
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as extra:
                got = b""
                while True:
                    chunk = extra.recv(4096)
                    if not chunk:
                        break
                    got += chunk
            self.assertTrue(got.startswith(b"HTTP/1.1 503 "), got[:60])
            self.assertIn(b"\r\nserver: peerchat/", got.lower())
            members[0].request("GET", "/api/me", headers={"Authorization": "Bearer " + garage})
            self.assertEqual(members[0].getresponse().status, 200, "a signed-in connection goes on working")
        finally:
            for s in held:
                s.close()
        for _ in range(50):   # when they are gone there is room again
            if self.call("GET", "/api/hello")[0] == 200:
                break
            threading.Event().wait(0.1)
        self.assertEqual(self.call("GET", "/api/hello")[0], 200)

    def test_a_broken_request_line_is_answered_with_headers_too(self):
        for junk in (b"GARBAGE\r\n\r\n", b"GET\r\n\r\n", b"GET / HTTP/9.9\r\n\r\n", b"\x00\x01\x02\r\n\r\n"):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(junk)
                s.shutdown(socket.SHUT_WR)
                got = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    got += chunk
            head = got.split(b"\r\n\r\n")[0].lower()
            self.assertTrue(head.startswith(b"http/1."), (junk, got[:80]))
            self.assertIn(b"\r\nserver: peerchat/", head, junk)
