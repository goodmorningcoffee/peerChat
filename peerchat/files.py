"""File transfer: an agent or the owner uploads a file, a message carries it, anyone in the room
can fetch it. Files are stored under random ids and are always served as downloads, never as
pages, so an uploaded HTML file cannot run in the room's web page.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import tempfile

from . import store, util
from .util import Fail

CHUNK = 1 << 16
FILE_ID = re.compile(r"[0-9a-f]{16}")


def safe_name(name) -> str:
    """A file name without folders or odd characters; what the downloader will be offered."""
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w .()+@,=-]", "_", name).strip(" .")[:120]
    return name or "file"


class Files:
    def __init__(self, app):
        self.app = app
        self.dir = app.data / "files"
        self.path = app.data / "files.json"
        self.meta = store.read_json(self.path, {})   # {id: {id, name, size, sha256, by, ts}}

    def save(self) -> None:
        store.write_json(self.path, self.meta)

    def get(self, fid) -> dict:
        meta = self.meta.get(fid) if isinstance(fid, str) and FILE_ID.fullmatch(fid) else None
        if not meta:
            raise Fail(404, f"no file '{fid}'")
        return meta

    def brief(self, fid) -> dict:
        meta = self.get(fid)
        return {"id": meta["id"], "name": meta["name"], "size": meta["size"]}

    def blob(self, fid: str):
        return self.dir / self.get(fid)["id"]

    def list(self, limit: int = 100) -> list:
        return sorted(self.meta.values(), key=lambda m: m["ts"], reverse=True)[:limit]

    def receive(self, who: str, name, stream, length: int) -> dict:
        """Read exactly `length` bytes of an upload into the store. The app's lock is NOT held while
        the bytes arrive, so a large upload does not stop the room."""
        top = self.app.config["file_max_mb"] << 20
        if length <= 0:
            raise Fail(400, "an upload needs a Content-Length above 0")
        if length > top:
            raise Fail(413, f"files are at most {self.app.config['file_max_mb']} MB here")
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        digest, left = hashlib.sha256(), length
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix="upload.", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as f:
                while left:
                    chunk = stream.read(min(CHUNK, left))
                    if not chunk:
                        raise Fail(400, "the upload ended early")
                    f.write(chunk)
                    digest.update(chunk)
                    left -= len(chunk)
            fid = secrets.token_hex(8)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.dir / fid)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        meta = {"id": fid, "name": safe_name(name), "size": length, "sha256": digest.hexdigest(),
                "by": who, "ts": util.now()}
        with self.app.cond:
            self.meta[fid] = meta
            self.save()
        return meta

    def delete(self, who: str, fid) -> dict:
        meta = self.get(fid)
        if who not in (util.OWNER, meta["by"]):
            raise Fail(403, f"only the owner or {meta['by']}, who sent it, may delete this file")
        try:
            os.unlink(self.dir / meta["id"])
        except FileNotFoundError:
            pass
        del self.meta[meta["id"]]
        self.save()
        return {"deleted": meta["id"]}
