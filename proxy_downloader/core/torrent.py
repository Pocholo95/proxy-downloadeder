"""BitTorrent through the same `aria2c` binary aria2.py uses for HTTP.

A magnet link carries no file list, so it's a two-step job: fetch_metadata()
turns it into a .torrent, parse() reads name/size/files from it, download()
fetches the content. There is no seeding once it completes, and no proxy
support: aria2 can't route peer connections through the HTTP/SOCKS proxies
this project rotates.
"""
import re
import subprocess
import time
from collections import deque
from pathlib import Path

from .aria2 import ARIA2_BIN, _PROGRESS_RE, _to_bytes

MAX_TORRENT_SIZE = 20 * 1024 * 1024
METADATA_TIMEOUT = 300
STALL_TIMEOUT = 600
_PEERS_RE = re.compile(r"\bCN:(\d+)")
_EXIT_STALLED = 7   # aria2: "there were unfinished downloads", what --bt-stop-timeout ends in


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


def parse(data):
    """{"name", "total", "multi", "files": {path under the output dir: size}} of a .torrent."""
    try:
        meta, _ = _bdecode(data)
        info = meta[b"info"]
        name = _name(info.get(b"name.utf-8") or info[b"name"])
        if b"files" not in info:
            return {"name": name, "total": info[b"length"], "files": {name: info[b"length"]}, "multi": False}
        files = {"/".join([name, *(_name(p) for p in (f.get(b"path.utf-8") or f[b"path"]))]): f[b"length"]
                 for f in info[b"files"]}
        return {"name": name, "total": sum(f[b"length"] for f in info[b"files"]), "files": files, "multi": True}
    except TorrentError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, RecursionError):
        raise TorrentError("No es un archivo .torrent válido") from None


def conflict(info, dest_dir):
    """First file already in dest_dir that this torrent would overwrite, or
    None. One with the expected size is taken as the same content: aria2
    verifies it piece by piece anyway."""
    for rel, size in info["files"].items():
        path = Path(dest_dir) / rel
        if path.exists() and (not path.is_file() or path.stat().st_size != size):
            return rel
    return None


# ── aria2 ──

def _run(args, on_line, cancel_event, timeout=None):
    """Runs aria2c until it ends, is cancelled or times out.
    Returns (outcome, last lines); outcome is "cancelled", "timeout" or the exit code."""
    cmd = [ARIA2_BIN, "--summary-interval=1", "--console-log-level=warn", "--file-allocation=none", *args]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", bufsize=1)
    except FileNotFoundError:
        raise TorrentError("aria2c no está instalado") from None
    deadline = time.time() + timeout if timeout else None
    tail = deque(maxlen=15)
    outcome = None
    try:
        # aria2 prints a summary every second, so this wakes up often enough
        # to notice a cancel.
        for line in proc.stdout:
            line = line.strip()
            if cancel_event.is_set():
                outcome = "cancelled"
            elif deadline and time.time() > deadline:
                outcome = "timeout"
            if outcome:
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


def fetch_metadata(magnet, work_dir, dht_file, cancel_event, log=lambda line: None):
    """Bytes of the .torrent behind `magnet`, or None if cancelled."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    outcome, tail = _run([*_bt_args(dht_file), "--bt-metadata-only=true", "--bt-save-metadata=true",
                          "--follow-torrent=false", "-d", str(work_dir), magnet],
                         lambda line: None, cancel_event, METADATA_TIMEOUT)
    for line in tail:
        log(line)
    if outcome == "cancelled":
        return None
    found = next(work_dir.glob("*.torrent"), None)
    if found:
        return found.read_bytes()
    if outcome == "timeout":
        raise TorrentError("Nadie respondió con la información del torrent. Prueba más tarde.")
    raise TorrentError(_error(tail))


def download(torrent_file, dest_dir, dht_file, cancel_event, on_progress, log=lambda line: None):
    """Downloads the whole torrent into dest_dir, resuming what's there.
    on_progress(bytes_done, total, speed_kb, peers). Returns False if cancelled."""
    def on_line(line):
        m = _PROGRESS_RE.search(line)
        if m:
            peers = _PEERS_RE.search(line)
            on_progress(_to_bytes(m.group(1), m.group(2)), _to_bytes(m.group(3), m.group(4)),
                        (_to_bytes(m.group(5), m.group(6)) or 0) / 1024, int(peers.group(1)) if peers else 0)

    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    # check-integrity: verified pieces already on disk are kept, whether or
    # not aria2's own control file survived.
    outcome, tail = _run([*_bt_args(dht_file), "--continue=true", "--check-integrity=true", "--seed-time=0",
                          f"--bt-stop-timeout={STALL_TIMEOUT}", "-d", str(dest_dir), "-T", str(torrent_file)],
                         on_line, cancel_event)
    for line in tail:
        log(line)
    if outcome == "cancelled":
        return False
    if outcome == _EXIT_STALLED:
        raise TorrentError("Sin actividad durante 10 minutos: ahora mismo nadie lo comparte. "
                           "Lo descargado se conserva; reintenta más tarde.")
    if outcome != 0:
        raise TorrentError(_error(tail))
    return True
