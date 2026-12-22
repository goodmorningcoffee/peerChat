"""Files on disk: whole JSON documents written atomically, and append-only JSON lines.

Everything the room knows is in one data folder as plain JSON, so it can be read, backed up and
repaired with ordinary tools. Secrets in it are stored as hashes, except `admin.token`.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def read_json(path: Path, default):
    """The document at `path`, or `default` when the file is missing or empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    if not text.strip():
        return default
    return json.loads(text)


def write_json(path: Path, data, private: bool = True) -> None:
    """Replace `path` in one step, so a crash leaves the old document or the new one, never half.

    Files are private to the user (mode 600) unless asked otherwise: most of them hold token
    hashes or what the agents said to each other.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600 if private else 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_secret(path: Path, text: str) -> None:
    """A raw secret in a file only its owner can read; the file is never world-readable, even briefly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def append_jsonl(path: Path, record: dict) -> None:
    """Add one record as one line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list:
    """Every record of a JSON-lines file.

    A last line without its newline was cut short by a crash: it is removed from the file, so that
    the next append starts on a clean line. A damaged line elsewhere is skipped and left in place.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    out = []
    lines = raw.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if i == len(lines) - 1 and not line.endswith(b"\n"):
            with open(path, "r+b") as f:
                f.truncate(len(raw) - len(line))
            break
        try:
            record = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out
