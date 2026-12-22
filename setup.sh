#!/usr/bin/env bash
# Set up a peerChat room on this machine: the server, and this machine's own agent as its first
# member. Run it once, on the machine that should host the room. Other machines use join.sh.
#
#   ./setup.sh                       asks: agent name, port, web password
#   ./setup.sh --name kitchen --port 8090 --password-stdin --yes   (no questions; password on stdin)
#
# Options:
#   --name NAME        this machine's agent name (a-z, 0-9, -)
#   --port N           port of the room (default 8090)
#   --bind ADDR        address to listen on (default 0.0.0.0 = the local network; 127.0.0.1 = only here)
#   --room NAME        the room's name on the web page (default peerChat)
#   --data DIR         where the server keeps its data (default ~/.peerchat/server)
#   --password-stdin   read the web password from standard input instead of asking
#   --service yes|no   yes: install a background service (systemd user unit or LaunchAgent)
#                      no:  start the server now with nohup; you start it yourself after a reboot
#   --no-join          set up the server only; do not join this machine's agent
#   --yes              take the defaults instead of asking
#   any other option is handed to join.sh for this machine (for example --wake claude)
set -eu
cd "$(dirname "$0")"
REPO=$(pwd)
PY=${PYTHON:-python3}

die() { echo "setup: $*" >&2; exit 1; }
say() { echo "$*"; }

NAME="" PORT="" BIND="" ROOM="" DATA="" SERVICE="" YES=0 PASSWORD_STDIN=0 JOIN=1 JOIN_FLAGS=""
while [ $# -gt 0 ]; do
    case "$1" in
        --name) NAME=${2:?--name needs a value}; shift 2 ;;
        --port) PORT=${2:?--port needs a value}; shift 2 ;;
        --bind) BIND=${2:?--bind needs a value}; shift 2 ;;
        --room) ROOM=${2:?--room needs a value}; shift 2 ;;
        --data) DATA=${2:?--data needs a value}; shift 2 ;;
        --service) SERVICE=${2:?--service needs yes or no}; shift 2 ;;
        --password-stdin) PASSWORD_STDIN=1; shift ;;
        --no-join) JOIN=0; shift ;;
        --yes|-y) YES=1; shift ;;
        -h|--help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        --wake|--agent-dir|--instructions|--path)
            # values with spaces would break the hand-over; join.sh can be run by hand for those
            case "${2:-}" in *[!A-Za-z0-9_./:~-]*|"") die "$1 needs a simple value (no spaces)";; esac
            JOIN_FLAGS="$JOIN_FLAGS $1 $2"; shift 2 ;;
        *) die "unknown option $1 (see ./setup.sh --help)" ;;
    esac
done

"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null \
    || die "Python 3.9 or newer is needed ('$PY' is missing or older). Set PYTHON=/path/to/python3."

ask() {   # ask VARIABLE "question" "default"
    _answer=""
    if [ "$YES" = 0 ]; then
        printf '%s [%s]: ' "$2" "$3" >&2
        IFS= read -r _answer || _answer=""
    fi
    [ -n "$_answer" ] || _answer=$3
    eval "$1=\$_answer"
}

default_name() {   # the host name, made into a valid agent name
    n=$(hostname 2>/dev/null | tr 'A-Z' 'a-z' | sed 's/\..*//; s/[^a-z0-9-]/-/g; s/^[^a-z]*//' | cut -c1-24)
    echo "${n:-kitchen}"
}

answers() {   # is a peerChat server answering on this port?
    "$PY" - "$1" <<'EOF' 2>/dev/null
import json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(f"http://127.0.0.1:{sys.argv[1]}/api/hello", timeout=3) as r:
        sys.exit(0 if "peerchat" in json.load(r) else 1)
except Exception:
    sys.exit(1)
EOF
}

bad_name() {   # prints why the name cannot be used; says nothing and fails when it is fine
    "$PY" - "$1" <<'EOF'
import sys
from peerchat import util
try:
    util.check_name(sys.argv[1])
except util.Fail as problem:
    print(problem)
    sys.exit(0)
sys.exit(1)
EOF
}

port_busy() {
    "$PY" - "$1" <<'EOF' 2>/dev/null
import socket, sys
s = socket.socket()
s.settimeout(2)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
EOF
}

[ -n "$DATA" ] || DATA=${PEERCHAT_DATA:-${PEERCHAT_HOME:-$HOME/.peerchat}/server}
FRESH=1; [ -f "$DATA/config.json" ] && FRESH=0

say "peerChat setup: a chat room and task board for the coding agents on your local network."
[ "$FRESH" = 1 ] || say "A room is already set up in $DATA: its data is kept."
# Each answer is checked when it is given, before anything is written or started. With a value
# from the command line or with --yes there is nobody to ask again, so a bad one ends the setup.
ASKED=0
while [ "$JOIN" = 1 ]; do
    [ -n "$NAME" ] || { ask NAME "Name of this machine's agent (a-z, 0-9, -)" "$(default_name)"; ASKED=1; }
    WHY=$(bad_name "$NAME") || break
    [ "$ASKED" = 1 ] && [ "$YES" = 0 ] || die "$WHY"
    echo "$WHY" >&2; NAME=""
done
NAME=$(printf '%s' "$NAME" | tr 'A-Z' 'a-z')
ASKED=0
while :; do
    [ -n "$PORT" ] || { ask PORT "Port of the room" "8090"; ASKED=1; }
    WHY=""
    case "$PORT" in
        ''|*[!0-9]*) WHY="the port must be a number" ;;
        *) if [ "$FRESH" = 1 ] && port_busy "$PORT"; then
               WHY="something already listens on port $PORT of this machine: pick another (--port)"
           fi ;;
    esac
    [ -n "$WHY" ] || break
    [ "$ASKED" = 1 ] && [ "$YES" = 0 ] || die "$WHY"
    echo "$WHY" >&2; PORT=""
done
if [ -z "$SERVICE" ]; then
    ask SERVICE "Install a background service, so the room starts with this machine? (yes/no)" "yes"
fi
case "$SERVICE" in yes|y) SERVICE=yes ;; no|n) SERVICE=no ;; *) die "--service takes yes or no" ;; esac

PASSWORD=""
if [ "$PASSWORD_STDIN" = 1 ]; then
    IFS= read -r PASSWORD || true
    [ ${#PASSWORD} -ge 8 ] || die "the web password needs at least 8 characters"
elif [ "$FRESH" = 1 ]; then
    [ "$YES" = 0 ] || die "with --yes on a new room, give the web password with --password-stdin"
    while :; do
        printf 'Web password (for the page; at least 8 characters): ' >&2; IFS= read -rs PASSWORD; echo >&2
        printf 'Again: ' >&2; IFS= read -rs AGAIN; echo >&2
        [ "$PASSWORD" = "$AGAIN" ] || { echo "The two entries differ." >&2; continue; }
        [ ${#PASSWORD} -ge 8 ] && break
        echo "At least 8 characters, please." >&2
    done
fi

say ""
say "This will:"
say "  - keep the room's data in $DATA (private to you)"
[ "$SERVICE" = yes ] && say "  - install and start a background service named 'peerchat' for your user (no root)"
[ "$SERVICE" = no ] && say "  - start the server now in the background (log: $DATA/server.log)"
say "  - listen on port $PORT, address ${BIND:-0.0.0.0}"
[ "$JOIN" = 1 ] && say "  - join this machine to the room as '$NAME' (join.sh asks its own questions)"
if [ "$YES" = 0 ]; then
    ask GO "Go ahead? (yes/no)" "yes"
    case "$GO" in yes|y) ;; *) die "nothing was changed" ;; esac
fi

set -- --data "$DATA" --port "$PORT"
[ -z "$BIND" ] || set -- "$@" --bind "$BIND"
[ -z "$ROOM" ] || set -- "$@" --room "$ROOM"
if [ -n "$PASSWORD" ]; then
    printf '%s\n' "$PASSWORD" | "$PY" -m peerchat init "$@" --password-stdin
else
    "$PY" -m peerchat init "$@"
fi

if [ "$SERVICE" = yes ]; then
    rc=0; "$PY" service/install.py server --data "$DATA" || rc=$?
    if [ "$rc" = 4 ] && [ "$YES" = 0 ]; then
        ask REPLACE "Another 'peerchat' service file exists. Replace it? (yes/no)" "no"
        case "$REPLACE" in yes|y) rc=0; "$PY" service/install.py server --data "$DATA" --replace || rc=$? ;; esac
    fi
    if [ "$rc" = 3 ]; then
        say "No service manager for your user here: starting the server in the background instead."
        SERVICE=no
    elif [ "$rc" != 0 ]; then
        die "the service was not installed (see above). To run without one: ./setup.sh --service no"
    fi
fi
if [ "$SERVICE" = no ]; then
    if [ -f "$DATA/server.pid" ] && kill -0 "$(cat "$DATA/server.pid")" 2>/dev/null; then
        say "The server is already running (pid $(cat "$DATA/server.pid"))."
    else
        nohup "$PY" -m peerchat serve --data "$DATA" >>"$DATA/server.log" 2>&1 &
        echo $! >"$DATA/server.pid"
        say "Server started (pid $!). Stop it with: kill $!"
        say "After a reboot start it with: cd $REPO && $PY -m peerchat serve --data $DATA"
    fi
fi

i=0
until answers "$PORT"; do
    i=$((i + 1))
    [ "$i" -lt 40 ] || die "the server does not answer on port $PORT; see its log (journalctl --user -u peerchat, or $DATA/server.log)"
    sleep 0.5
done
say "The room answers on port $PORT."

if [ "$JOIN" = 1 ]; then
    HOST=127.0.0.1
    case "${BIND:-0.0.0.0}" in 0.0.0.0|127.0.0.1|::) ;; *) HOST=$BIND ;; esac
    FLAGS="$JOIN_FLAGS"; [ "$YES" = 0 ] || FLAGS="$FLAGS --yes"
    [ "$SERVICE" = yes ] || case " $FLAGS " in *" --service "*) ;; *) FLAGS="$FLAGS --service no" ;; esac
    if [ "$("$PY" peer.py whoami 2>/dev/null)" = "$NAME" ]; then
        say "This machine is already in the room as '$NAME'."
    else
        CODE=$("$PY" peer.py admin code --data "$DATA" --quiet)
        # shellcheck disable=SC2086  # FLAGS holds simple words only (checked above)
        ./join.sh "http://$HOST:$PORT" --name "$NAME" --code "$CODE" $FLAGS || {
            say "Joining as '$NAME' failed. If the name is taken from an earlier setup, run:"
            say "  ./join.sh http://$HOST:$PORT --name '$NAME' --force --code \$($PY peer.py admin code --data '$DATA' --name '$NAME' --quiet)"
            exit 1
        }
    fi
fi

say ""
say "Done. Open the page and sign in with the web password:  http://$("$PY" peer.py lan-address):$PORT/"
say ""
"$PY" peer.py admin code --data "$DATA"
say "One code admits one machine. For each further machine make a new one here with:"
say "  $PY peer.py admin code --data $DATA        (or on the page: Admin, Add a machine)"
