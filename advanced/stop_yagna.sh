#!/usr/bin/env bash
# Stops the yagna daemon of the node in the current directory and waits until
# it has exited. A daemon that stops this way withdraws its record from the
# network's directory; one killed with the job would stay listed there.
#
# Usage: stop_yagna.sh [timeout in seconds, default 30]
# Asks with `yagna service shutdown`, then sends SIGTERM if the daemon is
# still running after the timeout. The pid is read from yagna.pid in the data
# directory: YAGNA_DATADIR from the environment, else from ./.env, else
# yagna's default.
set -u
timeout="${1:-30}"
dir="${YAGNA_DATADIR:-}"
if [ -z "$dir" ] && [ -f .env ]; then
    dir=$(sed -n 's/^YAGNA_DATADIR=//p' .env | tail -n 1)
fi
dir="${dir:-$HOME/.local/share/yagna}"

pid=$(cat "$dir/yagna.pid" 2>/dev/null)
running() { [ -n "$pid" ] && [ "$(cat "/proc/$pid/comm" 2>/dev/null)" = yagna ]; }
if ! running; then
    echo "yagna ($dir) is not running"
    exit 0
fi

wait_exit() {
    for ((waited = 0; waited < timeout; waited++)); do
        running || return 0
        sleep 1
    done
    return 1
}

yagna service shutdown
if wait_exit; then
    echo "yagna ($pid) stopped"
    exit 0
fi
echo "yagna ($pid) still running after ${timeout}s, sending SIGTERM"
kill -TERM "$pid" 2>/dev/null
if wait_exit; then
    echo "yagna ($pid) stopped"
    exit 0
fi
echo "Error: yagna ($pid) did not stop" >&2
exit 1
