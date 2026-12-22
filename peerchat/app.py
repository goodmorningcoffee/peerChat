"""One room: its configuration, its one lock, and the parts that make it up."""
from __future__ import annotations

import os
import secrets
import threading
import time
from pathlib import Path

from . import store
from .auth import Auth
from .execs import Execs
from .files import Files
from .goals import Goals
from .loops import Loops
from .machines import Machines
from .room import Room
from .tasks import Tasks

DEFAULT_PORT = 8090
# Every setting, with its default and the range a config file may give it.
SETTINGS = {
    "room": ("peerChat", None),            # the name shown on the page
    "port": (DEFAULT_PORT, (1, 65535)),
    "bind": ("0.0.0.0", None),             # the address to listen on; 127.0.0.1 = this machine only
    "max_hops": (20, (0, 1000)),           # times agents may answer each other in a row; 0 = no limit
    "lease_minutes": (120, (1, 10080)),    # how long a task claim lasts without a renewal
    "daily_budget": (24, (0, 10000)),      # timed prompts per agent per day (first value; the owner changes it)
    "file_max_mb": (200, (1, 4096)),
    "code_minutes": (30, (1, 10080)),      # how long a join code works
    "max_agents": (50, (1, 500)),
}
LOOP_EVERY_S = 15   # how often the clock looks at the timed prompts


def default_data() -> Path:
    """Where the server keeps its data unless told otherwise."""
    if os.environ.get("PEERCHAT_DATA"):
        return Path(os.environ["PEERCHAT_DATA"]).expanduser()
    home = Path(os.environ.get("PEERCHAT_HOME") or Path.home() / ".peerchat").expanduser()
    return home / "server"


def load_config(data: Path) -> dict:
    """config.json over the defaults. A wrong value stops the start with a message that names it."""
    given = store.read_json(data / "config.json", {})
    if not isinstance(given, dict):
        raise SystemExit(f"{data / 'config.json'}: must hold one JSON object")
    config = {}
    for key, (default, limits) in SETTINGS.items():
        value = given.get(key, default)
        if isinstance(default, int):
            if isinstance(value, bool) or not isinstance(value, int) or not limits[0] <= value <= limits[1]:
                raise SystemExit(f"config.json: {key} must be a whole number from {limits[0]} to {limits[1]}")
        elif not isinstance(value, str) or not value.strip() or len(value) > 100:
            raise SystemExit(f"config.json: {key} must be a short text")
        config[key] = value
    unknown = sorted(set(given) - set(SETTINGS))
    if unknown:
        raise SystemExit(f"config.json: unknown setting(s) {', '.join(unknown)}; known: {', '.join(SETTINGS)}")
    return config


class App:
    def __init__(self, data: Path):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        os.chmod(self.data, 0o700)   # tokens' hashes and every message live here
        self.config = load_config(self.data)
        # One lock for all state. Requests are short and a home network is small, so one lock is
        # fast enough, and it makes "only one agent gets the task" true by construction.
        self.cond = threading.Condition(threading.RLock())
        self.stopping = False
        # A new random id for every start. The admin client compares it with what the server it
        # reaches says, so that it never hands the admin token to something else on that port.
        self.instance = secrets.token_hex(8)
        self.auth = Auth(self)
        self.files = Files(self)
        self.machines = Machines(self)
        self.room = Room(self)
        self.tasks = Tasks(self)
        self.goals = Goals(self)
        self.loops = Loops(self)
        self.execs = Execs(self)
        self._clock = None

    def start_clock(self) -> None:
        """Send due timed prompts in the background."""
        def run():
            while not self.stopping:
                time.sleep(LOOP_EVERY_S)
                if self.stopping:
                    break
                try:
                    self.loops.round()
                except Exception as error:   # the clock must outlive one bad round
                    print(f"peerchat: timed prompts: {type(error).__name__}: {error}", flush=True)
        self._clock = threading.Thread(target=run, name="peerchat-clock", daemon=True)
        self._clock.start()

    def stop(self) -> None:
        """End every open wait and write what is only in memory."""
        with self.cond:
            self.stopping = True
            self.cond.notify_all()
            self.room.save_presence()
            store.write_json(self.machines.path, self.machines.reports)
        try:
            os.unlink(self.data / "server.json")
        except OSError:
            pass

    def announce(self, bind: str, port: int) -> None:
        """Write where this server really listens, for `peer admin` on the same machine."""
        store.write_json(self.data / "server.json", {"bind": bind, "port": port, "instance": self.instance,
                                                     "pid": os.getpid()})
