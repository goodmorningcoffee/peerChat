"""The task board. A claim is a lease: it runs out unless renewed, so a task held by an agent
that stopped can be taken over. Claiming happens under the room's one lock, which is what
guarantees that two agents asking at the same moment never both get the task.
"""
from __future__ import annotations

from . import store, util
from .util import Fail, OWNER

STATES = ("open", "claimed", "blocked", "done")
TASKS_MAX = 5000


class Tasks:
    def __init__(self, app):
        self.app = app
        self.path = app.data / "tasks.json"
        doc = store.read_json(self.path, {})
        self.next = doc.get("next", 1)
        self.tasks = doc.get("tasks", {})

    def save(self) -> None:
        store.write_json(self.path, {"next": self.next, "tasks": self.tasks})

    # ---- reading ---------------------------------------------------------------------------------

    def expired(self, task: dict) -> bool:
        return task["state"] == "claimed" and (task.get("lease_until") or 0) <= util.now()

    def view(self, task: dict) -> dict:
        return dict(task, expired=self.expired(task))

    def get(self, tid) -> dict:
        task = self.tasks.get(tid.strip().upper() if isinstance(tid, str) else "")
        if not task:
            raise Fail(404, f"no task '{tid}'")
        return task

    def list(self, state=None, goal=None, mine=None) -> list:
        out = []
        for task in sorted(self.tasks.values(), key=lambda t: t["num"]):
            if state == "open-work":
                if task["state"] == "done":
                    continue
            elif state and task["state"] != state:
                continue
            if goal and task.get("goal") != goal:
                continue
            if mine and task.get("holder") != mine and mine not in task["for"]:
                continue
            out.append(self.view(task))
        return out

    def may_take(self, task: dict, me: str) -> bool:
        return not task["for"] or me in task["for"]

    def has_work(self, name: str) -> bool:
        """Something this agent holds, or an open task it may take."""
        for task in self.tasks.values():
            if task["state"] in ("claimed", "blocked") and task.get("holder") == name:
                return True
            if (task["state"] == "open" or self.expired(task)) and self.may_take(task, name):
                return True
        return False

    # ---- changes (the app's lock is held) --------------------------------------------------------

    def new(self, who: str, title, brief="", for_=None, goal=None, thread=None) -> dict:
        title = util.one_line(title, 200, "title")
        if not title:
            raise Fail(400, "title: empty")
        names = util.name_list(for_, "for")
        known = self.app.auth.names()
        for name in names:
            if name not in known:
                raise Fail(400, f"for: no agent named '{name}'")
        if goal:
            goal = self.app.goals.get(goal)["id"]
        if len(self.tasks) >= TASKS_MAX:
            raise Fail(409, f"{TASKS_MAX} tasks exist; delete finished ones")
        tid = f"T-{self.next}"
        task = {"id": tid, "num": self.next, "title": title, "brief": util.clean(brief, 8000, "brief"),
                "for": names, "goal": goal or None, "by": who, "ts": util.now(), "state": "open",
                "holder": None, "lease_until": None, "waiting_on": "", "result": "", "done_ts": None,
                "thread": thread if thread in self.app.room.threads else "main"}
        self.next += 1
        self.tasks[tid] = task
        self.save()
        whom = " for " + ", ".join("@" + n for n in names) if names else ""
        self.app.room.note(f"{tid} new task{whom} (from {who}): {title}", to=names,
                           wake=[n for n in names if n != who], thread=task["thread"], task=tid)
        return self.view(task)

    def _lease(self, task: dict, who: str) -> None:
        task.update(state="claimed", holder=who, waiting_on="",
                    lease_until=util.now() + self.app.config["lease_minutes"] * 60)

    def claim(self, who: str, tid) -> dict:
        task = self.get(tid)
        if not self.may_take(task, who):
            raise Fail(403, f"{task['id']} is for {', '.join(task['for'])}")
        if task["state"] == "done":
            raise Fail(409, f"{task['id']} is done")
        if task["state"] in ("claimed", "blocked") and task["holder"] != who and not self.expired(task):
            raise Fail(409, f"{task['id']} is held by {task['holder']}")
        before = task["holder"] if task["holder"] != who else None
        self._lease(task, who)
        self.save()
        took = f" (taken over from {before}, whose claim ran out)" if before else ""
        self.app.room.note(f"{task['id']} claimed by {who}{took}: {task['title']}", thread=task["thread"],
                           task=task["id"])
        return self.view(task)

    def next_for(self, who: str, goal=None):
        """Claim the first task this agent may take: those named for it first, then by number.
        None when there is nothing to take."""
        free = [t for t in self.tasks.values()
                if (t["state"] == "open" or self.expired(t)) and self.may_take(t, who)
                and t.get("holder") != who and (not goal or t.get("goal") == goal)]
        if not free:
            return None
        free.sort(key=lambda t: (who not in t["for"], t["num"]))
        return self.claim(who, free[0]["id"])

    def _held(self, who: str, tid, owner_too: bool = True) -> dict:
        task = self.get(tid)
        if task["state"] not in ("claimed", "blocked"):
            raise Fail(409, f"{task['id']} is {task['state']}, not claimed")
        if task["holder"] != who and not (owner_too and who == OWNER):
            raise Fail(403, f"{task['id']} is held by {task['holder']}")
        return task

    def renew(self, who: str, tid) -> dict:
        task = self._held(who, tid, owner_too=False)
        self._lease(task, who)
        self.save()
        return self.view(task)

    def block(self, who: str, tid, waiting_on) -> dict:
        """Keep the task but say what it waits on. A blocked task has no lease to run out."""
        task = self._held(who, tid, owner_too=False)
        task.update(state="blocked", lease_until=None, waiting_on=util.one_line(waiting_on, what="waiting_on"))
        self.save()
        self._tell(task, who, f"{task['id']} blocked ({who}), waiting on: {task['waiting_on'] or '?'}")
        return self.view(task)

    def release(self, who: str, tid, why="") -> dict:
        task = self._held(who, tid)
        holder = task["holder"]
        task.update(state="open", holder=None, lease_until=None, waiting_on="")
        self.save()
        why = util.one_line(why, what="why")
        self._tell(task, who, f"{task['id']} released by {who}" + (f" (was {holder}'s)" if holder != who else "")
                   + (f": {why}" if why else ""))
        return self.view(task)

    def done(self, who: str, tid, result="") -> dict:
        task = self.get(tid)
        if not (who == OWNER and task["state"] == "open"):   # the owner may close a task nobody took
            task = self._held(who, tid)
        task.update(state="done", lease_until=None, waiting_on="", done_ts=util.now(),
                    result=util.clean(result, 8000, "result"), done_by=who)
        self.save()
        first = task["result"].split("\n")[0][:200]
        self._tell(task, who, f"{task['id']} done by {who}: {task['title']}" + (f" -- {first}" if first else ""))
        return self.view(task)

    def reopen(self, who: str, tid) -> dict:
        task = self.get(tid)
        if who not in (OWNER, task["by"]):
            raise Fail(403, f"only the owner or {task['by']}, who made {task['id']}, may reopen it")
        task.update(state="open", holder=None, lease_until=None, waiting_on="", done_ts=None)
        self.save()
        self.app.room.note(f"{task['id']} reopened by {who}: {task['title']}", thread=task["thread"],
                           task=task["id"])
        return self.view(task)

    def delete(self, who: str, tid) -> dict:
        task = self.get(tid)
        if who not in (OWNER, task["by"]):
            raise Fail(403, f"only the owner or {task['by']}, who made {task['id']}, may delete it")
        if task["state"] in ("claimed", "blocked") and not self.expired(task) and who != OWNER:
            raise Fail(409, f"{task['id']} is held by {task['holder']}")
        del self.tasks[task["id"]]
        self.save()
        return {"deleted": task["id"]}

    def _tell(self, task: dict, actor: str, text: str) -> None:
        """A note about a task, addressed to whoever made it (and waking it, unless it acted itself)."""
        maker = task["by"]
        known = maker == OWNER or maker in self.app.auth.known()
        wakes = maker != actor and maker in self.app.auth.names()
        self.app.room.note(text, to=[maker] if known else [], wake=[maker] if wakes else [],
                           thread=task["thread"], task=task["id"])
