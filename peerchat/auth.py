"""Who is calling: agent tokens, one-time join codes, the web password and browser sessions.

Nothing here keeps a secret in readable form except `admin.token`, which belongs to the user who
runs the server: agent tokens, join codes and session ids are stored as SHA-256 hashes, the web
password as a salted slow hash.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from . import store, util
from .util import Fail

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O and 1/I: codes are read aloud and typed
CODE_LENGTH = 8
SESSION_DAYS = 30
PASSWORD_MIN = 8
BAD_TRIES = 8             # wrong passwords or codes from one address ...
BAD_WINDOW_S = 300        # ... within this long ...
BAD_LOCK_S = 300          # ... lock that address out for this long


class Identity:
    """The caller of one request."""

    def __init__(self, name: str, kind: str, via: str, key: str = ""):
        self.name = name     # an agent's name, or "owner"
        self.kind = kind     # "agent" or "owner"
        self.via = via       # "token", "web" or "admin"
        self.key = key       # the hash of the token or session that proved it, see Auth.valid

    @property
    def owner(self) -> bool:
        return self.kind == "owner"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password: str, salt: bytes, scheme: str) -> str:
    data = password.encode("utf-8")
    if scheme == "scrypt":
        return hashlib.scrypt(data, salt=salt, n=1 << 14, r=8, p=1, dklen=32).hex()
    if scheme == "pbkdf2":
        return hashlib.pbkdf2_hmac("sha256", data, salt, 600000, dklen=32).hex()
    raise ValueError(f"unknown password scheme {scheme!r}")


def best_scheme() -> str:
    """scrypt where this Python has it; some builds (those linked to LibreSSL) do not."""
    return "scrypt" if hasattr(hashlib, "scrypt") else "pbkdf2"


def normal_code(code) -> str:
    return "".join(c for c in str(code or "").upper() if c.isalnum())


class Auth:
    def __init__(self, app):
        self.app = app
        data = app.data
        self.agents_path = data / "agents.json"       # {name: {hash, joined, revoked}}
        self.codes_path = data / "codes.json"         # {sha256(code): {name, made, expires}}
        self.password_path = data / "password.json"   # {scheme, salt, hash}
        self.sessions_path = data / "sessions.json"   # {sha256(session id): {made, seen}}
        self.admin_path = data / "admin.token"
        self.agents = store.read_json(self.agents_path, {})
        self.codes = store.read_json(self.codes_path, {})
        self.sessions = store.read_json(self.sessions_path, {})
        self.by_hash = {a["hash"]: n for n, a in self.agents.items() if a.get("hash")}
        self.admin_hash = None
        self.bad = {}   # address -> [times of failed tries]; in memory only
        self.load_admin()

    # ---- the admin token: whoever can read the data folder owns the room -------------------------

    def load_admin(self) -> None:
        try:
            token = self.admin_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            token = ""
        self.admin_hash = sha(token) if token else None

    def make_admin(self) -> str:
        token = "pca_" + secrets.token_urlsafe(32)
        store.write_secret(self.admin_path, token + "\n")
        self.admin_hash = sha(token)
        return token

    # ---- lock-out after repeated wrong secrets ---------------------------------------------------

    def locked(self, address: str) -> bool:
        tries = [t for t in self.bad.get(address, []) if t > util.now() - BAD_WINDOW_S]
        if tries:
            self.bad[address] = tries
        else:
            self.bad.pop(address, None)
        return len(tries) >= BAD_TRIES and tries[-1] > util.now() - BAD_LOCK_S

    def refuse_if_locked(self, address: str) -> None:
        if self.locked(address):
            raise Fail(429, "too many wrong tries from this address; wait a few minutes")

    def note_bad(self, address: str) -> None:
        if len(self.bad) > 10000:   # never grow without bound
            self.bad.clear()
        self.bad.setdefault(address, []).append(util.now())

    # ---- agents and their tokens -----------------------------------------------------------------

    def names(self) -> list:
        """Agents that can sign in now, in the order they joined."""
        return [n for n, a in sorted(self.agents.items(), key=lambda kv: kv[1].get("joined", 0))
                if a.get("hash")]

    def known(self) -> list:
        """Every agent that ever joined, revoked ones too: their lines stay in the history."""
        return [n for n, _ in sorted(self.agents.items(), key=lambda kv: kv[1].get("joined", 0))]

    def identify(self, token: str):
        """The identity behind a bearer token, or None."""
        if not token:
            return None
        digest = sha(token)
        if self.admin_hash and hmac.compare_digest(digest, self.admin_hash):
            return Identity(util.OWNER, "owner", "admin", digest)
        name = self.by_hash.get(digest)
        return Identity(name, "agent", "token", digest) if name else None

    def valid(self, ident) -> bool:
        """Is the token or session behind this identity still in force? A long wait asks this again
        and again: a token that was revoked, or replaced because it may be known to someone else,
        must not receive one more line. The name alone would not tell: after a new join the name
        is active again, with another token."""
        if ident.via == "token":
            return self.by_hash.get(ident.key) == ident.name
        if ident.via == "web":
            return ident.key in self.sessions
        return bool(self.admin_hash) and hmac.compare_digest(ident.key, self.admin_hash)

    def new_code(self, name=None, minutes=None) -> dict:
        """A join code that works once. With `name` it lets that agent join again (a new token for a
        lost or revoked one); without, it admits one new name."""
        minutes = util.whole(minutes, "minutes", 1, 7 * 24 * 60, self.app.config["code_minutes"])
        if name:
            name = util.check_name(name)
        t = util.now()
        self.codes = {h: c for h, c in self.codes.items() if c["expires"] > t}
        if len(self.codes) >= 50:
            raise Fail(409, "50 unused join codes already exist; wait for them to expire")
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        self.codes[sha(code)] = {"name": name or None, "made": t, "expires": t + minutes * 60}
        store.write_json(self.codes_path, self.codes)
        return {"code": code[:4] + "-" + code[4:], "name": name or None, "expires": t + minutes * 60,
                "minutes": minutes}

    def join(self, name, code, address: str) -> dict:
        """Trade a join code for an agent token. The code is spent whether or not the name is free,
        so a guessed or overheard code cannot be tried against several names."""
        self.refuse_if_locked(address)
        name = util.check_name(name)
        digest = sha(normal_code(code))
        record = self.codes.get(digest)
        if not record or record["expires"] <= util.now():
            self.note_bad(address)
            raise Fail(403, "this join code is not valid: wrong, already used, or expired")
        del self.codes[digest]
        store.write_json(self.codes_path, self.codes)
        current = self.agents.get(name)
        if record["name"]:
            if record["name"] != name:
                raise Fail(403, "this join code was made for another name; it is now used up")
        elif current:
            raise Fail(409, f"the name '{name}' is taken; ask for a code made for that name to "
                            f"join again, or pick another name (this code is now used up)")
        if len(self.agents) >= self.app.config["max_agents"] and not current:
            raise Fail(409, f"this room is full ({self.app.config['max_agents']} agents)")
        token = "pc_" + secrets.token_urlsafe(32)
        if current and current.get("hash"):
            self.by_hash.pop(current["hash"], None)
        self.agents[name] = {"hash": sha(token), "joined": (current or {}).get("joined", util.now()),
                             "renewed": util.now() if current else None, "revoked": None}
        self.by_hash[sha(token)] = name
        store.write_json(self.agents_path, self.agents)
        return {"name": name, "token": token, "rejoined": bool(current)}

    def revoke(self, name: str) -> None:
        """Take an agent's token away. Its name and its lines stay."""
        agent = self.agents.get(name)
        if not agent:
            raise Fail(404, f"no agent named '{name}'")
        if agent.get("hash"):
            self.by_hash.pop(agent["hash"], None)
        agent["hash"] = None
        agent["revoked"] = util.now()
        store.write_json(self.agents_path, self.agents)

    # ---- the web password and browser sessions ---------------------------------------------------

    def password_set(self) -> bool:
        return bool(store.read_json(self.password_path, None))

    def set_password(self, password) -> None:
        if not isinstance(password, str) or len(password) < PASSWORD_MIN:
            raise Fail(400, f"the password needs at least {PASSWORD_MIN} characters")
        if len(password) > 1000:
            raise Fail(400, "the password is too long")
        salt, scheme = os.urandom(16), best_scheme()
        store.write_json(self.password_path, {"scheme": scheme, "salt": salt.hex(),
                                              "hash": hash_password(password, salt, scheme)})
        self.sessions = {}   # a new password signs every browser out
        store.write_json(self.sessions_path, self.sessions)

    def check_password(self, password) -> bool:
        record = store.read_json(self.password_path, None)
        if not record or not isinstance(password, str) or len(password) > 1000:
            return False
        try:
            got = hash_password(password, bytes.fromhex(record["salt"]), record["scheme"])
        except (ValueError, AttributeError):
            return False   # hashed on a Python with a scheme this one lacks: set the password again
        return hmac.compare_digest(got, record["hash"])

    def login(self, password, address: str) -> str:
        self.refuse_if_locked(address)
        if not self.check_password(password):
            self.note_bad(address)
            raise Fail(403, "wrong password")
        session = secrets.token_urlsafe(32)
        t = util.now()
        self.sessions = {h: s for h, s in self.sessions.items() if s["seen"] > t - SESSION_DAYS * 86400}
        self.sessions[sha(session)] = {"made": t, "seen": t}
        store.write_json(self.sessions_path, self.sessions)
        return session

    def session(self, session: str):
        """The owner's identity for a live browser session, or None."""
        record = self.sessions.get(sha(session)) if session else None
        if not record:
            return None
        t = util.now()
        if record["seen"] <= t - SESSION_DAYS * 86400:
            return None
        if t - record["seen"] > 3600:   # remember use, but do not write the file on every request
            record["seen"] = t
            store.write_json(self.sessions_path, self.sessions)
        return Identity(util.OWNER, "owner", "web", sha(session))

    def logout(self, session: str) -> None:
        if self.sessions.pop(sha(session or ""), None):
            store.write_json(self.sessions_path, self.sessions)

    def view(self) -> list:
        """The agents, for the owner's page."""
        return [{"name": n, "joined": a.get("joined"), "renewed": a.get("renewed"),
                 "revoked": a.get("revoked"), "active": bool(a.get("hash"))}
                for n, a in sorted(self.agents.items(), key=lambda kv: kv[1].get("joined", 0))]
