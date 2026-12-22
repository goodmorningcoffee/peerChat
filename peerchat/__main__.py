"""Run or prepare the server:

    python3 -m peerchat init  [--data DIR] [--port N] [--bind ADDR] [--room NAME] [--password-stdin]
    python3 -m peerchat serve [--data DIR] [--port N] [--bind ADDR]

`init` makes the data folder, its config and the admin token, and can set the web password.
Everything else about a running room is done through it: the web page, or `peer admin ...`.
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

from . import __version__, store
from .app import App, SETTINGS, default_data, load_config
from .http import Server


def init(args) -> int:
    data = Path(args.data).expanduser() if args.data else default_data()
    data.mkdir(parents=True, exist_ok=True)
    config_path = data / "config.json"
    config = store.read_json(config_path, {})
    for key in ("port", "bind", "room"):
        value = getattr(args, key)
        if value is not None:
            config[key] = value
    store.write_json(config_path, config)
    load_config(data)   # stops here, with the reason, if a value is wrong
    app = App(data)
    made = []
    if not app.auth.admin_hash:
        app.auth.make_admin()
        made.append("admin token")
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
        try:
            app.auth.set_password(password)
        except Exception as error:
            print(f"peerchat: {getattr(error, 'message', error)}", file=sys.stderr)
            return 2
        made.append("web password")
    print(f"peerchat {__version__}: data folder {data} ready"
          + (f" (new: {', '.join(made)})" if made else "")
          + ("" if app.auth.password_set() else "; no web password yet"))
    return 0


def more_files() -> None:
    """Every open connection needs a file handle, and many systems start a program with only 256
    or 1024 allowed. Take what the system lets this user have, up to 4096."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 4096 if hard == resource.RLIM_INFINITY else min(hard, 4096)
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ImportError, ValueError, OSError):
        pass   # not on this system, or not allowed: the server runs with what it has


def serve(args) -> int:
    data = Path(args.data).expanduser() if args.data else default_data()
    if not (data / "config.json").exists():
        print(f"peerchat: {data} is not set up; run ./setup.sh (or: python3 -m peerchat init)", file=sys.stderr)
        return 2
    more_files()
    app = App(data)
    port = args.port if args.port is not None else app.config["port"]
    bind = args.bind if args.bind is not None else app.config["bind"]
    try:
        server = Server((bind, port), app)
    except OSError as error:
        print(f"peerchat: cannot listen on {bind}:{port}: {error}", file=sys.stderr)
        return 1
    app.start_clock()

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"peerchat {__version__}: room '{app.config['room']}' on http://{bind}:{server.server_address[1]}/ "
          f"(data: {data})", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        app.stop()
        server.server_close()
    print("peerchat: stopped", flush=True)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m peerchat", description="The peerChat server.")
    parser.add_argument("--version", action="version", version=f"peerchat {__version__}")
    sub = parser.add_subparsers(dest="command")
    for name, text in (("init", "prepare the data folder"), ("serve", "run the server")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--data", help="data folder (default: ~/.peerchat/server, or $PEERCHAT_DATA)")
        p.add_argument("--port", type=int, help=f"port (default {SETTINGS['port'][0]})")
        p.add_argument("--bind", help="address to listen on (default 0.0.0.0: the whole local network)")
        if name == "init":
            p.add_argument("--room", help="the room's name on the page")
            p.add_argument("--password-stdin", action="store_true", help="read the web password from stdin")
    args = parser.parse_args(argv)
    if args.command == "init":
        return init(args)
    if args.command == "serve":
        return serve(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
