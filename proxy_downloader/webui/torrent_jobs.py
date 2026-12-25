"""Background torrent jobs — same shape as the other managers (persisted
history in state/, one dict per job for the UI), on top of core/torrent.py.

Unlike the rest it runs a few jobs at once: a torrent nobody is sharing right
now can sit idle for minutes, and shouldn't hold back the others. Each job
keeps its .torrent in state/torrents/ so a retry or a restart doesn't need to
look the magnet up again. Jobs that only wait for their file list have
workers of their own: the "add torrent" window must not wait for downloads.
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
_FIELDS = ("id", "source", "output_dir", "hold", "status", "error", "name", "multi", "file_count", "all_files", "selected",
           "owns_files", "bytes_done", "total", "uploaded", "created_at", "started_at", "finished_at")


def _free_space(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _remove_files(paths, base):
    """Deletes those files and the folders under `base` they leave empty."""
    for path in paths:
        try:
            path.unlink()
        except OSError:
            continue
        for parent in path.parents:
            if parent == base:
                break
            try:
                parent.rmdir()
            except OSError:
                break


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
        self.file_count = 0             # how many will be downloaded, of all_files
        self.all_files = 0
        self.selected = None            # 1-based indexes of the chosen files; None = all
        self.owns_files = False         # what's on disk is ours to resume, not someone else's file
        self.bytes_done = 0
        self.total = 0
        self.uploaded = 0
        self.speed_kb = 0
        self.up_kb = 0
        self.peers = 0                  # connected, seeds included
        self.seeds = 0
        self.verifying = False
        self.rpc = None                 # live connection to aria2 while it runs
        self.discarded = False          # drop it as soon as it stops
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
            data = {f: getattr(self, f) for f in _FIELDS if f != "selected"}
            return {**data, "speed_kb": self.speed_kb, "up_kb": self.up_kb, "peers": self.peers,
                    "seeds": self.seeds, "verifying": self.verifying}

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
        self._lookups = queue.Queue()   # jobs on hold: metadata only
        self._load()
        for i in range(WORKERS):
            for q, name in ((self._queue, "worker"), (self._lookups, "lookup")):
                threading.Thread(target=self._worker, args=(q,), daemon=True, name=f"torrent-{name}-{i}").start()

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
                self._put(job)
            elif job.status not in TERMINAL_STATUSES and job.status != "held":
                self._finish(job, "error", "Interrumpido (el servidor se reinició)")

    def _persist(self):
        with self._lock:
            finished = [j for j in self.jobs.values() if j.status in TERMINAL_STATUSES]
            for job in finished[:max(0, len(self.jobs) - MAX_HISTORY)]:
                self._forget(job)
            tmp = self._jobs_file.with_suffix(".json.tmp")
            try:
                tmp.write_text(json.dumps([{**j.to_dict(), "selected": j.selected, "log": list(j.log_lines)} for j in self.jobs.values()]))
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
        name = info = None
        if data is not None:
            info = torrent.parse(data)
        elif torrent.is_magnet(source):
            name = (parse_qs(urlsplit(source).query).get("dn") or [None])[0]
        elif not re.match(r"https?://", source or "", re.I):
            raise torrent.TorrentError("No es un enlace magnet ni un archivo .torrent")
        out_dir = Path(output_dir).expanduser() if output_dir else self.base_output_dir
        job = TorrentJob(uuid.uuid4().hex[:12], source, str(out_dir), name, hold)
        if data is not None:
            self._torrent_file(job).write_bytes(data)
            self._describe(job, info)
            if hold:
                job.status = "held"
        with self._lock:
            self.jobs[job.id] = job
        if job.status == "held":
            self._persist()
        else:
            self._enqueue(job)
        return job

    @staticmethod
    def _describe(job, info):
        """Name, sizes and counts, for the files chosen in the job."""
        chosen = [f for i, f in enumerate(info["files"], 1)
                  if not f["pad"] and (job.selected is None or i in job.selected)]
        with job.lock:
            job.name, job.multi = info["name"], info["multi"]
            job.all_files = sum(not f["pad"] for f in info["files"])
            job.file_count, job.total = len(chosen), sum(f["size"] for f in chosen)

    def _put(self, job):
        (self._lookups if job.hold else self._queue).put(job.id)

    def _enqueue(self, job):
        self._persist()
        self._put(job)

    def get(self, job_id):
        return self.jobs.get(job_id)

    def list_jobs(self):
        with self._lock:
            return [j for j in reversed(self.jobs.values()) if not j.discarded]

    def details(self, job_id, output_dir=None):
        """Everything the torrent windows show: job, files, peers, metadata."""
        job = self.jobs.get(job_id)
        if not job:
            raise KeyError(job_id)
        out = {**job.to_dict(), "files": None, "live_peers": [], "free": _free_space(output_dir or job.output_dir)}
        saved = self._torrent_file(job)
        if not saved.exists():
            return out
        info = torrent.parse(saved.read_bytes())
        done, rpc = {}, job.rpc
        if rpc:
            try:
                done, out["live_peers"] = rpc.file_progress(), rpc.peers()
            except (requests.RequestException, ValueError, torrent.TorrentError):
                pass  # it just finished, or is busy
        out["files"] = [{"index": i, "path": f["path"], "size": f["size"],
                         "selected": job.selected is None or i in job.selected,
                         "done": f["size"] if job.status == "done" else done.get(i)}
                        for i, f in enumerate(info["files"], 1) if not f["pad"]]
        for key in ("hash", "piece_size", "trackers", "private", "comment", "created"):
            out[key] = info[key]
        return out

    def _requeue(self, job_id, allowed, message):
        job = self.jobs.get(job_id)
        if not job:
            raise ValueError("Job not found")
        with job.lock:
            if job.status not in allowed:
                raise ValueError(message)
            job.status = "queued"
            job.error = job.started_at = job.finished_at = None
            job.cancel_event.clear()
        self._enqueue(job)
        return job

    def start_job(self, job_id, files=None, output_dir=None):
        """Starts a torrent, optionally choosing which files (1-based
        indexes) and where. Also restarts a stopped one with other choices."""
        job = self.jobs.get(job_id)
        if not job:
            raise ValueError("Job not found")
        saved = self._torrent_file(job)
        with self._lock, job.lock:
            if job.status != "held" and job.status not in TERMINAL_STATUSES:
                raise ValueError("Este torrent ya está en marcha")
            if not saved.exists():
                raise ValueError("Todavía no se conocen los archivos de este torrent")
            info = torrent.parse(saved.read_bytes())
            valid = {i for i, f in enumerate(info["files"], 1) if not f["pad"]}
            selected = job.selected
            if files is not None:
                if not isinstance(files, list) or not files or not all(type(i) is int and i in valid for i in files):
                    raise ValueError("Elige al menos un archivo del torrent")
                selected = None if set(files) == valid else sorted(set(files))
            target = str(Path(output_dir).expanduser()) if output_dir else job.output_dir
            owns = job.owns_files and target == job.output_dir
            if not owns:
                self._check_conflict(info, target)
            job.selected, job.output_dir, job.owns_files, job.hold = selected, target, owns, False
            job.bytes_done = 0
            self._describe(job, info)
            return self._requeue(job_id, TERMINAL_STATUSES | {"held"}, "Este torrent ya está en marcha")

    @staticmethod
    def _check_conflict(info, output_dir):
        clash = torrent.conflict(info, output_dir)
        if clash:
            raise torrent.TorrentError(f'Ya existe otro archivo llamado "{clash}". Muévelo o elige otra carpeta')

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

    def discard(self, job_id):
        """Cancels if needed and forgets the job, whatever it was doing."""
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            with job.lock:
                if job.status in ("metadata", "running", "cancelling"):
                    job.discarded = True    # its worker forgets it
                    job.cancel_event.set()
                else:
                    self._forget(job)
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
            job.speed_kb = job.up_kb = job.peers = job.seeds = 0
            job.verifying, job.rpc = False, None
            job.finished_at = time.time()

    def _worker(self, jobs):
        while True:
            job = self.jobs.get(jobs.get())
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
            with self._lock:
                if job.discarded and job.id in self.jobs:
                    self._forget(job)
            self._persist()

    def _read_torrent(self, job):
        """The job's .torrent bytes, fetching them the first time. None if cancelled."""
        saved = self._torrent_file(job)
        if saved.exists():
            return saved.read_bytes()
        if torrent.is_magnet(job.source):
            work_dir = self.dir / job.id
            try:
                data = torrent.fetch_metadata(job.source, work_dir, self._dht_file, job.cancel_event, job.log,
                                              lambda peers, seeds: self._set_peers(job, peers, seeds))
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
        else:
            data = self._fetch_url(job.source)
        if data:
            torrent.parse(data)  # never keep something that isn't a torrent
            saved.write_bytes(data)
        return data

    @staticmethod
    def _set_peers(job, peers, seeds):
        job.peers, job.seeds = peers, seeds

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
            if not job.owns_files and not job.hold:
                self._check_conflict(info, job.output_dir)
            self._describe(job, info)
            with job.lock:
                if job.cancel_event.is_set():
                    return self._finish(job, "cancelled")
                job.status = "held" if job.hold else "running"
                job.peers = job.seeds = 0
                if job.hold:
                    return None
                job.owns_files = True
        self._persist()

        uploaded_before = job.uploaded

        def on_progress(done, _total, speed_kb, peers, seeds=0, up_kb=0, uploaded=0, verifying=False, rpc=None):
            with job.lock:
                job.bytes_done = min(done or 0, job.total)
                job.speed_kb, job.up_kb, job.peers, job.seeds = speed_kb, up_kb, peers, seeds
                job.uploaded = uploaded_before + uploaded
                job.verifying, job.rpc = verifying, rpc

        # Pieces span file boundaries, so aria2 also writes bits of the files
        # next to the chosen ones. Those that weren't there before go away
        # (its own option for this would delete the user's files too).
        extra = [Path(job.output_dir) / f["path"] for i, f in enumerate(info["files"], 1)
                 if f["pad"] or (job.selected is not None and i not in job.selected)]
        extra = [p for p in extra if not p.exists()]
        select = {"select": job.selected} if job.selected is not None else {}
        try:
            finished = torrent.download(self._torrent_file(job), job.output_dir, self._dht_file,
                                        job.cancel_event, on_progress, job.log, **select)
        finally:
            _remove_files(extra, Path(job.output_dir))
        if not finished:
            return self._finish(job, "cancelled")
        # aria2 keeps its control file when only some files were chosen.
        Path(job.output_dir, f"{info['name']}.aria2").unlink(missing_ok=True)
        job.bytes_done = job.total
        return self._finish(job, "done")
