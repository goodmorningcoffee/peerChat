"""Goals: what the tasks and timed prompts are for. Pausing a goal pauses its timed prompts."""
from __future__ import annotations

from . import store, util
from .util import Fail

STATES = ("open", "paused", "done")


class Goals:
    def __init__(self, app):
        self.app = app
        self.path = app.data / "goals.json"
        doc = store.read_json(self.path, {})
        self.next = doc.get("next", 1)
        self.goals = doc.get("goals", {})

    def save(self) -> None:
        store.write_json(self.path, {"next": self.next, "goals": self.goals})

    def get(self, gid) -> dict:
        goal = self.goals.get(gid.strip().upper() if isinstance(gid, str) else "")
        if not goal:
            raise Fail(404, f"no goal '{gid}'")
        return goal

    def paused(self, gid) -> bool:
        goal = self.goals.get(gid) if gid else None
        return bool(goal) and goal["state"] != "open"

    def view(self, goal: dict) -> dict:
        tasks = [t for t in self.app.tasks.tasks.values() if t.get("goal") == goal["id"]]
        counts = {s: sum(1 for t in tasks if t["state"] == s) for s in ("open", "claimed", "blocked", "done")}
        loops = [lp["id"] for lp in self.app.loops.loops.values() if lp.get("goal") == goal["id"]]
        return dict(goal, tasks=counts, loops=loops)

    def list(self, every: bool = False) -> list:
        return [self.view(g) for g in sorted(self.goals.values(), key=lambda g: g["num"])
                if every or g["state"] != "done"]

    def new(self, who: str, title, brief="") -> dict:
        title = util.one_line(title, 200, "title")
        if not title:
            raise Fail(400, "title: empty")
        if len(self.goals) >= 500:
            raise Fail(409, "500 goals exist")
        gid = f"G-{self.next}"
        self.goals[gid] = {"id": gid, "num": self.next, "title": title,
                           "brief": util.clean(brief, 8000, "brief"), "by": who, "ts": util.now(),
                           "state": "open", "summary": "", "changed_ts": None}
        self.next += 1
        self.save()
        self.app.room.note(f"{gid} new goal (from {who}): {title}", goal=gid)
        return self.view(self.goals[gid])

    def set_state(self, who: str, gid, state, summary="") -> dict:
        goal = self.get(gid)
        if state not in STATES:
            raise Fail(400, f"state: one of {', '.join(STATES)}")
        goal.update(state=state, changed_ts=util.now())
        summary = util.clean(summary, 8000, "summary")
        if summary:
            goal["summary"] = summary
        self.save()
        word = {"open": "resumed", "paused": "paused", "done": "finished"}[state]
        self.app.room.note(f"{goal['id']} {word} by {who}: {goal['title']}"
                           + (f" -- {summary.splitlines()[0][:200]}" if summary else ""), goal=goal["id"])
        return self.view(goal)
