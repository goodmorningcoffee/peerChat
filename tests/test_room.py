"""Messages: who a line wakes, waiting, the inbox, threads, search, presence, and what survives a restart."""
import threading
import time
from unittest import mock

from peerchat import room

from .helpers import RoomCase


class Starting(RoomCase):
    def test_the_start_does_not_wait_for_a_name_lookup(self):
        with mock.patch("socket.getfqdn", side_effect=AssertionError("looked up a name")):
            self.restart()
        self.say(self.join("kitchen"), "hello")


class Addressing(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage, self.attic = self.join("kitchen"), self.join("garage"), self.join("attic")

    def test_a_line_wakes_exactly_the_agents_it_addresses(self):
        cases = [
            ("@garage please build", None, ["garage"]),
            ("please build", "garage,attic", ["garage", "attic"]),
            ("please build", ["attic"], ["attic"]),
            ("@all stop", None, ["garage", "attic"]),             # never the sender itself
            ("everyone listen", "all", ["garage", "attic"]),
            ("just talking", None, []),
            ("@kitchen note to self", None, []),
            ("@GARAGE upper case", None, ["garage"]),
            ("see `@garage` and ```\n@attic\n``` in code", None, []),
            ("mail me at someone@garage.example or user@attic", None, []),
            ("@nobody-here and @garage", None, ["garage"]),       # an unknown @word is only text
            ("thanks @garage, @attic.", None, ["garage", "attic"]),
        ]
        for text, to, wake in cases:
            message = self.say(self.kitchen, text, to=to)
            self.assertEqual(sorted(message["wake"]), sorted(wake), text)

    def test_an_unknown_name_in_to_is_an_error(self):
        status, data, _ = self.call("POST", "/api/say", {"text": "hi", "to": "cellar"}, self.kitchen)
        self.assertEqual(status, 400)
        self.assertIn("cellar", data["error"])

    def test_text_that_cannot_be_written_out_does_not_break_the_room(self):
        # Half an emoji, as cut-off output gives it. Stored as it is, every later answer that
        # contains the line would fail, for everybody.
        self.assertEqual(self.say(self.kitchen, "half \ud83d here", to="garage")["text"], "half ? here")
        self.ok("POST", "/api/thread", {"title": "\udcff"}, self.kitchen)
        for number in ("NaN", "Infinity", "1e999"):
            status, _, _ = self.call("POST", "/api/machine", token=self.kitchen, raw=b'{"load1": %s}' % number.encode())
            self.assertEqual(status, 400, number)
        for path in ("/api/log", "/api/state", "/api/threads", "/api/machines"):
            self.ok("GET", path, token=self.garage)
        self.restart()
        self.assertIn("half ? here", str(self.ok("GET", "/api/inbox", token=self.garage)))

    def test_the_owner_can_be_addressed_but_is_not_woken(self):
        message = self.say(self.kitchen, "@owner may I?")
        self.assertEqual(message["to"], ["owner"])
        self.assertEqual(message["wake"], [])

    def test_text_is_cleaned_and_limited(self):
        message = self.say(self.kitchen, "  a\x00b\x07c\r\nnext\tline  ")
        self.assertEqual(message["text"], "abc\nnext\tline")
        self.assertEqual(self.call("POST", "/api/say", {"text": "x" * 16001}, self.kitchen)[0], 413)
        self.assertEqual(self.call("POST", "/api/say", {"text": "   "}, self.kitchen)[0], 400)
        self.assertEqual(self.call("POST", "/api/say", {"text": 5}, self.kitchen)[0], 400)

    def test_the_same_key_posts_once(self):
        first = self.say(self.kitchen, "@garage once", key="abc")
        again = self.say(self.kitchen, "@garage once", key="abc")
        self.assertEqual(first["n"], again["n"])
        other = self.say(self.garage, "mine", key="abc")   # keys are per sender
        self.assertNotEqual(other["n"], first["n"])


class Waiting(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage, self.attic = self.join("kitchen"), self.join("garage"), self.join("attic")
        self.base = self.app.room.last_n()

    def wait_in_thread(self, token, **query):
        result = {}

        def run():
            result["answer"] = self.ok("GET", "/api/wait", token=token, query=dict(query, timeout=20))

        thread = threading.Thread(target=run)
        thread.start()
        return thread, result

    def listening(self, name):
        for _ in range(200):
            if self.app.room.listening.get(name):
                return
            time.sleep(0.01)
        self.fail(f"{name} never started to wait")

    def test_a_message_wakes_the_right_agent_and_only_it(self):
        g_thread, g = self.wait_in_thread(self.garage, for_me=1)
        a_thread, a = self.wait_in_thread(self.attic, for_me=1)
        self.listening("garage")
        self.listening("attic")
        self.say(self.kitchen, "room talk")
        self.say(self.kitchen, "@garage your turn")
        g_thread.join(5)
        self.assertFalse(g_thread.is_alive())
        self.assertEqual([m["text"] for m in g["answer"]["messages"]], ["@garage your turn"])
        time.sleep(0.2)
        self.assertTrue(a_thread.is_alive(), "attic was not addressed and must keep waiting")
        self.say(self.kitchen, "@attic and now you")
        a_thread.join(5)
        self.assertEqual([m["text"] for m in a["answer"]["messages"]], ["@attic and now you"])

    def test_wait_without_news_returns_empty_at_the_timeout(self):
        started = time.time()
        answer = self.ok("GET", "/api/wait", token=self.garage, query={"for_me": 1, "timeout": 1})
        self.assertEqual(answer["messages"], [])
        self.assertLess(time.time() - started, 5)

    def test_wait_returns_at_once_what_already_waits(self):
        self.say(self.kitchen, "@garage one")
        self.say(self.kitchen, "@garage two")
        answer = self.ok("GET", "/api/wait", token=self.garage, query={"for_me": 1, "timeout": 20})
        self.assertEqual([m["text"] for m in answer["messages"]], ["@garage one", "@garage two"])

    def test_marking_wait_and_inbox_never_show_a_line_twice(self):
        self.say(self.kitchen, "@garage one")
        first = self.ok("GET", "/api/wait", token=self.garage, query={"for_me": 1, "mark": 1, "timeout": 5})
        self.assertEqual(len(first["messages"]), 1)
        self.assertEqual(self.ok("GET", "/api/inbox", token=self.garage)["messages"], [])
        self.say(self.kitchen, "@garage two")
        self.assertEqual([m["text"] for m in self.ok("GET", "/api/inbox", token=self.garage)["messages"]],
                         ["@garage two"])
        again = self.ok("GET", "/api/wait", token=self.garage, query={"for_me": 1, "mark": 1, "timeout": 0})
        self.assertEqual(again["messages"], [])

    def test_the_watchers_wait_leaves_the_inbox_alone(self):
        self.say(self.kitchen, "@garage wake up")
        seen = self.ok("GET", "/api/wait", token=self.garage, query={"for_me": 1, "after": self.base, "timeout": 5},
                       headers={"X-Peerchat-Watcher": "1"})
        self.assertEqual(len(seen["messages"]), 1)
        self.assertEqual(len(self.ok("GET", "/api/inbox", token=self.garage)["messages"]), 1)

    def test_the_owner_sees_every_line(self):
        self.say(self.kitchen, "room talk")
        self.say(self.kitchen, "@garage direct")
        answer = self.ok("GET", "/api/wait", token=self.owner, query={"after": self.base, "timeout": 5})
        self.assertEqual(len(answer["messages"]), 2)
        self.assertEqual(self.call("GET", "/api/wait", token=self.owner, query={"for_me": 1})[0], 400)


class Inbox(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage = self.join("kitchen"), self.join("garage")
        self.ok("POST", "/api/inbox/catch-up", {}, self.garage)

    def test_inbox_shows_what_addresses_me_and_counts_the_rest(self):
        self.say(self.kitchen, "room talk 1")
        self.say(self.kitchen, "@garage for you")
        self.say(self.kitchen, "room talk 2")
        self.say(self.garage, "my own line")
        peek = self.ok("GET", "/api/inbox", token=self.garage, query={"peek": 1})
        self.assertEqual([m["text"] for m in peek["messages"]], ["@garage for you"])
        self.assertEqual(peek["room_talk"], 2)
        again = self.ok("GET", "/api/inbox", token=self.garage)
        self.assertEqual(len(again["messages"]), 1, "peek must not mark anything read")
        after = self.ok("GET", "/api/inbox", token=self.garage)
        self.assertEqual((after["messages"], after["room_talk"]), ([], 0))

    def test_unread_and_catch_up(self):
        for i in range(3):
            self.say(self.kitchen, f"@garage {i}")
        unread = {u["name"]: u for u in self.ok("GET", "/api/unread", token=self.kitchen)["unread"]}
        self.assertEqual(unread["garage"]["unread"], 3)
        self.assertEqual(unread["kitchen"]["unread"], 0)
        self.assertEqual(self.ok("POST", "/api/inbox/catch-up", {}, self.garage)["skipped"], 3)
        unread = {u["name"]: u for u in self.ok("GET", "/api/unread", token=self.kitchen)["unread"]}
        self.assertEqual(unread["garage"]["unread"], 0)

    def test_a_long_backlog_comes_in_pages(self):
        for i in range(room.PAGE_MAX + 5):
            self.say(self.owner, f"@garage {i}")
        first = self.ok("GET", "/api/inbox", token=self.garage)
        self.assertEqual(len(first["messages"]), room.PAGE_MAX)
        self.assertTrue(first["more"])
        second = self.ok("GET", "/api/inbox", token=self.garage)
        self.assertEqual(len(second["messages"]), 5)
        self.assertFalse(second["more"])


class Threads(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage = self.join("kitchen"), self.join("garage")

    def test_threads_keep_lines_apart(self):
        thread = self.ok("POST", "/api/thread", {"title": "Roof repair!", "purpose": "who does what"},
                         self.kitchen)["thread"]
        self.assertEqual(thread["id"], "roof-repair")
        self.say(self.kitchen, "@garage in the thread", thread="roof-repair")
        self.say(self.kitchen, "in main")
        log = self.ok("GET", "/api/log", token=self.garage, query={"thread": "roof-repair"})["messages"]
        self.assertEqual([m["text"] for m in log], ["@garage in the thread"])
        same = self.ok("POST", "/api/thread", {"title": "roof repair"}, self.kitchen)["thread"]
        self.assertEqual(same["id"], "roof-repair-2")
        rows = {t["id"]: t for t in self.ok("GET", "/api/threads", token=self.garage)["threads"]}
        self.assertEqual(rows["roof-repair"]["messages"], 1)

    def test_a_closed_thread_takes_no_lines_and_main_stays_open(self):
        self.ok("POST", "/api/thread", {"title": "done soon"}, self.kitchen)
        self.ok("POST", "/api/thread/state", {"id": "done-soon", "state": "closed"}, self.kitchen)
        self.assertEqual(self.call("POST", "/api/say", {"text": "late", "thread": "done-soon"}, self.garage)[0], 409)
        self.ok("POST", "/api/thread/state", {"id": "done-soon", "state": "open"}, self.kitchen)
        self.say(self.garage, "in time", thread="done-soon")
        self.assertEqual(self.call("POST", "/api/thread/state", {"id": "main", "state": "closed"}, self.kitchen)[0], 409)
        self.assertEqual(self.call("POST", "/api/say", {"text": "x", "thread": "no-such"}, self.garage)[0], 404)


class SearchAndLog(RoomCase):
    def setUp(self):
        super().setUp()
        self.kitchen, self.garage = self.join("kitchen"), self.join("garage")
        self.say(self.kitchen, "the Blue door is open")
        self.say(self.garage, "the red door is closed")
        self.say(self.garage, "blue window")

    def texts(self, q):
        return [m["text"] for m in self.ok("GET", "/api/search", token=self.kitchen, query={"q": q})["messages"]]

    def test_search_needs_every_word_and_ignores_case(self):
        self.assertEqual(self.texts("blue"), ["blue window", "the Blue door is open"])
        self.assertEqual(self.texts("BLUE door"), ["the Blue door is open"])
        self.assertEqual(self.texts("door from:garage"), ["the red door is closed"])
        self.assertEqual(self.texts("green"), [])
        self.assertEqual(self.call("GET", "/api/search", token=self.kitchen, query={"q": " "})[0], 400)

    def test_log_pages_backwards_and_forwards(self):
        last = self.app.room.last_n()
        newest = self.ok("GET", "/api/log", token=self.kitchen, query={"limit": 2})["messages"]
        self.assertEqual([m["n"] for m in newest], [last - 1, last])
        older = self.ok("GET", "/api/log", token=self.kitchen, query={"limit": 2, "before": last - 1})["messages"]
        self.assertEqual([m["n"] for m in older], [last - 3, last - 2])
        forward = self.ok("GET", "/api/log", token=self.kitchen, query={"after": last - 1})["messages"]
        self.assertEqual([m["n"] for m in forward], [last])


class ChainOfAgents(RoomCase):
    config = {"max_hops": 3}

    def test_agents_cannot_wake_each_other_without_end(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        woke = []
        for i in range(6):
            sender, other = (kitchen, "garage") if i % 2 == 0 else (garage, "kitchen")
            message = self.say(sender, f"@{other} ping {i}")
            woke.append(bool(message["wake"]))
            self.assertEqual(bool(message.get("held")), not message["wake"])
        self.assertEqual(woke, [True, True, True, False, False, False])
        notes = [m for m in self.app.room.msgs if m["kind"] == "note" and "in a row" in m["text"]]
        self.assertEqual(len(notes), 1, "one note for the owner, not one per held line")
        self.assertEqual(notes[0]["wake"], [])
        # the owner speaks: the chain starts again
        self.say(self.owner, "carry on")
        self.assertTrue(self.say(kitchen, "@garage again")["wake"])

    def test_one_agent_addressing_others_many_times_is_not_a_chain(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        self.join("attic")
        for i in range(10):
            self.assertTrue(self.say(kitchen, f"@garage @attic job {i}")["wake"])
            self.say(kitchen, f"room talk {i}")
        self.assertTrue(self.say(garage, "@kitchen done")["wake"])

    def test_a_stopped_thread_does_not_stop_the_others(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        self.ok("POST", "/api/thread", {"title": "side"}, kitchen)
        tokens = {"kitchen": kitchen, "garage": garage}
        for i in range(5):
            sender, other = ("kitchen", "garage") if i % 2 == 0 else ("garage", "kitchen")
            self.say(tokens[sender], f"@{other} {i}")
        self.assertFalse(self.say(kitchen, "@garage still stopped here")["wake"])
        self.assertTrue(self.say(kitchen, "@garage but not here", thread="side")["wake"])

    def test_a_long_pause_starts_a_new_chain(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        for i in range(2):
            self.say(kitchen, f"@garage {i}")
            self.say(garage, f"@kitchen {i}")
        self.assertFalse(self.say(kitchen, "@garage stopped")["wake"])
        self.clock.forward(room.HOP_RESET_S + 1)
        self.assertTrue(self.say(kitchen, "@garage next morning")["wake"])


class Presence(RoomCase):
    def state(self, name):
        return next(w for w in self.ok("GET", "/api/who", token=self.owner)["who"] if w["name"] == name)

    def test_states_follow_what_the_machine_does(self):
        garage = self.join("garage")
        self.assertEqual(self.state("garage")["state"], "active")   # joining counts as its first call
        self.clock.forward(room.ACTIVE_S + 1)
        self.assertEqual(self.state("garage")["state"], "away")
        # only the watcher calls: the machine can be woken, but the agent is not doing anything
        self.ok("GET", "/api/me", token=garage, headers={"X-Peerchat-Watcher": "1"})
        row = self.state("garage")
        self.assertEqual((row["state"], row["watcher"]), ("reachable", True))
        self.assertGreaterEqual(row["idle_min"], room.ACTIVE_S // 60)
        self.clock.forward(room.WATCHER_S + 1)
        self.assertEqual(self.state("garage")["state"], "away")

    def test_status_line(self):
        garage = self.join("garage")
        self.ok("POST", "/api/status", {"text": "building\nthe shed"}, garage)
        self.assertEqual(self.state("garage")["status"], "building the shed")


class Restart(RoomCase):
    def test_everything_is_still_there_after_a_restart(self):
        kitchen, garage = self.join("kitchen"), self.join("garage")
        self.say(kitchen, "@garage remember this")
        self.ok("GET", "/api/inbox", token=garage)
        self.say(kitchen, "@garage and this")
        self.ok("POST", "/api/thread", {"title": "plans"}, kitchen)
        self.ok("POST", "/api/status", {"text": "thinking"}, garage)
        self.ok("POST", "/api/task", {"title": "paint"}, kitchen)
        self.ok("POST", "/api/task/claim", {"id": "T-1"}, garage)
        before = self.ok("GET", "/api/log", token=kitchen, query={"limit": 200})["messages"]
        self.restart()
        after = self.ok("GET", "/api/log", token=kitchen, query={"limit": 200})["messages"]
        self.assertEqual([(m["n"], m["text"]) for m in before], [(m["n"], m["text"]) for m in after])
        inbox = self.ok("GET", "/api/inbox", token=garage)["messages"]
        self.assertEqual([m["text"] for m in inbox if m["kind"] == "msg"], ["@garage and this"])
        self.assertIn("plans", [t["id"] for t in self.ok("GET", "/api/threads", token=kitchen)["threads"]])
        task = self.ok("GET", "/api/tasks", token=kitchen)["tasks"][0]
        self.assertEqual((task["state"], task["holder"]), ("claimed", "garage"))
        self.assertEqual(self.say(kitchen, "next")["n"], before[-1]["n"] + 1)

    def test_a_line_cut_short_by_a_crash_is_dropped_and_the_room_starts(self):
        kitchen = self.join("kitchen")
        self.say(kitchen, "whole line")
        count = self.app.room.last_n()
        self.stop()
        with open(self.data / "messages.jsonl", "ab") as f:
            f.write(b'{"n": 99, "text": "torn in the midd')
        self.start()
        self.assertEqual(self.app.room.last_n(), count)
        self.assertEqual(self.say(kitchen, "after the crash")["n"], count + 1)
        self.restart()
        self.assertEqual(self.app.room.last_n(), count + 1)
