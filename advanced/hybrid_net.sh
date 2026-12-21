#!/usr/bin/env bash
# The network of the yagna 0.18 nodes of a job: the hybrid net, with a
# ya-relay server of its own on 127.0.0.1. A 0.18 yagna without
# YA_NET_RELAY_HOST looks up the relay of the public Golem network (SRV record
# _net_relay_2._udp.dev.golem.network) and joins it, so every node of these
# tests takes its net settings from `node-env` below.
#
# Usage:
#   hybrid_net.sh start        start the relay server (downloaded once)
#   hybrid_net.sh stop         stop it
#   hybrid_net.sh node-env N   print the settings of node N (0, 1, ...) for
#                              its .env; each node on the machine needs its
#                              own N
#
# The relay server is release v0.7.0 of golemfactory/ya-relay, checked against
# its digest. YA_RELAY_SERVER_BIN names another ya-relay-server binary to run
# instead (for example one built from the ya-relay revision yagna pins).
# HYBRID_RELAY_PORT moves the relay off UDP port 7477. The binary, pid file
# and log of the relay are kept in golem/relay.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="$ROOT/golem/relay"
PID_FILE="$DIR/relay.pid"
LOG="$DIR/relay.log"

RELAY_TAG=v0.7.0
RELAY_SHA256=d9b3df59df8f6ae5d09479f25ce3f4d2a001a5a702381c53e7d60c54d9583914
RELAY_URL="https://github.com/golemfactory/ya-relay/releases/download/$RELAY_TAG/ya-relay-server"
RELAY_PORT="${HYBRID_RELAY_PORT:-7477}"
RELAY_ADDR="127.0.0.1:$RELAY_PORT"
# Node N takes UDP port NODE_PORT_BASE + N for the net.
NODE_PORT_BASE=11950

node_env() {
    local n=$1
    [[ $n =~ ^[0-9]+$ ]] || {
        echo "node number expected, got: '$n'" >&2
        exit 2
    }
    cat <<EOF
# The hybrid net on the relay of advanced/hybrid_net.sh, never the public one.
YA_NET_TYPE=hybrid
YA_NET_RELAY_HOST=$RELAY_ADDR
YA_NET_BIND_URL=udp://0.0.0.0:$((NODE_PORT_BASE + n))
# No metrics pushed to the Golem metrics server.
YA_CONSENT_STATS=deny
# On one machine no address is public: the ExeUnit endpoints of the direct
# link list all of them (the default lists public ones only, and there would
# be no link). Releases without the link ignore the setting.
YA_EXEUNIT_ENDPOINT_ADDRESSES=all
EOF
}

# The relay binary: YA_RELAY_SERVER_BIN, or the release, downloaded once.
relay_bin() {
    if [[ -n ${YA_RELAY_SERVER_BIN:-} ]]; then
        [[ -x $YA_RELAY_SERVER_BIN ]] || {
            echo "YA_RELAY_SERVER_BIN is not an executable: $YA_RELAY_SERVER_BIN" >&2
            exit 2
        }
        echo "$YA_RELAY_SERVER_BIN"
        return
    fi
    local bin="$DIR/ya-relay-server-$RELAY_TAG"
    if [[ ! -x $bin ]]; then
        echo "downloading ya-relay-server $RELAY_TAG" >&2
        curl -fsSL -o "$bin.part" "$RELAY_URL"
        if ! echo "$RELAY_SHA256  $bin.part" | sha256sum --check --status; then
            echo "ya-relay-server $RELAY_TAG does not match its digest" >&2
            rm -f "$bin.part"
            exit 1
        fi
        chmod +x "$bin.part"
        mv "$bin.part" "$bin"
    fi
    echo "$bin"
}

relay_pid() { cat "$PID_FILE" 2>/dev/null || true; }

# Whether the relay of the pid file runs, on this address.
running() {
    local pid
    pid=$(relay_pid)
    [[ -n $pid ]] && tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q -- "--listen-on $RELAY_ADDR"
}

start() {
    mkdir -p "$DIR"
    if running; then
        echo "ya-relay-server already running on udp://$RELAY_ADDR (pid $(relay_pid))"
        return
    fi
    local bin
    bin=$(relay_bin)
    echo "$("$bin" --version) on udp://$RELAY_ADDR, log in $LOG"
    # Started in its own directory with a scrubbed environment: the server
    # reads the .env file of its working directory.
    (cd "$DIR" && exec env -i PATH=/usr/bin:/bin RUST_LOG=info \
        "$bin" --listen-on "$RELAY_ADDR") </dev/null >"$LOG" 2>&1 &
    local pid=$! waited
    echo "$pid" >"$PID_FILE"
    for ((waited = 0; waited < 30; waited++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "Error: ya-relay-server exited:" >&2
            tail -n 20 "$LOG" >&2
            exit 1
        fi
        # Logged once the server is bound.
        if grep -q '] started$' "$LOG"; then
            echo "ya-relay-server (pid $(relay_pid)) is up after ${waited}s"
            return
        fi
        sleep 1
    done
    echo "Error: ya-relay-server is not up after ${waited}s:" >&2
    tail -n 20 "$LOG" >&2
    exit 1
}

stop() {
    if ! running; then
        echo "ya-relay-server is not running"
        rm -f "$PID_FILE"
        return
    fi
    local pid waited
    pid=$(relay_pid)
    kill -INT "$pid" 2>/dev/null || true
    for ((waited = 0; waited < 10; waited++)); do
        running || break
        sleep 1
    done
    if running; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    echo "ya-relay-server ($pid) stopped"
}

case "${1:-}" in
start) start ;;
stop) stop ;;
node-env) node_env "${2:-}" ;;
*)
    echo "usage: $0 start | stop | node-env N" >&2
    exit 2
    ;;
esac
