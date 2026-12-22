"""Machine reports: load, memory, disk and a few facts each machine's watcher sends about once a
minute, so that people and agents can see which machine is busy before giving it more work.
"""
from __future__ import annotations

from . import store, util
from .util import Fail

# Field -> type. Unknown fields are refused, so a report cannot become a place to park data.
FIELDS = {
    "host": str, "os": str, "python": str, "cpus": int, "load1": float, "load5": float,
    "mem_used_pct": float, "mem_total_gb": float, "disk_free_gb": float, "disk_used_pct": float,
    "temp_c": float, "uptime_s": float, "wake": str, "exec": bool, "busy": str, "client": str,
}
TEXT_MAX = 120


class Machines:
    def __init__(self, app):
        self.app = app
        self.path = app.data / "machines.json"
        self.reports = store.read_json(self.path, {})   # {agent: report + ts}
        self._saved = 0.0

    def report(self, who: str, body: dict) -> dict:
        if not isinstance(body, dict):
            raise Fail(400, "a machine report is an object")
        out = {}
        for key, value in body.items():
            kind = FIELDS.get(key)
            if kind is None:
                raise Fail(400, f"machine report: unknown field '{key}' (known: {', '.join(sorted(FIELDS))})")
            if value is None:
                continue
            if kind is bool:
                if not isinstance(value, bool):
                    raise Fail(400, f"machine report: {key} is true or false")
                out[key] = value
            elif kind is str:
                out[key] = util.one_line(value, TEXT_MAX, key)
            else:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                    raise Fail(400, f"machine report: {key} is a number")
                out[key] = kind(round(value, 2)) if kind is float else int(value)
        out["ts"] = util.now()
        self.reports[who] = out
        if util.now() - self._saved > 60:   # the newest report is in memory; the disk copy may lag a minute
            self._saved = util.now()
            store.write_json(self.path, self.reports)
        return out

    def list(self) -> list:
        return [dict(r, name=n, age_s=round(util.now() - r["ts"])) for n, r in sorted(self.reports.items())]

    def forget(self, name: str) -> None:
        if self.reports.pop(name, None) is not None:
            store.write_json(self.path, self.reports)
