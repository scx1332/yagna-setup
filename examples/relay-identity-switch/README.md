# Relay identity switch test

Checks that a yagna node stays reachable after it changes its default
identity. On the old ya-relay network this failed (a peer kept a stale session
for the old identity); the test now runs on the p2p net of yagna 0.19.0.

## How it works

Each scenario gets a fresh relay, a fresh directory and two fresh nodes:
`switcher` changes identity and `peer` tries to reach it. A check passes only
with a measured round trip on both the reliable and the unreliable channel
(`yagna net ping`), in each direction where the check applies.

The relay (`iroh-relay`) and the directory (`golem-p2p directory
--neighbours`) are the binaries of the `ghcr.io/golemfactory/golem-p2p` Docker
image, run as local processes. The relay has a certificate from a CA the test
creates; the nodes trust it through `YA_NET_RELAY_CA`. QUIC address discovery is
off, so the nodes publish only the address they are bound to.

With `ROUTE=relayed` (default) the switcher binds its UDP socket on IPv4
loopback and the peer on IPv6 loopback, so there is no direct path and all
traffic goes through the relay. `ROUTE=p2p` binds both on IPv4 loopback and
the nodes connect directly. The baseline checks confirm the route.

The test is safe next to a live node: nodes run with a scrubbed environment,
`HOME` inside the test directory and their own ports (`BASE_PORT`, default
17600, and the next 8). It needs no root and no firewall changes.

## Running it

```bash
./download_binaries.sh
examples/relay-identity-switch/run_test.sh               # all scenarios, about 2 minutes
ROUTE=p2p examples/relay-identity-switch/run_test.sh
SCENARIOS="control-graceful switch-graceful" examples/relay-identity-switch/run_test.sh
```

Docker is used only to take the two binaries out of the image (`DOCKER="sudo
docker"` if your user is not in the `docker` group, or set `RELAY_BIN` and
`DIRECTORY_BIN`). See the top of `run_test.sh` for the other variables. Logs go
to `golem/relay-identity-switch/<scenario>/`.

## Scenarios

| Scenario | What happens |
| --- | --- |
| `control-graceful` | restart, same identity |
| `control-crash` | `kill -9` and restart, same identity |
| `new-alias` | add a secondary identity while connected |
| `live-switch` | set a new default, no restart, identity A stays in use |
| `switch-graceful` | new default, then restart |
| `switch-crash` | new default, then `kill -9` and restart |
| `switch-peer-restart` | new default, restart switcher, then restart peer |

With `pre-rel-v0.19.0-p2p3` every scenario passes on both routes.
