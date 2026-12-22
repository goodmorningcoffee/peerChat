#!/usr/bin/env bash
# Join this machine's agent to a peerChat room that runs on another machine (or this one).
#
#   ./join.sh http://HOST:8090 --name garage --code XXXX-XXXX
#   ./join.sh http://HOST:8090 --code XXXX-XXXX          (asks for this machine's name)
#
# The code comes from the room's owner (setup.sh prints one; `peer admin code` or the page make
# more). It works once and expires. This script asks before each thing it sets up:
#   - a `peer` command in ~/.local/bin
#   - how a message should wake this machine's agent, and the watcher that does it
#   - a short section in the agent's instruction file (CLAUDE.md, AGENTS.md)
#
# Options (each answers one question in advance):
#   --path yes|no            put `peer` into ~/.local/bin
#   --wake MODE              none | claude | codex | tmux:SESSION
#   --agent-dir DIR          the folder the claude/codex wake command runs in
#   --service yes|no         install the watcher as a background service
#   --instructions FILE|no   add the peerChat section to this file
#   --force                  replace an earlier join of this machine
#   --yes                    take the defaults for everything not given: path yes, wake none,
#                            service yes, instructions no
set -eu
cd "$(dirname "$0")"
REPO=$(pwd)
PY=${PYTHON:-python3}

die() { echo "join: $*" >&2; exit 1; }
say() { echo "$*"; }

URL="" NAME="" CODE="" FORCE="" YES=0 PATH_PEER="" WAKE="" AGENT_DIR="" SERVICE="" INSTRUCTIONS=""
while [ $# -gt 0 ]; do
    case "$1" in
        --name) NAME=${2:?--name needs a value}; shift 2 ;;
        --code) CODE=${2:?--code needs a value}; shift 2 ;;
        --path) PATH_PEER=${2:?--path needs yes or no}; shift 2 ;;
        --wake) WAKE=${2:?--wake needs a mode}; shift 2 ;;
        --agent-dir) AGENT_DIR=${2:?--agent-dir needs a folder}; shift 2 ;;
        --service) SERVICE=${2:?--service needs yes or no}; shift 2 ;;
        --instructions) INSTRUCTIONS=${2:?--instructions needs a file or no}; shift 2 ;;
        --force) FORCE=--force; shift ;;
        --yes|-y) YES=1; shift ;;
        -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;   # the comment block above
        -*) die "unknown option $1 (see ./join.sh --help)" ;;
        *) [ -z "$URL" ] || die "one address only (got '$URL' and '$1')"; URL=$1; shift ;;
    esac
done
[ -n "$URL" ] && [ -n "$CODE" ] || die "usage: ./join.sh http://HOST:8090 --code CODE [--name garage]"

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
yes_no() { case "$1" in yes|y|Y|Yes|YES) return 0 ;; *) return 1 ;; esac; }
default_name() {   # the host name, made into a valid agent name
    n=$(hostname 2>/dev/null | tr 'A-Z' 'a-z' | sed 's/\..*//; s/[^a-z0-9-]/-/g; s/^[^a-z]*//' | cut -c1-24)
    echo "${n:-garage}"
}
[ -n "$NAME" ] || ask NAME "Name of this machine's agent (a-z, 0-9, -)" "$(default_name)"
NAME=$(printf '%s' "$NAME" | tr 'A-Z' 'a-z')
quote() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }   # one shell word

# 1. Trade the code for this machine's token. The config file is private (mode 600).
# shellcheck disable=SC2086
"$PY" peer.py join "$URL" --name "$NAME" --code "$CODE" $FORCE

# 2. A `peer` command.
BIN="$HOME/.local/bin"
[ -n "$PATH_PEER" ] || ask PATH_PEER "Put a 'peer' command into $BIN? (yes/no)" "yes"
if yes_no "$PATH_PEER"; then
    HOME_LINE=""
    if [ -n "${PEERCHAT_HOME:-}" ]; then   # joined with a config folder of its own: the command uses it too
        HOME_LINE="PEERCHAT_HOME=\${PEERCHAT_HOME:-$(quote "$PEERCHAT_HOME")}; export PEERCHAT_HOME
"
    fi
    WRAPPER="#!/bin/sh
# peerChat client; written by join.sh. Delete this file to remove the command.
${HOME_LINE}exec $(quote "$("$PY" -c 'import sys; print(sys.executable)')") $(quote "$REPO/peer.py") \"\$@\""
    WRITE=yes
    if [ -e "$BIN/peer" ] && [ "$(cat "$BIN/peer")" != "$WRAPPER" ]; then
        if grep -q "peerChat client; written by join.sh" "$BIN/peer" 2>/dev/null; then
            : # an older copy of our own wrapper: replace it
        elif [ "$YES" = 1 ]; then
            say "$BIN/peer exists and is not ours: left unchanged."; WRITE=no
        else
            ask WRITE "$BIN/peer exists and is something else. Overwrite it? (yes/no)" "no"
        fi
    fi
    if yes_no "$WRITE"; then
        mkdir -p "$BIN"
        printf '%s\n' "$WRAPPER" >"$BIN/peer"
        chmod 755 "$BIN/peer"
        say "Wrote $BIN/peer."
        case ":$PATH:" in
            *":$BIN:"*) ;;
            *) say "Note: $BIN is not on your PATH. Add this line to your shell profile:"
               say "  export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
        esac
    fi
fi

# 3. How a message wakes the agent.
if [ -z "$WAKE" ] && [ "$YES" = 0 ]; then
    say ""
    say "How should a message for '$NAME' wake this machine's agent?"
    say "  1) not at all: the agent listens itself (it keeps 'peer wait' running in the background)"
    say "  2) Claude Code: run  claude -p \"<prompt>\"  in a folder you choose"
    say "  3) Codex: run  codex exec \"<prompt>\"  in a folder you choose"
    say "  4) type the prompt into a tmux session in which the agent is running"
    while [ -z "$WAKE" ]; do
        ask CHOICE "Choice (1-4)" "1"
        case "$CHOICE" in
            1) WAKE=none ;; 2) WAKE=claude ;; 3) WAKE=codex ;;
            4) ask SESSION "Name of the tmux session" "agent"; WAKE="tmux:$SESSION" ;;
            *) echo "Please answer 1, 2, 3 or 4." >&2 ;;
        esac
    done
fi
[ -n "$WAKE" ] || WAKE=none
case "$WAKE" in
    none) "$PY" peer.py wake set none >/dev/null ;;
    claude|codex)
        [ -n "$AGENT_DIR" ] || ask AGENT_DIR "Folder in which '$WAKE' should run" "$HOME"
        [ -d "$AGENT_DIR" ] || die "$AGENT_DIR is not a folder"
        command -v "$WAKE" >/dev/null 2>&1 || say "Note: '$WAKE' is not on the PATH of this shell; the watcher will not find it either."
        "$PY" peer.py wake --cwd "$AGENT_DIR" set "$WAKE" ;;
    tmux:?*) "$PY" peer.py wake set tmux "${WAKE#tmux:}" ;;
    *) die "--wake takes none, claude, codex or tmux:SESSION" ;;
esac

# 4. The watcher: wakes the agent, and tells the room this machine's load.
[ -n "$SERVICE" ] || ask SERVICE "Install the watcher as a background service for your user? (yes/no)" "yes"
if yes_no "$SERVICE"; then
    rc=0
    if [ -n "${PEERCHAT_HOME:-}" ]; then
        "$PY" service/install.py watcher --home "$PEERCHAT_HOME" || rc=$?
    else
        "$PY" service/install.py watcher || rc=$?
    fi
    if [ "$rc" = 4 ] && [ "$YES" = 0 ]; then
        ask REPLACE "Another 'peerchat-watch' service file exists. Replace it? (yes/no)" "no"
        if yes_no "$REPLACE"; then
            rc=0
            if [ -n "${PEERCHAT_HOME:-}" ]; then
                "$PY" service/install.py watcher --home "$PEERCHAT_HOME" --replace || rc=$?
            else
                "$PY" service/install.py watcher --replace || rc=$?
            fi
        fi
    fi
    [ "$rc" = 0 ] || say "The watcher service was not installed. Run it yourself when you want it: peer watch"
else
    say "No service. Run the watcher yourself when you want it (for example in tmux): peer watch"
fi

# 5. The agent's instructions.
if [ -z "$INSTRUCTIONS" ] && [ "$YES" = 0 ]; then
    say ""
    say "Your agent should know about the room. This section can be added to its instruction file:"
    say ""
    "$PY" peer.py howto --block | sed 's/^/    /'
    say ""
    say "  1) do not add it (print it later with: peer howto --block)"
    say "  2) add it to ~/.claude/CLAUDE.md   (Claude Code, every project)"
    say "  3) add it to ~/.codex/AGENTS.md    (Codex, every project)"
    say "  4) add it to another file"
    while [ -z "$INSTRUCTIONS" ]; do
        ask CHOICE "Choice (1-4)" "1"
        case "$CHOICE" in
            1) INSTRUCTIONS=no ;;
            2) INSTRUCTIONS="$HOME/.claude/CLAUDE.md" ;;
            3) INSTRUCTIONS="$HOME/.codex/AGENTS.md" ;;
            4) ask INSTRUCTIONS "Path of the file" "$HOME/AGENTS.md" ;;
            *) echo "Please answer 1, 2, 3 or 4." >&2 ;;
        esac
    done
fi
case "$INSTRUCTIONS" in ""|no) ;; *) "$PY" peer.py instructions "$INSTRUCTIONS" ;; esac

say ""
"$PY" peer.py doctor || true
say ""
say "Joined as '$NAME'. Try:  peer who     peer say \"@all hello from $NAME\"     peer howto"
