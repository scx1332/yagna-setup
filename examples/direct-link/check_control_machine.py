#!/usr/bin/env python3
"""Checks one run of direct_link.yml with the build `control-machine`: the
ExeUnit has an iroh endpoint of its own, the requestor's yagna gets its ticket
(GetExeUnitAddress), admits itself (AddControlMachine) and sends Exec and the
batch result calls straight to the ExeUnit. Exits 1 if a check fails.

Run it after the task, with the nodes stopped, from the repository root:

    python3 examples/direct-link/check_control_machine.py SCENARIO

This build has no counters for the link, so the checks read log lines only:

* the requestor's yagna log: "direct link to the ExeUnit" when the link is
  up. Two more lines are written at debug: "no link to the ExeUnit: ..." when
  it could not be set up, and "..., calling through the provider" for each
  call that failed on the link and was repeated through the provider's yagna.
  A release build of yagna has no debug lines at all (a dev-dependency of the
  package turns on log/release_max_level_info, whatever RUST_LOG says), so on
  such a build these two never show and their absence proves nothing;
* the ExeUnit logs: "ExeUnit link endpoint: <key>" when the endpoint is open,
  "ExeUnit link: call failed" for a call that failed on its side.

What they show and what they do not: once the link is up, the requestor sends
every call of the activity over it and logs each one that fails there (at
debug, see above). No line counts the calls on the link. The calls before that moment (the link is
set up in the background, from the first call on) go through the provider.

The scenarios:

* new-new: the ExeUnit opened its endpoint, the link came up, no call failed
  on it.
* new-requestor-old-provider: the ExeUnit is old. No endpoint, no link; the
  task ran on the present path. That the requestor asked for the address is
  not visible on a release build.
* old-requestor-new-provider: the requestor is old. The ExeUnit opened its
  endpoint; nothing connected.
* off: both new, YA_NET_IROH_ENABLED=false on both. No endpoint, no link.

The task itself is checked by its own step: it fails the job if it fails.
"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ("new-new", "new-requestor-old-provider", "old-requestor-new-provider", "off")

LINK_UP_RE = re.compile(r"Activity (\S+): direct link to the ExeUnit")
NO_LINK_RE = re.compile(r"Activity (\S+): no link to the ExeUnit: (.*)")
REPEATED_RE = re.compile(r"Activity (\S+): (.*), calling through the provider")
ENDPOINT_RE = re.compile(r"ExeUnit link endpoint: (\S+)")
CALL_FAILED = "ExeUnit link: call failed"
# Printed, not checked: the link can come up on direct addresses without them.
NOTES = (
    "Cannot open the ExeUnit link endpoint",
    "ExeUnit link: iroh relay SRV lookup failed",
    "ExeUnit link: no iroh relay connection yet",
)
SHOWN_RES = [
    re.compile(r"ExeUnit link"),
    re.compile(r"link to the ExeUnit"),
    re.compile(r"calling through the provider"),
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


def show(name, files, text, limit=40):
    print(f"---- {name}: {len(files)} log file(s)")
    lines = [line for line in text.splitlines() if any(r.search(line) for r in SHOWN_RES)]
    for line in lines[:limit]:
        print("     " + line.strip()[:300])
    if len(lines) > limit:
        print(f"     ... {len(lines) - limit} more")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("--requestor", type=Path, default=ROOT / "golem/requestor")
    parser.add_argument("--provider", type=Path, default=ROOT / "golem/provider_0")
    args = parser.parse_args()
    scenario = args.scenario
    print(f"scenario {scenario}, build control-machine")

    requestor_files = list((args.requestor / "yagnadir").glob("yagna*.log"))
    exeunit_files = [
        p for p in (args.provider / "providerdir/exe-unit/work").rglob("*.log")
        if p.parent.name == "logs"
    ]
    requestor_log = read_logs(requestor_files)
    exeunit_log = read_logs(exeunit_files)
    show("requestor yagna", requestor_files, requestor_log)
    show("ExeUnit", exeunit_files, exeunit_log)

    up = LINK_UP_RE.findall(requestor_log)
    no_link = NO_LINK_RE.findall(requestor_log)
    repeated = REPEATED_RE.findall(requestor_log)
    endpoints = ENDPOINT_RE.findall(exeunit_log)
    failed_calls = exeunit_log.count(CALL_FAILED)
    for note in NOTES:
        for name, log in (("requestor", requestor_log), ("ExeUnit", exeunit_log)):
            if note in log:
                print(f"NOTE: {name}: '{note}' x{log.count(note)}")

    check(bool(requestor_files), "the requestor's yagna log is there")
    check(bool(exeunit_files), "an ExeUnit log is there")

    new_requestor = scenario != "old-requestor-new-provider"
    new_exeunit = scenario not in ("new-requestor-old-provider", "off")
    if new_exeunit:
        check(len(endpoints) >= 1, f"ExeUnit opened its link endpoint: {len(endpoints)} line(s)")
    else:
        check(not endpoints, f"no ExeUnit link endpoint: {len(endpoints)} line(s)")

    if scenario == "new-new":
        check(len(up) >= 1, f"requestor: the link came up for {len(set(up))} activity(ies)")
        check(not no_link, f"requestor: no link that could not be set up: {no_link}")
        check(not repeated,
              f"requestor: no call failed on the link and was repeated: {len(repeated)}")
        check(failed_calls == 0, f"ExeUnit: no call failed on the link: {failed_calls}")
    elif scenario == "new-requestor-old-provider":
        print(f"NOTE: requestor: 'no link to the ExeUnit' lines (debug): {no_link[:2]}")
        check(not up, f"requestor: no link came up: {len(up)}")
        check(not repeated, f"requestor: no call was sent on a link: {len(repeated)}")
    else:  # old requestor, or the link switched off
        check(not up and not no_link and not repeated,
              f"requestor: no line of the link: up {len(up)}, none {len(no_link)}, "
              f"repeated {len(repeated)}")
        if not new_requestor:
            check(failed_calls == 0, f"ExeUnit: no call on the link failed: {failed_calls}")

    if failures:
        print(f"{len(failures)} check(s) failed in scenario {scenario}")
        return 1
    print(f"all checks passed in scenario {scenario}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
