# ExeUnit endpoint measurement

yagna's ExeUnit endpoints (`YA_EXEUNIT_ENDPOINT`) let the requestor's yagna
call an ExeUnit directly, on a connection of the ExeUnit's own, instead of
through the provider's yagna. `measure.py` compares the two paths on one
machine: the old path (`YA_EXEUNIT_ENDPOINT=off` on both daemons) and the
direct path (`on`), in alternating rounds, and proves in every round which
path the calls took.

It runs everything on 127.0.0.1, without traffic shaping and without any
shared network: a relay (`iroh-relay`) and a directory (`golem-p2p
directory`) of its own, a provider (yagna, ya-provider, the exe-unit with the
VM runtime) and a requestor yagna. The harness is the requestor and uses the
REST API only. Each round starts its nodes from fresh data directories on a
subnet of the run's own, so every daemon reads its `YA_EXEUNIT_ENDPOINT` at
start.

## What a round measures

| figure | how |
| --- | --- |
| activity creation | N activities created and destroyed one after another (ms per create) |
| call round trip | `GET exec/{batch}` (GetExecBatchResults) of a finished small batch, N calls in sequence on one keep-alive HTTP connection: median, p99, max |
| small Exec | `POST exec` of `/bin/true` to its finished result (Exec + one GetExecBatchResults) |
| streamed output | one command writes S MiB to stdout with stream capture; the harness reads it as server-sent events (`Accept: text/event-stream`): seconds from the first to the last output event, MiB/s |
| CPU | CPU seconds (from `/proc/<pid>/stat`) during the stream of the requestor's yagna, the provider's yagna, the ExeUnit and the runtime (ya-runtime-vm and the VM), each on its own |
| memory | resident memory of the ExeUnit and of the requestor's yagna, with the measured activity created and idle |
| guest alone (control) | before the stream, the stream's command with its output to `/dev/null`, timed inside the guest: how fast this boot of the VM is by itself, with nothing crossing the runtime, the ExeUnit or the net |
| endpoint setup, dial | from the logs: the ExeUnit's start to its endpoint registered (it has 5 s), and the activity created to the requestor connected to the ExeUnit |
| wall time | of every phase |

The streamed output is text, with capture format `str`: text is the realistic
case, and with `bin` every event carries a JSON array of numbers, several
bytes on the connection per byte of output. The output is numbered lines of 64
bytes cut at S MiB; the harness checks every byte at its place. A round fails
if a byte is missing, out of place or different.

## Path proof

The harness counts the allowlisted calls it makes on the measured activity
(Exec, GetExecBatchResults, StreamExecBatchResults). Two log lines give the
other side:

* the requestor's yagna, when the link to an ExeUnit ends: `Net: no longer
  dialing the ExeUnit of activity A; calls of all ExeUnit endpoints so far:
  direct D, fallback F, failed X, old path O`;
* the ExeUnit, at shutdown: `ExeUnit endpoint closed; requestor calls
  dispatched D, refused R, failed F`, or `ExeUnit endpoint not used: <why>`.

A direct round is valid if the ExeUnit dispatched every call (refused and
failed 0) and the requestor's net sent every call it counted on the ExeUnit's
connection (old path and fallback 0). The stream of a batch does not end at
its last command's Finished event, so the client closes it there. Such a
stream ends without its last reply: the requestor's net abandons it once it
sees that the client went away, and does not count it, or counts it as failed
if it is still open when the activity ends. The requestor's expected figures
are therefore: direct = the calls besides the streams, failed anywhere from 0
to the streams. An old round is valid if no endpoint was set up: no requestor
line about an ExeUnit link and the ExeUnit's `not used` line. A round whose
path does not match its configuration is invalid and is not counted.

## Payments

yagna is built with its default features (the erc20 driver, as released). Both
sides have fresh unfunded identities; the requestor's daemon runs with
`YAGNA_DEV_SKIP_ALLOCATION_VALIDATION=1`, so its allocation is accepted
without a balance check. The payment network is `sepolia`. On both daemons the
RPC of every chain the driver knows (`<CHAIN>_GETH_ADDR`, sepolia, hoodi,
polygon, mainnet and the others of its config) points at a closed port on
127.0.0.1: no node contacts a chain, and the run depends on none. The harness
samples the TCP connections of the nodes once a second and records any whose
far end is not on 127.0.0.1 (`external_tcp_samples_by_port` in
`results.json`).

Nothing is ever paid. The demand negotiates no debit note acceptance timeout
and no payments during the agreement, so unaccepted debit notes end nothing,
and the agreement expires after 25 minutes, under ya-provider's 30-minute
limit for agreements without them. Each round terminates its agreement.

## VM runtime

The release of ya-runtime-vm (default `v0.5.3`) and the task image (alpine
with coreutils, `examples/transfertest/image`, resolved through
`GOLEM_REGISTRY_URL`) are downloaded once into the cache directory; the image
is checked against its sha3-224 and served to the ExeUnits from 127.0.0.1.
ya-provider and the ExeUnit need `/dev/kvm`.

ya-runtime-vm v0.5.x drops output that is still in the process's stdout pipe
when the process exits (up to 64 KiB, the end of the output). The streaming
command therefore stays alive one second after its output (`sleep 1`,
`--stream-exit-delay`); with `--stream-exit-delay 0` the rounds show the loss
on both paths.

## Running it

```bash
python3 examples/exeunit-endpoint/measure.py --preset smoke \
    --bin-dir ../yagna/target/release-fast --build-profile release-fast \
    --yagna-commit "$(git -C ../yagna rev-parse HEAD)" \
    --relay-bin golem/exeunit-endpoint/p2p-bin/iroh-relay \
    --directory-bin golem/exeunit-endpoint/p2p-bin/golem-p2p
```

`--bin-dir` holds `yagna`, `ya-provider` and `exe-unit` built from one yagna
tree; `examples/exeunit-endpoint/p2p_tools.sh get <yagna tree> <dir>` puts the
relay and the directory of the revisions that tree pins into `<dir>`. Results
go to `golem/exeunit-endpoint/out` (`--out`): `results.json`, `summary.md` and
the logs of every round under `logs/`. `python3 measure.py --help` lists the
other options. Needs Python 3.8 or newer (standard library only) and openssl.

| preset | rounds per configuration | creations | GetExecBatchResults calls | small Execs | streamed | guest alone |
| --- | --- | --- | --- | --- | --- | --- |
| `smoke` | 1 | 3 | 100 | 5 | 8 MiB | 8 MiB |
| `measure` | 7 | 5 | 1000 | 20 | 256 MiB | – |
| `stream` | 15 | – | – | – | 256 MiB | 256 MiB |

`--rounds`, `--creations`, `--calls`, `--exec-trips`, `--stream-mib` and
`--control-mib` override the preset. The `stream` preset is for the streamed
output alone: its rate differs from one round to the next more than between
the paths, so it takes more rounds. For every stream `results.json` also has
the output received in each second (`mib_by_second`), the runtime's CPU time
by thread (`runtime_threads`) and the whole machine's CPU time by kind, steal
included (`machine`). `--max-minutes` starts no round that would end after that
many minutes. The build profile is recorded; with a dev profile the summary
says first that the figures come from an unoptimized build and show only that
the parts work, not speed.

## Runtime built from source

`--runtime-binary <file>` names a `ya-runtime-vm` binary built from the
runtime's repository. The configurations `old-built` and `direct-built` use it
in place of the release's runtime binary, with the guest files of the runtime
release; `--configs` picks the configurations of a run and the order they
alternate in (with `--runtime-binary` the default is `direct,direct-built`).
`--runtime-guest-dir <dir>` names the guest files of the same build (kernel,
initramfs, self-test image), for a runtime whose guest protocol differs from
the release's; they then replace the release's in those configurations.
`--runtime-output-buffer <bytes>` sets `YA_RUNTIME_VM_OUTPUT_BUFFER`, the
guest's buffer for a process's output, in the rounds of the `-built`
configurations; each round records the value.

## Workflow

`.github/workflows/exeunit_endpoint_measure.yml`, started by hand only. It
checks out `scx1332/yagna-dev` at `yagna_ref` (default `golem-p2p`), builds
`yagna`, `ya-provider` and `exe-unit` in one cargo invocation with the profile
of the `build` input (`release-fast`, the default, or `dev-fast`; never the
LTO `release` profile), takes the relay and the directory for the revisions
that checkout pins, and runs the harness. The step summary is `summary.md`;
the artifact holds `results.json`, `summary.md` and the logs.

Caches: the three binaries per profile and yagna commit (the same commit is
not built twice), the dependencies per profile (Swatinem/rust-cache), the
relay and directory per revision pair, the VM runtime and the image. The
workflow uses no secrets and no shared network.
