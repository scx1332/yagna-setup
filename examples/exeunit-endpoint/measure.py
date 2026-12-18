#!/usr/bin/env python3
"""ExeUnit endpoints of yagna: the requestor's calls on the old path (through
the provider's yagna) against the direct path (straight to the ExeUnit), on
one machine.

Starts a local iroh relay and a local golem-p2p directory once, then runs
rounds that alternate the two configurations (old, direct, old, direct ...):

* old:    YA_EXEUNIT_ENDPOINT=off on both yagna daemons;
* direct: YA_EXEUNIT_ENDPOINT=on on both.

Each round starts from fresh data directories: a requestor yagna, a provider
yagna with ya-provider and the real exe-unit with the VM runtime
(ya-runtime-vm), all on 127.0.0.1 on a subnet of their own. The harness is the
requestor and uses yagna's REST API only (market, payment, activity).

Payments: the erc20 driver as released, unfunded throwaway identities on both
sides, the requestor's daemon with YAGNA_DEV_SKIP_ALLOCATION_VALIDATION=1 (its
allocation is accepted without a balance check). The RPC of every chain the
driver knows is pointed at a closed port on 127.0.0.1, so no node contacts a
chain and the run depends on none. Nothing is
ever paid: the demand negotiates no debit note acceptance timeout and no
mid-agreement payments, so unaccepted debit notes end nothing, and the
agreement lasts less than 30 minutes, the provider's limit without them.

A round measures:

* activity creation: N activities created and destroyed one after another;
* call round trip: GetExecBatchResults of a finished small batch, N calls in
  sequence on one keep-alive HTTP connection; and Exec of a small command to
  its finished result;
* streamed output: one command writes S MiB of text to stdout with stream
  capture, read as server-sent events; the bytes are checked;
* CPU seconds of the requestor's yagna, the provider's yagna, the ExeUnit and
  the runtime during the stream; resident memory of the ExeUnit and of the
  requestor's yagna with the activity created and idle;
* the wall time of every phase.

Every round proves its path from the logs: in a direct round the ExeUnit's
endpoint dispatched every allowlisted call of the activity and the requestor's
net sent none on the old path or in fallback (see prove_path); in an old round
no endpoint was set up and the requestor kept no connection to an ExeUnit. A
round whose path does not match its configuration is invalid and not counted.

Writes results.json and summary.md (for $GITHUB_STEP_SUMMARY) into --out, with
the logs of every round under logs/.

Needs Python 3.8+, openssl, /dev/kvm access, and:
  --bin-dir        yagna, ya-provider and exe-unit built from one yagna tree
  --relay-bin      iroh-relay (server feature)
  --directory-bin  golem-p2p (the CLI, for `golem-p2p directory`)
Downloads the VM runtime release and the task image once into --cache-dir.

With --runtime-binary, a runtime binary built from source replaces the
release's in the "-built" configurations; the release's guest files stay,
unless --runtime-guest-dir names a directory with the guest files of the
same build (kernel, initramfs, self-test image).
--runtime-output-buffer sets YA_RUNTIME_VM_OUTPUT_BUFFER for those rounds.

  python3 measure.py --preset smoke --bin-dir .../target/release-fast \\
      --build-profile release-fast --relay-bin .../iroh-relay \\
      --directory-bin .../golem-p2p --work-dir golem/exeunit-endpoint/work \\
      --out golem/exeunit-endpoint/out
"""

import argparse
import hashlib
import http.client
import http.server
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HARNESS_VERSION = 2

PRESETS = {
    # Proves that every part runs: a few minutes even on a dev build.
    "smoke": {
        "rounds": 1,
        "creations": 3,
        "calls": 100,
        "exec_trips": 5,
        "stream_mib": 8,
        "control_mib": 8,
    },
    # The design values. 7 rounds of each configuration: about 2 minutes a
    # round on a GitHub runner (an estimate, see the README), under 40
    # minutes of measuring.
    "measure": {
        "rounds": 7,
        "creations": 5,
        "calls": 1000,
        "exec_trips": 20,
        "stream_mib": 256,
        "control_mib": 0,
    },
    # The streamed output alone, in more rounds: its rate differs from one
    # round to the next more than between the paths. Before the stream the
    # guest writes the same output to /dev/null (the control).
    "stream": {
        "rounds": 15,
        "creations": 0,
        "calls": 0,
        "exec_trips": 0,
        "stream_mib": 256,
        "control_mib": 256,
    },
}

# Configuration -> YA_EXEUNIT_ENDPOINT of both daemons. With "-built" the
# plugin's runtime is the binary of --runtime-binary instead of the release's.
CONFIGS = {"old": "off", "direct": "on", "old-built": "off", "direct-built": "on"}


def is_built(config):
    return config.endswith("-built")

DEFAULT_RUNTIME_VERSION = "v0.5.3"
# golem/alpine with coreutils (examples/transfertest/image), as the transfer
# test uses it.
DEFAULT_IMAGE_HASH = "bbeda53ac70424285a5e40329b87868ecfe80f1e85a93a05404a51ab"
DEFAULT_REGISTRY = "https://registry.golem.network"
DEFAULT_PAYMENT_NETWORK = "sepolia"
# The chains of the erc20 driver's payment config (config-payments.toml).
ERC20_CHAINS = ("mainnet", "goerli", "holesky", "mumbai", "polygon", "amoy", "sepolia", "hoodi")

# The streamed output is text: numbered lines of 64 bytes (a 12-digit line
# number, a space, this text, a newline), cut at S MiB by `head -c`. The
# numbers let the harness check every byte at its place and name any missing
# range.
STREAM_TEXT = b"exeunit endpoint measurement: the quick brown fox."
LINE_BYTES = 64
assert 12 + 1 + len(STREAM_TEXT) + 1 == LINE_BYTES


def stream_line(number):
    return b"%012d %s\n" % (number, STREAM_TEXT)


def stream_bytes(start, length):
    """The command's output from byte `start`, `length` bytes."""
    first, last = start // LINE_BYTES, (start + length - 1) // LINE_BYTES
    blob = b"".join(stream_line(i) for i in range(first, last + 1))
    offset = start - first * LINE_BYTES
    return blob[offset:offset + length]


def stream_offset(data):
    """Where `data` (a piece of the output) starts, from the number of its
    first whole line; None if it holds none."""
    nl = data.find(b"\n")
    head = data[nl + 1:nl + 13]
    if nl < 0 or len(head) < 12 or not head.isdigit():
        return None
    return int(head) * LINE_BYTES - (nl + 1)

CAPTURE_FORMAT = "str"
CAPTURE_FORMAT_REASON = (
    "Text output is the realistic case. With format str each event carries "
    "the output as a JSON string; with bin it is a JSON array of numbers, "
    "several bytes per byte on the SSE connection."
)

# Requestor-side lines that show a link to an ExeUnit (any activity).
LINK_LINES = (
    "ExeUnit endpoint of activity",
    "connected to the ExeUnit of activity",
    "no longer dialing the ExeUnit of activity",
)


class RoundFailed(Exception):
    pass


class Interrupted(BaseException):
    """SIGINT or SIGTERM: the round stops, its processes are stopped."""


def log(msg):
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


LOG_TIME = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+[+-]\d{4}) ", re.M)


def log_time(text, needle):
    """Time of the first log line of yagna's format that contains `needle`."""
    pos = text.find(needle)
    if pos < 0:
        return None
    start = text.rfind("\n", 0, pos) + 1
    m = LOG_TIME.match(text, start)
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S.%f%z") if m else None


def ms_between(a, b):
    return round((b - a).total_seconds() * 1000, 1) if a and b else None


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(what, timeout, check, interval=0.25):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except Exception as e:  # noqa: BLE001 - reported on timeout
            last = e
        time.sleep(interval)
    raise RoundFailed(f"{what}: not within {timeout} s" + (f" ({last})" if last else ""))


def percentile(values, p):
    """Nearest-rank percentile."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(-(-p * len(s) // 100)) - 1))
    return s[k]


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# --- processes ---------------------------------------------------------------

CLK_TCK = os.sysconf("SC_CLK_TCK")


def proc_stat(pid):
    """(ppid, comm, utime+stime ticks, starttime) of a process, or None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode(errors="replace")
    except OSError:
        return None
    lp, rp = data.find("("), data.rfind(")")
    comm = data[lp + 1:rp]
    fields = data[rp + 2:].split()
    # fields[0] is the state (field 3 of stat).
    return int(fields[1]), comm, int(fields[11]) + int(fields[12]), int(fields[19])


def proc_table():
    table = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            st = proc_stat(int(entry))
            if st:
                table[int(entry)] = st
    return table


def descendants(root, table=None):
    table = table if table is not None else proc_table()
    children = {}
    for pid, (ppid, _, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        for child in children.get(pid, []):
            out.append(child)
            todo.append(child)
    return out


def cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().split(b"\0")
    except OSError:
        return []


def rss_kib(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return None


def cpu_ticks(pid):
    st = proc_stat(pid)
    return st[2] if st else None


def thread_ticks(pid):
    """utime+stime ticks of every thread of a process: {tid: (comm, ticks)}."""
    out = {}
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return out
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/stat", "rb") as f:
                data = f.read().decode(errors="replace")
        except OSError:
            continue
        lp, rp = data.find("("), data.rfind(")")
        fields = data[rp + 2:].split()
        out[int(tid)] = (data[lp + 1:rp], int(fields[11]) + int(fields[12]))
    return out


def host_cpu_ticks():
    """The machine's CPU time by kind, from the first line of /proc/stat."""
    try:
        with open("/proc/stat") as f:
            fields = f.readline().split()
    except OSError:
        return {}
    names = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
    return dict(zip(names, map(int, fields[1:])))


def _remote_tcp():
    """socket inode -> (remote address, remote port, state) of TCP sockets
    whose remote end is set."""
    out = {}
    for name, width in (("/proc/net/tcp", 8), ("/proc/net/tcp6", 32)):
        try:
            with open(name) as f:
                next(f)
                for line in f:
                    parts = line.split()
                    addr, port = parts[2].split(":")
                    if int(addr, 16) == 0:
                        continue
                    if width == 8:
                        ip = socket.inet_ntop(socket.AF_INET, bytes.fromhex(addr)[::-1])
                    else:
                        raw = bytes.fromhex(addr)
                        raw = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
                        ip = socket.inet_ntop(socket.AF_INET6, raw)
                    out[parts[9]] = (ip, int(port, 16), parts[3])
        except OSError:
            pass
    return out


def _is_local(ip):
    return ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1") or ip.startswith("::ffff:127.")


class ExternalTcp:
    """Samples the TCP connections of some processes (and their descendants)
    whose remote end is not on 127.0.0.0/8 or ::1. Keeps remote ports only."""

    def __init__(self, roots):
        self.roots = roots
        self.ports = {}
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def sample(self):
        table = proc_table()
        pids = set()
        for root in self.roots():
            pids.add(root)
            pids.update(descendants(root, table))
        inodes = set()
        for pid in pids:
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                    if target.startswith("socket:["):
                        inodes.add(target[8:-1])
            except OSError:
                continue
        seen = set()
        for inode, (ip, port, _state) in _remote_tcp().items():
            if inode in inodes and not _is_local(ip):
                seen.add((ip, port))
        for _ip, port in seen:
            self.ports[port] = self.ports.get(port, 0) + 1

    def loop(self):
        while not self.stop_event.wait(1.0):
            try:
                self.sample()
            except Exception:  # noqa: BLE001 - a sample may race with exits
                pass

    def close(self):
        self.stop_event.set()
        self.thread.join(5)
        return {str(k): v for k, v in sorted(self.ports.items())}


class Proc:
    """A process this harness started; its output goes to a log file."""

    def __init__(self, name, argv, env, cwd, log_path):
        self.name = name
        self.log_path = Path(log_path)
        self.log_file = open(self.log_path, "ab")
        self.p = subprocess.Popen(
            [str(a) for a in argv],
            env=env,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.pid = self.p.pid

    def alive(self):
        return self.p.poll() is None

    def text(self):
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return ""

    def wait_for_line(self, pattern, timeout, what=None):
        rx = re.compile(pattern)

        def found():
            m = rx.search(self.text())
            if m:
                return m
            if not self.alive():
                raise RoundFailed(f"{self.name} exited with {self.p.returncode}")
            return None

        return wait_until(what or f"{self.name}: {pattern}", timeout, found)

    def stop(self, timeout=30):
        """SIGTERM, then SIGKILL; also kills what is left of its own
        descendants (by PID, checked against their start time)."""
        table = proc_table()
        left = [(pid, table[pid][3]) for pid in descendants(self.pid, table)]
        if self.alive():
            try:
                self.p.send_signal(signal.SIGTERM)
                self.p.wait(timeout)
            except subprocess.TimeoutExpired:
                log(f"{self.name}: still running after {timeout} s, killing it")
                self.p.kill()
                self.p.wait(10)
        for pid, start in left:
            st = proc_stat(pid)
            if st and st[3] == start:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self.log_file.close()
        return self.p.returncode


# --- HTTP --------------------------------------------------------------------


class Api:
    """yagna's REST API with an app key, on one keep-alive connection."""

    def __init__(self, url, key):
        u = urllib.parse.urlsplit(url)
        self.host, self.port, self.key = u.hostname, u.port, key
        self.conn = None

    def connection(self, timeout=120):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def headers(self, extra=None):
        h = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        h.update(extra or {})
        return h

    def call(self, method, path, body=None, timeout=120, conn=None, ok=(200, 201, 204)):
        """Returns the decoded JSON answer (or None). Raises RoundFailed."""
        own = conn is None
        for attempt in (1, 2):
            c = conn or self.conn or self.connection(timeout)
            if own:
                self.conn = c
            c.timeout = timeout
            if c.sock is not None:
                c.sock.settimeout(timeout)
            data = None if body is None else json.dumps(body).encode()
            headers = self.headers({"Content-Type": "application/json"} if data else None)
            try:
                c.request(method, path, body=data, headers=headers)
                resp = c.getresponse()
                raw = resp.read()
            except (http.client.HTTPException, OSError) as e:
                c.close()
                if own:
                    self.conn = None
                # A stale keep-alive connection: one more try on a new one,
                # but only for a request that cannot have run.
                if attempt == 1 and own and isinstance(e, (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError)) and method == "GET":
                    continue
                raise RoundFailed(f"{method} {path}: {e}")
            if resp.status not in ok:
                raise RoundFailed(f"{method} {path}: {resp.status} {raw[:500]!r}")
            if not raw:
                return None
            try:
                return json.loads(raw)
            except ValueError:
                return raw.decode(errors="replace")
        raise RoundFailed(f"{method} {path}: no answer")


class ImageServer:
    """Serves the task image on 127.0.0.1, so that the ExeUnits download it
    from here and not from the registry in every round."""

    def __init__(self, path):
        image = Path(path)

        class Handler(http.server.BaseHTTPRequestHandler):
            # Keep-alive, as the transfer client expects of a web server.
            protocol_version = "HTTP/1.1"

            def answer(self, body):
                if self.path != "/image.gvmi":
                    self.send_error(404)
                    return
                size = image.stat().st_size
                start, end = 0, size - 1
                m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                if m:
                    start = int(m.group(1))
                    end = min(end, int(m.group(2))) if m.group(2) else end
                    if start > end:
                        self.send_error(416)
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                if not body:
                    return
                with open(image, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        block = f.read(min(left, 1 << 20))
                        if not block:
                            break
                        self.wfile.write(block)
                        left -= len(block)

            def do_GET(self):  # noqa: N802
                try:
                    self.answer(True)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_HEAD(self):  # noqa: N802
                self.answer(False)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/image.gvmi"

    def close(self):
        self.server.shutdown()


def download(url, dest, timeout=300):
    tmp = Path(str(dest) + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "exeunit-endpoint-measure"})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp.rename(dest)


# --- setup ---------------------------------------------------------------------


def prepare_runtime(args, work, built):
    """The VM runtime release (cached), unpacked, and a plugin descriptor that
    points at our exe-unit; if `built`, with the --runtime-binary file in
    place of the release's runtime binary, next to the release's guest files."""
    version = args.runtime_version
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    name = f"ya-runtime-vm-linux-{version}"
    tarball = cache / f"{name}.tar.gz"
    if not tarball.exists():
        url = f"https://github.com/golemfactory/ya-runtime-vm/releases/download/{version}/{name}.tar.gz"
        log(f"downloading the VM runtime {version}")
        download(url, tarball)
    kind = "built" if built else "release"
    dest = work / f"runtime-{kind}"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(tarball) as t:
        for member in t.getmembers():
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep):
                raise SystemExit(f"runtime archive: unexpected path {member.name}")
        t.extractall(dest)
    root = dest / name
    descriptors = json.loads((root / "ya-runtime-vm.json").read_text())
    plugins = work / f"plugins-{kind}"
    plugins.mkdir(exist_ok=True)
    guest = {}
    for d in descriptors:
        runtime = (root / d["runtime-path"]).resolve()
        if built:
            # A copy, not a link: the runtime finds the guest files next to
            # its own path.
            runtime.unlink()
            shutil.copy2(args.runtime_binary, runtime)
            if args.runtime_guest_dir:
                # The guest files of the same build, by the release's names.
                for old in sorted((runtime.parent / "runtime").iterdir()):
                    new = Path(args.runtime_guest_dir) / old.name
                    if not new.is_file():
                        raise SystemExit(f"--runtime-guest-dir: no {old.name}")
                    old.unlink()
                    shutil.copy2(new, old)
                    guest[old.name] = sha256_of(old)
        d["supervisor-path"] = str(Path(args.bin_dir).resolve() / "exe-unit")
        d["runtime-path"] = str(runtime)
    (plugins / "ya-runtime-vm.json").write_text(json.dumps(descriptors, indent=2))
    return {
        "version": version,
        "descriptor_version": descriptors[0].get("version"),
        "archive_sha256": sha256_of(tarball),
        "binary": kind,
        # sha256 of guest files taken from --runtime-guest-dir.
        "guest_files": guest,
        "plugins": str(plugins),
    }


def prepare_image(args):
    """The task image (cached), checked against its sha3-224."""
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    image = cache / f"image-{args.image_hash}.gvmi"

    def matches():
        h = hashlib.sha3_224()
        with open(image, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return h.hexdigest() == args.image_hash

    source = "cache"
    if not image.exists() or not matches():
        query = f"{args.registry.rstrip('/')}/v1/image/info?count=true&hash={args.image_hash}"
        log("resolving the task image")
        with urllib.request.urlopen(query, timeout=60) as r:
            info = json.loads(r.read())
        if info.get("sha3") != args.image_hash:
            raise SystemExit(f"registry answered another image: {info}")
        log("downloading the task image")
        download(info["http"], image)
        if not matches():
            image.unlink()
            raise SystemExit("task image: sha3-224 does not match")
        source = "registry"
    return image, {"sha3_224": args.image_hash, "bytes": image.stat().st_size, "source": source}


class Network:
    """The local relay and directory."""

    def __init__(self, args, work, logs):
        tls = work / "tls"
        tls.mkdir(parents=True)
        cmds = [
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes", "-days", "2", "-subj", "/CN=exeunit-endpoint test CA",
             "-keyout", "ca.key", "-out", "ca.pem"],
            ["openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-subj", "/CN=localhost", "-keyout", "relay.key", "-out", "relay.csr"],
            ["openssl", "x509", "-req", "-in", "relay.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
             "-CAcreateserial", "-days", "2", "-extfile", "relay.ext", "-out", "relay.pem"],
        ]
        (tls / "relay.ext").write_text(
            "subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
        )
        for cmd in cmds:
            subprocess.run(cmd, cwd=tls, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ca = tls / "ca.pem"
        self.relay_port, relay_http = free_port(), free_port()
        (work / "relay.toml").write_text(
            "enable_relay = true\n"
            f'http_bind_addr = "127.0.0.1:{relay_http}"\n'
            "enable_quic_addr_discovery = false\n"
            "enable_metrics = false\n\n"
            "[tls]\n"
            f'https_bind_addr = "127.0.0.1:{self.relay_port}"\n'
            'hostname = "localhost"\n'
            'cert_mode = "Manual"\n'
            f'manual_cert_path = "{tls / "relay.pem"}"\n'
            f'manual_key_path = "{tls / "relay.key"}"\n'
        )
        env = {"PATH": "/usr/bin:/bin", "RUST_LOG": "info", "HOME": str(work)}
        self.relay = self.directory = None
        self.dir_port = free_port()

        def relay_up():
            with socket.create_connection(("127.0.0.1", self.relay_port), timeout=1):
                return True

        def directory_up():
            c = http.client.HTTPConnection("127.0.0.1", self.dir_port, timeout=2)
            c.request("GET", "/health")
            return c.getresponse().status == 200

        try:
            self.relay = Proc("relay", [args.relay_bin, "--config-path", work / "relay.toml"], env, work,
                              logs / "relay.log")
            self.directory = Proc(
                "directory",
                [args.directory_bin, "directory", "--listen", f"127.0.0.1:{self.dir_port}", "--neighbours"],
                env, work, logs / "directory.log",
            )
            wait_until("relay listens", 30, relay_up)
            wait_until("directory answers", 30, directory_up)
        except BaseException:
            self.stop()
            raise

    def env(self):
        return {
            "YA_NET_RELAY_URLS": f"https://127.0.0.1:{self.relay_port},quic=off",
            "YA_NET_DIRECTORY_URLS": f"http://127.0.0.1:{self.dir_port}/",
            "YA_NET_RELAY_CA": str(self.ca),
            "YA_NET_P2P_BIND_ADDR": "127.0.0.1:0",
        }

    def stop(self):
        for proc in (self.directory, self.relay):
            if proc:
                proc.stop()


# --- one round -------------------------------------------------------------------


class Round:
    def __init__(self, ctx, index, config):
        self.ctx, self.args = ctx, ctx.args
        self.index, self.config = index, config
        self.runtime = ctx.runtimes[is_built(config)]
        # YA_RUNTIME_VM_OUTPUT_BUFFER of the round, None: not set.
        self.output_buffer = ctx.args.runtime_output_buffer if is_built(config) else None
        self.name = f"round-{index:02d}-{config}"
        self.dir = ctx.work / self.name
        self.logs = ctx.out / "logs" / self.name
        self.procs = {}
        self.result = {
            "index": index,
            "config": config,
            "yagna_exeunit_endpoint": CONFIGS[config],
            "runtime_binary": self.runtime["binary"],
            "runtime_guest_files": bool(self.runtime["guest_files"]),
            "runtime_output_buffer": self.output_buffer,
            "valid": False,
            "failed": None,
            "phases_s": {},
        }
        self.phases = self.result["phases_s"]
        # Allowlisted calls of the measured activity, as the REST calls that
        # make them: POST exec (Exec), GET exec (GetExecBatchResults), GET
        # exec as SSE (StreamExecBatchResults).
        self.calls = {"Exec": 0, "GetExecBatchResults": 0, "StreamExecBatchResults": 0}

    # -- helpers

    def phase(self, name):
        rnd = self

        class Phase:
            def __enter__(self):
                self.t = time.monotonic()
                log(f"{rnd.name}: {name}")

            def __exit__(self, *exc):
                rnd.phases[name] = round(time.monotonic() - self.t, 3)

        return Phase()

    def node_env(self, node, gsb, api, appkey):
        home = self.dir / node
        env = {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "YAGNA_DATADIR": str(home / "yagnadir"),
            "GSB_URL": f"tcp://127.0.0.1:{gsb}",
            "YAGNA_API_URL": f"http://127.0.0.1:{api}",
            "YAGNA_AUTOCONF_APPKEY": appkey,
            "YAGNA_APPKEY": appkey,
            "YA_EXEUNIT_ENDPOINT": CONFIGS[self.config],
            "YA_CONSENT_INTERNAL": "allow",
            "YA_CONSENT_EXTERNAL": "allow",
            "YA_PAYMENT_NETWORK": self.args.payment_network,
            # Offers again every few seconds, should one broadcast be missed.
            "MEAN_CYCLIC_BCAST_INTERVAL": "10sec",
        }
        # The RPC of every chain the erc20 driver knows: a closed port on
        # this machine, so that no node contacts any chain.
        env.update({f"{chain.upper()}_GETH_ADDR": self.ctx.chain_rpc for chain in ERC20_CHAINS})
        env.update(self.ctx.network.env())
        return env

    def start_yagna(self, node, extra=None):
        gsb, api = free_port(), free_port()
        appkey = secrets.token_hex(16)
        env = self.node_env(node, gsb, api, appkey)
        env.update(extra or {})
        (self.dir / node / "yagnadir").mkdir(parents=True)
        proc = Proc(
            f"{node} yagna",
            [self.ctx.bins["yagna"], "service", "run", "--disable-metrics-push", "--no-clock-check"],
            env, self.dir / node, self.logs / f"{node}-yagna.log",
        )
        self.procs[f"{node}_yagna"] = proc
        api_client = Api(env["YAGNA_API_URL"], appkey)
        me = wait_until(f"{node} yagna answers", 60, lambda: api_client.call("GET", "/me", timeout=5))
        return proc, api_client, env, me["identity"]

    def yagna_cli(self, env, *argv, timeout=60):
        r = subprocess.run([str(self.ctx.bins["yagna"]), *argv], env=env, cwd=env["HOME"],
                           capture_output=True, text=True, timeout=timeout)
        with open(self.logs / "cli.log", "a") as f:
            f.write(f"$ yagna {' '.join(argv)}\n{r.stdout}{r.stderr}(exit {r.returncode})\n")
        if r.returncode != 0:
            raise RoundFailed(f"yagna {' '.join(argv)}: exit {r.returncode}: {r.stderr.strip()[-300:]}")
        return r.stdout

    def provider_cli(self, env, *argv):
        r = subprocess.run([str(self.ctx.bins["ya-provider"]), *argv], env=env, cwd=env["HOME"],
                           capture_output=True, text=True, timeout=120)
        with open(self.logs / "cli.log", "a") as f:
            f.write(f"$ ya-provider {' '.join(argv)}\n{r.stdout}{r.stderr}(exit {r.returncode})\n")
        if r.returncode != 0:
            raise RoundFailed(f"ya-provider {' '.join(argv)}: exit {r.returncode}: {r.stderr.strip()[-300:]}")
        return r.stdout

    # -- the round

    def run(self):
        self.dir.mkdir(parents=True)
        self.logs.mkdir(parents=True)
        started = time.monotonic()
        external = ExternalTcp(lambda: [p.pid for p in list(self.procs.values()) if p.alive()])
        try:
            self.start_nodes()
            self.negotiate()
            self.creations()
            self.measured_activity()
            self.result["failed"] = None
        except Exception as e:  # noqa: BLE001 - the round is reported as failed
            self.result["failed"] = f"{type(e).__name__}: {e}"
            log(f"{self.name}: FAILED: {e}")
            if not isinstance(e, RoundFailed):
                traceback.print_exc()
        except Interrupted as e:
            self.result["failed"] = f"interrupted: {e}"
            log(f"{self.name}: interrupted, stopping its processes")
            raise
        finally:
            with self.phase("teardown"):
                self.teardown()
            # Remote ports of connections outside 127.0.0.1 seen in the
            # once-a-second samples (count of samples per port).
            self.result["external_tcp_samples_by_port"] = external.close()
            self.result["wall_s"] = round(time.monotonic() - started, 3)
        if self.result["failed"] is None:
            self.prove_path()
        return self.result

    def start_nodes(self):
        with self.phase("start_nodes"):
            # The requestor first: the provider's first offer broadcast then
            # reaches it.
            _, self.req, self.req_env, self.req_id = self.start_yagna(
                "requestor", {"YAGNA_DEV_SKIP_ALLOCATION_VALIDATION": "1"})
            _, self.prov, self.prov_env, self.prov_id = self.start_yagna("provider")
            self.result["requestor_id"] = self.req_id
            self.result["provider_id"] = self.prov_id
            penv = dict(self.prov_env)
            if self.output_buffer is not None:
                # ya-provider passes its environment on to the ExeUnit, and
                # the ExeUnit to the runtime.
                penv["YA_RUNTIME_VM_OUTPUT_BUFFER"] = str(self.output_buffer)
            penv.update({
                "DATA_DIR": str(self.dir / "provider" / "providerdir"),
                "EXE_UNIT_PATH": str(Path(self.runtime["plugins"]) / "*.json"),
                "SUBNET": self.ctx.subnet,
                "NODE_NAME": f"measure-provider-{self.index}",
                # The image comes from the harness on 127.0.0.1.
                "YA_TRANSFER_ALLOWED_IPS": "127.0.0.1/32",
                # The hardware profile offered: small, so that it fits any runner.
                "YA_RT_CORES": "2",
                "YA_RT_MEM": "1.0",
                "YA_RT_STORAGE": "4.0",
            })
            self.provider_cli(penv, "preset", "create", "--no-interactive", "--preset-name", "vm",
                              "--exe-unit", "vm", "--pricing", "linear",
                              "--price", "duration=0.0001", "--price", "cpu=0.0001",
                              "--price", "initial=0")
            self.provider_cli(penv, "preset", "activate", "vm")
            presets = self.provider_cli(penv, "preset", "active")
            for other in re.findall(r"^\s*(\S+)\s*$", presets, re.M):
                if other not in ("vm",) and not other.startswith("-") and other.isidentifier():
                    try:
                        self.provider_cli(penv, "preset", "deactivate", other)
                    except RoundFailed:
                        pass
            self.agent = Proc("ya-provider", [self.ctx.bins["ya-provider"], "run"], penv,
                              penv["HOME"], self.logs / "ya-provider.log")
            self.procs["ya_provider"] = self.agent

    def negotiate(self):
        with self.phase("payment_setup"):
            net = self.args.payment_network
            # An unfunded throwaway account: registered with the driver, never
            # used to pay.
            self.yagna_cli(self.req_env, "payment", "init", "--sender", "--network", net)
            timeout = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            alloc = self.req.call("POST", "/payment-api/v1/allocations", {
                "totalAmount": "1",
                "spentAmount": "0",
                "remainingAmount": "0",
                "makeDeposit": False,
                "paymentPlatform": {"driver": "erc20", "network": net},
                "address": self.req_id,
                "timeout": timeout,
            })
            self.allocation = alloc["allocationId"]
            deco = self.req.call("GET", f"/payment-api/v1/demandDecorations?allocationIds={self.allocation}")
            platforms = [m.group(1) for m in (re.fullmatch(r"golem\.com\.payment\.platform\.(.+)\.address", p["key"])
                                               for p in deco.get("properties", [])) if m]
            if len(platforms) != 1:
                raise RoundFailed(f"demand decorations: {deco}")
            # The requestor names the platform it pays on.
            self.platform = platforms[0]
            self.result["payment_platform"] = self.platform

        with self.phase("market"):
            # Under the provider's 30 min limit for agreements without debit
            # note acceptance.
            expires = datetime.now(timezone.utc) + timedelta(minutes=25)
            props = {
                "golem.node.debug.subnet": self.ctx.subnet,
                "golem.srv.comp.expiration": int(expires.timestamp() * 1000),
                "golem.srv.comp.task_package": f"hash:sha3:{self.args.image_hash}:{self.ctx.image_server.url}",
                "golem.srv.comp.vm.package_format": "gvmkit-squash",
                # Several activities on one agreement; without it the
                # provider ends the agreement with its first activity.
                "golem.srv.caps.multi-activity": True,
            }
            for p in deco.get("properties", []):
                props[p["key"]] = p["value"]
            props["golem.com.payment.chosen-platform"] = self.platform
            constraints = [
                f"(golem.node.debug.subnet={self.ctx.subnet})",
                "(golem.runtime.name=vm)",
                "(golem.inf.mem.gib>=0.5)",
                "(golem.inf.storage.gib>=1)",
            ] + [c if c.startswith("(") else f"({c})" for c in deco.get("constraints", [])]
            demand = {"properties": props, "constraints": "(&" + "".join(constraints) + ")"}
            sub = self.req.call("POST", "/market-api/v1/demands", demand)
            self.subscription = sub
            deadline = time.monotonic() + self.args.market_timeout
            agreement_proposal = None
            rejected = []
            while agreement_proposal is None:
                if time.monotonic() > deadline:
                    raise RoundFailed(f"no agreement within {self.args.market_timeout} s; rejections: {rejected}")
                if not self.agent.alive():
                    raise RoundFailed("ya-provider exited")
                events = self.req.call("GET", f"/market-api/v1/demands/{sub}/events?timeout=3&maxEvents=20",
                                       timeout=30) or []
                for ev in events:
                    kind = ev.get("eventType")
                    if kind == "ProposalEvent":
                        p = ev["proposal"]
                        if p.get("issuerId") != self.prov_id:
                            continue
                        if p.get("state") == "Initial":
                            self.req.call("POST", f"/market-api/v1/demands/{sub}/proposals/{p['proposalId']}",
                                          demand)
                        elif p.get("state") == "Draft":
                            agreement_proposal = p
                            break
                    elif kind == "ProposalRejectedEvent":
                        rejected.append(ev.get("reason"))
            valid_to = expires.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            self.agreement = self.req.call("POST", "/market-api/v1/agreements",
                                           {"proposalId": agreement_proposal["proposalId"], "validTo": valid_to})
            self.req.call("POST", f"/market-api/v1/agreements/{self.agreement}/confirm")
            # 204 when approved; any other end is an error status.
            state = self.req.call("POST", f"/market-api/v1/agreements/{self.agreement}/wait?timeout=60", timeout=90,
                                  ok=(204,))
            if state is not None:
                raise RoundFailed(f"agreement not approved: {state}")
            self.result["agreement_id"] = self.agreement

    def create_activity(self):
        t = time.monotonic()
        answer = self.req.call("POST", "/activity-api/v1/activity?timeout=60", {"agreementId": self.agreement},
                               timeout=90)
        ms = (time.monotonic() - t) * 1000
        activity = answer["activityId"] if isinstance(answer, dict) else answer
        return activity, ms

    def destroy_activity(self, activity):
        t = time.monotonic()
        self.req.call("DELETE", f"/activity-api/v1/activity/{activity}?timeout=30", timeout=60)
        return (time.monotonic() - t) * 1000

    def creations(self):
        if self.args.creations == 0:
            return
        with self.phase("creations"):
            created = []
            for _ in range(self.args.creations):
                activity, ms = self.create_activity()
                destroy_ms = self.destroy_activity(activity)
                created.append({"activity": activity, "create_ms": round(ms, 1), "destroy_ms": round(destroy_ms, 1)})
            self.result["creations"] = created
            values = [c["create_ms"] for c in created]
            self.result["create_ms"] = {
                "median": round(statistics.median(values), 1),
                "min": min(values),
                "max": max(values),
                "n": len(values),
            }

    def exeunit_pid(self, activity):
        def find():
            table = proc_table()
            for pid in descendants(self.agent.pid, table):
                if table[pid][1] == "exe-unit" and activity.encode() in b" ".join(cmdline(pid)):
                    return pid
            return None

        return wait_until(f"exe-unit of {activity}", 30, find)

    def exec(self, activity, script, conn=None):
        self.calls["Exec"] += 1
        return self.req.call("POST", f"/activity-api/v1/activity/{activity}/exec",
                             {"text": json.dumps(script)}, timeout=60, conn=conn)

    def results(self, activity, batch, query="", conn=None, timeout=60):
        self.calls["GetExecBatchResults"] += 1
        return self.req.call("GET", f"/activity-api/v1/activity/{activity}/exec/{batch}{query}",
                             timeout=timeout, conn=conn)

    def wait_batch(self, activity, batch, last_index, timeout):
        """Polls until the batch is finished. Without commandIndex the ExeUnit
        answers when the last command is done or, at the latest, after the
        timeout with what it has (a failed command never ends the wait)."""
        deadline = time.monotonic() + timeout
        while True:
            res = self.results(activity, batch, "?timeout=10", timeout=40)
            done = [r for r in res if r.get("index") == last_index and r.get("isBatchFinished")]
            errors = [r for r in res if r.get("result") == "Error"]
            if errors:
                raise RoundFailed(f"batch {batch}: {errors[0]}")
            if done:
                return res
            if time.monotonic() > deadline:
                raise RoundFailed(f"batch {batch} not finished within {timeout} s")

    def measured_activity(self):
        with self.phase("measured_create"):
            activity, ms = self.create_activity()
            self.activity = activity
            self.result["activity_id"] = activity
            self.result["measured_create_ms"] = round(ms, 1)
            if CONFIGS[self.config] == "on":
                # The calls start once the requestor is connected (else the
                # first ones would rightly go the old path).
                m = self.procs["requestor_yagna"].wait_for_line(
                    rf"connected to the ExeUnit of activity {re.escape(activity)} \((\w+) path\)", 30,
                    "the requestor's connection to the ExeUnit")
                self.result["exeunit_path_kind"] = m.group(1)
            self.exe_pid = self.exeunit_pid(activity)

        with self.phase("idle_memory"):
            time.sleep(self.args.idle_seconds)
            self.result["rss_idle_kib"] = {
                "exeunit": rss_kib(self.exe_pid),
                "requestor_yagna": rss_kib(self.procs["requestor_yagna"].pid),
            }

        with self.phase("deploy"):
            batch = self.exec(activity, [{"deploy": {}}, {"start": {}}])
            self.wait_batch(activity, batch, 1, self.args.deploy_timeout)
            # With the VM started: the ExeUnit, and the runtime's processes
            # (the VM's memory is theirs) summed.
            runtime_rss = [rss_kib(p) for p in descendants(self.exe_pid)]
            self.result["rss_started_kib"] = {
                "exeunit": rss_kib(self.exe_pid),
                "runtime": sum(r for r in runtime_rss if r),
            }

        if self.args.exec_trips > 0:
            self.exec_round_trips(activity)
        if self.args.calls > 0:
            self.get_round_trips(activity)
        if self.args.control_mib > 0:
            with self.phase("guest_control"):
                self.guest_control(activity)

        with self.phase("stream"):
            self.stream(activity)

        with self.phase("after_stream_memory"):
            self.result["rss_after_stream_kib"] = {
                "exeunit": rss_kib(self.exe_pid),
                "requestor_yagna": rss_kib(self.procs["requestor_yagna"].pid),
            }

        with self.phase("measured_destroy"):
            self.result["measured_destroy_ms"] = round(self.destroy_activity(activity), 1)
        self.result["allowlisted_calls"] = dict(self.calls)

    def exec_round_trips(self, activity):
        with self.phase("exec_round_trips"):
            trips = []
            script = [{"run": {"entry_point": "/bin/true", "args": []}}]
            for _ in range(self.args.exec_trips):
                t = time.monotonic()
                small = self.exec(activity, script)
                self.wait_batch(activity, small, 0, 60)
                trips.append((time.monotonic() - t) * 1000)
            self.small_batch = small
            self.result["exec_rtt_ms"] = {
                "median": round(statistics.median(trips), 2),
                "min": round(min(trips), 2),
                "max": round(max(trips), 2),
                "n": len(trips),
            }

    def get_round_trips(self, activity):
        small = self.small_batch
        with self.phase("get_round_trips"):
            conn = self.req.connection(timeout=30)
            first = self.results(activity, small, conn=conn)
            expected = json.dumps(first, sort_keys=True)
            if not (first and first[-1].get("isBatchFinished")):
                raise RoundFailed(f"small batch not finished: {first}")
            rtts = []
            for _ in range(self.args.calls):
                t = time.perf_counter_ns()
                got = self.results(activity, small, conn=conn)
                rtts.append((time.perf_counter_ns() - t) / 1000)
                if json.dumps(got, sort_keys=True) != expected:
                    raise RoundFailed("GetExecBatchResults answered differently")
            conn.close()
            self.result["get_rtt_us"] = {
                "median": round(statistics.median(rtts), 1),
                "p99": round(percentile(rtts, 99), 1),
                "max": round(max(rtts), 1),
                "min": round(min(rtts), 1),
                "n": len(rtts),
            }

    def stream_command(self, size):
        lines = size // LINE_BYTES + 1
        return f"seq -f '%012.0f {STREAM_TEXT.decode()}' 0 {lines - 1} | head -c {size}"

    def guest_control(self, activity):
        """The guest alone: the stream's command with its output to /dev/null,
        timed inside the guest. Nothing of it crosses the runtime, the ExeUnit
        or the net, so it shows how fast this boot of the VM is by itself."""
        size = self.args.control_mib * 1024 * 1024
        command = (
            "cat /sys/devices/system/clocksource/clocksource0/current_clocksource; nproc; "
            f"s=$(date +%s%N); {self.stream_command(size)} > /dev/null; e=$(date +%s%N); "
            "echo $(( (e - s) / 1000000 )); sleep 1"
        )
        script = [{"run": {
            "entry_point": "/bin/sh",
            "args": ["-c", command],
            "capture": {"stdout": {"atEnd": {"format": "str"}}},
        }}]
        pids, _ = self.stream_pids()
        before = {p: cpu_ticks(p) for p in pids["runtime"]}
        t = time.monotonic()
        batch = self.exec(activity, script)
        res = self.wait_batch(activity, batch, 0, 300)
        wall = time.monotonic() - t
        ticks = 0
        for p, b in before.items():
            a = cpu_ticks(p)
            if a is not None and b is not None:
                ticks += a - b
        out = (res[-1].get("stdout") or "") if res else ""
        words = out.split() if isinstance(out, str) else []
        control = {
            "mib": self.args.control_mib,
            "guest_clocksource": words[0] if len(words) == 3 else None,
            "guest_cpus": int(words[1]) if len(words) == 3 and words[1].isdigit() else None,
            "guest_ms": int(words[2]) if len(words) == 3 and words[2].isdigit() else None,
            # Exec to the finished result, with the command's last second of sleep.
            "exec_to_finished_s": round(wall, 3),
            "cpu_runtime_s": round(ticks / CLK_TCK, 2),
        }
        if control["guest_ms"]:
            control["mib_per_s"] = round(self.args.control_mib / (control["guest_ms"] / 1000), 1)
        self.result["guest_control"] = control

    def stream_pids(self):
        table = proc_table()
        pids = {
            "requestor_yagna": [self.procs["requestor_yagna"].pid],
            "provider_yagna": [self.procs["provider_yagna"].pid],
            "provider_agent": [self.agent.pid],
            "exeunit": [self.exe_pid],
            "runtime": descendants(self.exe_pid, table),
        }
        names = {pid: table[pid][1] for pid in pids["runtime"] if pid in table}
        return pids, names

    def stream(self, activity):
        size = self.args.stream_mib * 1024 * 1024
        command = self.stream_command(size)
        if self.args.stream_exit_delay > 0:
            # ya-runtime-vm v0.5.x drops what is still in the process's
            # stdout pipe when the process exits (up to 64 KiB, the end of
            # the output); the shell keeps the pipe open meanwhile.
            command += f"; sleep {self.args.stream_exit_delay:g}"
        script = [{"run": {
            "entry_point": "/bin/sh",
            "args": ["-c", command],
            "capture": {
                "stdout": {"stream": {"format": CAPTURE_FORMAT}},
                "stderr": {"stream": {"format": CAPTURE_FORMAT}},
            },
        }}]
        pids, names = self.stream_pids()
        before = {k: {p: cpu_ticks(p) for p in v} for k, v in pids.items()}
        # The ExeUnit's threads too.
        threads_before = {p: thread_ticks(p) for p in pids["runtime"] + pids["exeunit"]}
        host_before = host_cpu_ticks()
        own_before = os.times()
        t_exec = time.monotonic()
        batch = self.exec(activity, script)
        self.calls["StreamExecBatchResults"] += 1
        # A read that waits this long means the stream is stuck.
        conn = self.req.connection(timeout=self.args.stream_stall_timeout)
        deadline = time.monotonic() + self.args.stream_timeout
        conn.request("GET", f"/activity-api/v1/activity/{activity}/exec/{batch}",
                     headers=self.req.headers({"Accept": "text/event-stream"}))
        resp = conn.getresponse()
        if resp.status != 200:
            raise RoundFailed(f"SSE: {resp.status} {resp.read()[:300]!r}")
        st = {"position": 0, "gaps": [], "stdout": 0, "stderr": 0, "events": 0, "first": None, "last": None, "finished": None,
              "finished_at": None, "mismatch": None, "after_finished_bytes": 0, "after_finished_events": 0, "by_second": []}

        def on_event(ev):
            st["events"] += 1
            kind = ev.get("kind", {})
            if "stdout" in kind:
                now = time.monotonic()
                out = kind["stdout"]
                data = out.encode() if isinstance(out, str) else bytes(out)
                if st["first"] is None:
                    st["first"] = now
                st["last"] = now
                second = int(now - st["first"])
                while len(st["by_second"]) <= second:
                    st["by_second"].append(0)
                st["by_second"][second] += len(data)
                if st["finished"] is not None:
                    st["after_finished_bytes"] += len(data)
                    st["after_finished_events"] += 1
                at = st["position"]
                if st["mismatch"] is None and data != stream_bytes(at, len(data)):
                    # Not what follows: a range is missing (or repeated) if
                    # the piece is the output from another place.
                    found = stream_offset(data)
                    if found is not None and data == stream_bytes(found, len(data)):
                        st["gaps"].append({"at": at, "bytes": found - at})
                        at = found
                    else:
                        st["mismatch"] = at
                st["position"] = at + len(data)
                st["stdout"] += len(data)
            elif "stderr" in kind:
                out = kind["stderr"]
                st["stderr"] += len(out.encode() if isinstance(out, str) else bytes(out))
            elif "finished" in kind and ev.get("index") == 0:
                st["finished"] = kind["finished"]
                st["finished_at"] = time.monotonic()

        # The stream of a batch stays open after its last command finished
        # (until the batch is dropped), so a client closes it at the last
        # command's Finished event. This reads on after it until all the
        # output is there or nothing comes for --stream-linger seconds, and
        # records any output that came after Finished.
        buf = b""
        data_lines = []
        while True:
            if st["finished"] is not None:
                if st["stdout"] >= size:
                    break
                if conn.sock is not None:
                    conn.sock.settimeout(self.args.stream_linger)
            if time.monotonic() > deadline:
                conn.close()
                raise RoundFailed(f"stream: not done within {self.args.stream_timeout} s, "
                                  f"{st['stdout']} bytes received")
            try:
                chunk = resp.read1(1 << 16)
            except (socket.timeout, TimeoutError):
                if st["finished"] is not None:
                    break
                conn.close()
                raise RoundFailed(f"stream: stalled after {st['stdout']} bytes")
            except OSError as e:
                conn.close()
                raise RoundFailed(f"stream: {e} after {st['stdout']} bytes")
            if not chunk:
                break
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line, buf = buf[:nl].rstrip(b"\r"), buf[nl + 1:]
                if line.startswith(b"data:"):
                    data_lines.append(line[5:].lstrip(b" "))
                elif line == b"" and data_lines:
                    on_event(json.loads(b"\n".join(data_lines)))
                    data_lines = []
        # Closing it ends the call as abandoned on the requestor's side: its
        # net does not count it, the ExeUnit does (see prove_path).
        conn.close()
        stdout_bytes, stderr_bytes, events = st["stdout"], st["stderr"], st["events"]
        first_out, last_out, finished, mismatch = st["first"], st["last"], st["finished"], st["mismatch"]
        own_after = os.times()
        host_after = host_cpu_ticks()
        threads_after = {p: thread_ticks(p) for p in pids["runtime"] + pids["exeunit"]}
        after = {k: {p: cpu_ticks(p) for p in v} for k, v in pids.items()}
        cpu = {}
        for k, v in before.items():
            total = 0
            for p, b in v.items():
                a = after[k].get(p)
                if a is not None and b is not None:
                    total += a - b
            cpu[k] = round(total / CLK_TCK, 2)
        runtime_parts = {}
        for p, b in before["runtime"].items():
            a = after["runtime"].get(p)
            if a is not None and b is not None:
                runtime_parts[names.get(p, str(p))] = round(
                    runtime_parts.get(names.get(p, str(p)), 0) + (a - b) / CLK_TCK, 2)
        cpu["runtime_parts"] = runtime_parts
        # The runtime's and the ExeUnit's CPU by thread, under "process/thread name": every
        # thread that used any, the busiest first (the VM's virtual CPUs and
        # its I/O threads apart).
        by_thread = {}
        for p, threads in threads_before.items():
            for tid, (comm, b) in threads.items():
                a = threads_after.get(p, {}).get(tid)
                if a is not None and a[1] > b:
                    process = names.get(p, "exe-unit" if p == self.exe_pid else p)
                    by_thread.setdefault(f"{process}/{comm}", []).append(a[1] - b)
        cpu["runtime_threads"] = {k: [round(t / CLK_TCK, 2) for t in sorted(v, reverse=True)]
                                  for k, v in sorted(by_thread.items())}
        # The whole machine in the same time, steal included.
        cpu["machine"] = {k: round((host_after.get(k, 0) - v) / CLK_TCK, 2) for k, v in host_before.items()}
        cpu["harness_sse_client"] = round(
            (own_after.user - own_before.user) + (own_after.system - own_before.system), 2)
        seconds = (last_out - first_out) if first_out is not None else None
        code = None
        if isinstance(finished, dict):
            code = finished.get("return_code", finished.get("returnCode"))
        self.result["stream"] = {
            "expected_bytes": size,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "events": events,
            "content_ok": mismatch is None,
            "return_code": code,
            "first_to_last_output_s": round(seconds, 3) if seconds is not None else None,
            "exec_to_first_output_s": round(first_out - t_exec, 3) if first_out is not None else None,
            # Exec to the later of the last output and the Finished event.
            "exec_to_end_s": round(max(x for x in (last_out, st["finished_at"], t_exec) if x) - t_exec, 3),
            "mib_per_s": round(stdout_bytes / (1 << 20) / seconds, 2) if seconds else None,
            # Output received in each second after the first output event, MiB.
            "mib_by_second": [round(b / (1 << 20), 2) for b in st["by_second"]],
            # Output that came after the command's Finished event: a client
            # that stops reading at Finished loses it.
            "stdout_bytes_after_finished": st["after_finished_bytes"],
            "stdout_events_after_finished": st["after_finished_events"],
            # Output ranges that never came: {"at": offset, "bytes": length}
            # in the middle, and the missing end.
            "gaps": st["gaps"][:20],
            "gap_count": len(st["gaps"]),
            "missing_end_bytes": max(0, size - st["position"]),
        }
        self.result["cpu_s_stream"] = cpu
        if finished is None:
            raise RoundFailed(f"stream: ended without the command's Finished event after {stdout_bytes} bytes")
        if stdout_bytes != size:
            raise RoundFailed(f"stream: {stdout_bytes} bytes of output received, {size} written")
        if mismatch is not None:
            raise RoundFailed(f"stream: output differs from what was written at byte {mismatch}")
        if code != 0:
            raise RoundFailed(f"stream: the command finished with {finished}")

    def teardown(self):
        if getattr(self, "agreement", None):
            # A fresh connection: an interrupted call may have left the
            # kept-alive one in the middle of a request.
            if self.req.conn is not None:
                self.req.conn.close()
                self.req.conn = None
            try:
                self.req.call("POST", f"/market-api/v1/agreements/{self.agreement}/terminate",
                              {"message": "measurement round over"}, timeout=30)
            except Exception as e:  # noqa: BLE001 - best effort
                log(f"{self.name}: terminating the agreement: {e}")
        for key in ("ya_provider", "provider_yagna", "requestor_yagna"):
            proc = self.procs.get(key)
            if proc:
                code = proc.stop(timeout=30)
                self.result.setdefault("exit_codes", {})[key] = code
        self.keep_logs()
        if not self.args.keep_work:
            shutil.rmtree(self.dir, ignore_errors=True)

    def keep_logs(self):
        """Copies the nodes' log files (not the caches) next to the console logs."""
        skipped = []
        for path in sorted(self.dir.rglob("*.log")):
            rel = path.relative_to(self.dir)
            if "cache" in rel.parts:
                continue
            if path.stat().st_size > self.args.max_log_mib * (1 << 20):
                skipped.append(f"{rel} ({path.stat().st_size} B)")
                continue
            dest = self.logs / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        if skipped:
            self.result["logs_skipped"] = skipped

    # -- path proof

    def exeunit_logs(self, activity):
        found = []
        for path in sorted((self.logs / "files").rglob("exe-unit_*.log")):
            if activity in str(path):
                found.append(path.read_text(errors="replace"))
        return "\n".join(found)

    def prove_path(self):
        """Direct: the ExeUnit's endpoint dispatched every allowlisted call of
        the activity (none refused or failed), and the requestor's net sent
        every call on the ExeUnit's connection (none on the old path or in
        fallback). A stream the client closed after Finished (see stream())
        ends without its last reply: the requestor's net abandons it once it
        sees that the client went away (such a call is counted nowhere), or
        counts it as failed if it is still open when the activity ends. The
        requestor's expected figures are therefore direct = the calls besides
        the streams, failed = anywhere from 0 to the streams (the range is
        given as [min, max]).
        Old: no endpoint, no link, nothing served on an endpoint."""
        activity = self.result["activity_id"]
        expected = sum(self.calls.values())
        streams = self.calls["StreamExecBatchResults"]
        expected_requestor = {"direct": expected - streams, "fallback": 0, "failed": [0, streams], "old_path": 0}
        requestor = self.procs["requestor_yagna"].text()
        exeunit = self.exeunit_logs(activity)
        proof = {
            "allowlisted_calls": dict(self.calls),
            "expected_exeunit_dispatched": expected,
            "expected_requestor": expected_requestor,
        }
        problems = []
        counters = re.search(
            rf"no longer dialing the ExeUnit of activity {re.escape(activity)}; calls of all ExeUnit "
            r"endpoints so far: direct (\d+), fallback (\d+), failed (\d+), old path (\d+)", requestor)
        stats = re.search(r"ExeUnit endpoint closed; requestor calls dispatched (\d+), refused (\d+), failed (\d+)",
                          exeunit)
        not_used = re.search(r"ExeUnit endpoint not used: (.*)", exeunit)
        if counters:
            proof["requestor_counters"] = dict(zip(("direct", "fallback", "failed", "old_path"),
                                                   map(int, counters.groups())))
        if stats:
            proof["exeunit_stats"] = dict(zip(("dispatched", "refused", "failed"), map(int, stats.groups())))
        if not_used:
            proof["exeunit_endpoint_not_used"] = not_used.group(1).strip()
        if not exeunit:
            problems.append("no ExeUnit log of the measured activity")
        # Timings from the logs: the ExeUnit's endpoint ready after its start
        # (it has 5 s), and the requestor connected after the Create answer.
        first = LOG_TIME.search(exeunit)
        started = datetime.strptime(first.group(1), "%Y-%m-%dT%H:%M:%S.%f%z") if first else None
        self.result["endpoint_setup_ms"] = ms_between(started, log_time(exeunit, "ExeUnit endpoint registered"))
        self.result["dial_ms"] = ms_between(log_time(requestor, f"Created Activity [{activity}]"),
                                            log_time(requestor, f"connected to the ExeUnit of activity {activity}"))
        if CONFIGS[self.config] == "on":
            c, s = proof.get("requestor_counters"), proof.get("exeunit_stats")
            if c is None:
                problems.append("the requestor logged no call counters for the activity")
            elif ((c["direct"], c["fallback"], c["old_path"]) != (expected - streams, 0, 0)
                  or not 0 <= c["failed"] <= streams):
                problems.append(f"requestor counters {c}, expected {expected_requestor}")
            if s is None:
                problems.append("the ExeUnit logged no endpoint call statistics")
            elif s != {"dispatched": expected, "refused": 0, "failed": 0}:
                problems.append(f"ExeUnit statistics {s}, expected {expected} dispatched only")
            admitted = [c["activity"] for c in self.result.get("creations", [])
                        if f"ExeUnit endpoint of activity {c['activity']} admitted" in requestor]
            proof["creations_with_endpoint"] = f"{len(admitted)}/{len(self.result.get('creations', []))}"
        else:
            lines = [line for line in requestor.splitlines() if any(k in line for k in LINK_LINES)]
            if lines:
                problems.append(f"the requestor has ExeUnit endpoint lines: {lines[:3]}")
            if stats:
                problems.append(f"the ExeUnit served calls on an endpoint: {proof['exeunit_stats']}")
            if not not_used:
                problems.append("the ExeUnit did not log that its endpoint is not used")
        proof["problems"] = problems
        self.result["path_proof"] = proof
        self.result["valid"] = not problems
        log(f"{self.name}: path proof {'OK' if not problems else 'FAILED: ' + '; '.join(problems)}")


# --- report ------------------------------------------------------------------------


def metric_values(rounds, config, getter):
    values = []
    for r in rounds:
        if r["config"] != config or not r["valid"]:
            continue
        try:
            v = getter(r)
        except (KeyError, TypeError):
            v = None
        if v is not None:
            values.append(v)
    return values


METRICS = [
    ("create_ms", "Activity creation, ms (median of the round)", lambda r: r["create_ms"]["median"]),
    ("endpoint_setup_ms", "ExeUnit start to endpoint registered, ms", lambda r: r.get("endpoint_setup_ms")),
    ("dial_ms", "Activity created to requestor connected to the ExeUnit, ms", lambda r: r.get("dial_ms")),
    ("get_rtt_median_us", "GetExecBatchResults round trip, median, µs", lambda r: r["get_rtt_us"]["median"]),
    ("get_rtt_p99_us", "GetExecBatchResults round trip, p99, µs", lambda r: r["get_rtt_us"]["p99"]),
    ("get_rtt_max_us", "GetExecBatchResults round trip, max, µs", lambda r: r["get_rtt_us"]["max"]),
    ("exec_rtt_ms", "Small Exec to finished result, median, ms", lambda r: r["exec_rtt_ms"]["median"]),
    ("stream_mib_s", "Streamed output, MiB/s (first to last event)", lambda r: r["stream"]["mib_per_s"]),
    ("stream_s", "Streamed output, s (first to last event)", lambda r: r["stream"]["first_to_last_output_s"]),
    ("control_mib_s", "Guest alone, the same output to /dev/null, MiB/s",
     lambda r: r["guest_control"]["mib_per_s"]),
    ("stream_late_kib", "Streamed output after the Finished event, KiB",
     lambda r: r["stream"]["stdout_bytes_after_finished"] / 1024),
    ("cpu_requestor_yagna_s", "CPU during the stream, requestor yagna, s",
     lambda r: r["cpu_s_stream"]["requestor_yagna"]),
    ("cpu_provider_yagna_s", "CPU during the stream, provider yagna, s",
     lambda r: r["cpu_s_stream"]["provider_yagna"]),
    ("cpu_exeunit_s", "CPU during the stream, ExeUnit, s", lambda r: r["cpu_s_stream"]["exeunit"]),
    ("cpu_runtime_s", "CPU during the stream, runtime (incl. VM), s", lambda r: r["cpu_s_stream"]["runtime"]),
    ("cpu_exeunit_runtime_s", "CPU during the stream, ExeUnit and runtime together, s",
     lambda r: r["cpu_s_stream"]["exeunit"] + r["cpu_s_stream"]["runtime"]),
    ("rss_exeunit_mib", "Resident memory, ExeUnit, idle, MiB", lambda r: r["rss_idle_kib"]["exeunit"] / 1024),
    ("rss_started_mib", "Resident memory, ExeUnit and runtime together, VM started, MiB",
     lambda r: (r["rss_started_kib"]["exeunit"] + r["rss_started_kib"]["runtime"]) / 1024),
    ("rss_requestor_mib", "Resident memory, requestor yagna, idle, MiB",
     lambda r: r["rss_idle_kib"]["requestor_yagna"] / 1024),
    ("round_wall_s", "Round wall time, s", lambda r: r["wall_s"]),
]


def summarize(rounds):
    out = {}
    for config in CONFIGS:
        if not any(r["config"] == config for r in rounds):
            continue
        out[config] = {}
        for key, _, getter in METRICS:
            values = metric_values(rounds, config, getter)
            if values:
                out[config][key] = {
                    "median": round(statistics.median(values), 3),
                    "min": round(min(values), 3),
                    "max": round(max(values), 3),
                    "n": len(values),
                }
    return out


def fmt(v, digits=1):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def markdown(report):
    lines = []
    if not report["optimized_build"]:
        lines.append(f"**Unoptimized build ({report['build_profile']}): these figures show only that the parts "
                     f"work, not speed.**")
        lines.append("")
    lines.append(f"## ExeUnit endpoint measurement: {report['preset']}")
    lines.append("")
    p = report["parameters"]
    lines.append(f"* yagna `{report['yagna_commit']}`, build profile `{report['build_profile']}`; "
                 f"VM runtime {report['runtime']['version']}; task image sha3 `{report['image']['sha3_224'][:12]}…`")
    lines.append(f"* {p['rounds']} round(s) per configuration, alternating; {p['creations']} creations, "
                 f"{p['calls']} GetExecBatchResults calls, {p['exec_trips']} small Execs, "
                 f"{p['stream_mib']} MiB streamed per round; all on 127.0.0.1, no traffic shaping")
    if p.get("control_mib"):
        lines.append(f"* control before each stream: the guest writes {p['control_mib']} MiB of the same output "
                     f"to /dev/null, timed inside the guest")
    lines.append(f"* output capture format `{report['capture_format']}`: {report['capture_format_reason']}")
    lines.append(f"* rounds: {report['counts']['valid']} valid, {report['counts']['invalid']} invalid path, "
                 f"{report['counts']['failed']} failed; harness wall time {report['wall_s'] / 60:.1f} min")
    if report.get("stopped_early"):
        lines.append(f"* stopped early: {report['stopped_early']}")
    lines.append("")
    lines.append("Median and range (min–max) over the valid rounds of each configuration.")
    lines.append("")
    configs = [c for c in CONFIGS if c in p["configs"]]
    lines.append("| Figure | " + " | ".join(configs) + " |")
    lines.append("|---" * (len(configs) + 1) + "|")
    s = report["summary"]
    for key, label, _ in METRICS:
        cells = []
        for config in configs:
            m = s.get(config, {}).get(key)
            if not m:
                cells.append("–")
            elif m["n"] == 1:
                cells.append(fmt(m["median"]))
            else:
                cells.append(f"{fmt(m['median'])} ({fmt(m['min'])}–{fmt(m['max'])}, n={m['n']})")
        if all(c == "–" for c in cells):
            continue
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append("### Every round")
    lines.append("")
    lines.append("| # | config | path | create ms | GET µs p50 / p99 / max | Exec ms | guest alone MiB/s | "
                 "stream MiB/s | CPU s req / prov / ExeUnit / runtime | RSS MiB ExeUnit / req | wall s |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in report["rounds"]:
        if r.get("failed"):
            status = "failed"
        elif r["valid"]:
            status = "proven"
        else:
            status = "**invalid**"
        g = r.get("get_rtt_us") or {}
        cpu = r.get("cpu_s_stream") or {}
        rss = r.get("rss_idle_kib") or {}
        st = r.get("stream") or {}
        lines.append(
            f"| {r['index']} | {r['config']} | {status} | {fmt((r.get('create_ms') or {}).get('median'))} | "
            f"{fmt(g.get('median'), 0)} / {fmt(g.get('p99'), 0)} / {fmt(g.get('max'), 0)} | "
            f"{fmt((r.get('exec_rtt_ms') or {}).get('median'))} | "
            f"{fmt((r.get('guest_control') or {}).get('mib_per_s'))} | {fmt(st.get('mib_per_s'))} | "
            f"{fmt(cpu.get('requestor_yagna'), 2)} / {fmt(cpu.get('provider_yagna'), 2)} / "
            f"{fmt(cpu.get('exeunit'), 2)} / {fmt(cpu.get('runtime'), 2)} | "
            f"{fmt(rss.get('exeunit') / 1024 if rss.get('exeunit') else None)} / "
            f"{fmt(rss.get('requestor_yagna') / 1024 if rss.get('requestor_yagna') else None)} | "
            f"{fmt(r.get('wall_s'), 0)} |")
    problems = [(r["index"], r.get("failed") or "; ".join(r.get("path_proof", {}).get("problems", [])))
                for r in report["rounds"] if r.get("failed") or not r["valid"]]
    if problems:
        lines.append("")
        lines.append("Rounds not counted:")
        lines.append("")
        for index, why in problems:
            lines.append(f"* round {index}: {why}")
    lines.append("")
    lines.append("Path proof of each round: the allowlisted calls the harness made on the measured activity; "
                 "the requestor's net counters when the activity's link ended (expected: direct = the calls "
                 "besides the stream, failed 0 or 1: the client closed the stream after Finished, and the "
                 "requestor's net either abandoned it, which is not counted, or counted it as failed when the "
                 "activity ended); the ExeUnit endpoint's statistics at its shutdown (expected: dispatched = "
                 "all calls, refused and failed 0).")
    lines.append("")
    for r in report["rounds"]:
        pp = r.get("path_proof")
        if not pp:
            continue
        calls = ", ".join(f"{k} {v}" for k, v in pp["allowlisted_calls"].items())
        lines.append(f"* round {r['index']} ({r['config']}): calls {calls}; "
                     f"requestor {pp.get('requestor_counters', 'none')}; "
                     f"ExeUnit {pp.get('exeunit_stats', 'none')}"
                     + (f"; endpoint not used: {pp['exeunit_endpoint_not_used']}"
                        if pp.get("exeunit_endpoint_not_used") else "")
                     + ("; proven" if r["valid"] else "; NOT proven"))
    lines.append("")
    return "\n".join(lines)


# --- main ----------------------------------------------------------------------------


class Context:
    pass


def binary_info(path):
    info = {"sha256": sha256_of(path)}
    try:
        r = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=30,
                           env={"PATH": "/usr/bin:/bin"})
        info["version"] = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else None
    except (OSError, subprocess.SubprocessError, IndexError):
        info["version"] = None
    return info


def machine_info():
    info = {"cpus": os.cpu_count(), "kernel": platform.release(), "python": platform.python_version()}
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    info["cpu_model"] = line.split(":", 1)[1].strip()
                    break
        with open("/proc/meminfo") as f:
            info["mem_total_kib"] = int(f.readline().split()[1])
    except OSError:
        pass
    return info


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", choices=sorted(PRESETS), default="smoke")
    ap.add_argument("--rounds", type=int, help="rounds per configuration")
    ap.add_argument("--creations", type=int, help="activities created and destroyed per round")
    ap.add_argument("--calls", type=int, help="GetExecBatchResults calls per round")
    ap.add_argument("--exec-trips", type=int, help="small Execs per round")
    ap.add_argument("--stream-mib", type=int, help="MiB of streamed output per round")
    ap.add_argument("--control-mib", type=int,
                    help="MiB the guest writes to /dev/null before the stream (0: no control)")
    ap.add_argument("--configs",
                    help="configurations, in the order they alternate: old, direct, old-built, direct-built "
                         "[old,direct; with --runtime-binary direct,direct-built]")
    ap.add_argument("--bin-dir", required=True, help="directory with yagna, ya-provider and exe-unit")
    ap.add_argument("--build-profile", required=True, help="cargo profile of --bin-dir, recorded")
    ap.add_argument("--yagna-commit", default="unknown", help="yagna commit of --bin-dir, recorded")
    ap.add_argument("--relay-bin", required=True)
    ap.add_argument("--directory-bin", required=True)
    ap.add_argument("--runtime-version", default=DEFAULT_RUNTIME_VERSION, help="ya-runtime-vm release tag")
    ap.add_argument("--runtime-binary",
                    help="ya-runtime-vm built from source: the plugin's runtime in the -built configurations")
    ap.add_argument("--runtime-guest-dir",
                    help="directory with the guest files built with --runtime-binary (vmlinuz-virt, "
                         "initramfs.cpio.gz, self-test.gvmi); they replace the release's in the -built "
                         "configurations [the release's guest files]")
    ap.add_argument("--runtime-output-buffer", type=int,
                    help="YA_RUNTIME_VM_OUTPUT_BUFFER (bytes) of the rounds of the -built configurations [not set]")
    ap.add_argument("--image-hash", default=DEFAULT_IMAGE_HASH, help="sha3-224 of the task image")
    ap.add_argument("--registry", default=os.environ.get("GOLEM_REGISTRY_URL", DEFAULT_REGISTRY),
                    help="image registry [GOLEM_REGISTRY_URL or the official one]")
    ap.add_argument("--payment-network", default=DEFAULT_PAYMENT_NETWORK,
                    help="erc20 network of the agreement; its RPC is pointed at a closed local port")
    ap.add_argument("--cache-dir", default="golem/exeunit-endpoint/cache")
    ap.add_argument("--work-dir", default="golem/exeunit-endpoint/work", help="removed and created anew")
    ap.add_argument("--out", default="golem/exeunit-endpoint/out", help="removed and created anew")
    ap.add_argument("--keep-work", action="store_true", help="keep the rounds' data directories")
    ap.add_argument("--max-minutes", type=float, help="start no round that would end after this")
    ap.add_argument("--market-timeout", type=int, default=180)
    ap.add_argument("--deploy-timeout", type=int, default=300)
    ap.add_argument("--stream-timeout", type=int, default=900, help="seconds for the whole stream")
    ap.add_argument("--stream-stall-timeout", type=int, default=120, help="seconds without stream data")
    ap.add_argument("--stream-linger", type=float, default=2.0,
                    help="seconds to wait for more output after the Finished event")
    ap.add_argument("--stream-exit-delay", type=float, default=1.0,
                    help="seconds the streaming command stays alive after its output (0: none; see README)")
    ap.add_argument("--idle-seconds", type=float, default=3.0)
    ap.add_argument("--max-log-mib", type=int, default=64, help="larger log files are not kept")
    args = ap.parse_args(argv)
    for key, value in PRESETS[args.preset].items():
        if getattr(args, key) is None:
            setattr(args, key, value)
    for key in PRESETS[args.preset]:
        if getattr(args, key) < (1 if key in ("rounds", "stream_mib") else 0):
            ap.error(f"--{key.replace('_', '-')} {getattr(args, key)}")
    if args.calls > 0 and args.exec_trips == 0:
        ap.error("--calls needs a small Exec to ask about: --exec-trips 1 or more")
    if args.configs is None:
        args.configs = "direct,direct-built" if args.runtime_binary else "old,direct"
    args.configs = [c.strip() for c in args.configs.split(",") if c.strip()]
    for c in args.configs:
        if c not in CONFIGS:
            ap.error(f"unknown configuration {c}")
        if is_built(c) and not args.runtime_binary:
            ap.error(f"configuration {c} needs --runtime-binary")
    if args.runtime_guest_dir:
        if not args.runtime_binary:
            ap.error("--runtime-guest-dir needs --runtime-binary")
        args.runtime_guest_dir = str(Path(args.runtime_guest_dir).resolve())
    return args


def safe_reset(path, marker):
    p = Path(path).resolve()
    if p.exists():
        if not (p / marker).exists() and any(p.iterdir()):
            raise SystemExit(f"{p} exists and was not made by this harness; remove it first")
        shutil.rmtree(p)
    p.mkdir(parents=True)
    (p / marker).write_text("exeunit-endpoint measurement\n")
    return p


def main(argv):
    args = parse_args(argv)
    t0 = time.monotonic()
    ctx = Context()
    ctx.args = args
    ctx.work = safe_reset(args.work_dir, ".exeunit-endpoint-work")
    ctx.out = safe_reset(args.out, ".exeunit-endpoint-out")
    (ctx.out / "logs" / "setup").mkdir(parents=True)
    bin_dir = Path(args.bin_dir).resolve()
    ctx.bins = {name: bin_dir / name for name in ("yagna", "ya-provider", "exe-unit")}
    if args.runtime_binary:
        args.runtime_binary = str(Path(args.runtime_binary).resolve())
        ctx.bins["runtime-binary"] = Path(args.runtime_binary)
    for name, path in list(ctx.bins.items()) + [("relay", Path(args.relay_bin)),
                                                ("directory", Path(args.directory_bin))]:
        if not os.access(path, os.X_OK):
            raise SystemExit(f"{name}: {path} is not an executable")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise SystemExit("/dev/kvm is not accessible: the VM runtime needs it")
    args.relay_bin = str(Path(args.relay_bin).resolve())
    args.directory_bin = str(Path(args.directory_bin).resolve())
    ctx.subnet = "measure-" + secrets.token_hex(4)
    # A port nothing listens on: the chain's RPC for both daemons.
    ctx.chain_rpc = f"http://127.0.0.1:{free_port()}"

    profile = args.build_profile
    report = {
        "harness_version": HARNESS_VERSION,
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "preset": args.preset,
        "parameters": {k: getattr(args, k) for k in ("rounds", "creations", "calls", "exec_trips", "stream_mib",
                                                    "control_mib", "configs", "idle_seconds", "payment_network",
                                                    "stream_exit_delay")},
        "yagna_commit": args.yagna_commit,
        "build_profile": profile,
        "optimized_build": not (profile.startswith("dev") or profile in ("debug", "test")),
        "binaries": {},
        "machine": machine_info(),
        "capture_format": CAPTURE_FORMAT,
        "capture_format_reason": CAPTURE_FORMAT_REASON,
        "payments": {
            "driver": "erc20",
            "network": args.payment_network,
            "chain_rpc": "a closed port on 127.0.0.1, for every chain (" + ", ".join(ERC20_CHAINS) + ")",
            "requestor": "YAGNA_DEV_SKIP_ALLOCATION_VALIDATION=1, unfunded throwaway identity",
            "debit_notes": "no acceptance timeout negotiated; never accepted or paid",
        },
        "rounds": [],
    }
    setup = {}
    t = time.monotonic()
    for name, path in list(ctx.bins.items()) + [("iroh-relay", Path(args.relay_bin)),
                                                ("golem-p2p", Path(args.directory_bin))]:
        report["binaries"][name] = binary_info(path)
    setup["binaries_s"] = round(time.monotonic() - t, 3)
    t = time.monotonic()
    ctx.runtimes = {built: prepare_runtime(args, ctx.work, built)
                    for built in sorted({is_built(c) for c in args.configs})}
    report["runtime"] = {k: v for k, v in next(iter(ctx.runtimes.values())).items()
                         if k in ("version", "descriptor_version", "archive_sha256")}
    setup["runtime_s"] = round(time.monotonic() - t, 3)
    t = time.monotonic()
    image, report["image"] = prepare_image(args)
    setup["image_s"] = round(time.monotonic() - t, 3)
    ctx.image_server = ImageServer(image)

    # The first SIGINT or SIGTERM ends the current round; its processes and
    # the relay and directory are stopped before the harness exits.
    signals = []

    def on_signal(signum, _frame):
        signals.append(signum)
        if len(signals) == 1:
            raise Interrupted(f"signal {signum}")
        log(f"signal {signum}: already stopping")

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    order = [c for _ in range(args.rounds) for c in args.configs]
    longest = 0.0
    ctx.network = None
    try:
        t = time.monotonic()
        ctx.network = Network(args, ctx.work / "net", ctx.out / "logs" / "setup")
        setup["network_s"] = round(time.monotonic() - t, 3)
        report["setup_s"] = setup
        for index, config in enumerate(order, 1):
            elapsed = (time.monotonic() - t0) / 60
            if args.max_minutes and elapsed + longest / 60 > args.max_minutes:
                report["stopped_early"] = (f"before round {index} of {len(order)}: {elapsed:.1f} min used, the "
                                           f"longest round took {longest / 60:.1f} min, limit {args.max_minutes} min")
                break
            rnd = Round(ctx, index, config)
            try:
                result = rnd.run()
            except Interrupted:
                report["rounds"].append(rnd.result)
                raise
            longest = max(longest, result.get("wall_s", 0))
            report["rounds"].append(result)
            write_report(ctx, report, t0)
    except Interrupted as e:
        report["stopped_early"] = f"by {e}"
        log(f"stopped by {e}")
    finally:
        if ctx.network:
            ctx.network.stop()
        ctx.image_server.close()
        if not args.keep_work:
            for kind in ("release", "built"):
                shutil.rmtree(ctx.work / f"runtime-{kind}", ignore_errors=True)
    write_report(ctx, report, t0)
    bad = report["counts"]["failed"] + report["counts"]["invalid"]
    log(f"done: {report['counts']}; results in {ctx.out}")
    return 1 if bad or not report["rounds"] else 0


def write_report(ctx, report, t0):
    rounds = report["rounds"]
    report["counts"] = {
        "valid": sum(1 for r in rounds if r["valid"]),
        "invalid": sum(1 for r in rounds if not r["valid"] and not r.get("failed")),
        "failed": sum(1 for r in rounds if r.get("failed")),
    }
    report["summary"] = summarize(rounds)
    report["wall_s"] = round(time.monotonic() - t0, 1)
    (ctx.out / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    (ctx.out / "summary.md").write_text(markdown(report))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
