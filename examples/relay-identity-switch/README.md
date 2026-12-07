# Relay identity switch test

Reproduces connectivity loss after a yagna node connected to a relay changes its
default identity. It fails while the bug exists and should pass once it is fixed.
The `Relay identity switch` workflow is red on `main` on purpose until then.

## How it works

Each scenario gets a fresh relay and two fresh nodes: `switcher` changes identity
and `peer` tries to reach it. A check passes only with a measured round trip on
both the TCP and UDP transports, in each direction where the check applies.

With `ROUTE=relayed` (default) every node sits behind `udp_nat.py`, a userspace
NAT that drops everything except the relay's own port, so traffic really goes
through the relay. The baseline checks confirm that. `ROUTE=p2p` connects the
nodes directly.

The test is safe next to a live node: nodes run with a scrubbed environment,
`HOME` inside the test directory and their own ports (`BASE_PORT`, default 17600).
It needs no root and no firewall changes.

## Running it

```bash
# Relay server from the newest ya-relay, checked out next to yagna-setup.
# Needs protoc 24.4, see .github/workflows/relay_identity_switch.yml
(cd ../ya-relay && cargo build --release -p ya-relay-server)

examples/relay-identity-switch/run_test.sh               # all scenarios, about 7 minutes
ROUTE=p2p examples/relay-identity-switch/run_test.sh

# The shortest reproduction: the control passes, the switch fails
SCENARIOS="control-graceful switch-graceful" examples/relay-identity-switch/run_test.sh
```

The yagna bundle is downloaded automatically. See the top of `run_test.sh` for
the variables that can be overridden. Logs go to
`golem/relay-identity-switch/<scenario>/`.

## Scenarios and measured results

`pre-rel-v0.18.2-rc4` (`180a7dc5`) with ya-relay-server from `main` (`5a96b475`).
Each cell is the number of failed runs out of the total.

| Scenario | What happens | relayed | p2p |
| --- | --- | --- | --- |
| `control-graceful` | restart, same identity | 0 / 6 | 0 / 2 |
| `live-switch` | set a new default, no restart, identity A stays in use | 0 / 2 | 0 / 2 |
| `switch-peer-restart` | new default, restart switcher, then restart peer | 0 / 2 | 0 / 2 |
| `switch-graceful` | new default, then restart | **6 / 6** | 0 / 2 |
| `switch-crash` | new default, then `kill -9` and restart | **2 / 2** | **4 / 4** |
| `control-crash` | `kill -9` and restart, same identity | **5 / 5** | 2 / 4 |
| `new-alias` | add a secondary identity while connected | **2 / 2** | **2 / 2** |

In `switch-graceful` on the relayed route the failure did not clear during
8 minutes of retries.

## What the failure looks like

The switcher connects to the relay under its new identity, and `yagna net find`
on the peer shows the correct identities. Messages between the nodes still fail:

```
Failed to ping node: <B> (Udp ping). GSB failure: Net: error forwarding message:
Internal error: Session with [<A>] closed immediately after establishing.
```

Restarting only the peer fixes it (`switch-peer-restart`), so the stale state is
on the peer and not on the relay or the switcher.

## Likely cause

From reading ya-relay `client/src/session/` alongside the logs. This has not been
confirmed by instrumenting the client:

- `NodeView::update_info` bails with `Default NodeId changed from A to B`, under
  `TODO: We should be resilient to identity change`.
- `NetworkView::update_entry` discards that error with `.ok()`, so the peer keeps
  the old node entry.
- `SessionLayer::query_node_info` returns that cached entry, so B resolves to A.
  `net find` asks the relay directly, which is why it looks correct.

## Separate findings

- `control-crash` fails without any identity change, so a crash alone can leave a
  peer unable to reach the restarted node. `switch-crash` is therefore not
  evidence about switching on the relayed route.
- `new-alias` shows the same error with no switch or restart, so it may share the
  cause above.
- In `switch-crash` on p2p the relay answers `409` (`conflicting session_id`) for
  about 4 seconds, because the session ID is derived from `ip:port` and the old
  session is still held. It clears by itself and does not explain the lasting
  failure.
