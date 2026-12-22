#!/usr/bin/env python3
"""Install, show or remove the background services of peerChat for the current user.

    python3 service/install.py server  [--data DIR]          the room server      (peerchat)
    python3 service/install.py watcher [--home DIR]          this machine's watcher (peerchat-watch)
    options: --kind systemd|launchd|auto   --print   --remove   --replace   --no-start

Linux: a systemd *user* unit in ~/.config/systemd/user (no root needed).
macOS: a LaunchAgent in ~/Library/LaunchAgents.
An existing service file with other contents is never overwritten unless --replace is given.
"""
from __future__ import annotations

import argparse
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UNITS = {"server": "peerchat", "watcher": "peerchat-watch"}       # systemd unit names
LABELS = {"server": "local.peerchat.server", "watcher": "local.peerchat.watch"}   # launchd labels
TEXT = {"server": "peerChat room server", "watcher": "peerChat watcher (wakes this machine's agent)"}


def command(what: str, args) -> list:
    """The command the service runs."""
    if what == "server":
        line = [sys.executable, "-m", "peerchat", "serve"]
        if args.data:
            line += ["--data", str(Path(args.data).expanduser().resolve())]
        return line
    return [sys.executable, str(REPO / "peer.py"), "watch"]


def environment(what: str, args) -> dict:
    env = {"PYTHONUNBUFFERED": "1"}
    if what == "watcher":
        # The watcher starts the agent's command, which is found through the PATH of the shell that
        # ran the installer; a service's own PATH is much shorter.
        env["PATH"] = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        if args.home:
            env["PEERCHAT_HOME"] = str(Path(args.home).expanduser().resolve())
    return env


def systemd_plain(text: str) -> str:
    """A value systemd reads to the end of the line; only its % specifiers need escaping."""
    if any(c in text for c in '\n\r"') or "\\" in text:
        raise SystemExit(f"this path cannot be written into a systemd unit: {text!r}")
    return text.replace("%", "%%")


def systemd_quote(text: str, exec_line: bool = False) -> str:
    """One word of an ExecStart or Environment line. Only ExecStart expands $, so only there it
    is doubled."""
    text = systemd_plain(text)
    if exec_line:
        text = text.replace("$", "$$")
    return f'"{text}"' if any(c in text for c in " \t';") else text


def systemd_unit(what: str, args) -> str:
    env = "".join(f"Environment={systemd_quote(k + '=' + v)}\n" for k, v in environment(what, args).items())
    return (f"[Unit]\nDescription={TEXT[what]}\nAfter=network-online.target\nWants=network-online.target\n\n"
            f"[Service]\nExecStart={' '.join(systemd_quote(a, True) for a in command(what, args))}\n"
            f"WorkingDirectory={systemd_plain(str(REPO))}\n{env}"
            f"Restart=on-failure\nRestartSec={5 if what == 'server' else 30}\n\n"
            f"[Install]\nWantedBy=default.target\n")


def launchd_plist(what: str, args) -> bytes:
    logs = Path.home() / "Library" / "Logs"
    return plistlib.dumps({
        "Label": LABELS[what], "ProgramArguments": command(what, args), "WorkingDirectory": str(REPO),
        "EnvironmentVariables": environment(what, args), "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 5 if what == "server" else 30,
        "StandardOutPath": str(logs / f"{UNITS[what]}.log"), "StandardErrorPath": str(logs / f"{UNITS[what]}.log"),
    })


def run(argv: list, quiet: bool = False) -> int:
    done = subprocess.run(argv, capture_output=True, text=True)
    if done.returncode and not quiet:
        print(f"  {' '.join(argv)}: {(done.stderr or done.stdout).strip()}", file=sys.stderr)
    return done.returncode


def write(path: Path, content: bytes, replace: bool) -> bool:
    """Write the service file. False when an existing file with other contents was left alone."""
    if path.exists() and path.read_bytes() != content and not replace:
        print(f"{path} exists with other contents; left unchanged (--replace overwrites it)", file=sys.stderr)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("what", choices=("server", "watcher"))
    parser.add_argument("--kind", choices=("systemd", "launchd", "auto"), default="auto")
    parser.add_argument("--data", help="server: its data folder (default ~/.peerchat/server)")
    parser.add_argument("--home", help="watcher: the client's folder (default ~/.peerchat)")
    parser.add_argument("--print", action="store_true", help="print the service file and change nothing")
    parser.add_argument("--remove", action="store_true", help="stop the service and delete its file")
    parser.add_argument("--replace", action="store_true", help="overwrite an existing, different service file")
    parser.add_argument("--no-start", action="store_true", help="write the file but do not start the service")
    args = parser.parse_args()
    kind = args.kind
    if kind == "auto" and os.environ.get("PEERCHAT_SERVICE_KIND") in ("systemd", "launchd"):
        kind = os.environ["PEERCHAT_SERVICE_KIND"]   # for the tests, which bring a stand-in service manager
    if kind == "auto":
        if platform.system() == "Darwin":
            kind = "launchd"
        elif shutil.which("systemctl") and run(["systemctl", "--user", "show-environment"], quiet=True) == 0:
            kind = "systemd"
        else:
            print("no systemd user session and no launchd here: run the command yourself, for example in tmux:\n  "
                  + " ".join(command(args.what, args)), file=sys.stderr)
            return 3
    unit, label = UNITS[args.what], LABELS[args.what]
    if kind == "systemd":
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path, content = base / "systemd" / "user" / f"{unit}.service", systemd_unit(args.what, args).encode()
    else:
        path, content = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist", launchd_plist(args.what, args)
    if args.print:
        sys.stdout.write(f"# {path}\n" + content.decode())
        return 0
    domain = f"gui/{os.getuid()}"
    if args.remove:
        if kind == "systemd":
            run(["systemctl", "--user", "disable", "--now", unit], quiet=True)
        else:
            run(["launchctl", "bootout", f"{domain}/{label}"], quiet=True)
        if path.exists():
            path.unlink()
            print(f"stopped the service and removed {path}")
        else:
            print(f"no service file {path}: nothing to remove. A server or watcher started by hand "
                  f"is not a service; stop it yourself.")
        if kind == "systemd":
            run(["systemctl", "--user", "daemon-reload"], quiet=True)
        return 0
    if not write(path, content, args.replace):
        return 4
    print(f"wrote {path}")
    if args.no_start:
        return 0
    if kind == "systemd":
        failed = run(["systemctl", "--user", "daemon-reload"]) or run(["systemctl", "--user", "enable", unit]) \
            or run(["systemctl", "--user", "restart", unit])
        if not failed:
            print(f"started: systemctl --user status {unit}    log: journalctl --user -u {unit}")
            linger = subprocess.run(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"],
                                    capture_output=True, text=True).stdout.strip()
            if linger == "no":
                print("note: it stops when you log out. To keep it running: sudo loginctl enable-linger $USER")
    else:
        (Path.home() / "Library" / "Logs").mkdir(parents=True, exist_ok=True)
        run(["launchctl", "bootout", f"{domain}/{label}"], quiet=True)   # replace a loaded older copy
        failed = run(["launchctl", "bootstrap", domain, str(path)])
        if not failed:
            print(f"started: launchctl print {domain}/{label}    log: ~/Library/Logs/{unit}.log")
    return 5 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
