#!/usr/bin/env bash
# Installs the yagna release under test and the VM runtime into golem/downloaded.
#
# YAGNA_TAG is the one place that selects the yagna release; workflows and test
# scripts take it from here unless it is set in the environment.
set -euo pipefail

YAGNA_REPO="${YAGNA_REPO:-scx1332/yagna-dev}"
YAGNA_TAG="${YAGNA_TAG:-pre-rel-v0.19.0-p2p3}"
RUNTIME_VM_TAG="${RUNTIME_VM_TAG:-v0.5.3}"

cd "$(dirname "${BASH_SOURCE[0]}")"
rm -rf golem/downloaded
mkdir -p golem/downloaded
cd golem/downloaded

echo "yagna $YAGNA_TAG from $YAGNA_REPO, ya-runtime-vm $RUNTIME_VM_TAG"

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
