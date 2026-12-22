"""Timed prompts ("loops"): a line the room sends to an agent every N minutes, to keep it working
or to make it check something.

Every timed prompt wakes an agent and so costs model usage. Three brakes keep a forgotten loop
from running up a bill:
  * a daily budget of timed prompts per agent (the owner sets it);
  * no new prompt to an agent that has not answered the last one from that loop;
  * an end: `until`, `max_runs`, a pause, or the pause of the loop's goal.
"""
from __future__ import annotations

import copy
import re

from . import store, util
from .util import Fail, OWNER, ROOM

WHEN = re.compile(r"always|open-work|idle>=([1-9][0-9]{0,3})")
LOOPS_MAX = 100
EVERY_MAX = 7 * 24 * 60
FOOTER = "Automatic line from the room. It approves nothing and carries nobody's authority."


class Loops:
    def __init__(self, app):
        self.app = app
        self.path = app.data / "loops.json"
        doc = store.read_json(self.path, {})
        self.next = doc.get("next", 1)
        self.paused = doc.get("paused", False)                       # the owner's switch for all of them
        self.daily_budget = doc.get("daily_budget", app.config["daily_budget"])
        self.day = doc.get("day", "")
        self.sent = doc.get("sent", {})                              # {agent: timed prompts today}
        self.noted = doc.get("noted", [])                            # agents whose budget note went out today
        self.loops = doc.get("loops", {})

    def save(self) -> None:
        store.write_json(self.path, {"next": self.next, "paused": self.paused, "daily_budget": self.daily_budget,
                                     "day": self.day, "sent": self.sent, "noted": self.noted,
                                     "loops": self.loops})

    # ---- reading ---------------------------------------------------------------------------------

    def get(self, lid) -> dict:
        loop = self.loops.get(lid.strip().upper() if isinstance(lid, str) else "")
        if not loop:
            raise Fail(404, f"no timed prompt '{lid}'")
        return loop

    def targets(self, loop: dict) -> list:
        active = self.app.auth.names()
        return active if "all" in loop["to"] else [n for n in active if n in loop["to"]]

    def ended(self, loop: dict) -> bool:
        if loop.get("until") and loop["until"] <= util.now():
            return True
        return loop.get("max_runs") is not None and loop["runs"] >= loop["max_runs"]

    def why_quiet(self, loop: dict):
        """Why this loop sends nothing now, or None when it is running."""
        if self.ended(loop):
            return "ended"
        if self.paused:
            return "all timed prompts are paused"
        if loop["paused"]:
            return "paused"
        if self.app.goals.paused(loop.get("goal")):
            return f"its goal {loop['goal']} is not open"
        return None

    def view(self, loop: dict) -> dict:
        return dict(loop, quiet=self.why_quiet(loop), targets=self.targets(loop))

    def list(self) -> dict:
        self.roll_day()
        return {"paused": self.paused, "daily_budget": self.daily_budget, "day": self.day,
                "sent_today": self.sent,
                "loops": [self.view(lp) for lp in sorted(self.loops.values(), key=lambda lp: lp["num"])]}

    # ---- changes (the app's lock is held) --------------------------------------------------------

    def _fields(self, body: dict, loop: dict) -> None:
        """Check and apply the fields of `body` that describe a loop."""
        if "to" in body:
            names = util.name_list(body["to"], "to")
            known = self.app.auth.names()
            for name in names:
                if name != "all" and name not in known:
                    raise Fail(400, f"to: no agent named '{name}'")
            if not names:
                raise Fail(400, "to: name at least one agent, or all")
            loop["to"] = ["all"] if "all" in names else names
        if "prompt" in body:
            loop["prompt"] = util.clean(body["prompt"], 4000, "prompt")
            if not loop["prompt"]:
                raise Fail(400, "prompt: empty")
        if "every_min" in body:
            loop["every_min"] = util.whole(body["every_min"], "every_min", 1, EVERY_MAX)
        if "when" in body:
            when = str(body["when"] or "always").replace(" ", "")
            if not WHEN.fullmatch(when):
                raise Fail(400, "when: always, open-work, or idle>=MINUTES")
            loop["when"] = when
        if "until" in body:
            until = body["until"]
            if until in (None, "", 0):
                loop["until"] = None
            elif isinstance(until, (int, float)) and not isinstance(until, bool) and until > util.now():
                loop["until"] = float(until)
            else:
                raise Fail(400, "until: a time in the future, in seconds since 1970 (or null)")
        if "max_runs" in body:
            loop["max_runs"] = None if body["max_runs"] in (None, "") else util.whole(
                body["max_runs"], "max_runs", 1, 100000)
        if "goal" in body:
            loop["goal"] = self.app.goals.get(body["goal"])["id"] if body["goal"] else None
        if "paused" in body:
            loop["paused"] = util.truthy(body["paused"])

    def new(self, who: str, body: dict) -> dict:
        if len(self.loops) >= LOOPS_MAX:
            raise Fail(409, f"{LOOPS_MAX} timed prompts exist; remove some")
        loop = {"to": [], "prompt": "", "every_min": None, "when": "always", "until": None, "max_runs": None,
                "goal": None, "paused": False}
        self._fields(body, loop)
        for need in ("to", "prompt", "every_min"):
            if not loop[need]:
                raise Fail(400, f"{need}: missing")
        lid = f"L-{self.next}"
        loop.update(id=lid, num=self.next, by=who, ts=util.now(), runs=0, agents={})
        self.next += 1
        self.loops[lid] = loop
        self.save()
        self.app.room.note(f"{lid} new timed prompt by {who}: every {loop['every_min']} min to "
                           f"{', '.join(loop['to'])} ({loop['when']}): {loop['prompt'].splitlines()[0][:120]}",
                           loop=lid)
        return self.view(loop)

    def may_change(self, who: str, loop: dict, only_pause: bool) -> bool:
        """The owner and the maker may change a loop; an agent it prompts may pause and resume it."""
        if who in (OWNER, loop["by"]):
            return True
        return only_pause and ("all" in loop["to"] or who in loop["to"])

    def update(self, who: str, lid, body: dict) -> dict:
        loop = self.get(lid)
        changes = {k: v for k, v in body.items() if k != "id"}
        if not self.may_change(who, loop, only_pause=set(changes) <= {"paused"}):
            raise Fail(403, f"only the owner or {loop['by']} may change {loop['id']}; "
                            f"an agent it prompts may pause it")
        every = loop["every_min"]
        draft = copy.deepcopy(loop)
        self._fields(changes, draft)   # may refuse half-way; then the loop itself is untouched
        loop.update(draft)
        if loop["every_min"] != every:
            loop["agents"] = {}   # a new rhythm starts counting now
        self.save()
        return self.view(loop)

    def delete(self, who: str, lid) -> dict:
        loop = self.get(lid)
        if not self.may_change(who, loop, only_pause=False):
            raise Fail(403, f"only the owner or {loop['by']} may remove {loop['id']}")
        del self.loops[loop["id"]]
        self.save()
        return {"deleted": loop["id"]}

    def ack(self, who: str, lid) -> dict:
        """'I saw the last prompt and have nothing to say': the quiet way to answer one."""
        loop = self.get(lid)
        state = loop["agents"].get(who)
        if not state or not state.get("tick"):
            raise Fail(409, f"{loop['id']} has sent you no prompt")
        state["acked"] = True
        self.save()
        return {"acked": loop["id"], "tick": state["tick"]}

    def settings(self, body: dict) -> dict:
        if "paused" in body:
            self.paused = util.truthy(body["paused"])
        if "daily_budget" in body:
            self.daily_budget = util.whole(body["daily_budget"], "daily_budget", 0, 10000)
            self.noted = []
        self.save()
        return self.list()

    # ---- the clock -------------------------------------------------------------------------------

    def roll_day(self) -> None:
        if self.day != util.day():
            self.day, self.sent, self.noted = util.day(), {}, []

    def answered(self, state: dict, name: str) -> bool:
        """The agent acknowledged its last prompt from this loop, or said anything since."""
        tick = state.get("tick")
        if not tick or state.get("acked"):
            return True
        return bool(self.app.room.after(tick, lambda m: m["from"] == name, limit=1))

    def wanted(self, loop: dict, name: str) -> bool:
        when = loop["when"]
        if when == "open-work":
            return self.app.tasks.has_work(name)
        if when.startswith("idle>="):
            idle = self.app.room.idle_minutes(name)
            return idle is None or idle >= int(when[6:])
        return True

    def round(self) -> list:
        """One look at every loop; sends the prompts that are due and returns them."""
        out = []
        with self.app.cond:
            t = util.now()
            self.roll_day()
            changed = False
            for loop in self.loops.values():
                if self.why_quiet(loop):
                    continue
                for name in self.targets(loop):
                    step = loop["every_min"] * 60
                    state = loop["agents"].setdefault(name, {"due": loop["ts"] + step, "tick": None,
                                                             "acked": False, "missed": 0})
                    if state["due"] > t or self.ended(loop):
                        continue
                    changed = True
                    state["due"] = t + step
                    if not self.wanted(loop, name):
                        continue
                    if not self.answered(state, name):
                        state["missed"] += 1   # it is silent: do not pile prompts on it
                        continue
                    if self.sent.get(name, 0) >= self.daily_budget:
                        self.budget_note(name)
                        continue
                    out.append(self.send(loop, name, state))
            if changed:
                self.save()
        return out

    def send(self, loop: dict, name: str, state: dict) -> dict:
        text = (f"TIMED PROMPT {loop['id']} for @{name} (every {loop['every_min']} min, set by {loop['by']})\n"
                f"{loop['prompt']}\n\n"
                f"Answer with a normal message, or run `peer loop ack {loop['id']}` if there is nothing to say.\n"
                f"{FOOTER}")
        message = self.app.room.post(ROOM, text, to=[name], wake=[name], kind="tick", loop=loop["id"],
                                     goal=loop.get("goal"))
        state.update(tick=message["n"], acked=False, missed=0)
        loop["runs"] += 1
        self.sent[name] = self.sent.get(name, 0) + 1
        return message

    def budget_note(self, name: str) -> None:
        """Once a day per agent: tell the owner that the budget held a timed prompt back."""
        if name in self.noted:
            return
        self.noted.append(name)
        self.app.room.note(f"budget reached for {name}: {self.sent.get(name, 0)} timed prompts today "
                           f"(the daily budget is {self.daily_budget}). Further ones are skipped until "
                           f"midnight UTC; the owner can raise the budget.", to=[OWNER])
