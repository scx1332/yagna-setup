#!/usr/bin/env bash
# Waits until the yagna daemon of the node in the current directory answers
# its REST API. yagna opens the API last, after its services and the p2p net
# are up (which takes longer when the directory is slow), so commands run
# after this do not race the start.
#
# Usage: wait_for_yagna.sh [timeout in seconds, default 60]
# The API URL is YAGNA_API_URL from the environment, else from ./.env (as
# yagna reads it), else yagna's default.
set -u
timeout="${1:-60}"
url="${YAGNA_API_URL:-}"
if [ -z "$url" ] && [ -f .env ]; then
    url=$(sed -n 's/^YAGNA_API_URL=//p' .env | tail -n 1)
fi
url="${url:-http://127.0.0.1:7465}"

for ((waited = 0; waited < timeout; waited++)); do
    if curl -sf -o /dev/null "$url/version/get"; then
        echo "yagna at $url is ready after ${waited}s"
        exit 0
    fi
    sleep 1
done
echo "Error: yagna at $url did not answer within ${timeout}s" >&2
exit 1
