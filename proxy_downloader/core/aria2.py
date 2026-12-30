"""Thin wrapper around the `aria2c` CLI for fast, resumable, multi-connection
downloads.

Used for every download that doesn't need per-chunk proxy rotation: proxy
downloads (`download_file`) stay on `requests`, since aria2 has no way to
hop to a different proxy mid-download the way this project's own
speed-based rotation does (see PROXY_MODE docs) -- this module only ever
gets used for the "no proxy" paths (`download_direct`, and the
Violentmonkey-userscript-fed jobs, which never go through a proxy at all).

aria2 handles resume, integrity-preserving partial-file continuation and
multi-connection splitting internally (via its own `.aria2` control file
next to the destination), so callers don't need to do any of that
bookkeeping themselves -- just point it at a destination path and it either
resumes what's there or starts fresh.
"""
import re
import secrets
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import requests

from .speed import limiter

ARIA2_BIN = "aria2c"
RPC_TIMEOUT = 30  # seconds without an answer to give it up

# aria2's periodic progress line, like:
#   [#2089b0 298KiB/972KiB(30%) CN:1 DL:44KiB ETA:15s]
_PROGRESS_RE = re.compile(r"\[#\S+\s+[\d.]+(?:B|[KMGT]iB)[^\]]*?DL:[\d.]+(?:B|[KMGT]iB)")


class Rpc:
    """The JSON-RPC interface (loopback only, a random port and secret) of one
    aria2 process with a single download."""
    error = RuntimeError

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.secret = secrets.token_hex(16)
        self.gid = None
        self._share = None

    def args(self):
        return ["--enable-rpc=true", "--rpc-listen-all=false",
                f"--rpc-listen-port={self.port}", f"--rpc-secret={self.secret}"]

    def call(self, method, *params):
        # Not through requests' session defaults: an HTTP_PROXY variable must
        # not catch this.
        with requests.Session() as s:
            s.trust_env = False
            r = s.post(f"http://127.0.0.1:{self.port}/jsonrpc", timeout=5, json={
                "jsonrpc": "2.0", "id": "1", "method": f"aria2.{method}", "params": [f"token:{self.secret}", *params]})
        data = r.json()
        if "error" in data:
            raise self.error(data["error"].get("message") or "aria2 respondió con un error")
        return data["result"]

    def status(self):
        found = self.call("tellActive") or self.call("tellStopped", 0, 1) or self.call("tellWaiting", 0, 1)
        if found:
            self.gid = found[0]["gid"]
        return found[0] if found else None

    def set_share(self, rate):
        """Its share of the general speed limit (see speed.py), in bytes/s, 0
        for none. Small changes aren't worth a call."""
        rate = int(rate)
        if self._share is None or bool(rate) != bool(self._share) or abs(rate - self._share) > 0.03 * self._share:
            self.call("changeGlobalOption", {"max-overall-download-limit": str(rate)})
            self._share = rate


def fetch(url, dest, headers=None, connections=4, on_progress=None, cancel_event=None):
    """Download `url` into the exact path `dest` (a Path), resuming if it
    already partially exists there.

    Returns (status, message): status is "done", "cancelled" or "failed"
    (message is None unless "failed", in which case it's the tail of
    aria2c's own output).

    `on_progress(bytes_done, total_or_None, speed_kb)` is called about once
    a second. aria2 runs with its RPC on, which is how it gets its share of
    the speed limit while it downloads.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    rpc = Rpc()
    cmd = [
        ARIA2_BIN,
        *rpc.args(),
        "--continue=true",
        "--auto-file-renaming=false",
        "--allow-overwrite=true",
        "--file-allocation=none",
        "--max-tries=5",
        "--retry-wait=2",
        "--summary-interval=0",
        "--console-log-level=warn",
        f"--max-connection-per-server={connections}",
        f"--split={connections}",
        "--min-split-size=1M",
    ]
    for k, v in (headers or {}).items():
        cmd.append(f"--header={k}: {v}")
    cmd += ["-o", dest.name, "-d", str(dest.parent), url]

    with limiter.join() as share:
        cmd[1:1] = [f"--max-overall-download-limit={int(share.rate)}"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return "failed", "aria2c no está instalado"

        tail = deque(maxlen=15)

        def drain():
            for line in proc.stdout:
                if line.strip():
                    tail.append(line.strip())
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            status, message = _follow(proc, rpc, share, on_progress, cancel_event or threading.Event())
        finally:
            # With its RPC on aria2 doesn't leave by itself. A plain terminate
            # lets it save its state.
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            reader.join(timeout=5)
            proc.stdout.close()
    if status == "failed":
        message = message or " | ".join(tail) or f"aria2c exit code {proc.returncode}"
    return status, message


def _follow(proc, rpc, share, on_progress, cancel_event):
    """Watches the download until it ends: (status, message) as in fetch()."""
    last_answer, last_report = time.time(), 0
    while not cancel_event.is_set():
        if proc.poll() is not None:
            return "failed", None
        now = time.time()
        try:
            st = rpc.status()
            last_answer = now
            if st and st["status"] == "active":
                speed = int(st["downloadSpeed"])
                share.report(speed)
                rpc.set_share(share.rate)
                if on_progress and now - last_report >= 1:
                    last_report = now
                    on_progress(int(st["completedLength"]), int(st["totalLength"]) or None, speed / 1024)
        except (requests.RequestException, ValueError, RuntimeError):
            # Starting up, or busy for a moment.
            if now - last_answer > RPC_TIMEOUT:
                return "failed", "aria2 dejó de responder"
            cancel_event.wait(0.2)
            continue
        if st and st["status"] == "complete":
            return "done", None
        if st and st["status"] in ("error", "removed"):
            return "failed", st.get("errorMessage")
        cancel_event.wait(0.5)
    return "cancelled", None
