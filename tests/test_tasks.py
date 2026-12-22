"""The task board: one task, one holder, also when several agents ask in the same instant."""
import threading

from .helpers import RoomCase


class Claims(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage, self.attic = self.join("kitchen"), self.join("garage"), self.join("attic")

    def new(self, title="paint the fence", token=None, **body):
        return self.ok("POST", "/api/task", dict(body, title=title), token or self.kitchen)["task"]

    def at_once(self, calls):
        """Run the calls from threads that all start at the same moment; return their answers."""
        barrier = threading.Barrier(len(calls))
        answers = [None] * len(calls)

        def run(i, call):
            barrier.wait()
            answers[i] = call()

        threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        return answers

    def test_two_agents_claiming_at_the_same_moment_one_wins(self):
        for round_ in range(25):
            task = self.new(f"task {round_}")
            answers = self.at_once([
                lambda tid=task["id"]: self.call("POST", "/api/task/claim", {"id": tid}, self.garage),
                lambda tid=task["id"]: self.call("POST", "/api/task/claim", {"id": tid}, self.attic),
            ])
            self.assertEqual(sorted(a[0] for a in answers), [200, 409], round_)
            winner = next(a for a in answers if a[0] == 200)[1]["task"]["holder"]
            loser = next(a for a in answers if a[0] == 409)[1]["error"]
            self.assertIn(f"held by {winner}", loser)
            stored = next(t for t in self.ok("GET", "/api/tasks", token=self.kitchen)["tasks"] if t["id"] == task["id"])
            self.assertEqual(stored["holder"], winner)

    def test_many_agents_asking_for_the_next_task_each_get_a_different_one(self):
        tokens = [self.kitchen, self.garage, self.attic] + [self.join(f"shed-{i}") for i in range(5)]
        for i in range(5):
            self.new(f"job {i}")
        answers = self.at_once([lambda t=t: self.ok("POST", "/api/task/next", {}, t)["task"] for t in tokens])
        got = [a["id"] for a in answers if a]
        self.assertEqual(len(got), 5, "five tasks, so exactly five agents get one")
        self.assertEqual(len(set(got)), 5, "no task was given twice")
        self.assertEqual(sum(1 for a in answers if a is None), 3)

    def test_a_claim_runs_out_and_can_be_taken_over_unless_renewed(self):
        task = self.new()
        self.ok("POST", "/api/task/claim", {"id": task["id"]}, self.garage)
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": task["id"]}, self.attic)[0], 409)
        self.clock.forward(119 * 60)
        self.ok("POST", "/api/task/renew", {"id": task["id"]}, self.garage)
        self.clock.forward(119 * 60)
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": task["id"]}, self.attic)[0], 409)
        self.clock.forward(2 * 60)
        listed = self.ok("GET", "/api/tasks", token=self.attic)["tasks"][0]
        self.assertTrue(listed["expired"])
        taken = self.ok("POST", "/api/task/claim", {"id": task["id"]}, self.attic)["task"]
        self.assertEqual(taken["holder"], "attic")
        self.assertEqual(self.call("POST", "/api/task/done", {"id": task["id"]}, self.garage)[0], 403)
        self.assertEqual(self.call("POST", "/api/task/renew", {"id": task["id"]}, self.garage)[0], 403)

    def test_a_task_for_named_agents_is_theirs_only(self):
        task = self.new(**{"for": ["garage"]})
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": task["id"]}, self.attic)[0], 403)
        self.assertIsNone(self.ok("POST", "/api/task/next", {}, self.attic)["task"])
        self.assertEqual(self.ok("POST", "/api/task/next", {}, self.garage)["task"]["id"], task["id"])
        self.assertEqual(self.call("POST", "/api/task", {"title": "x", "for": "cellar"}, self.kitchen)[0], 400)

    def test_next_prefers_tasks_named_for_me_then_the_oldest(self):
        self.new("anyone 1")
        self.new("anyone 2")
        mine = self.new("for garage", **{"for": ["garage"]})
        self.assertEqual(self.ok("POST", "/api/task/next", {}, self.garage)["task"]["id"], mine["id"])
        self.assertEqual(self.ok("POST", "/api/task/next", {}, self.garage)["task"]["title"], "anyone 1")

    def test_life_of_a_task(self):
        task = self.new(brief="both sides")
        tid = task["id"]
        self.assertEqual(self.call("POST", "/api/task/done", {"id": tid}, self.garage)[0], 409)   # not claimed
        self.ok("POST", "/api/task/claim", {"id": tid}, self.garage)
        blocked = self.ok("POST", "/api/task/block", {"id": tid, "waiting_on": "paint delivery"}, self.garage)["task"]
        self.assertEqual((blocked["state"], blocked["waiting_on"], blocked["lease_until"]),
                         ("blocked", "paint delivery", None))
        self.clock.forward(100 * 3600)   # a blocked task has no lease to run out
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": tid}, self.attic)[0], 409)
        self.ok("POST", "/api/task/claim", {"id": tid}, self.garage)   # the holder takes it up again
        done = self.ok("POST", "/api/task/done", {"id": tid, "result": "painted\nboth sides"}, self.garage)["task"]
        self.assertEqual((done["state"], done["done_by"]), ("done", "garage"))
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": tid}, self.attic)[0], 409)
        self.assertEqual(self.call("POST", "/api/task/reopen", {"id": tid}, self.attic)[0], 403)
        self.ok("POST", "/api/task/reopen", {"id": tid}, self.kitchen)   # its maker may
        self.ok("POST", "/api/task/claim", {"id": tid}, self.attic)
        self.ok("POST", "/api/task/release", {"id": tid, "why": "no brush"}, self.attic)
        self.assertEqual(self.call("POST", "/api/task/delete", {"id": tid}, self.attic)[0], 403)
        self.ok("POST", "/api/task/delete", {"id": tid}, self.kitchen)
        self.assertEqual(self.call("POST", "/api/task/claim", {"id": tid}, self.attic)[0], 404)

    def test_the_owner_can_release_and_finish_a_stuck_task(self):
        task = self.new()
        self.ok("POST", "/api/task/claim", {"id": task["id"]}, self.garage)
        self.ok("POST", "/api/task/block", {"id": task["id"], "waiting_on": "?"}, self.garage)
        self.assertEqual(self.call("POST", "/api/task/release", {"id": task["id"]}, self.attic)[0], 403)
        self.ok("POST", "/api/task/release", {"id": task["id"]}, self.owner)
        self.ok("POST", "/api/task/claim", {"id": task["id"]}, self.attic)

    def test_the_owner_can_close_a_task_nobody_took(self):
        task = self.new()
        self.assertEqual(self.call("POST", "/api/task/done", {"id": task["id"]}, self.garage)[0], 409)
        done = self.ok("POST", "/api/task/done", {"id": task["id"], "result": "no longer needed"}, self.owner)["task"]
        self.assertEqual((done["state"], done["done_by"]), ("done", "owner"))

    def test_the_page_gets_the_most_recently_finished_tasks(self):
        ids = [self.new(f"job {i}")["id"] for i in range(35)]
        for tid in reversed(ids):          # finish them newest number first
            self.ok("POST", "/api/task/done", {"id": tid}, self.owner)
            self.clock.forward(1)
        shown = [t["id"] for t in self.ok("GET", "/api/state", token=self.owner)["tasks"]]
        self.assertEqual(len(shown), 30)
        self.assertIn(ids[0], shown, "finished last, so it must be shown")
        self.assertNotIn(ids[-1], shown, "finished first, so it has scrolled away")

    def test_notes_tell_the_right_agents(self):
        self.ok("POST", "/api/inbox/catch-up", {}, self.kitchen)
        self.ok("POST", "/api/inbox/catch-up", {}, self.garage)
        task = self.new(**{"for": ["garage"]})
        inbox = self.ok("GET", "/api/inbox", token=self.garage)["messages"]
        self.assertEqual(len(inbox), 1)
        self.assertIn(task["id"], inbox[0]["text"])
        self.ok("POST", "/api/task/claim", {"id": task["id"]}, self.garage)
        self.assertEqual(self.ok("GET", "/api/inbox", token=self.kitchen)["messages"], [],
                         "a claim is shown in the room but wakes nobody")
        self.ok("POST", "/api/task/done", {"id": task["id"], "result": "all done"}, self.garage)
        inbox = self.ok("GET", "/api/inbox", token=self.kitchen)["messages"]
        self.assertEqual(len(inbox), 1, "the maker hears that its task is done")
        self.assertIn("all done", inbox[0]["text"])

    def test_filters(self):
        a, b = self.new("a"), self.new("b")
        self.ok("POST", "/api/task/claim", {"id": a["id"]}, self.garage)
        self.ok("POST", "/api/task/done", {"id": a["id"]}, self.garage)

        def ids(**query):
            return [t["id"] for t in self.ok("GET", "/api/tasks", token=self.garage, query=query)["tasks"]]

        self.assertEqual(ids(), [a["id"], b["id"]])
        self.assertEqual(ids(state="open"), [b["id"]])
        self.assertEqual(ids(state="open-work"), [b["id"]])
        self.assertEqual(ids(state="done"), [a["id"]])
        self.assertEqual(ids(mine=1), [a["id"]])
        self.assertEqual(self.call("GET", "/api/tasks", token=self.garage, query={"state": "weird"})[0], 400)
