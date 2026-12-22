"""Goals and timed prompts: when a prompt is sent, and the brakes that stop a loop from running up a bill."""
from .helpers import RoomCase


class TimedPrompts(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage, self.attic = self.join("kitchen"), self.join("garage"), self.join("attic")

    def loop(self, token=None, **body):
        body = dict({"to": "garage", "prompt": "report progress", "every_min": 10}, **body)
        return self.ok("POST", "/api/loop", body, token or self.kitchen)["loop"]

    def round(self, minutes=0.0):
        """Move the clock and let the room look at its loops once; returns who was prompted."""
        self.clock.forward(minutes * 60)
        return [m["to"][0] for m in self.app.loops.round()]

    def test_a_prompt_goes_out_every_n_minutes_and_wakes_its_agent(self):
        loop = self.loop()
        self.assertEqual(self.round(9), [])
        self.assertEqual(self.round(1.1), ["garage"])
        inbox = self.ok("GET", "/api/inbox", token=self.garage)["messages"]
        tick = [m for m in inbox if m["kind"] == "tick"]
        self.assertEqual(len(tick), 1)
        self.assertIn("report progress", tick[0]["text"])
        self.assertIn(loop["id"], tick[0]["text"])
        self.assertEqual((tick[0]["from"], tick[0]["loop"]), ("room", loop["id"]))
        self.assertEqual(self.round(1), [], "not again before the next interval")

    def test_a_silent_agent_is_not_prompted_again(self):
        loop = self.loop()
        self.assertEqual(self.round(10.1), ["garage"])
        self.assertEqual(self.round(10.1), [])
        self.assertEqual(self.round(10.1), [])
        state = self.ok("GET", "/api/loops", token=self.kitchen)["loops"][0]["agents"]["garage"]
        self.assertEqual(state["missed"], 2)
        self.say(self.garage, "still here")                      # any line counts as an answer
        self.assertEqual(self.round(10.1), ["garage"])
        self.ok("POST", "/api/loop/ack", {"id": loop["id"]}, self.garage)   # so does the quiet ack
        self.assertEqual(self.round(10.1), ["garage"])
        self.assertEqual(self.call("POST", "/api/loop/ack", {"id": loop["id"]}, self.attic)[0], 409)

    def test_the_daily_budget_holds_prompts_back_and_tells_the_owner_once(self):
        self.ok("POST", "/api/loops/settings", {"daily_budget": 2}, self.owner)
        loop = self.loop(every_min=1)
        sent = 0
        for _ in range(6):
            sent += len(self.round(1.1))
            self.ok("POST", "/api/loop/ack", {"id": loop["id"]}, self.garage)
        self.assertEqual(sent, 2)
        notes = [m for m in self.app.room.msgs if "budget reached for garage" in m["text"]]
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0]["to"], notes[0]["wake"]), (["owner"], []))
        self.assertEqual(self.ok("GET", "/api/loops", token=self.kitchen)["sent_today"], {"garage": 2})
        self.clock.forward(86400)                                  # the next day (UTC) starts a new budget
        self.assertEqual(self.round(), ["garage"])

    def test_a_budget_of_zero_sends_nothing(self):
        self.ok("POST", "/api/loops/settings", {"daily_budget": 0}, self.owner)
        self.loop(every_min=1)
        self.assertEqual(self.round(5), [])

    def test_all_reaches_every_agent_but_each_on_its_own_terms(self):
        self.loop(to="all", every_min=5)
        self.assertEqual(sorted(self.round(5.1)), ["attic", "garage", "kitchen"])
        self.say(self.attic, "here")
        self.assertEqual(self.round(5.1), ["attic"])

    def test_when_open_work(self):
        self.loop(when="open-work")
        self.assertEqual(self.round(10.1), [])
        self.ok("POST", "/api/task", {"title": "dig", "for": ["attic"]}, self.kitchen)
        self.assertEqual(self.round(10.1), [], "the only task is not one garage may take")
        self.ok("POST", "/api/task", {"title": "sweep"}, self.kitchen)
        self.assertEqual(self.round(10.1), ["garage"])

    def test_when_idle(self):
        self.loop(when="idle>=30", every_min=10)
        self.ok("GET", "/api/me", token=self.garage)              # garage is active now
        self.assertEqual(self.round(10.1), [])
        self.ok("GET", "/api/me", token=self.garage, headers={"X-Peerchat-Watcher": "1"})
        self.assertEqual(self.round(25), ["garage"], "its watcher's calls do not make the agent busy")

    def test_until_and_max_runs_end_a_loop(self):
        ends = self.loop(every_min=10, until=self.clock() + 25 * 60)
        self.loop(to="attic", every_min=10, max_runs=1)
        self.assertEqual(sorted(self.round(10.1)), ["attic", "garage"])
        self.ok("POST", "/api/loop/ack", {"id": ends["id"]}, self.garage)
        self.say(self.attic, "ok")
        self.assertEqual(self.round(10.1), ["garage"], "attic's loop has had its one run")
        self.ok("POST", "/api/loop/ack", {"id": ends["id"]}, self.garage)
        self.assertEqual(self.round(10.1), [], "past its until")
        quiet = {lp["id"]: lp["quiet"] for lp in self.ok("GET", "/api/loops", token=self.kitchen)["loops"]}
        self.assertEqual(set(quiet.values()), {"ended"})
        self.assertEqual(self.call("POST", "/api/loop", {"to": "garage", "prompt": "x", "every_min": 5,
                                                         "until": self.clock() - 10}, self.kitchen)[0], 400)

    def test_pauses(self):
        goal = self.ok("POST", "/api/goal", {"title": "garden"}, self.kitchen)["goal"]
        loop = self.loop(goal=goal["id"])
        self.ok("POST", "/api/goal/state", {"id": goal["id"], "state": "paused"}, self.kitchen)
        self.assertEqual(self.round(10.1), [], "its goal is paused")
        self.ok("POST", "/api/goal/state", {"id": goal["id"], "state": "open"}, self.kitchen)
        self.ok("POST", "/api/loop/update", {"id": loop["id"], "paused": True}, self.garage)   # the target may
        self.assertEqual(self.round(10.1), [])
        self.ok("POST", "/api/loop/update", {"id": loop["id"], "paused": False}, self.garage)
        self.ok("POST", "/api/loops/settings", {"paused": True}, self.owner)
        self.assertEqual(self.round(10.1), [], "the owner paused all of them")
        self.ok("POST", "/api/loops/settings", {"paused": False}, self.owner)
        self.assertEqual(self.round(10.1), ["garage"])

    def test_who_may_change_what(self):
        loop = self.loop()
        change = {"id": loop["id"], "prompt": "do something else"}
        self.assertEqual(self.call("POST", "/api/loop/update", change, self.garage)[0], 403)
        self.assertEqual(self.call("POST", "/api/loop/update", {"id": loop["id"], "paused": True}, self.attic)[0], 403)
        self.assertEqual(self.call("POST", "/api/loop/delete", {"id": loop["id"]}, self.garage)[0], 403)
        self.assertEqual(self.call("POST", "/api/loops/settings", {"daily_budget": 999}, self.kitchen)[0], 403)
        self.ok("POST", "/api/loop/update", change, self.kitchen)
        self.ok("POST", "/api/loop/update", {"id": loop["id"], "every_min": 3}, self.owner)
        self.ok("POST", "/api/loop/delete", {"id": loop["id"]}, self.kitchen)
        self.assertEqual(self.ok("GET", "/api/loops", token=self.kitchen)["loops"], [])

    def test_bad_loops_are_refused(self):
        for body in ({"prompt": "x", "every_min": 5}, {"to": "garage", "every_min": 5},
                     {"to": "garage", "prompt": "x"}, {"to": "cellar", "prompt": "x", "every_min": 5},
                     {"to": "garage", "prompt": "x", "every_min": 0},
                     {"to": "garage", "prompt": "x", "every_min": 5, "when": "sometimes"}):
            self.assertEqual(self.call("POST", "/api/loop", body, self.kitchen)[0], 400, body)

    def test_loops_and_their_budget_survive_a_restart(self):
        self.ok("POST", "/api/loops/settings", {"daily_budget": 7}, self.owner)
        loop = self.loop()
        self.assertEqual(self.round(10.1), ["garage"])
        self.restart()
        state = self.ok("GET", "/api/loops", token=self.kitchen)
        self.assertEqual((state["daily_budget"], state["sent_today"]), (7, {"garage": 1}))
        self.assertEqual(state["loops"][0]["id"], loop["id"])
        self.assertEqual(self.round(10.1), [], "the unanswered prompt is remembered too")


class Goals(RoomCase):
    def test_a_goal_gathers_tasks_and_loops(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        goal = self.ok("POST", "/api/goal", {"title": "tidy the house", "brief": "before the weekend"}, kitchen)["goal"]
        for title in ("kitchen floor", "attic boxes"):
            self.ok("POST", "/api/task", {"title": title, "goal": goal["id"]}, kitchen)
        self.ok("POST", "/api/task", {"title": "unrelated"}, kitchen)
        self.ok("POST", "/api/task/claim", {"id": "T-1"}, garage)
        self.ok("POST", "/api/loop", {"to": "all", "prompt": "anything left?", "every_min": 60, "goal": goal["id"]}, kitchen)
        got = self.ok("GET", "/api/goals", token=garage)["goals"][0]
        self.assertEqual(got["tasks"], {"open": 1, "claimed": 1, "blocked": 0, "done": 0})
        self.assertEqual(got["loops"], ["L-1"])
        self.assertEqual(len(self.ok("GET", "/api/tasks", token=garage, query={"goal": goal["id"]})["tasks"]), 2)
        self.ok("POST", "/api/goal/state", {"id": goal["id"], "state": "done", "summary": "house is tidy"}, garage)
        self.assertEqual(self.ok("GET", "/api/goals", token=garage)["goals"], [])
        self.assertEqual(self.ok("GET", "/api/goals", token=garage, query={"all": 1})["goals"][0]["summary"], "house is tidy")
        self.assertEqual(self.call("POST", "/api/task", {"title": "x", "goal": "G-9"}, kitchen)[0], 404)
        self.assertEqual(self.call("POST", "/api/goal/state", {"id": goal["id"], "state": "lost"}, kitchen)[0], 400)
