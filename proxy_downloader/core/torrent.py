"""BitTorrent through the same `aria2c` binary aria2.py uses for HTTP.

A magnet link carries no file list, so it's a two-step job: fetch_metadata()
turns it into a .torrent, parse() reads name/size/files from it, download()
fetches the content and shares it for as long as asked, driving aria2 over its
JSON-RPC (loopback only, a random port and secret per process) because that is
where seeders, per-file progress and the peer list are. Neither gives up on
its own: a torrent nobody shares right now waits for someone who does. No
proxy support: aria2 can't route peer connections through the HTTP/SOCKS
proxies this project rotates.
"""
import hashlib
import re
import secrets
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import unquote_to_bytes

import requests

from .aria2 import ARIA2_BIN, _PROGRESS_RE, _to_bytes

MAX_TORRENT_SIZE = 20 * 1024 * 1024
RPC_START_TIMEOUT = 20
_PEERS_RE = re.compile(r"\bCN:(\d+)(?: SD:(\d+))?")


class TorrentError(Exception):
    pass


def is_magnet(text):
    return bool(re.match(r"magnet:\?.*xt=urn:btih:[0-9a-z]{32,40}", text or "", re.I))


# ── .torrent parsing ──

def _bdecode(data, i=0):
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c in (b"l", b"d"):
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            value, i = _bdecode(data, i)
            out.append(value)
        return (dict(zip(out[::2], out[1::2])) if c == b"d" else out), i + 1
    colon = data.index(b":", i)
    start = colon + 1
    end = start + int(data[i:colon])
    if end > len(data) or end < start:
        raise ValueError("truncated")
    return data[start:end], end


def _name(raw):
    name = raw.decode("utf-8", "replace")
    if name in ("", ".", "..") or "/" in name or "\\" in name or "\0" in name:
        raise TorrentError("El torrent tiene nombres de archivo no permitidos")
    return name


def _text(raw):
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""


def _info_hash(data):
    """SHA-1 of the raw `info` value, as it appears in the file."""
    i = 1
    while data[i:i + 1] != b"e":
        key, start = _bdecode(data, i)
        _, i = _bdecode(data, start)
        if key == b"info":
            return hashlib.sha1(data[start:i]).hexdigest()
    return None


def parse(data):
    """{"name", "total", "multi", "files": [{"path" (under the output dir),
    "size", "pad"}], ...} of a .torrent. A file's position in the list, plus
    one, is the index aria2 knows it by; "pad" marks alignment filler."""
    try:
        meta, _ = _bdecode(data)
        info = meta[b"info"]
        name = _name(info.get(b"name.utf-8") or info[b"name"])
        multi = b"files" in info
        files = [{"path": "/".join([name, *(_name(p) for p in (f.get(b"path.utf-8") or f[b"path"]))]),
                  "size": int(f[b"length"]), "pad": b"p" in f.get(b"attr", b"")}
                 for f in info[b"files"]] if multi else [{"path": name, "size": int(info[b"length"]), "pad": False}]
        trackers = [t for tier in meta.get(b"announce-list") or [] for t in tier] or [meta.get(b"announce")]
        return {"name": name, "multi": multi, "files": files,
                "total": sum(f["size"] for f in files if not f["pad"]),
                "hash": _info_hash(data), "piece_size": info.get(b"piece length") or 0,
                "trackers": [_text(t) for t in trackers if t], "private": info.get(b"private") == 1,
                "comment": _text(meta.get(b"comment")), "created": meta.get(b"creation date")}
    except TorrentError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, RecursionError):
        raise TorrentError("No es un archivo .torrent válido") from None


def conflict(info, dest_dir):
    """First file already in dest_dir that this torrent would overwrite, or
    None. One with the expected size is taken as the same content: aria2
    verifies it piece by piece anyway."""
    for f in info["files"]:
        path = Path(dest_dir) / f["path"]
        if path.exists() and (not path.is_file() or path.stat().st_size != f["size"]):
            return f["path"]
    return None


# ── aria2 ──

def _run(args, on_line, cancel_event):
    """Runs aria2c until it ends or is cancelled.
    Returns (outcome, last lines); outcome is "cancelled" or the exit code."""
    cmd = [ARIA2_BIN, "--summary-interval=1", "--console-log-level=warn", "--file-allocation=none", *args]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", bufsize=1)
    except FileNotFoundError:
        raise TorrentError("aria2c no está instalado") from None
    tail = deque(maxlen=15)
    outcome = None
    try:
        # aria2 prints a summary every second, so this wakes up often enough
        # to notice a cancel.
        for line in proc.stdout:
            line = line.strip()
            if cancel_event.is_set():
                outcome = "cancelled"
                proc.terminate()
                break
            if line:
                if not _PROGRESS_RE.search(line):
                    tail.append(line)
                on_line(line)
    finally:
        proc.stdout.close()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    return (outcome or proc.returncode), list(tail)


def _bt_args(dht_file):
    return ["--enable-dht=true", f"--dht-file-path={dht_file}",
            "--dht-entry-point=router.bittorrent.com:6881", "--bt-tracker-connect-timeout=15"]


def _error(tail):
    found = [line for line in tail if "error" in line.lower()]
    return (found or tail or ["aria2 terminó con un error"])[-1][:300]


def fetch_metadata(magnet, work_dir, dht_file, cancel_event, log=lambda line: None,
                   on_peers=lambda peers, seeds: None):
    """Bytes of the .torrent behind `magnet`, or None if cancelled."""
    def on_line(line):
        m = _PEERS_RE.search(line)
        if m:
            on_peers(int(m.group(1)), int(m.group(2) or 0))

    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    outcome, tail = _run([*_bt_args(dht_file), "--bt-metadata-only=true", "--bt-save-metadata=true",
                          "--follow-torrent=false", "-d", str(work_dir), magnet],
                         on_line, cancel_event)
    for line in tail:
        log(line)
    if outcome == "cancelled":
        return None
    found = next(work_dir.glob("*.torrent"), None)
    if found:
        return found.read_bytes()
    raise TorrentError(_error(tail))


class Rpc:
    """The JSON-RPC interface of one running aria2 with a single download."""

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.secret = secrets.token_hex(16)
        self.gid = None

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
            raise TorrentError(data["error"].get("message") or "aria2 respondió con un error")
        return data["result"]

    def status(self):
        found = self.call("tellActive") or self.call("tellStopped", 0, 1) or self.call("tellWaiting", 0, 1)
        if found:
            self.gid = found[0]["gid"]
        return found[0] if found else None

    def set_limits(self, up_kb, down_kb):
        """Speed limits in KB/s, 0 for none. They apply at once."""
        self.call("changeOption", self.gid, {"max-upload-limit": f"{up_kb}K", "max-download-limit": f"{down_kb}K"})

    def file_progress(self):
        """Bytes done of each file, by 1-based index."""
        return {int(f["index"]): int(f["completedLength"]) for f in self.call("getFiles", self.gid)} if self.gid else {}

    def peers(self):
        if not self.gid:
            return []
        pieces = int(self.call("tellStatus", self.gid, ["numPieces"]).get("numPieces") or 0)
        out = []
        for p in self.call("getPeers", self.gid):
            have = bin(int(p.get("bitfield") or "0", 16)).count("1")
            seed = p.get("seeder") == "true"
            out.append({"address": f"{p['ip']}:{p['port']}", "client": _client(p.get("peerId") or ""), "seed": seed,
                        "progress": 1 if seed else min(1, have / pieces) if pieces else 0,
                        # aria2 names both from its own side.
                        "down_kb": int(p["downloadSpeed"]) / 1024, "up_kb": int(p["uploadSpeed"]) / 1024})
        return sorted(out, key=lambda p: (-p["down_kb"], -p["up_kb"], not p["seed"]))


_CLIENTS = {"qB": "qBittorrent", "TR": "Transmission", "UT": "µTorrent", "UM": "µTorrent", "DE": "Deluge",
            "LT": "libtorrent", "lt": "rTorrent", "AZ": "Vuze", "BT": "BitTorrent", "BI": "BiglyBT", "KT": "KTorrent",
            "TX": "Tixati", "WW": "WebTorrent", "XL": "Xunlei", "FD": "Free Download Manager"}


def _client(peer_id):
    raw = unquote_to_bytes(peer_id)
    if raw.startswith(b"A2-"):
        return "aria2 " + ".".join(_text(raw[3:]).split("-")[:3])
    m = re.match(rb"-([A-Za-z]{2})(\w{4})-", raw)
    name = _CLIENTS.get(m.group(1).decode()) if m else None
    return f"{name} {'.'.join(m.group(2).decode()[:3])}" if name else ""


def _ranges(indexes):
    """[1, 2, 3, 7] -> "1-3,7", so thousands of files still fit in an argument."""
    out = []
    for i in sorted(indexes):
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def download(torrent_file, dest_dir, dht_file, cancel_event, on_progress, log=lambda line: None, select=None,
             up_kb=0, down_kb=0):
    """Downloads the torrent into dest_dir, resuming what's there. `select`
    limits it to those 1-based file indexes; up_kb/down_kb are speed limits.
    on_progress(bytes_done, total, speed_kb, peers, **more) runs every second;
    more: seeds, up_kb, uploaded, verifying, complete and rpc, the live Rpc.
    Once complete it keeps sharing until on_progress returns something true:
    how long is the caller's decision, so it can change along the way.
    Returns False if cancelled."""
    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    rpc = Rpc()
    # check-integrity: verified pieces already on disk are kept, whether or
    # not aria2's own control file survived.
    cmd = [ARIA2_BIN, *_bt_args(dht_file), *rpc.args(), "--summary-interval=0", "--console-log-level=warn",
           "--file-allocation=none", "--continue=true", "--check-integrity=true", "--seed-ratio=0.0",
           f"--max-upload-limit={up_kb}K", f"--max-download-limit={down_kb}K",
           "-d", str(dest_dir), "-T", str(torrent_file)]
    if select:
        cmd.append(f"--select-file={_ranges(select)}")
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise TorrentError("aria2c no está instalado") from None
    tail = deque(maxlen=15)

    def drain():
        for line in proc.stdout:
            if line.strip():
                tail.append(line.strip())
                log(line.strip())
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    last_answer = time.time()
    try:
        while not cancel_event.is_set():
            if proc.poll() is not None:
                raise TorrentError(_error(tail))
            try:
                st = rpc.status()
            except (requests.RequestException, ValueError):
                # Starting up, or busy for a moment.
                if time.time() - last_answer > RPC_START_TIMEOUT:
                    raise TorrentError("aria2 dejó de responder") from None
                cancel_event.wait(0.3)
                continue
            last_answer = time.time()
            if st:
                if st["status"] == "complete":
                    return True
                complete = st.get("seeder") == "true"
                stop = on_progress(
                            int(st["completedLength"]), int(st["totalLength"]), int(st["downloadSpeed"]) / 1024,
                            int(st.get("connections") or 0), seeds=int(st.get("numSeeders") or 0),
                            up_kb=int(st["uploadSpeed"]) / 1024, uploaded=int(st.get("uploadLength") or 0),
                            verifying="verifiedLength" in st or st.get("verifyIntegrityPending") == "true",
                            complete=complete, rpc=rpc)
                if complete and stop:
                    return True
                if st["status"] in ("error", "removed"):
                    raise TorrentError(st.get("errorMessage") or _error(tail))
            cancel_event.wait(1)
        return False
    finally:
        # A plain terminate lets aria2 save its state and say goodbye to
        # trackers; it may take a few seconds to do so.
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        reader.join(timeout=5)
        proc.stdout.close()
