#!/usr/bin/env bash
# Installs the yagna release under test and the VM runtime into golem/downloaded,
# or into golem/NAME with `./download_binaries.sh NAME` (to keep two releases
# side by side, as direct_link.yml does).
#
# YAGNA_TAG is the one place that selects the yagna release; workflows and test
# scripts take it from here unless it is set in the environment. The default
# is the 0.18 line with the direct link from the requestor to the ExeUnit.
set -euo pipefail

YAGNA_REPO="${YAGNA_REPO:-scx1332/yagna-dev}"
YAGNA_TAG="${YAGNA_TAG:-pre-rel-v0.18.3-dev1}"
RUNTIME_VM_TAG="${RUNTIME_VM_TAG:-v0.5.3}"
NAME="${1:-downloaded}"
if [[ ! $NAME =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "a directory name under golem/ expected, got: '$NAME'" >&2
    exit 2
fi

cd "$(dirname "${BASH_SOURCE[0]}")"
rm -rf "golem/$NAME"
mkdir -p "golem/$NAME"
cd "golem/$NAME"

echo "yagna $YAGNA_TAG from $YAGNA_REPO, ya-runtime-vm $RUNTIME_VM_TAG, into golem/$NAME"

for component in provider requestor; do
    bundle="golem-${component}-linux-${YAGNA_TAG}"
    curl -fsSL "https://github.com/$YAGNA_REPO/releases/download/$YAGNA_TAG/$bundle.tar.gz" | tar -xz
    cp -a "$bundle/." .
    rm -r "$bundle"
done

runtime="ya-runtime-vm-linux-$RUNTIME_VM_TAG"
curl -fsSL "https://github.com/golemfactory/ya-runtime-vm/releases/download/$RUNTIME_VM_TAG/$runtime.tar.gz" | tar -xz
mv "$runtime"/* plugins/
rm -r "$runtime"

./yagna --version
