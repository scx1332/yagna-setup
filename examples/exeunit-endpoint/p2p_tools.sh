#!/usr/bin/env bash
# The relay (iroh-relay) and the directory (golem-p2p CLI) for the revisions a
# yagna checkout pins.
#
#   p2p_tools.sh revs YAGNA_DIR          prints golem_p2p_rev=... and iroh_rev=...
#   p2p_tools.sh get YAGNA_DIR OUT_DIR   puts iroh-relay and golem-p2p into OUT_DIR
#
# The golem-p2p revision is the one of yagna's core/net/Cargo.toml, the iroh
# revision the one of iroh-relay in [patch.crates-io] of yagna's Cargo.toml.
# `get` takes both binaries from the golem-p2p image of that revision
# (ghcr.io/golemfactory/golem-p2p:sha-<12 hex>) if the image exists, carries
# that revision in its label and was built with the same iroh revision (its
# docker/Dockerfile at that revision); otherwise it builds them from source at
# those revisions with cargo. OUT_DIR/source.txt says which.
set -euo pipefail

die() {
    echo "p2p_tools.sh: $*" >&2
    exit 2
}

revs() {
    local yagna=$1 p2p iroh
    p2p=$(sed -n 's/^golem-p2p = {.*golemfactory\/golem-p2p".*rev = "\([0-9a-f]\{40\}\)".*/\1/p' \
        "$yagna/core/net/Cargo.toml" | head -n 1)
    iroh=$(sed -n 's/^iroh-relay = {.*golemfactory\/iroh".*rev = "\([0-9a-f]\{40\}\)".*/\1/p' \
        "$yagna/Cargo.toml" | head -n 1)
    [[ -n $p2p ]] || die "no golem-p2p revision in $yagna/core/net/Cargo.toml"
    [[ -n $iroh ]] || die "no iroh-relay revision in $yagna/Cargo.toml"
    echo "golem_p2p_rev=$p2p"
    echo "iroh_rev=$iroh"
}

from_image() {
    local p2p=$1 iroh=$2 out=$3 image cid label dockerfile_rev bin
    image="ghcr.io/golemfactory/golem-p2p:sha-${p2p:0:12}"
    command -v docker >/dev/null || return 1
    docker pull -q "$image" >/dev/null 2>&1 || {
        echo "no image $image"
        return 1
    }
    label=$(docker inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image")
    [[ $label == "$p2p" ]] || {
        echo "image $image is of revision $label"
        return 1
    }
    dockerfile_rev=$(curl -fsSL "https://raw.githubusercontent.com/golemfactory/golem-p2p/$p2p/docker/Dockerfile" |
        sed -n 's/^ARG IROH_REV=\([0-9a-f]\{40\}\)$/\1/p')
    [[ $dockerfile_rev == "$iroh" ]] || {
        echo "image $image has the relay of iroh ${dockerfile_rev:-?}, yagna pins $iroh"
        return 1
    }
    cid=$(docker create "$image")
    for bin in iroh-relay golem-p2p; do
        docker cp "$cid:/usr/local/bin/$bin" - | tar -x -C "$out" || {
            docker rm "$cid" >/dev/null
            return 1
        }
    done
    docker rm "$cid" >/dev/null
    echo "image $image@$(docker inspect --format '{{ index .RepoDigests 0 }}' "$image" | sed 's/.*@//')" \
        >"$out/source.txt"
}

from_source() {
    local p2p=$1 iroh=$2 out=$3 root
    root=$(mktemp -d)
    cargo install --locked --root "$root" --git https://github.com/golemfactory/iroh --rev "$iroh" \
        iroh-relay --features server
    cargo install --locked --root "$root" --git https://github.com/golemfactory/golem-p2p --rev "$p2p" \
        golem-p2p-cli
    cp "$root/bin/iroh-relay" "$root/bin/golem-p2p" "$out/"
    rm -rf "$root"
    echo "built from source: golem-p2p $p2p, iroh $iroh" >"$out/source.txt"
}

case "${1:-}" in
revs)
    [[ $# == 2 ]] || die "usage: $0 revs YAGNA_DIR"
    revs "$2"
    ;;
get)
    [[ $# == 3 ]] || die "usage: $0 get YAGNA_DIR OUT_DIR"
    eval "$(revs "$2")"
    mkdir -p "$3"
    # shellcheck disable=SC2154 # set by the eval above
    if ! from_image "$golem_p2p_rev" "$iroh_rev" "$3"; then
        echo "building iroh-relay and golem-p2p from source"
        from_source "$golem_p2p_rev" "$iroh_rev" "$3"
    fi
    "$3/iroh-relay" --version
    "$3/golem-p2p" --version
    cat "$3/source.txt"
    ;;
*)
    die "usage: $0 revs|get ..."
    ;;
esac
