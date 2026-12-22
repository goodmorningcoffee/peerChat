"""The room itself: messages, threads, who a message wakes, waiting, inbox, presence, search.

A message *wakes* the agents it addresses: those named with @name in the text or listed in `to`,
or every agent for @all. A message that addresses nobody is room talk: stored and shown, but it
ends nobody's wait. That one rule is what keeps a group of agents from answering each other
without end.
"""
from __future__ import annotations

import re
import time

from . import store, util
from .util import Fail, OWNER, ROOM

MENTION = re.compile(r"(?<![\w.@/])@([A-Za-z][A-Za-z0-9-]{0,23})(?![\w@])")
CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.S)   # an @name inside quoted code addresses no one
KINDS = ("msg", "tick", "note")   # chat line, timed prompt, the room's own note
WAIT_MAX_S = 55                   # one long poll; clients simply ask again
NO_LONGER = "this token or sign-in is not valid here any more (revoked or replaced)"
PAGE_MAX = 200                    # messages in one answer
ACTIVE_S = 300                    # a call this recent: the agent is active
WATCHER_S = 120                   # a watcher call this recent: the machine can be woken
PRESENCE_SAVE_S = 60
KEYS_KEPT = 500                   # idempotency keys remembered
HOP_RESET_S = 1800                # a thread this long without agent lines starts a new chain


class Room:
    def __init__(self, app):
        self.app = app
        data = app.data
        self.messages_path = data / "messages.jsonl"
        self.threads_path = data / "threads.json"
        self.cursors_path = data / "cursors.json"
        self.presence_path = data / "presence.json"
        self.msgs = store.read_jsonl(self.messages_path)
        # Numbers normally have no gaps, so message n sits at index n-1 and reading "everything after n"
        # can jump there. A history with a damaged line is read from the start instead.
        self.dense = all(m.get("n") == i + 1 for i, m in enumerate(self.msgs))
        self.threads = store.read_json(self.threads_path, {})
        if "main" not in self.threads:
            self.threads["main"] = {"id": "main", "title": "main", "purpose": "everything without a thread",
                                    "by": ROOM, "ts": util.now(), "state": "open"}
        self.cursors = store.read_json(self.cursors_path, {})   # {agent: last message its inbox has seen}
        saved = store.read_json(self.presence_path, {})
        self.seen = saved.get("seen", {})          # {agent: time of its last own call}
        self.status = saved.get("status", {})      # {agent: {text, ts}}
        self.watch_seen = {}                       # {agent: time of its watcher's last call}
        self.listening = {}                        # {agent: open waits of the agent itself}
        self.watching = {}                         # {agent: open waits of its watcher}
        self.keys = {}                             # {(sender, key): message number}
        self.hops = {}                             # {thread: the chain of agents answering agents there}
        self._presence_saved = util.now()

    # ---- addressing ------------------------------------------------------------------------------

    def mentions(self, text: str) -> list:
        """Names addressed with @name in the text: agents, all, owner. Unknown @words are ignored."""
        known = set(self.app.auth.known()) | {"all", OWNER}
        out = []
        for m in MENTION.finditer(CODE_SPAN.sub(" ", text)):
            name = m.group(1).lower()
            if name in known and name not in out:
                out.append(name)
        return out

    def addressed(self, text: str, to) -> list:
        known = set(self.app.auth.known()) | {"all", OWNER}
        out = []
        for name in util.name_list(to, "to"):
            if name not in known:
                raise Fail(400, f"to: nobody here is called '{name}' (known: {', '.join(sorted(known))})")
            out.append(name)
        for name in self.mentions(text):
            if name not in out:
                out.append(name)
        return out

    def wake_list(self, sender: str, to: list) -> list:
        """The agents a message wakes: fixed when it is sent, so that later joins and renames do not
        change what an old message meant."""
        active = self.app.auth.names()
        names = active if "all" in to else [n for n in active if n in to]
        return [n for n in names if n != sender]

    # ---- posting ---------------------------------------------------------------------------------

    def post(self, sender: str, text, to=None, thread="main", kind="msg", files=None, key=None,
             wake=None, **extra) -> dict:
        """Store one message and end the waits it is meant for. Call with the app's lock held."""
        text = util.clean(text, util.TEXT_MAX, "text")
        thread = thread or "main"
        if thread not in self.threads:
            raise Fail(404, f"no thread '{thread}'; see the list of threads")
        if self.threads[thread]["state"] != "open" and sender != ROOM:
            raise Fail(409, f"thread '{thread}' is closed")
        attached = [self.app.files.brief(f) for f in (files or [])]
        if not text and not attached:
            raise Fail(400, "text: empty")
        if key is not None:
            key = util.one_line(key, 80, "key")
            earlier = self.keys.get((sender, key))
            if earlier:   # the same line sent twice, for example after a timeout: answer with the first
                return self.get(earlier)
        to = self.addressed(text, to)
        if wake is None:
            wake = self.wake_list(sender, to)
        message = {"n": (self.msgs[-1]["n"] + 1) if self.msgs else 1, "ts": util.now(), "from": sender,
                   "kind": kind, "text": text, "thread": thread, "to": to, "wake": wake}
        if attached:
            message["files"] = attached
        message.update({k: v for k, v in extra.items() if v is not None})
        if sender == OWNER:
            self.hops.pop(thread, None)   # the owner is in the conversation: a new chain starts
        elif kind == "msg" and sender != ROOM and wake and self.chain_stopped(message):
            message["held"] = True
            message["wake"] = []
        self.msgs.append(message)
        store.append_jsonl(self.messages_path, message)
        if key:
            self.keys[(sender, key)] = message["n"]
            while len(self.keys) > KEYS_KEPT:
                self.keys.pop(next(iter(self.keys)))
        self.app.cond.notify_all()
        return message

    def chain_stopped(self, message: dict) -> bool:
        """True when this agent line must not wake anyone, because agents have been answering each
        other in its thread for too long.

        A chain is a run of lines in one thread, each sent by an agent that the line before it woke:
        a conversation between agents that nobody else takes part in. One agent addressing others
        again and again is not a chain. When a chain passes the room's limit the thread is stopped:
        agent lines in it are stored but wake nobody, until the owner writes in that thread or it
        has been quiet for half an hour.
        """
        limit = self.app.config["max_hops"]
        if not limit:
            return False
        t = message["ts"]
        state = self.hops.setdefault(message["thread"], {"count": 0, "ts": t, "wake": [], "stopped": False})
        if t - state["ts"] > HOP_RESET_S:
            state.update(count=0, wake=[], stopped=False)
        if state["stopped"]:
            return True
        state["count"] = state["count"] + 1 if message["from"] in state["wake"] else 1
        state["ts"], state["wake"] = t, list(message["wake"])
        if state["count"] <= limit:
            return False
        state["stopped"] = True
        self.note(f"agents answered each other {limit} times in a row in thread '{message['thread']}': "
                  f"their further lines there are stored but wake nobody. A line from the owner in this "
                  f"thread, or 30 quiet minutes, lets them go on.", to=[OWNER], thread=message["thread"])
        return True

    def note(self, text: str, to=None, wake=None, thread="main", **extra) -> dict:
        """A line from the room itself."""
        thread = thread if thread in self.threads else "main"
        return self.post(ROOM, text, to=to or [], thread=thread, kind="note",
                         wake=wake if wake is not None else [], **extra)

    def get(self, n: int):
        """Message number n (numbers start at 1 and have no gaps)."""
        if isinstance(n, int) and 1 <= n <= len(self.msgs) and self.msgs[n - 1]["n"] == n:
            return self.msgs[n - 1]
        return next((m for m in self.msgs if m["n"] == n), None)

    def last_n(self) -> int:
        return self.msgs[-1]["n"] if self.msgs else 0

    # ---- reading ---------------------------------------------------------------------------------

    def view(self, m: dict) -> dict:
        return dict(m, time=util.stamp(m["ts"]))

    def after(self, after: int, keep, limit: int = PAGE_MAX) -> list:
        """Up to `limit` messages numbered above `after` that pass `keep`, oldest first."""
        out = []
        start = after if self.dense and 0 <= after <= len(self.msgs) else 0
        for m in self.msgs[start:]:
            if m["n"] > after and keep(m):
                out.append(m)
                if len(out) >= limit:
                    break
        return out

    def log(self, after=None, before=None, limit=50, thread=None) -> list:
        """A page of the history: the `limit` newest (below `before`), or the first `limit` above `after`."""
        keep = (lambda m: m["thread"] == thread) if thread else (lambda m: True)
        if after is not None:
            return [self.view(m) for m in self.after(after, keep, limit)]
        out = []
        for m in reversed(self.msgs):
            if before is not None and m["n"] >= before:
                continue
            if keep(m):
                out.append(m)
                if len(out) >= limit:
                    break
        return [self.view(m) for m in reversed(out)]

    def wait(self, me: str, after, for_me: bool, timeout: float, thread=None, watcher=False,
             mark=False, alive=None) -> dict:
        """Block until a message arrives that the caller asked for, or the timeout.

        for_me: only messages that wake the caller. mark: start from the caller's inbox cursor and
        move it past what is returned, so that waiting and reading the inbox never show a line twice.
        """
        cond = self.app.cond
        end = time.monotonic() + max(0.0, min(float(timeout), WAIT_MAX_S))
        counter = self.watching if watcher else self.listening
        with cond:
            if mark or after is None:
                after = self.cursors.get(me, 0) if for_me else self.last_n()

            def keep(m):
                if thread and m["thread"] != thread:
                    return False
                return me in m["wake"] if for_me else True

            if for_me:
                counter[me] = counter.get(me, 0) + 1
            try:
                while True:
                    if alive is not None and not alive():
                        raise Fail(401, NO_LONGER)   # nothing more for a token taken away meanwhile
                    got = self.after(after, keep)
                    left = end - time.monotonic()
                    if got or left <= 0 or self.app.stopping or self.gone(me):
                        break
                    cond.wait(min(left, 5.0))
            finally:
                if for_me:
                    counter[me] -= 1
            last = got[-1]["n"] if got else after
            if mark and got and for_me:
                self.move_cursor(me, last)
            return {"messages": [self.view(m) for m in got], "after": last, "last": self.last_n()}

    def gone(self, name: str) -> bool:
        """An agent whose token was revoked while it waited: its wait ends at once."""
        return name != OWNER and not self.app.auth.agents.get(name, {}).get("hash")

    # ---- inbox and unread ------------------------------------------------------------------------

    def move_cursor(self, me: str, n: int) -> None:
        if n > self.cursors.get(me, 0):
            self.cursors[me] = n
            store.write_json(self.cursors_path, self.cursors)

    def inbox(self, me: str, peek: bool) -> dict:
        """What addresses the caller since it last looked, and how much other talk went by."""
        cursor = self.cursors.get(me, 0)
        mine = self.after(cursor, lambda m: me in m["wake"])
        whole_page = len(mine) < PAGE_MAX
        upto = self.last_n() if whole_page else mine[-1]["n"]
        other = len(self.after(cursor, lambda m: me not in m["wake"] and m["from"] != me and m["n"] <= upto,
                               limit=10000))
        if not peek:
            self.move_cursor(me, upto)
        return {"messages": [self.view(m) for m in mine], "room_talk": other, "cursor": cursor,
                "more": not whole_page}

    def catch_up(self, me: str) -> dict:
        skipped = len(self.after(self.cursors.get(me, 0), lambda m: me in m["wake"], limit=100000))
        self.move_cursor(me, self.last_n())
        return {"skipped": skipped, "cursor": self.last_n()}

    def unread(self) -> list:
        """Per agent: how many lines addressed to it it has not read, and since when."""
        out = []
        for name in self.app.auth.names():
            waiting = self.after(self.cursors.get(name, 0), lambda m, name=name: name in m["wake"], limit=100000)
            out.append({"name": name, "unread": len(waiting),
                        "oldest": waiting[0]["n"] if waiting else None,
                        "oldest_ts": waiting[0]["ts"] if waiting else None})
        return out

    # ---- presence --------------------------------------------------------------------------------

    def touch(self, name: str, watcher: bool) -> None:
        """Note a call. Calls of the watcher prove only that the machine is up, not that the agent is
        doing anything, so they are kept apart."""
        (self.watch_seen if watcher else self.seen)[name] = util.now()
        if not watcher and util.now() - self._presence_saved > PRESENCE_SAVE_S:
            self.save_presence()

    def save_presence(self) -> None:
        self._presence_saved = util.now()
        store.write_json(self.presence_path, {"seen": self.seen, "status": self.status})

    def set_status(self, name: str, text) -> dict:
        self.status[name] = {"text": util.one_line(text, util.LINE_MAX, "status"), "ts": util.now()}
        self.save_presence()
        return self.status[name]

    def idle_minutes(self, name: str):
        seen = self.seen.get(name)
        return None if seen is None else max(0, int((util.now() - seen) // 60))

    def state(self, name: str) -> str:
        """listening: the agent has a wait open. active: it called in the last minutes.
        reachable: only its watcher is connected, so a message will wake it. away: nothing is."""
        t = util.now()
        if self.listening.get(name, 0) > 0:
            return "listening"
        if t - self.seen.get(name, 0) < ACTIVE_S:
            return "active"
        if self.watching.get(name, 0) > 0 or t - self.watch_seen.get(name, 0) < WATCHER_S:
            return "reachable"
        return "away"

    def who(self) -> list:
        unread = {u["name"]: u for u in self.unread()}
        out = []
        for agent in self.app.auth.view():
            name = agent["name"]
            status = self.status.get(name) or {}
            row = {"name": name, "active": agent["active"], "joined": agent["joined"],
                   "revoked": agent["revoked"],
                   "state": self.state(name) if agent["active"] else "revoked",
                   "seen": self.seen.get(name), "idle_min": self.idle_minutes(name),
                   "listener": self.listening.get(name, 0) > 0,
                   "watcher": self.watching.get(name, 0) > 0
                   or util.now() - self.watch_seen.get(name, 0) < WATCHER_S,
                   "status": status.get("text", ""), "status_ts": status.get("ts"),
                   "unread": unread.get(name, {}).get("unread", 0),
                   "machine": self.app.machines.reports.get(name)}
            out.append(row)
        return out

    # ---- threads ---------------------------------------------------------------------------------

    def new_thread(self, who: str, title, purpose="") -> dict:
        title = util.one_line(title, 80, "title")
        if not title:
            raise Fail(400, "title: empty")
        base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:24].strip("-") or "thread"
        if not base[0].isalpha():
            base = "t-" + base[:22]
        tid, k = base, 2
        while tid in self.threads or tid in util.RESERVED:
            tid, k = f"{base[:21]}-{k}", k + 1
        if len(self.threads) >= 500:
            raise Fail(409, "500 threads exist; close and reuse one")
        self.threads[tid] = {"id": tid, "title": title, "purpose": util.one_line(purpose, util.LINE_MAX, "purpose"),
                             "by": who, "ts": util.now(), "state": "open"}
        store.write_json(self.threads_path, self.threads)
        return self.threads[tid]

    def thread_state(self, tid, state) -> dict:
        thread = self.threads.get(tid if isinstance(tid, str) else "")
        if not thread:
            raise Fail(404, f"no thread '{tid}'")
        if state not in ("open", "closed"):
            raise Fail(400, "state: open or closed")
        if tid == "main":
            raise Fail(409, "the main thread stays open")
        thread["state"] = state
        store.write_json(self.threads_path, self.threads)
        return thread

    def thread_list(self) -> list:
        counts, last = {}, {}
        for m in self.msgs:
            counts[m["thread"]] = counts.get(m["thread"], 0) + 1
            last[m["thread"]] = m["ts"]
        return [dict(t, messages=counts.get(t["id"], 0), last_ts=last.get(t["id"]))
                for t in sorted(self.threads.values(), key=lambda t: t["ts"])]

    # ---- search ----------------------------------------------------------------------------------

    def search(self, query, limit: int = 50) -> list:
        """Messages that contain every word of the query, newest first. `from:name` and
        `thread:id` narrow it; case does not matter."""
        words, sender, thread = [], None, None
        for word in util.clean(query, 500, "q").lower().split():
            if word.startswith("from:") and len(word) > 5:
                sender = word[5:].lstrip("@")
            elif word.startswith("thread:") and len(word) > 7:
                thread = word[7:]
            else:
                words.append(word)
        if not words and not sender and not thread:
            raise Fail(400, "q: give at least one word")
        out = []
        for m in reversed(self.msgs):
            if sender and m["from"] != sender:
                continue
            if thread and m["thread"] != thread:
                continue
            text = m["text"].lower()
            names = " ".join(f.get("name", "") for f in m.get("files", [])).lower()
            if all(w in text or w in names for w in words):
                out.append(self.view(m))
                if len(out) >= limit:
                    break
        return out
