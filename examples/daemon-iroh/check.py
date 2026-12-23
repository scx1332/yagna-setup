#!/usr/bin/env python3
"""The two-node check of the iroh transport between yagna daemons
(golemfactory/yagna pull request 34, docs/yagna/iroh-cli.md), for
daemon_iroh.yml. Exits 1 if a check fails.

Run it from the repository root while both daemons run:

    python3 examples/daemon-iroh/check.py PHASE

Node A is the daemon of golem/requestor, node B the one of golem/provider_0.
The yagna binary of a node is YAGNA_BIN_A/yagna or YAGNA_BIN_B/yagna, else
YAGNA_BIN/yagna (default golem/bin). Every command is the yagna CLI of the
node's binary, run in the node's directory.

Phases:

* both-on: both daemons with iroh (the default). Each has its endpoint ready
  and its ticket acknowledged by the ya-relay server; each finds a usable
  ticket of the other, for the endpoint the other reports; a ping forced
  over iroh works in both directions; a ping with the automatic choice goes
  over iroh; a ping forced over ya-relay still works; node A lists an iroh
  connection to node B. Then a series of pings from A to B on each transport,
  for the round trip times (two daemons on one machine: the ya-relay path is
  local, the iroh path crosses the iroh relay, so the figures are no
  comparison of the transports on a real line).
* b-off: node B restarted with YA_NET_IROH_ENABLED=false. B reports iroh as
  disabled; a ping from A to B with the automatic choice completes over
  ya-relay (every attempt until then is recorded); a ping forced over iroh
  fails; a ping from B to A completes over ya-relay.

* mixed --old A|B: the named node runs yagna 0.18.2 (no iroh, the CLI of
  that release), the other one the build with iroh, on the ya-relay server
  with alternative addresses. The new node has its ticket acknowledged and
  finds none of the old node; its pings to the old node complete over
  ya-relay with the automatic choice and fail when forced over iroh; the old
  node finds the new one and its pings to it complete. Then a series of pings
  in each direction.
* legacy-relay: both daemons with iroh, on a ya-relay server without
  alternative addresses. Each reports the publication of its ticket as
  unsupported and finds no ticket of the other; pings with the automatic
  choice complete over ya-relay in both directions; a ping forced over iroh
  fails.

The raw output of every command is kept in golem/iroh-check/PHASE.json, and a
summary is added to the job summary.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODES = {"A": ROOT / "golem" / "requestor", "B": ROOT / "golem" / "provider_0"}
OLD_RELEASE = "0.18.2"
OUT_DIR = ROOT / "golem" / "iroh-check"
SERIES = 10

record = []    # every command: node, arguments, exit code, output
failures = []  # checks that failed
summary = []   # lines of the job summary


def yagna_of(node):
    directory = os.environ.get(f"YAGNA_BIN_{node}") or os.environ.get("YAGNA_BIN") or ROOT / "golem" / "bin"
    return str(Path(directory) / "yagna")


def version(node):
    done = subprocess.run([yagna_of(node), "--version"], capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


def cli(node, *args, timeout=60):
    """Runs `yagna --json net ARGS` on a node. Returns (exit code, parsed JSON or None)."""
    cmd = [yagna_of(node), "--json", "net", *args]
    started = time.time()
    try:
        done = subprocess.run(cmd, cwd=NODES[node], capture_output=True, text=True, timeout=timeout)
        code, out, err = done.returncode, done.stdout, done.stderr
    except subprocess.TimeoutExpired as e:
        code, out, err = -1, e.stdout or "", f"timed out after {timeout}s"
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
    try:
        value = json.loads(out)
    except ValueError:
        value = None
    record.append({
        "node": node, "args": list(args), "exitCode": code,
        "seconds": round(time.time() - started, 3),
        "json": value, "stdout": None if value is not None else out[-2000:], "stderr": err[-2000:],
    })
    return code, value


def check(ok, text):
    print(("ok    " if ok else "FAIL  ") + text)
    if not ok:
        failures.append(text)
    return ok


def note(text):
    print("      " + text)
    summary.append(text)


def iroh_of(value):
    return (value or {}).get("iroh") or {}


def wait_for(timeout, probe):
    """Calls probe() every 2 s until it returns a true value or the time is up."""
    deadline = time.time() + timeout
    while True:
        value = probe()
        if value or time.time() >= deadline:
            return value
        time.sleep(2)


def status(node):
    _, value = cli(node, "status", "--details")
    return value or {}


def ping(src, dst_id, transport=None):
    """One ping. Returns (exit code, the `reliable` object of the row, or {})."""
    args = ["ping", dst_id] + (["--transport", transport] if transport else [])
    code, value = cli(src, *args)
    row = value[0] if isinstance(value, list) and value else {}
    return code, (row.get("reliable") or {})


def completed(reliable):
    return isinstance(reliable.get("elapsedMs"), (int, float))


def describe(reliable):
    keys = ("transport", "path", "elapsedMs", "setupMs", "reused", "fallbackReason", "error")
    return ", ".join(f"{k}={reliable.get(k)}" for k in keys)


def series(src, dst_id, transport, forced=True):
    """Pings in a row, forced over the transport or with the automatic choice.
    Returns the times of those that completed over the transport."""
    times = []
    for _ in range(SERIES):
        code, reliable = ping(src, dst_id, transport if forced else None)
        if code == 0 and completed(reliable) and reliable.get("transport") == transport:
            times.append(reliable["elapsedMs"])
    return times


def note_series(text, times):
    if times:
        note(f"{len(times)} {text}: median {statistics.median(times):.1f} ms, "
             f"min {min(times):.1f} ms, max {max(times):.1f} ms")


def auto_ping(src, dst, dst_id, timeout):
    """Pings with the automatic choice until one completes or the time is up;
    every attempt goes to the summary. Returns the `reliable` object of the
    last attempt that completed, or {}."""
    attempts = []

    def attempt():
        code, reliable = ping(src, dst_id)
        attempts.append(describe(reliable) + f", exit={code}")
        return reliable if code == 0 and completed(reliable) else None

    reliable = wait_for(timeout, attempt) or {}
    note(f"automatic ping {src} to {dst}: {'completed' if reliable else 'not completed'} "
         f"on attempt {len(attempts)}")
    for i, text in enumerate(attempts, 1):
        note(f"attempt {i}: {text}")
    return reliable


def old_ping(src, dst_id):
    """One ping with the CLI of the old release, which prints a table.
    Returns (exit code, {"reliable": ms or None, "unreliable": ms or None})."""
    code, value = cli(src, "ping", dst_id)
    rows = value.get("values") if isinstance(value, dict) else value
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            node, tcp, udp = row.get("nodeId"), row.get("ping (tcp)"), row.get("ping (udp)")
        elif isinstance(row, list) and len(row) == 5:
            node, tcp, udp = row[0], row[3], row[4]
        else:
            continue
        if node == dst_id:
            return code, {"reliable": None if tcp is None else float(tcp),
                          "unreliable": None if udp is None else float(udp)}
    return code, {"reliable": None, "unreliable": None}


def both_on():
    ids, endpoints = {}, {}
    for node in NODES:
        ready = wait_for(120, lambda: (
            lambda s: s if iroh_of(s).get("endpoint") == "ready"
            and iroh_of(s).get("publication") == "acknowledged" else None)(status(node)))
        last = ready or status(node)
        iroh = iroh_of(last)
        ids[node] = last.get("nodeId")
        endpoints[node] = iroh.get("endpointId")
        check(bool(ready), f"node {node}: endpoint ready and ticket acknowledged "
              f"(endpoint={iroh.get('endpoint')}, publication={iroh.get('publication')}, "
              f"lastError={iroh.get('lastError')})")
        note(f"node {node}: relays from `{iroh.get('relaySource')}`: {iroh.get('relayUrls')}, "
             f"advertised: {iroh.get('advertisedRelays')}")
    if not all(ids.values()):
        check(False, "node IDs of both nodes known")
        return

    for src, dst in (("A", "B"), ("B", "A")):
        found = wait_for(40, lambda: (
            lambda t: t if t.get("status") == "usable" else None)(
                iroh_of(cli(src, "find", ids[dst], "--details")[1])))
        ticket = found or iroh_of(cli(src, "find", ids[dst], "--details")[1])
        check(bool(found), f"node {src} finds a usable ticket of node {dst} (status={ticket.get('status')})")
        check(bool(found) and ticket.get("endpointId") == endpoints[dst],
              f"the ticket names the endpoint node {dst} reports")

    for src, dst in (("A", "B"), ("B", "A")):
        code, reliable = ping(src, ids[dst], "iroh")
        check(code == 0 and completed(reliable) and reliable.get("transport") == "iroh",
              f"ping {src} to {dst} forced over iroh ({describe(reliable)})")
        note(f"first ping {src} to {dst} over iroh: {describe(reliable)}")

    code, reliable = ping("A", ids["B"])
    check(code == 0 and completed(reliable) and reliable.get("transport") == "iroh",
          f"ping A to B with the automatic choice goes over iroh ({describe(reliable)})")
    code, reliable = ping("A", ids["B"], "ya-relay")
    check(code == 0 and completed(reliable) and reliable.get("transport") == "ya-relay",
          f"ping A to B forced over ya-relay ({describe(reliable)})")

    _, sessions = cli("A", "sessions", "--details")
    connections = sessions.get("irohConnections") or [] if isinstance(sessions, dict) else []
    to_b = [c for c in connections if c.get("nodeId") == ids["B"] or c.get("defaultId") == ids["B"]]
    check(bool(to_b), f"node A lists an iroh connection to node B ({len(connections)} iroh connections)")
    for c in to_b:
        note(f"iroh connection A to B: path={c.get('path')}, rttMs={c.get('rttMs')}")
    cli("A", "routes", ids["B"])

    for transport in ("iroh", "ya-relay"):
        times = series("A", ids["B"], transport)
        check(len(times) == SERIES, f"{SERIES} pings A to B over {transport} completed ({len(times)} did)")
        note_series(f"pings A to B over {transport}", times)


def b_off():
    ids = {node: status(node).get("nodeId") for node in NODES}
    if not all(ids.values()):
        check(False, "node IDs of both nodes known")
        return
    iroh = iroh_of(status("B"))
    check(iroh.get("endpoint") == "disabled", f"node B reports iroh as disabled (endpoint={iroh.get('endpoint')})")

    # Node A may still hold the connection to the endpoint node B had before
    # its restart: every attempt is recorded, and how many it took.
    reliable = auto_ping("A", "B", ids["B"], 90)
    check(completed(reliable) and reliable.get("transport") == "ya-relay",
          f"ping A to B with the automatic choice completes over ya-relay ({describe(reliable)})")
    check(reliable.get("fallbackReason") is not None,
          f"the fallback reason is reported (fallbackReason={reliable.get('fallbackReason')})")

    code, reliable = ping("A", ids["B"], "iroh")
    check(code != 0, f"ping A to B forced over iroh fails (exit={code}, {describe(reliable)})")

    ticket = iroh_of(cli("A", "find", ids["B"], "--details")[1])
    note(f"node A's lookup of node B's ticket now: status={ticket.get('status')}")

    code, reliable = ping("B", ids["A"])
    check(code == 0 and completed(reliable) and reliable.get("transport") == "ya-relay",
          f"ping B to A completes over ya-relay ({describe(reliable)})")
    cli("A", "routes", ids["B"])


def mixed(old):
    new = "B" if old == "A" else "A"
    for node in (new, old):
        note(f"node {node}: `{version(node)}`")
    check(OLD_RELEASE in version(old) and OLD_RELEASE not in version(new),
          f"node {old} runs yagna {OLD_RELEASE}, node {new} the build with iroh")

    ready = wait_for(120, lambda: (
        lambda s: s if iroh_of(s).get("endpoint") == "ready"
        and iroh_of(s).get("publication") == "acknowledged" else None)(status(new)))
    last = ready or status(new)
    iroh = iroh_of(last)
    check(bool(ready), f"node {new}: endpoint ready and ticket acknowledged "
          f"(endpoint={iroh.get('endpoint')}, publication={iroh.get('publication')}, "
          f"lastError={iroh.get('lastError')})")
    # The CLI of the old release has no --details.
    ids = {new: last.get("nodeId"), old: (cli(old, "status")[1] or {}).get("nodeId")}
    if not all(ids.values()):
        check(False, "node IDs of both nodes known")
        return

    # New node to old node.
    found = wait_for(40, lambda: (
        lambda code, value: value if code == 0 and value else None)(
            *cli(new, "find", ids[old], "--details")))
    ticket = iroh_of(found)
    check(bool(found) and ticket.get("status") == "absent",
          f"node {new} finds node {old} and no ticket of it (status={ticket.get('status')})")
    reliable = auto_ping(new, old, ids[old], 60)
    check(completed(reliable) and reliable.get("transport") == "ya-relay",
          f"ping {new} to {old} with the automatic choice completes over ya-relay ({describe(reliable)})")
    check(reliable.get("fallbackReason") is not None,
          f"the fallback reason is reported (fallbackReason={reliable.get('fallbackReason')})")
    code, reliable = ping(new, ids[old], "iroh")
    check(code != 0, f"ping {new} to {old} forced over iroh fails (exit={code}, {describe(reliable)})")
    code, reliable = ping(new, ids[old], "ya-relay")
    check(code == 0 and completed(reliable) and reliable.get("transport") == "ya-relay",
          f"ping {new} to {old} forced over ya-relay ({describe(reliable)})")

    # Old node to new node: the node record now carries an alternative address.
    code, value = cli(old, "find", ids[new])
    check(code == 0 and bool(value), f"node {old} finds node {new} (exit={code})")
    code, times = old_ping(old, ids[new])
    check(code == 0 and times["reliable"] is not None,
          f"ping {old} to {new} completes on the reliable channel "
          f"(exit={code}, reliable={times['reliable']} ms, unreliable={times['unreliable']} ms)")
    check(times["unreliable"] is not None, f"ping {old} to {new} completes on the unreliable channel")

    _, sessions = cli(new, "sessions", "--details")
    connections = sessions.get("irohConnections") or [] if isinstance(sessions, dict) else []
    check(not connections, f"node {new} has no iroh connection ({len(connections)} listed)")

    times = series(new, ids[old], "ya-relay", forced=False)
    check(len(times) == SERIES,
          f"{SERIES} pings {new} to {old} with the automatic choice completed over ya-relay ({len(times)} did)")
    note_series(f"pings {new} to {old} (new to old) with the automatic choice, over ya-relay", times)
    times = [t for t in (old_ping(old, ids[new])[1]["reliable"] for _ in range(SERIES)) if t is not None]
    check(len(times) == SERIES, f"{SERIES} pings {old} to {new} completed ({len(times)} did)")
    note_series(f"pings {old} to {new} (old to new), reliable channel", times)
    cli(new, "routes", ids[old])

    iroh = iroh_of(status(new))
    check(iroh.get("endpoint") == "ready" and iroh.get("publication") == "acknowledged",
          f"node {new} still has its endpoint ready and its ticket acknowledged at the end "
          f"(endpoint={iroh.get('endpoint')}, publication={iroh.get('publication')})")


def legacy_relay():
    ids = {}
    for node in NODES:
        settled = wait_for(120, lambda: (
            lambda s: s if iroh_of(s).get("endpoint") == "ready"
            and iroh_of(s).get("publication") == "unsupported" else None)(status(node)))
        last = settled or status(node)
        iroh = iroh_of(last)
        ids[node] = last.get("nodeId")
        check(bool(settled), f"node {node}: endpoint ready and publication reported as unsupported "
              f"(endpoint={iroh.get('endpoint')}, publication={iroh.get('publication')}, "
              f"lastError={iroh.get('lastError')}, retryAfterMs={iroh.get('retryAfterMs')})")
    if not all(ids.values()):
        check(False, "node IDs of both nodes known")
        return

    for src, dst in (("A", "B"), ("B", "A")):
        found = wait_for(40, lambda: (
            lambda code, value: value if code == 0 and value else None)(
                *cli(src, "find", ids[dst], "--details")))
        ticket = iroh_of(found)
        check(bool(found) and ticket.get("status") == "absent",
              f"node {src} finds node {dst} and no ticket of it (status={ticket.get('status')})")

    for src, dst in (("A", "B"), ("B", "A")):
        reliable = auto_ping(src, dst, ids[dst], 60)
        check(completed(reliable) and reliable.get("transport") == "ya-relay",
              f"ping {src} to {dst} with the automatic choice completes over ya-relay ({describe(reliable)})")
        check(reliable.get("fallbackReason") is not None,
              f"the fallback reason is reported (fallbackReason={reliable.get('fallbackReason')})")

    code, reliable = ping("A", ids["B"], "iroh")
    check(code != 0, f"ping A to B forced over iroh fails (exit={code}, {describe(reliable)})")

    times = series("A", ids["B"], "ya-relay", forced=False)
    check(len(times) == SERIES,
          f"{SERIES} pings A to B with the automatic choice completed over ya-relay ({len(times)} did)")
    note_series("pings A to B with the automatic choice, over ya-relay", times)
    cli("A", "sessions", "--details")
    cli("A", "routes", ids["B"])

    for node in NODES:
        iroh = iroh_of(status(node))
        note(f"node {node} at the end: endpoint={iroh.get('endpoint')}, publication={iroh.get('publication')}, "
             f"lastError={iroh.get('lastError')}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("phase", choices=["both-on", "b-off", "mixed", "legacy-relay"])
    parser.add_argument("--old", choices=["A", "B"], help="mixed: the node that runs the old release")
    args = parser.parse_args()
    phase = args.phase
    if phase == "mixed" and not args.old:
        parser.error("mixed needs --old A or --old B")
    try:
        {"both-on": both_on, "b-off": b_off, "legacy-relay": legacy_relay,
         "mixed": lambda: mixed(args.old)}[phase]()
    finally:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / f"{phase}.json").write_text(json.dumps(record, indent=1))
        lines = [f"### Daemon iroh transport: {phase}", ""]
        lines += [f"- {line}" for line in summary]
        lines += ["", f"**{'FAILED' if failures else 'passed'}**"] + [f"- failed: {f}" for f in failures] + [""]
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
                f.write("\n".join(lines) + "\n")
    if failures:
        print(f"{len(failures)} check(s) failed")
        sys.exit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
