"""Background torrent jobs — same shape as the other managers (persisted
history in state/, one dict per job for the UI), on top of core/torrent.py.

Unlike the rest it runs a few jobs at once: a torrent nobody is sharing right
now can sit idle for minutes, and shouldn't hold back the others. Each job
keeps its .torrent in state/torrents/ so a retry or a restart doesn't need to
look the magnet up again.
"""
import json
import queue
import re
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from ..config import TIMEOUT
from ..core import torrent

WORKERS = 3
MAX_HISTORY = 200
TERMINAL_STATUSES = {"done", "error", "cancelled"}
_FIELDS = ("id", "source", "output_dir", "hold", "status", "error", "name", "multi", "file_count", "owns_files",
           "bytes_done", "total", "created_at", "started_at", "finished_at")


class TorrentJob:
    def __init__(self, job_id, source, output_dir, name=None, hold=False):
        self.id = job_id
        self.source = source            # magnet, http(s) URL of a .torrent, or None (uploaded file)
        self.output_dir = output_dir
        self.hold = hold                # stop once the file list is known, until start_job()
        self.status = "queued"          # queued|metadata|held|running|cancelling|done|error|cancelled
        self.error = None
        self.name = name
        self.multi = False              # the torrent brings its own folder, called `name`
        self.file_count = 0
        self.owns_files = False         # what's on disk is ours to resume, not someone else's file
        self.bytes_done = 0
        self.total = 0
        self.speed_kb = 0
        self.peers = 0
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.log_lines = deque(maxlen=500)
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()

    def log(self, line):
        self.log_lines.append(str(line))

    def to_dict(self):
        with self.lock:
            return {**{f: getattr(self, f) for f in _FIELDS}, "speed_kb": self.speed_kb, "peers": self.peers}

    @classmethod
    def from_dict(cls, data):
        job = cls(data["id"], data.get("source"), data["output_dir"])
        for f in _FIELDS:
            if f in data:
                setattr(job, f, data[f])
        job.log_lines.extend(data.get("log") or [])
        return job

    def log_text(self):
        return "\n".join(self.log_lines)


class TorrentManager:
    def __init__(self, base_output_dir, state_dir):
        self.base_output_dir = Path(base_output_dir)
        self.dir = Path(state_dir) / "torrents"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._jobs_file = Path(state_dir) / "torrents.json"
        self._dht_file = self.dir / "dht.dat"
        self.jobs = {}                  # insertion order = creation order
        self._lock = threading.RLock()
        self._queue = queue.Queue()
        self._load()
        for i in range(WORKERS):
            threading.Thread(target=self._worker, daemon=True, name=f"torrent-worker-{i}").start()

    # ── persistence ──
    def _load(self):
        try:
            payload = json.loads(self._jobs_file.read_text())
        except (OSError, ValueError):
            return
        for data in payload:
            job = TorrentJob.from_dict(data)
            self.jobs[job.id] = job
            if job.status == "queued":
                self._queue.put(job.id)
            elif job.status not in TERMINAL_STATUSES and job.status != "held":
                self._finish(job, "error", "Interrumpido (el servidor se reinició)")

    def _persist(self):
        with self._lock:
            finished = [j for j in self.jobs.values() if j.status in TERMINAL_STATUSES]
            for job in finished[:max(0, len(self.jobs) - MAX_HISTORY)]:
                self._forget(job)
            tmp = self._jobs_file.with_suffix(".json.tmp")
            try:
                tmp.write_text(json.dumps([{**j.to_dict(), "log": list(j.log_lines)} for j in self.jobs.values()]))
                tmp.replace(self._jobs_file)
            except OSError:
                pass

    def _torrent_file(self, job):
        return self.dir / f"{job.id}.torrent"

    def _forget(self, job):
        del self.jobs[job.id]
        self._torrent_file(job).unlink(missing_ok=True)

    # ── jobs ──
    def create_job(self, source=None, data=None, output_dir=None, hold=False):
        """`source` is a magnet or the URL of a .torrent; `data`, the bytes of one."""
        source = (source or "").strip() or None
        name = None
        if data is not None:
            name = torrent.parse(data)["name"]
        elif torrent.is_magnet(source):
            name = (parse_qs(urlsplit(source).query).get("dn") or [None])[0]
        elif not re.match(r"https?://", source or "", re.I):
            raise torrent.TorrentError("No es un enlace magnet ni un archivo .torrent")
        out_dir = Path(output_dir).expanduser() if output_dir else self.base_output_dir
        job = TorrentJob(uuid.uuid4().hex[:12], source, str(out_dir), name, hold)
        if data is not None:
            self._torrent_file(job).write_bytes(data)
        with self._lock:
            self.jobs[job.id] = job
        self._enqueue(job)
        return job

    def _enqueue(self, job):
        self._persist()
        self._queue.put(job.id)

    def get(self, job_id):
        return self.jobs.get(job_id)

    def list_jobs(self):
        with self._lock:
            return list(reversed(self.jobs.values()))

    def _requeue(self, job_id, allowed, message):
        job = self.jobs.get(job_id)
        if not job:
            raise ValueError("Job not found")
        with job.lock:
            if job.status not in allowed:
                raise ValueError(message)
            job.status = "queued"
            job.hold = False
            job.error = job.started_at = job.finished_at = None
            job.cancel_event.clear()
        self._enqueue(job)
        return job

    def start_job(self, job_id):
        return self._requeue(job_id, {"held"}, "Este torrent no está en espera")

    def retry_job(self, job_id):
        return self._requeue(job_id, {"error", "cancelled"}, "Solo se puede reintentar un torrent con error o cancelado")

    def cancel(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            return False
        with job.lock:
            if job.status in ("queued", "held"):
                self._finish(job, "cancelled")
            elif job.status in ("metadata", "running"):
                job.cancel_event.set()
                job.status = "cancelling"
            else:
                return False
        self._persist()
        return True

    def delete_job(self, job_id):
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            if job.status not in TERMINAL_STATUSES and job.status != "held":
                raise ValueError("Cancela el torrent antes de borrarlo")
            self._forget(job)
        self._persist()
        return True

    def clear_finished(self, only_done=False):
        statuses = {"done"} if only_done else TERMINAL_STATUSES
        with self._lock:
            gone = [j for j in self.jobs.values() if j.status in statuses]
            for job in gone:
                self._forget(job)
        self._persist()
        return len(gone)

    # ── worker ──
    def _finish(self, job, status, error=None):
        with job.lock:
            job.status, job.error = status, error
            job.speed_kb = job.peers = 0
            job.finished_at = time.time()

    def _worker(self):
        while True:
            job = self.jobs.get(self._queue.get())
            if not job:
                continue
            with job.lock:
                if job.status != "queued":
                    continue
                job.status = "metadata"
                job.started_at = time.time()
            self._persist()
            try:
                self._run(job)
            except torrent.TorrentError as e:
                self._finish(job, "error", str(e))
            except Exception as e:
                job.log(f"FATAL: {type(e).__name__}: {e}")
                self._finish(job, "error", f"{type(e).__name__}: {e}")
            self._persist()

    def _read_torrent(self, job):
        """The job's .torrent bytes, fetching them the first time. None if cancelled."""
        saved = self._torrent_file(job)
        if saved.exists():
            return saved.read_bytes()
        if torrent.is_magnet(job.source):
            work_dir = self.dir / job.id
            try:
                data = torrent.fetch_metadata(job.source, work_dir, self._dht_file, job.cancel_event, job.log)
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
        else:
            data = self._fetch_url(job.source)
        if data:
            torrent.parse(data)  # never keep something that isn't a torrent
            saved.write_bytes(data)
        return data

    @staticmethod
    def _fetch_url(url):
        try:
            with requests.get(url, timeout=TIMEOUT, stream=True) as r:
                r.raise_for_status()
                data = b""
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > torrent.MAX_TORRENT_SIZE:
                        raise torrent.TorrentError("Ese enlace no es un archivo .torrent")
                return data
        except requests.RequestException as e:
            raise torrent.TorrentError(f"No se pudo bajar el .torrent: {e}") from None

    def _run(self, job):
        data = self._read_torrent(job)
        if data is None or job.cancel_event.is_set():
            return self._finish(job, "cancelled")
        info = torrent.parse(data)
        with self._lock:
            # Two aria2 processes writing the same files would corrupt them.
            busy = any(o is not job and o.status in ("running", "cancelling")
                       and (o.output_dir, o.name) == (job.output_dir, info["name"]) for o in self.jobs.values())
            if busy:
                raise torrent.TorrentError("Ese torrent ya se está descargando")
            if not job.owns_files:
                clash = torrent.conflict(info, job.output_dir)
                if clash:
                    raise torrent.TorrentError(f'Ya existe otro archivo llamado "{clash}". Muévelo o elige otra carpeta')
            with job.lock:
                job.name, job.total, job.multi = info["name"], info["total"], info["multi"]
                job.file_count = len(info["files"])
                if job.cancel_event.is_set():
                    return self._finish(job, "cancelled")
                job.status = "held" if job.hold else "running"
                if job.hold:
                    return None
                job.owns_files = True
        self._persist()

        def on_progress(done, _total, speed_kb, peers):
            with job.lock:
                job.bytes_done = min(done or 0, job.total)
                job.speed_kb, job.peers = speed_kb, peers

        if not torrent.download(self._torrent_file(job), job.output_dir, self._dht_file,
                                job.cancel_event, on_progress, job.log):
            return self._finish(job, "cancelled")
        job.bytes_done = job.total
        return self._finish(job, "done")
