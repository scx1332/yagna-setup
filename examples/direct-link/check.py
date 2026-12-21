#!/usr/bin/env python3
"""Checks one run of direct_link.yml: the direct link from the requestor's
yagna to the provider's ExeUnit, for one scenario. Exits 1 if a check fails.

Run it after the task, with the nodes stopped (so that the ExeUnit has written
its closing line), from the repository root:

    python3 examples/direct-link/check.py SCENARIO

It reads:

* the requestor's metrics, saved from GET /metrics-api/v1/expose while the
  requestor ran (golem/requestor/link_metrics.txt). The link counters
  (net.exeunit-link.calls.*) appear only once they count something, so a
  missing counter is 0;
* the logs of both yagna daemons (yagna*.log in their data directories);
* the ExeUnit logs (logs/*.log in the activity directories of the provider).

A node of the release under test logs "ExeUnit endpoints on, ..." or
"ExeUnit endpoints off: ..." when its net starts; an old (v0.18.2) node logs
neither. The scenarios:

* new-new: both new. The link carried calls (calls.link > 0) and none failed
  (calls.failed = 0); the ExeUnit registered its endpoint and served calls
  (its closing line counts dispatched calls > 0).
* new-requestor-old-provider: the provider is old. No link counters; the
  requestor never started its side of the links.
* old-requestor-new-provider: the requestor is old. The provider registered
  the ExeUnit's endpoint, and the ExeUnit closed it when the requestor did not
  connect.
* off: both new, YA_EXEUNIT_ENDPOINT=off on both. Both say so, and there are
  no link counters.

The task itself is checked by its own step: it fails the job if it fails.
"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ("new-new", "new-requestor-old-provider", "old-requestor-new-provider", "off")

COUNTERS = ("link", "old_path", "fallback", "failed")
# Prometheus names of net.exeunit-link.calls.* ('.' and '-' become '_').
COUNTER_RE = re.compile(r"^net_exeunit_link_calls_(\w+)(?:\{[^}]*\})?\s+(\d+)\s*$", re.M)

ENDPOINTS_ON = "ExeUnit endpoints on, "
ENDPOINTS_OFF = "ExeUnit endpoints off: switched off (YA_EXEUNIT_ENDPOINT)"
LINKS_STARTED = "Net: ExeUnit links started"
LINKS_BOUND_RE = re.compile(r"Net: endpoint \S+ of the ExeUnit links bound")
EXEUNIT_REGISTERED = "ExeUnit endpoint registered"
PROVIDER_REGISTERED_RE = re.compile(r"ExeUnit endpoint of activity \S+ registered")
NOT_CONNECTED = "ExeUnit endpoint closed: the requestor did not connect within 60 s"
SERVED_RE = re.compile(r"ExeUnit endpoint closed; requestor calls dispatched (\d+), refused (\d+), failed (\d+)")
INFO_RES = [
    re.compile(r"ExeUnit endpoints? .*"),
    re.compile(r"Net: .*ExeUnit.*"),
    re.compile(r"Net: endpoint .*"),
]

failures = []


def check(ok, what):
    print(("PASS: " if ok else "FAIL: ") + what)
    if not ok:
        failures.append(what)


def read_logs(paths):
    text = ""
    for path in sorted(paths):
        text += path.read_text(errors="replace")
    return text


def show(name, files, text, limit=60):
    print(f"---- {name}: {len(files)} log file(s)")
    lines = [line for line in text.splitlines() if any(r.search(line) for r in INFO_RES)]
    for line in lines[:limit]:
        print("     " + line.strip()[:300])
    if len(lines) > limit:
        print(f"     ... {len(lines) - limit} more")


def counters(path):
    if not path.is_file() or not path.read_text().strip():
        return None
    found = {name: 0 for name in COUNTERS}
    for name, value in COUNTER_RE.findall(path.read_text()):
        found[name] = found.get(name, 0) + int(value)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("--requestor", type=Path, default=ROOT / "golem/requestor")
    parser.add_argument("--provider", type=Path, default=ROOT / "golem/provider_0")
    args = parser.parse_args()
    scenario = args.scenario
    print(f"scenario {scenario}")

    requestor_files = list((args.requestor / "yagnadir").glob("yagna*.log"))
    provider_files = list((args.provider / "yagnadir").glob("yagna*.log"))
    exeunit_files = [
        p for p in (args.provider / "providerdir/exe-unit/work").rglob("*.log")
        if p.parent.name == "logs"
    ]
    requestor_log = read_logs(requestor_files)
    provider_log = read_logs(provider_files)
    exeunit_log = read_logs(exeunit_files)
    show("requestor yagna", requestor_files, requestor_log)
    show("provider yagna", provider_files, provider_log)
    show("ExeUnit", exeunit_files, exeunit_log)

    metrics = counters(args.requestor / "link_metrics.txt")
    print(f"---- requestor link counters: {metrics}")

    new_requestor = scenario != "old-requestor-new-provider"
    new_provider = scenario != "new-requestor-old-provider"
    check(bool(requestor_files), "the requestor's yagna log is there")
    check(bool(provider_files), "the provider's yagna log is there")

    # Which build each node runs, from its log.
    if scenario == "off":
        check(ENDPOINTS_OFF in requestor_log, f"requestor: '{ENDPOINTS_OFF}'")
        check(ENDPOINTS_OFF in provider_log, f"provider: '{ENDPOINTS_OFF}'")
    else:
        for name, log, new in (("requestor", requestor_log, new_requestor),
                               ("provider", provider_log, new_provider)):
            if new:
                check(ENDPOINTS_ON in log, f"{name} runs the release under test: '{ENDPOINTS_ON}...'")
            else:
                check("ExeUnit endpoints " not in log, f"{name} runs the old release: no 'ExeUnit endpoints ...'")

    if new_requestor:
        check(metrics is not None, "the requestor's metrics were saved")
        metrics = metrics or {}
    if scenario == "new-new":
        check(metrics.get("link", 0) > 0, f"calls on the link: {metrics.get('link', 0)} > 0")
        check(metrics.get("failed", 0) == 0, f"failed link calls: {metrics.get('failed', 0)} = 0")
        check(EXEUNIT_REGISTERED in exeunit_log, f"ExeUnit: '{EXEUNIT_REGISTERED}'")
        served = [int(d) for d, _, _ in SERVED_RE.findall(exeunit_log)]
        check(sum(served) > 0, f"ExeUnit served requestor calls: dispatched {served} > 0")
    elif scenario in ("new-requestor-old-provider", "off"):
        check(all(metrics.get(name, 0) == 0 for name in COUNTERS),
              f"no link counters: {metrics}")
        if scenario == "new-requestor-old-provider":
            check(LINKS_STARTED not in requestor_log, f"requestor: no '{LINKS_STARTED}'")
            check(not LINKS_BOUND_RE.search(requestor_log),
                  "requestor: no endpoint of the ExeUnit links bound")
    else:  # old-requestor-new-provider
        check(bool(PROVIDER_REGISTERED_RE.search(provider_log)),
              "provider: 'ExeUnit endpoint of activity ... registered'")
        check(EXEUNIT_REGISTERED in exeunit_log, f"ExeUnit: '{EXEUNIT_REGISTERED}'")
        check(NOT_CONNECTED in exeunit_log, f"ExeUnit: '{NOT_CONNECTED}'")

    if failures:
        print(f"{len(failures)} check(s) failed in scenario {scenario}")
        return 1
    print(f"all checks passed in scenario {scenario}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
