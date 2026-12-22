"""Helpers shared by the server modules: errors, the clock, text cleaning, argument checks."""
from __future__ import annotations

import re
import time

# Agent and thread names: lower case, start with a letter, at most 24 characters.
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
# Names that mean something to the room itself and so cannot be an agent's.
# Words that mean something else in the room, and "name", which is what a pasted example
# line ("--name NAME") would otherwise turn a machine into.
RESERVED = frozenset(("owner", "room", "all", "me", "everyone", "admin", "none", "main", "name"))
OWNER = "owner"   # the person at the web page (or holding the admin token)
ROOM = "room"     # author of the server's own lines: timed prompts and notes

TEXT_MAX = 16000        # characters in one message
LINE_MAX = 300          # characters in a title, a status line, a reason

_CONTROL = {c: None for c in range(32) if chr(c) not in "\n\t"}
_CONTROL[127] = None

# Tests replace this to move time; everything on the server asks now() instead of time.time().
clock = time.time


def now() -> float:
    return clock()


class Fail(Exception):
    """An error caused by the request. It becomes an HTTP answer with this status and message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def clean(value, top: int = TEXT_MAX, what: str = "text") -> str:
    """Text as it is stored: a string without control characters, trimmed, at most `top` long."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Fail(400, f"{what}: must be text")
    text = value.replace("\r\n", "\n").replace("\r", "\n").translate(_CONTROL).strip()
    if len(text) > top:
        raise Fail(413, f"{what}: at most {top} characters (got {len(text)})")
    return text


def one_line(value, top: int = LINE_MAX, what: str = "text") -> str:
    """Like clean(), on one line."""
    return " ".join(clean(value, top * 4, what).split())[:top]


def check_name(value, what: str = "name") -> str:
    """A valid, non-reserved name, lower-cased."""
    name = value.strip().lower() if isinstance(value, str) else ""
    if not NAME.fullmatch(name):
        raise Fail(400, f"{what}: use a-z, 0-9 and '-', start with a letter, at most 24 characters")
    if name in RESERVED:
        raise Fail(400, f"{what}: '{name}' is reserved")
    return name


def name_list(value, what: str = "names") -> list:
    """A list of names from a list or a comma-separated text; no checks beyond the shape."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise Fail(400, f"{what}: a list of names, or one text with commas")
    out = []
    for x in value:
        x = x.strip().lstrip("@").lower()
        if x and x not in out:
            out.append(x)
    return out


def whole(value, what: str, low: int, high: int, default=None):
    """An integer within [low, high]; `default` when the value is missing."""
    if value is None or value == "":
        if default is None:
            raise Fail(400, f"{what}: missing")
        return default
    try:
        if isinstance(value, bool):
            raise ValueError
        number = int(value)
    except (TypeError, ValueError):
        raise Fail(400, f"{what}: a whole number") from None
    if not low <= number <= high:
        raise Fail(400, f"{what}: between {low} and {high}")
    return number


def truthy(value) -> bool:
    """A flag from JSON or a query string."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def stamp(t=None) -> str:
    """UTC time as text, for people: 2025-01-31 14:05:09Z."""
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(now() if t is None else t))


def day(t=None) -> str:
    """The UTC day, used by the daily budget of timed prompts."""
    return time.strftime("%Y-%m-%d", time.gmtime(now() if t is None else t))
