#!/usr/bin/env bash
# Reproduces: a yagna node connected to a relay loses connectivity after it
# switches its default identity.
#
# Two isolated nodes (`switcher`, `peer`) talk through a private ya-relay-server.
# Each scenario starts from a fresh relay and fresh nodes, restarts `switcher`
# with or without an identity change, then checks connectivity both ways. The
# same-identity scenarios are controls: they separate the effect of switching
# identity from the effect of restarting.
#
# Exit code: 0 all checks passed, 1 a check failed, 2 setup error.
#
# Required tools: bash, curl, jq, tar, python3.
# Environment overrides:
#   YAGNA_TAG    yagna (pre-)release to test           [pre-rel-v0.18.2-rc4]
#   YAGNA_BIN    use this yagna binary, skip download
#   RELAY_BIN    ya-relay-server binary                [../../../ya-relay/target/release/ya-relay-server]
#   TEST_ROOT    scratch directory, wiped on start     [golem/relay-identity-switch]
#   BASE_PORT    first of the local ports used         [17600]
#   ROUTE        relayed: each node sits behind udp_nat.py, as most nodes do
#                p2p: nodes are public and connect directly
#                                                      [relayed]
#   SCENARIOS    space separated subset of scenarios   [all]
#   WAIT_SECS    time a check may take to succeed      [45]
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

YAGNA_TAG="${YAGNA_TAG:-pre-rel-v0.18.2-rc4}"
RELAY_BIN="${RELAY_BIN:-$REPO_ROOT/../ya-relay/target/release/ya-relay-server}"
TEST_ROOT="${TEST_ROOT:-$REPO_ROOT/golem/relay-identity-switch}"
BASE_PORT="${BASE_PORT:-17600}"
WAIT_SECS="${WAIT_SECS:-45}"
ROUTE="${ROUTE:-relayed}"
ALL_SCENARIOS="control-graceful control-crash new-alias live-switch switch-graceful switch-crash switch-peer-restart"
SCENARIOS="${SCENARIOS:-$ALL_SCENARIOS}"

RELAY_PORT=$BASE_PORT
RELAY_METRICS_PORT=$((BASE_PORT + 1))
SWITCHER_GSB=$((BASE_PORT + 2))
SWITCHER_API=$((BASE_PORT + 3))
SWITCHER_NET=$((BASE_PORT + 4))
SWITCHER_NAT_IN=$((BASE_PORT + 5))
SWITCHER_NAT_OUT=$((BASE_PORT + 6))
PEER_GSB=$((BASE_PORT + 7))
PEER_API=$((BASE_PORT + 8))
PEER_NET=$((BASE_PORT + 9))
PEER_NAT_IN=$((BASE_PORT + 10))
PEER_NAT_OUT=$((BASE_PORT + 11))

RESULTS=()
FAILED=0
declare -A DAEMON_PID=()
HELPER_PIDS=()
SCENARIO_DIR=""
SCENARIO=""

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }
step() { printf '\n=== %s\n' "$*"; }

record() { # record PASS|FAIL description
    RESULTS+=("$(printf '%-4s  %-16s  %s' "$1" "$SCENARIO" "$2")")
    [[ $1 == PASS ]] || FAILED=$((FAILED + 1))
    log "$1: $2"
}

# Environment for a node, scrubbed by `env -i` in the callers. Everything,
# including HOME, points inside TEST_ROOT, so a stray command can never reach
# another daemon on this machine.
node_env() {
    local node=$1 gsb api net relay
    case $node in
    switcher) gsb=$SWITCHER_GSB api=$SWITCHER_API net=$SWITCHER_NET relay=$SWITCHER_NAT_IN ;;
    peer) gsb=$PEER_GSB api=$PEER_API net=$PEER_NET relay=$PEER_NAT_IN ;;
    *)
        echo "unknown node: $node" >&2
        return 1
        ;;
    esac
    [[ $ROUTE == relayed ]] || relay=$RELAY_PORT
    printf '%s\n' \
        "HOME=$SCENARIO_DIR/$node" \
        "PATH=/usr/bin:/bin" \
        "YAGNA_DATADIR=$SCENARIO_DIR/$node/yagnadir" \
        "GSB_URL=tcp://127.0.0.1:$gsb" \
        "YAGNA_API_URL=http://127.0.0.1:$api" \
        "YA_NET_TYPE=hybrid" \
        "YA_NET_RELAY_HOST=127.0.0.1:$relay" \
        "YA_NET_BIND_URL=udp://0.0.0.0:$net" \
        "YAGNA_AUTOCONF_APPKEY=relay-identity-switch-$node" \
        "YA_CONSENT_INTERNAL=allow" \
        "YA_CONSENT_EXTERNAL=allow" \
        "RUST_LOG=info,ya_net=debug,ya_relay_client=debug"
}

yn() { # yn node args...
    local node=$1
    shift
    local -a envs
    mapfile -t envs < <(node_env "$node")
    (cd "$SCENARIO_DIR/$node" && env -i "${envs[@]}" "$YAGNA_BIN" "$@")
}

start_daemon() {
    local node=$1
    local -a envs
    mapfile -t envs < <(node_env "$node")
    mkdir -p "$SCENARIO_DIR/$node/yagnadir"
    (cd "$SCENARIO_DIR/$node" && exec env -i "${envs[@]}" "$YAGNA_BIN" service run \
        --disable-metrics-push --no-clock-check --log-dir "") \
        >>"$SCENARIO_DIR/$node.log" 2>&1 &
    DAEMON_PID[$node]=$!
    log "$node: started, pid ${DAEMON_PID[$node]}"
    wait_for "$node daemon answers" "$WAIT_SECS" yn "$node" net status --json
}

stop_daemon() { # stop_daemon node [graceful|crash]
    local node=$1 mode=${2:-graceful} pid
    pid=${DAEMON_PID[$node]:-}
    [[ -n $pid ]] || return 0
    if [[ $mode == crash ]]; then
        kill -KILL "$pid" 2>/dev/null
    else
        kill -TERM "$pid" 2>/dev/null
        for _ in $(seq 1 100); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.2
        done
        kill -KILL "$pid" 2>/dev/null
    fi
    wait "$pid" 2>/dev/null
    unset "DAEMON_PID[$node]"
    log "$node: stopped ($mode)"
}

stop_all() {
    local node pid
    for node in "${!DAEMON_PID[@]}"; do stop_daemon "$node"; done
    for pid in "${HELPER_PIDS[@]:-}"; do
        [[ -n $pid ]] || continue
        kill "$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
    done
    HELPER_PIDS=()
}
trap stop_all EXIT

wait_for() { # wait_for description seconds cmd...
    local description=$1 seconds=$2 deadline
    shift 2
    deadline=$((SECONDS + seconds))
    while ((SECONDS < deadline)); do
        "$@" >/dev/null 2>&1 && return 0
        sleep 1
    done
    log "timed out after ${seconds}s: $description"
    return 1
}

check() { # check description cmd...
    local description=$1
    shift
    if wait_for "$description" "$WAIT_SECS" "$@"; then
        record PASS "$description"
    else
        record FAIL "$description"
    fi
}

# --- predicates ---------------------------------------------------------------

net_node_id() { yn "$1" --json net status 2>/dev/null | jq -r '.nodeId // empty' | tr 'A-F' 'a-f'; }
default_id() { yn "$1" --json id show 2>/dev/null | jq -r '.Ok.nodeId // .nodeId // empty' | tr 'A-F' 'a-f'; }
net_id_is() { [[ $(net_node_id "$1") == "$2" ]]; }
finds() { yn "$1" --json net find "$2" >/dev/null 2>&1; }

# `net ping` round-trips GSB messages over the network, which needs an
# authenticated session and working routing, not only a relay record. A row
# counts only with a measured round trip on both the TCP and UDP transports.
ping_rows() { # ping_rows node target -> matching rows
    local node=$1 target=$2 out
    out=$(yn "$node" --json net ping "$target" 2>/dev/null) || return 1
    echo "$(date +%T) $node -> $target: $(jq -c . <<<"$out")" >>"$SCENARIO_DIR/ping.log"
    jq -c --arg id "$target" '
        [.[] | select(((.nodeId // "") | ascii_downcase) == $id or ((.alias // "") | ascii_downcase) == $id)
             | select((."ping (tcp)" // "0" | tostring | tonumber) > 0)
             | select((."ping (udp)" // "0" | tostring | tonumber) > 0)]' <<<"$out"
}
pings() { ping_rows "$1" "$2" | jq -e 'length > 0' >/dev/null; }
reachable() { finds "$1" "$2" && pings "$1" "$2"; }
uses_route() {
    ping_rows "$1" "$2" | jq -e --argjson p2p "$([[ $ROUTE == p2p ]] && echo true || echo false)" \
        'length > 0 and all(.p2p == $p2p)' >/dev/null
}

# --- setup --------------------------------------------------------------------

prepare_binaries() {
    if [[ -n ${YAGNA_BIN:-} ]]; then
        return 0
    fi
    local bundle="golem-requestor-linux-$YAGNA_TAG" dir="$REPO_ROOT/golem/downloaded-$YAGNA_TAG"
    YAGNA_BIN="$dir/$bundle/yagna"
    if [[ ! -x $YAGNA_BIN ]]; then
        log "downloading $bundle"
        mkdir -p "$dir"
        curl -fsSL "https://github.com/golemfactory/yagna/releases/download/$YAGNA_TAG/$bundle.tar.gz" |
            tar -xz -C "$dir" || {
            echo "cannot download $bundle" >&2
            exit 2
        }
    fi
}

start_helper() { # start_helper logfile cmd...
    local logfile=$1
    shift
    "$@" >"$logfile" 2>&1 &
    HELPER_PIDS+=($!)
}

start_network() {
    start_helper "$SCENARIO_DIR/relay.log" env -i RUST_LOG=info "$RELAY_BIN" \
        --listen-on "127.0.0.1:$RELAY_PORT" \
        --metrics-scrape-addr "127.0.0.1:$RELAY_METRICS_PORT" \
        --state-dir "$SCENARIO_DIR/relay-state"
    if [[ $ROUTE == relayed ]]; then
        start_helper "$SCENARIO_DIR/nat-switcher.log" python3 "$SCRIPT_DIR/udp_nat.py" \
            --listen-port "$SWITCHER_NAT_IN" --external-port "$SWITCHER_NAT_OUT" --relay-port "$RELAY_PORT"
        start_helper "$SCENARIO_DIR/nat-peer.log" python3 "$SCRIPT_DIR/udp_nat.py" \
            --listen-port "$PEER_NAT_IN" --external-port "$PEER_NAT_OUT" --relay-port "$RELAY_PORT"
    fi
    sleep 1
    local pid
    for pid in "${HELPER_PIDS[@]}"; do
        kill -0 "$pid" 2>/dev/null || {
            echo "relay or NAT failed to start, see $SCENARIO_DIR" >&2
            exit 2
        }
    done
}

# --- scenarios ----------------------------------------------------------------

ID_A=""
ID_B=""
PEER_ID=""

begin_scenario() {
    SCENARIO=$1
    SCENARIO_DIR="$TEST_ROOT/$SCENARIO"
    step "Scenario $SCENARIO ($ROUTE): $2"
    mkdir -p "$SCENARIO_DIR/switcher" "$SCENARIO_DIR/peer"
    start_network
    start_daemon peer || exit 2
    start_daemon switcher || exit 2

    PEER_ID=$(default_id peer)
    ID_A=$(default_id switcher)
    [[ -n $PEER_ID && -n $ID_A && $PEER_ID != "$ID_A" ]] || {
        echo "could not read node identities (peer=$PEER_ID switcher=$ID_A)" >&2
        exit 2
    }
    log "peer=$PEER_ID identity-A=$ID_A"

    check "baseline: switcher is on the network as A" net_id_is switcher "$ID_A"
    check "baseline: peer reaches A" reachable peer "$ID_A"
    check "baseline: switcher reaches peer" reachable switcher "$PEER_ID"
    check "baseline: traffic uses the $ROUTE route" uses_route peer "$ID_A"
}

add_identity_b() {
    yn switcher --json id create --no-password identity-b >"$SCENARIO_DIR/id-create.json" 2>/dev/null || exit 2
    ID_B=$(jq -r '.Ok.nodeId // .nodeId' "$SCENARIO_DIR/id-create.json" | tr 'A-F' 'a-f')
    log "identity-B=$ID_B"
}

set_default_b() {
    yn switcher id update identity-b --set-default >/dev/null 2>&1 || exit 2
    log "default identity on disk is now $(default_id switcher)"
}

verify_connected_as() { # verify_connected_as expected-id
    local id=$1
    check "switcher is on the network as ${id:0:10}" net_id_is switcher "$id"
    check "peer finds ${id:0:10} on the relay" finds peer "$id"
    check "peer reaches ${id:0:10}" reachable peer "$id"
    check "switcher reaches peer" reachable switcher "$PEER_ID"
    yn peer --json net find "$id" >"$SCENARIO_DIR/peer-find.json" 2>/dev/null
    yn peer --json net sessions >"$SCENARIO_DIR/peer-sessions.json" 2>/dev/null
}

end_scenario() {
    grep -h 'conflicting session_id' "$SCENARIO_DIR/relay.log" | head -1 | cut -c1-200 >"$SCENARIO_DIR/conflict.txt"
    local conflicts
    conflicts=$(grep -c 'conflicting session_id' "$SCENARIO_DIR/relay.log")
    log "relay reported $conflicts session conflict(s)"
    stop_all
}

# Restarts must behave the same with or without a new identity, so these two
# controls show which failures are specific to switching.
scenario_control_graceful() {
    begin_scenario control-graceful "restart with the same identity"
    stop_daemon switcher graceful
    start_daemon switcher || exit 2
    verify_connected_as "$ID_A"
    end_scenario
}

scenario_control_crash() {
    begin_scenario control-crash "crash and restart with the same identity"
    stop_daemon switcher crash
    start_daemon switcher || exit 2
    verify_connected_as "$ID_A"
    end_scenario
}

# A secondary identity added while connected. No switch or restart is involved.
scenario_new_alias() {
    begin_scenario new-alias "add a secondary identity while connected"
    add_identity_b
    check "peer still reaches A" reachable peer "$ID_A"
    check "peer reaches new secondary identity B" reachable peer "$ID_B"
    end_scenario
}

# The CLI says --set-default needs a restart, so A stays in use. The existing
# connection must survive that.
scenario_live_switch() {
    begin_scenario live-switch "set a new default while connected, no restart"
    add_identity_b
    set_default_b
    verify_connected_as "$ID_A"
    end_scenario
}

scenario_switch_graceful() {
    begin_scenario switch-graceful "new default identity, then restart"
    add_identity_b
    set_default_b
    stop_daemon switcher graceful
    start_daemon switcher || exit 2
    verify_connected_as "$ID_B"
    end_scenario
}

scenario_switch_crash() {
    begin_scenario switch-crash "new default identity, then crash and restart"
    add_identity_b
    set_default_b
    stop_daemon switcher crash
    start_daemon switcher || exit 2
    verify_connected_as "$ID_B"
    end_scenario
}

# Restarting only the peer clears its session state and leaves the switcher and
# the relay as they are, which shows whether the stale state is on the peer.
scenario_switch_peer_restart() {
    begin_scenario switch-peer-restart "new default identity, restart switcher, then restart peer"
    add_identity_b
    set_default_b
    stop_daemon switcher graceful
    start_daemon switcher || exit 2
    stop_daemon peer graceful
    start_daemon peer || exit 2
    verify_connected_as "$ID_B"
    end_scenario
}

summary() {
    step "Summary ($ROUTE)"
    printf '%s\n' "${RESULTS[@]}"
    echo
    log "yagna: $("$YAGNA_BIN" --version)"
    log "relay: $("$RELAY_BIN" --version)"
    log "logs:  $TEST_ROOT/<scenario>/"
    if ((FAILED > 0)); then
        log "RESULT: FAILED, $FAILED check(s) failed"
        exit 1
    fi
    log "RESULT: PASSED"
}

main() {
    local tool scenario
    for tool in jq python3; do
        command -v "$tool" >/dev/null || {
            echo "$tool is required" >&2
            exit 2
        }
    done
    [[ -x $RELAY_BIN ]] || {
        echo "relay binary not found: $RELAY_BIN" >&2
        exit 2
    }
    [[ $ROUTE == relayed || $ROUTE == p2p ]] || {
        echo "ROUTE must be relayed or p2p" >&2
        exit 2
    }
    prepare_binaries

    # Refuse to wipe anything that is not this test's own directory.
    [[ $(basename "$TEST_ROOT") == relay-identity-switch* ]] || {
        echo "refusing to use TEST_ROOT=$TEST_ROOT" >&2
        exit 2
    }
    rm -rf "$TEST_ROOT"
    mkdir -p "$TEST_ROOT"

    for scenario in $SCENARIOS; do
        "scenario_${scenario//-/_}"
    done
    summary
}

main "$@"
