"""Background job manager for the web UI.

Reuses the exact same site providers, proxy pool and download engine as the
CLI (proxy_downloader/core, proxy_downloader/proxy, proxy_downloader/sites) —
this module is just an alternate front-end that runs jobs on a background
worker thread instead of blocking a terminal, and reports progress through
`progress_cb` instead of a live rich console.

Three kinds of threads share the work. The resolver reads links in submission
order, one job at a time, to find their files. The dispatcher then starts
those files, each on its own thread, while there is room for them: at most
`max_downloads` in total and each site's own limit. Every thread redirects
`console` to the log of its job.

Job history (including logs) is persisted to state_dir/jobs.json after every
meaningful state change, so it survives container restarts/redeploys — any
job still mid-flight when the process died is reconciled to "error" on the
next load, since the worker thread that owned it is gone (the partial .part
file on disk is untouched, so retrying/resubmitting just resumes it). Jobs that
were still waiting in the queue are simply queued again.
"""
import atexit
import hashlib
import json
import os
import re
import sys
import threading
import queue
import time
import uuid
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from .. import site_prefs
from ..cli import _resolve_folder_jobs, _job_uses_proxy, FOLDER_LABEL_RE
from ..config import MIN_SPEED_KB
from ..core import PasswordRequired, registry
from ..core.speed import limiter
from ..core.downloader import Cancelled, download_file, download_direct, download_direct_requests
from .. import proxy_sources
from ..ui import console
from ..utils import sanitize_filename
from . import download_history
from . import video_optimize

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

TERMINAL_STATUSES = {"done", "done_with_errors", "error", "cancelled"}
INFLIGHT_STATUSES = {"queued", "resolving", "fetching_proxies", "running", "cancelling"}
MAX_HISTORY = 300
DEFAULT_MAX_DOWNLOADS = 3
MAX_SAVED_LOG = 300
SAVE_EVERY = 1
POOL_IDLE = 600
MAX_DOWNLOADS = 20
MIN_LIMIT_KB = 10


def _wants_aria2(provider):
    """Same override-then-default precedence as _job_uses_proxy(), for
    use_aria2_by_default -- only meaningful on the no-proxy/direct path
    (aria2 has no way to hop proxies mid-download, so the proxy-rotation
    path is always plain `requests` regardless of this)."""
    override = site_prefs.get_aria2_override(provider.name)
    return provider.use_aria2_by_default if override is None else override


def _clean_max(value):
    try:
        number = int(str(value))
    except ValueError:
        number = 0
    if not 1 <= number <= MAX_DOWNLOADS:
        raise ValueError(f"Las descargas a la vez van de 1 a {MAX_DOWNLOADS}")
    return number


def _clean_speed(kb):
    try:
        number = int(float(kb or 0))
    except (TypeError, ValueError, OverflowError):
        number = -1
    if number and number < MIN_LIMIT_KB:
        raise ValueError("La velocidad máxima debe ser de al menos 0.01 MB/s, o vacía para no limitar")
    return number


def _dest_key(item):
    """What identifies the file an item writes, or None while unknown."""
    name = item["hint_name"] or item["filename"]
    return str(Path(item["dest_dir"]) / sanitize_filename(name)).lower() if name else None


def _strip_ansi(text):
    return _ANSI_RE.sub("", text)


class _JobLogWriter:
    """Stand-in for console.file: captures rich's output into the job's log
    (ANSI-stripped, since a non-tty file already makes rich itself skip
    colors — this is just a safety net) while still echoing to the real
    stdout so `docker logs` shows live activity."""

    def __init__(self, job):
        self.job = job
        self._buf = ""

    def write(self, text):
        if not text:
            return
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.job._append_log(_strip_ansi(line))
        try:
            sys.__stdout__.write(text)
        except Exception:
            pass
        return len(text)

    def flush(self):
        try:
            sys.__stdout__.flush()
        except Exception:
            pass

    def isatty(self):
        return False


def _fail_stranded_items(job):
    """Marks items still queued/running on a job that is already over (so
    they can never run on their own) as failed -- which is what makes them
    show a retry icon and be picked up by retry_job()."""
    if job.status not in TERMINAL_STATUSES:
        return
    for it in job.items:
        if it.get("status") in ("queued", "running"):
            it["status"] = "failed"
            it["message"] = it.get("message") or job.error or "Interrumpido"


class Job:
    def __init__(self, job_id, kind, raw_input, output_dir, proxy_mode, speed, hold=False):
        self.id = job_id
        self.kind = kind                # "file" | "folder" | "batch"
        self.raw_input = raw_input
        self.output_dir = output_dir
        self.proxy_mode = proxy_mode    # "auto" | "proxy" | "no-proxy"
        self.speed = speed
        self.status = "queued"          # queued|resolving|held|fetching_proxies|running|cancelling|done|done_with_errors|error|cancelled
        # One-shot: makes the worker stop right after resolving (items
        # populated, nothing downloaded yet) instead of proceeding straight
        # to the proxy pool/download loop -- a jDownloader-style "Linkgrabber"
        # step, so a big pasted batch can be reviewed/pruned before
        # committing any of it. Consumed (reset False) the first time the
        # job actually runs, so start_held_job()'s re-queue proceeds through
        # to a real download instead of holding again.
        self.hold = hold
        self.error = None
        # Links that couldn't be read while resolving (a folder whose site
        # answered with an error, an unknown line...). Kept apart from
        # `error` so one bad line doesn't stop the rest of the batch, and so
        # retry_job() knows the job has to be resolved again.
        self.unresolved = []
        self.already_complete = False   # a folder whose files are all on disk already
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.items = []                 # list[dict], see JobManager._mk_item
        self.log_lines = deque(maxlen=2000)
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.ready = False              # files known, waiting for the dispatcher
        self.proxy_pool = None
        self.proxy_pool_fetched = False
        self.proxy_lock = threading.Lock()

    def proxy_args(self):
        return SimpleNamespace(no_proxy=(self.proxy_mode == "no-proxy"), proxy=(self.proxy_mode == "proxy"))

    def _append_log(self, line):
        if line.strip():
            self.log_lines.append(line)

    def log(self, text):
        for line in text.splitlines():
            self._append_log(line)

    def to_dict(self):
        with self.lock:
            items = [{k: v for k, v in it.items() if k != "provider"} for it in self.items]
            done = sum(1 for it in items if it["status"] == "done")
            failed = sum(1 for it in items if it["status"] == "failed")
            return {
                "id": self.id,
                "kind": self.kind,
                "input": self.raw_input,
                "output_dir": self.output_dir,
                "proxy_mode": self.proxy_mode,
                "speed": self.speed,
                "status": self.status,
                "error": self.error,
                "unresolved": list(self.unresolved),
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "items": items,
                "summary": {"total": len(items), "done": done, "failed": failed},
            }

    def to_persist_dict(self):
        d = self.to_dict()
        d["log"] = list(self.log_lines)[-MAX_SAVED_LOG:]
        d["hold"] = self.hold
        return d

    @classmethod
    def from_dict(cls, data):
        job = cls(data["id"], data["kind"], data["input"], data["output_dir"],
                   data.get("proxy_mode", "auto"), data.get("speed") or MIN_SPEED_KB)
        job.status = data.get("status", "error")
        job.error = data.get("error")
        job.hold = bool(data.get("hold"))
        job.unresolved = data.get("unresolved") or []
        job.created_at = data.get("created_at") or time.time()
        job.started_at = data.get("started_at")
        job.finished_at = data.get("finished_at")
        job.items = data.get("items") or []
        for line in data.get("log") or []:
            job._append_log(line)
        return job

    def log_text(self):
        return "\n".join(self.log_lines)


class JobManager:
    def __init__(self, base_output_dir, state_dir):
        self.base_output_dir = Path(base_output_dir)
        self.state_dir = Path(state_dir)
        self.base_output_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._jobs_file = self.state_dir / "jobs.json"

        self.jobs = {}
        self.order = []
        self._preset_items = {}
        self._meta_lock = threading.Lock()
        self._queue = queue.Queue()
        self._settings_file = self.state_dir / "download_settings.json"
        self.max_downloads, self.speed_limit_kb, paused = self._load_settings()
        # Set while the queue may start things; the video and torrent queues
        # wait on it too.
        self.running = threading.Event()
        if not paused:
            self.running.set()
        limiter.set_limit(self.speed_limit_kb)
        # Taken before any job.lock, never while holding one.
        self._slots = threading.Lock()
        self._ready = []                # jobs with files left to start
        self._active = []               # (job, item) downloading now
        self._wake = threading.Event()
        self._unsaved = threading.Event()
        self._save_lock = threading.Lock()
        self._shared_pool = None        # (source, last used, pool)
        self._pool_lock = threading.Lock()
        self._optimize_lock = threading.Lock()

        self._ensure_config_files()
        self._load_persisted_jobs()

        self._worker = threading.Thread(target=self._worker_loop, daemon=True, name="job-worker")
        self._worker.start()
        threading.Thread(target=self._dispatch_loop, daemon=True, name="job-dispatcher").start()
        threading.Thread(target=self._save_loop, daemon=True, name="job-saver").start()
        atexit.register(self._save)

    # ── simultaneous downloads ──
    def _load_settings(self):
        """(files at once, speed limit in KB/s, whether the queue is paused)"""
        try:
            saved = json.loads(self._settings_file.read_text())
            return _clean_max(saved["max_downloads"]), _clean_speed(saved.get("speed_limit_kb")), saved.get("paused") is True
        except (OSError, ValueError, KeyError, TypeError):
            return DEFAULT_MAX_DOWNLOADS, 0, False

    def _save_settings(self):
        tmp = self._settings_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"max_downloads": self.max_downloads, "speed_limit_kb": self.speed_limit_kb,
                                   "paused": self.paused}))
        tmp.replace(self._settings_file)

    def set_max_downloads(self, value):
        self.max_downloads = _clean_max(value)
        self._save_settings()
        self._wake.set()

    def set_speed_limit(self, kb):
        """For everything that downloads, torrents and videos included. None
        or 0 for no limit. Applies at once."""
        self.speed_limit_kb = _clean_speed(kb)
        self._save_settings()
        limiter.set_limit(self.speed_limit_kb)

    @property
    def paused(self):
        return not self.running.is_set()

    def set_paused(self, paused):
        """What is downloading goes on; nothing else starts until it's
        resumed, not even after a restart."""
        with self._slots:  # not in the middle of starting files
            if paused:
                self.running.clear()
            else:
                self.running.set()
        self._save_settings()
        self._wake.set()

    @staticmethod
    def _site_limit(provider):
        return site_prefs.get_max_downloads(provider.name) or provider.max_downloads_by_default

    def set_site_max_downloads(self, name, value):
        if name not in {p.name for p in registry.all_providers()}:
            raise ValueError(f"Unknown site: {name}")
        site_prefs.set_max_downloads(name, None if value in (None, "") else _clean_max(value))
        self._wake.set()

    # ── site config (mirrors cli.py --list-sites / --enable-proxy) ──
    def _ensure_config_files(self):
        for p in registry.all_providers():
            site_prefs.sync_config_file(p.name, p.use_proxy_by_default, p.use_aria2_by_default)

    def list_sites(self):
        out = []
        for p in registry.all_providers():
            override = site_prefs.get_override(p.name)
            effective = p.use_proxy_by_default if override is None else override
            aria2_override = site_prefs.get_aria2_override(p.name)
            aria2_effective = p.use_aria2_by_default if aria2_override is None else aria2_override
            out.append({
                "name": p.name,
                "domains": p.domains,
                "is_default": p.is_default,
                "default_use_proxy": p.use_proxy_by_default,
                "override": override,
                "effective_use_proxy": effective,
                "default_use_aria2": p.use_aria2_by_default,
                "aria2_override": aria2_override,
                "effective_use_aria2": aria2_effective,
                "default_max_downloads": p.max_downloads_by_default,
                "max_downloads": site_prefs.get_max_downloads(p.name),
            })
        return out

    def set_site_proxy(self, name, action):
        known = {p.name for p in registry.all_providers()}
        if name not in known:
            raise ValueError(f"Unknown site: {name}")
        if action == "enable":
            site_prefs.set_override(name, True)
        elif action == "disable":
            site_prefs.set_override(name, False)
        elif action == "reset":
            site_prefs.clear_override(name)
        else:
            raise ValueError(f"Unknown action: {action}")

    def set_site_aria2(self, name, action):
        known = {p.name for p in registry.all_providers()}
        if name not in known:
            raise ValueError(f"Unknown site: {name}")
        if action == "enable":
            site_prefs.set_aria2_override(name, True)
        elif action == "disable":
            site_prefs.set_aria2_override(name, False)
        elif action == "reset":
            site_prefs.clear_aria2_override(name)
        else:
            raise ValueError(f"Unknown action: {action}")

    # ── persistence ──
    def _load_persisted_jobs(self):
        if not self._jobs_file.exists():
            return
        try:
            payload = json.loads(self._jobs_file.read_text())
        except Exception:
            return
        for jd in payload:
            try:
                job = Job.from_dict(jd)
            except Exception:
                continue
            if job.status in TERMINAL_STATUSES:
                # A job that crashed mid-run (e.g. the old retry's KeyError)
                # was saved as "error" with its re-queued items still
                # "queued" -- never failed, so nothing in the UI could
                # retry them. Repair those into proper failed items.
                _fail_stranded_items(job)
            for it in job.items:
                if it.get("phase") == "optimizing":
                    it["phase"] = "done"
            if job.status in INFLIGHT_STATUSES and job.status != "cancelling":
                # Back to the queue. The files that were downloading go on
                # from their .part. Without items, the link is read again.
                job.status = "queued"
                for it in job.items:
                    if it.get("status") == "running":
                        it.update(status="queued", phase=None, speed_kb=0, message=None)
                if job.items:
                    self._preset_items[job.id] = job.items
                self._queue.put(job.id)
            elif job.status == "cancelling":
                job.status = "cancelled"
                job.finished_at = job.finished_at or time.time()
                for it in job.items:
                    if it.get("status") in ("queued", "running"):
                        it["status"] = "cancelled"
            self.jobs[job.id] = job
            self.order.append(job.id)

    def _persist(self):
        """Asks for a save. The whole history is one file, so the changes of
        about a second are written together, on a thread of their own."""
        self._unsaved.set()

    def _save_loop(self):
        while True:
            self._unsaved.wait()
            time.sleep(SAVE_EVERY)
            self._save()

    def _save(self):
        with self._save_lock:
            if not self._unsaved.is_set():
                return
            self._unsaved.clear()
            with self._meta_lock:
                self._prune_locked()
                jobs = [self.jobs[i] for i in self.order if i in self.jobs]
            try:
                payload = [job.to_persist_dict() for job in jobs]
                tmp_path = self._jobs_file.with_suffix(".json.tmp")
                tmp_path.write_text(json.dumps(payload))
                tmp_path.replace(self._jobs_file)
            except Exception:
                pass

    def _prune_locked(self):
        """Keep at most MAX_HISTORY jobs, dropping the oldest *finished* ones
        first — active jobs are never pruned."""
        excess = len(self.order) - MAX_HISTORY
        if excess <= 0:
            return
        keep = []
        for jid in self.order:
            job = self.jobs.get(jid)
            if excess > 0 and job and job.status in TERMINAL_STATUSES:
                del self.jobs[jid]
                excess -= 1
                continue
            keep.append(jid)
        self.order = keep

    # ── jobs ──
    def create_job(self, kind, value, output_dir=None, proxy_mode="auto", speed=None, hold=False):
        if kind not in ("file", "folder", "batch", "auto"):
            raise ValueError("kind must be file, folder, batch or auto")
        if not value or not value.strip():
            raise ValueError("value is required")
        if proxy_mode not in ("auto", "proxy", "no-proxy"):
            raise ValueError("proxy_mode must be auto, proxy or no-proxy")

        out_dir = Path(output_dir).expanduser() if output_dir else self.base_output_dir
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, kind, value.strip(), str(out_dir), proxy_mode, speed or MIN_SPEED_KB, hold=hold)

        with self._meta_lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
        self._persist()
        self._queue.put(job_id)
        return job

    def create_preset_job(self, value, output_dir, entries, proxy_mode="auto"):
        """Creates a "folder" job whose files are already resolved --
        `entries` is [(provider, file_id, hint_name, dest_dir), ...] -- so
        the worker skips _build_items() and goes straight to downloading.
        Used by the folder watcher, which resolves the album itself to find
        out what's new and only wants a job (and a row in Descargas) when
        there's actually something to fetch. The preset is registered
        before the job is queued, same hand-off retry_job() relies on."""
        if not entries:
            raise ValueError("entries is required")
        out_dir = Path(output_dir).expanduser() if output_dir else self.base_output_dir
        for _p, _fid, _fname, dest in entries:
            Path(dest).mkdir(parents=True, exist_ok=True)
        preset = [self._mk_item(p, fid, fname, dest, p.extract_folder_id(value)) for p, fid, fname, dest in entries]
        return self._queue_preset(value, out_dir, preset, proxy_mode)

    def _queue_preset(self, value, out_dir, preset, proxy_mode="auto"):
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, "folder", value.strip(), str(out_dir), proxy_mode, MIN_SPEED_KB)
        job.items = preset  # persisted, so a restart while queued doesn't lose them
        with self._meta_lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            self._preset_items[job_id] = preset
        self._persist()
        self._queue.put(job_id)
        return job

    def redownload_from_history(self, key):
        """Forces a fresh download of one "Historial" entry. If its file is
        still there it's replaced, see redownload_files(). Otherwise the
        record is removed first, so _apply_history() doesn't ask about it."""
        entry = download_history.get_entry(self.state_dir, key)
        if not entry:
            raise ValueError("No se encontró ese elemento en el historial")
        path = Path(entry["path"]) if entry.get("path") else None
        if path and path.is_file():
            return self.redownload_files([path])[0]
        provider = registry.get(entry["site"])
        if not provider:
            raise ValueError(f"Sitio '{entry['site']}' ya no está disponible")
        dest_dir = path.parent if path else self.base_output_dir
        hint_name = path.name if path else None
        download_history.delete(self.state_dir, key)
        return self.create_preset_job(f"Redescarga: {hint_name or entry['file_id']}", str(dest_dir),
                                       [(provider, entry["file_id"], hint_name, dest_dir)])

    # ── replacing files on disk (corrupt ones) ──
    def redownload_files(self, paths, watched=()):
        """Downloads files on disk again, each from the link it came from or,
        if that's gone, from the file with its name in the same remote folder
        (see _find_by_name). The one on disk is only replaced by a complete
        download. `watched` is [(local folder, site, folder id), ...].
        Returns (job, names of the files whose origin is unknown)."""
        with self._meta_lock:
            jobs = [j for j in self.jobs.values()]
        busy = {it["replace"] for j in jobs if j.status not in TERMINAL_STATUSES
                for it in list(j.items) if it.get("replace") and it["status"] in ("queued", "running")}
        items, unknown = [], []
        for path in map(Path, paths):
            if str(path) in busy:
                continue
            entry = download_history.find_file(self.state_dir, path) or {}
            folders = self._folders_of(path, entry, jobs, watched)
            site = entry.get("site") or (folders[0][0] if folders else None)
            provider = registry.get(site) if site else None
            if not provider:
                unknown.append(path.name)
                continue
            item = self._mk_item(provider, entry.get("file_id") or "", path.name, path.parent, replace=str(path))
            item["folders"] = [fid for s, fid in folders if s == site]
            item["names"] = [n for n in (path.name, entry.get("name")) if n]
            # From scratch: a leftover piece could be the bad part.
            for leftover in (".part", ".part.aria2"):
                Path(path.parent, self._new_name(item) + leftover).unlink(missing_ok=True)
            items.append(item)
        if not items:
            raise ValueError("Ya se están descargando de nuevo" if not unknown else
                             "No se sabe de qué enlace salió. Pega el enlace en Descargas para bajarlo otra vez")
        label = items[0]["filename"] if len(items) == 1 else f"{len(items)} archivos"
        return self._queue_preset(f"Descargar de nuevo: {label}", items[0]["dest_dir"], items), unknown

    @staticmethod
    def _folders_of(path, entry, jobs, watched):
        """[(site, folder id)] where a file may have come from, best first."""
        found = [(entry["site"], entry["folder_id"])] if entry.get("folder_id") else []
        found += [(site, fid) for folder, site, fid in watched if Path(folder) == path.parent]
        for job in reversed(jobs):
            if any((it["site"], it["file_id"]) == (entry.get("site"), entry.get("file_id"))
                   or Path(it["dest_dir"]) == path.parent for it in list(job.items) if not it.get("replace")):
                for line in job.raw_input.splitlines():
                    provider = registry.detect(line)
                    folder_id = provider and provider.extract_folder_id(line)
                    if folder_id:
                        found.append((provider.name, folder_id))
        return list(dict.fromkeys(found))

    @staticmethod
    def _new_name(item):
        """Name of the new copy while it downloads. It carries the link, so
        pieces of two different ones are never joined."""
        path = Path(item["replace"])
        mark = hashlib.sha1(f"{item['site']}:{item['file_id']}".encode()).hexdigest()[:6]
        return sanitize_filename(f"{path.stem[:110]} (nuevo {mark}){path.suffix}")

    def _find_by_name(self, item):
        """The link of an item didn't work: looks for a file with its name in
        the folders it may have come from. Points the item at it and returns
        True, or leaves the reason in its message."""
        provider, names = item["provider"], {sanitize_filename(n) for n in item["names"]}
        history, read = download_history.snapshot(self.state_dir), False
        for folder_id in item["folders"]:
            console.print(f"  [dim]Buscando por nombre en {folder_id}[/dim]")
            try:
                files = provider.resolve_folder(folder_id)
            except Exception as e:
                console.print(f"  [yellow]⚠  {type(e).__name__}: {e}[/yellow]")
                continue
            read = read or bool(files)
            if any(fid == item["file_id"] for fid, _ in files):
                return False  # still there, so it failed for another reason
            found = []
            for fid, name in files:
                other = history.get(download_history.snapshot_key(provider.name, fid))
                if sanitize_filename(name) in names and not (
                        other and other != item["replace"] and Path(other).exists()):
                    found.append(fid)
            if len(found) == 1:
                console.print("  [green]✓ Encontrado por nombre con otro enlace[/green]")
                item["file_id"], item["folder_id"] = found[0], folder_id
                return True
            if found:
                item["message"] = "Hay varios con ese nombre en el sitio. Tu archivo se queda como estaba"
                return False
        if read:
            item["message"] = "Ya no está en el sitio. Tu archivo se queda como estaba"
        else:
            reason = item["message"] or "El enlace no funcionó"
            item["message"] = f"{reason}. No se pudo buscar por nombre. Tu archivo se queda como estaba"
        return False

    def get(self, job_id):
        return self.jobs.get(job_id)

    def list_jobs(self):
        with self._meta_lock:
            ids = list(reversed(self.order))
        return [self.jobs[i] for i in ids if i in self.jobs]

    def cancel(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            return False
        with job.lock:
            if job.status in ("queued", "held"):
                job.status = "cancelled"
                job.ready = False
                job.finished_at = time.time()
                for it in job.items:
                    if it["status"] == "queued":
                        it["status"] = "cancelled"
            elif job.status in ("resolving", "fetching_proxies", "running"):
                job.cancel_event.set()
                job.status = "cancelling"
            else:
                return False
        self._persist()
        self._wake.set()
        return True

    def start_held_job(self, job_id):
        """Releases a job that was resolved-and-parked via hold=True (the
        Linkgrabber-style "solo agregar" mode) into the real download queue.
        Reuses the items already found while resolving instead of
        re-resolving from scratch -- same _preset_items hand-off retry_job()
        uses, rebuilt with _mk_item() since a reloaded-from-disk job's items
        lost their live `provider` object reference (stripped before
        persisting, same as to_dict() always does)."""
        job = self.jobs.get(job_id)
        if not job:
            raise ValueError("Job not found")
        with job.lock:
            if job.status != "held":
                raise ValueError("Este trabajo no está en espera")
            raw_items = [dict(it) for it in job.items]

        preset = []
        for it in raw_items:
            provider = it.get("provider") or registry.get(it["site"])
            if not provider:
                continue
            # Skipped or still to confirm: that stays as the user left it.
            preset.append(self._again(it, provider) if it["status"] == "queued" else it)
        if not preset:
            raise ValueError("No se pudo reconstruir ningún archivo de este trabajo")

        with self._meta_lock:
            self._preset_items[job.id] = preset
        with job.lock:
            job.status = "queued"
            job.items = preset
        self._persist()
        self._queue.put(job.id)
        return job

    def delete_job(self, job_id):
        with self._meta_lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            if job.status not in TERMINAL_STATUSES and job.status != "held":
                raise ValueError("Cancela el trabajo antes de borrarlo")
            del self.jobs[job_id]
            self.order.remove(job_id)
        self._persist()
        return True

    def clear_finished(self, only_done=False):
        statuses = {"done"} if only_done else TERMINAL_STATUSES
        with self._meta_lock:
            to_remove = [jid for jid in self.order
                         if jid in self.jobs and self.jobs[jid].status in statuses]
            for jid in to_remove:
                del self.jobs[jid]
            self.order = [jid for jid in self.order if jid not in to_remove]
        self._persist()
        return len(to_remove)

    def retry_job(self, job_id, item_index=None):
        """`item_index` limits the retry to that one item (the per-row
        retry icon on a failed file inside a folder) instead of every
        failed/cancelled item in the job.

        Re-queues the failed/cancelled items of a terminated job in
        place -- same id, same spot in the list -- instead of the old
        behavior of spinning up a brand new job for just those items:
        that left the original sitting in the list forever (a permanent
        "fallido" row next to its own retry) and, since new jobs are
        appended, made the retry jump to the very top instead of staying
        where the thing being retried already was.

        Only the failed/cancelled entries get rebuilt (fresh provider
        reference + reset progress, via _mk_item); anything that already
        succeeded stays untouched in job.items, and the dispatcher
        skips any item still marked "done" instead of redownloading it."""
        src = self.jobs.get(job_id)
        if not src:
            raise ValueError("Job not found")
        with src.lock:
            if item_index is not None and src.status in ("queued", "fetching_proxies", "running"):
                # The job is still going (some other file is downloading):
                # swap just this failed item for a fresh queued one in
                # place -- the dispatcher re-reads the items every pass, so
                # it gets picked up without re-queueing the whole job.
                if not 0 <= item_index < len(src.items):
                    raise ValueError("Item not found")
                it = src.items[item_index]
                if it["status"] not in ("failed", "cancelled"):
                    raise ValueError("Este archivo no está fallido")
                provider = registry.get(it["site"])
                if not provider:
                    raise ValueError("Sitio no reconocido")
                src.items[item_index] = self._again(it, provider)
                self._persist()
                self._wake.set()
                return src
            if src.status not in TERMINAL_STATUSES or src.status == "done":
                raise ValueError("Solo se puede reintentar un trabajo terminado con fallos")

            new_items = []
            any_retried = False
            if item_index is not None and not 0 <= item_index < len(src.items):
                raise ValueError("Item not found")
            for i, it in enumerate(src.items):
                if it["status"] in ("failed", "cancelled") and (item_index is None or i == item_index):
                    provider = registry.get(it["site"])
                    if provider:
                        new_items.append(self._again(it, provider))
                        any_retried = True
                        continue
                new_items.append(it)
            # Nothing to retry file by file, but the link itself was never
            # (fully) read: resolve it again. Files already downloaded are
            # skipped through download_history, not fetched twice.
            resolve_again = item_index is None and (not src.items or bool(src.unresolved))
            if not any_retried and not resolve_again:
                raise ValueError("No hay items fallidos para reintentar")

            src.items = [] if resolve_again else new_items
            src.unresolved = []
            src.status = "queued"
            src.error = None
            src.finished_at = None
            src.cancel_event.clear()

        with self._meta_lock:
            if resolve_again:
                self._preset_items.pop(src.id, None)
            else:
                self._preset_items[src.id] = new_items
        self._persist()
        self._queue.put(src.id)
        return src

    def resolve_item(self, job_id, item_index, action):
        """Resolves one "needs_confirm" item -- a link _apply_history()
        recognized as downloaded before, but whose recorded file is gone --
        with the user's explicit choice: "skip" leaves it as a permanent
        no-op (never queued), "redownload" rebuilds it fresh via _mk_item()
        and re-queues the job, same in-place pattern retry_job() uses for a
        whole job's worth of failed items, just scoped to this one."""
        job = self.jobs.get(job_id)
        if not job:
            raise ValueError("Job not found")
        if action not in ("skip", "redownload"):
            raise ValueError("action debe ser skip o redownload")

        with job.lock:
            if item_index < 0 or item_index >= len(job.items):
                raise ValueError("Item not found")
            item = job.items[item_index]
            if item["status"] != "needs_confirm":
                raise ValueError("Este ítem no necesita confirmación")

            if action == "skip":
                item["status"] = "skipped"
                item["message"] = "Omitido por el usuario"
                # The job's own worker pass already finished with this item
                # left at needs_confirm (that's the only way this method
                # gets called) -- if nothing else in it is still pending,
                # its terminal status needs recomputing now, since nothing
                # will run again to do it.
                if job.status in TERMINAL_STATUSES and not any(
                        it["status"] == "needs_confirm" for it in job.items):
                    failed = sum(1 for it in job.items if it["status"] == "failed")
                    job.status = "done" if failed == 0 else "done_with_errors"
                self._persist()
                return job

            # redownload
            if job.status == "cancelling":
                raise ValueError("Se está cancelando. Inténtalo cuando termine")
            provider = registry.get(item["site"])
            if not provider:
                raise ValueError("Sitio no reconocido")
            job.items[item_index] = self._again(item, provider)
            if job.status not in TERMINAL_STATUSES:
                # Still going (or held): it just joins the files that are
                # waiting, and the dispatcher gives it a slot when there is one.
                self._persist()
                self._wake.set()
                return job
            job.status = "queued"
            job.error = None
            job.finished_at = None
            job.cancel_event.clear()

        with self._meta_lock:
            self._preset_items[job.id] = job.items
        self._persist()
        self._queue.put(job.id)
        return job

    # ── resolver: turns links into files, one job at a time ──
    def _worker_loop(self):
        while True:
            job_id = self._queue.get()
            job = self.jobs.get(job_id)
            if not job:
                continue
            with job.lock:
                # Cancelled meanwhile, or a stale duplicate entry (cancelled
                # and retried before the first one was picked up).
                if job.status != "queued" or job.ready:
                    continue
                job.status = "resolving"
                job.started_at = time.time()
            self._persist()
            try:
                with console.redirect(_JobLogWriter(job)):
                    self._prepare(job)
            except Exception as e:
                job.log(f"FATAL: {type(e).__name__}: {e}")
                with job.lock:
                    job.status = "error"
                    job.error = f"{type(e).__name__}: {e}"
                    job.finished_at = time.time()
                    _fail_stranded_items(job)
            self._persist()

    def _prepare(self, job):
        """Leaves the job with its files known, and waiting for a slot."""
        Path(job.output_dir).mkdir(parents=True, exist_ok=True)

        with self._meta_lock:
            preset = self._preset_items.pop(job.id, None)
        items = preset if preset is not None else self._build_items(job)

        # Items kept as-is across a retry/resolve (already done/skipped)
        # or reloaded from jobs.json lost their live `provider` object
        # (to_dict() strips it before persisting) -- reattach it here,
        # once, for every path that hands over a preset list.
        for it in items:
            if it.get("provider") is None:
                it["provider"] = registry.get(it["site"])
                if it["provider"] is None and it["status"] not in ("done", "skipped"):
                    it["status"] = "failed"
                    it["message"] = f"El sitio '{it['site']}' ya no está disponible"

        with job.lock:
            job.items = items
            job.proxy_pool = None
            job.proxy_pool_fetched = False
            cancelled = job.cancel_event.is_set()
            if job.unresolved:
                job.error = "No se pudo leer: " + ", ".join(job.unresolved)
            if not items:
                if cancelled:
                    job.status = "cancelled"
                elif job.already_complete and not job.error:
                    job.status = "done"
                else:
                    job.status = "error"
                    job.error = job.error or "No se encontraron archivos para descargar"
                job.finished_at = time.time()
                return
            # A cancel that arrived while resolving wins over the hold: the
            # dispatcher marks everything cancelled.
            if job.hold and not cancelled:
                job.status = "held"
                job.hold = False
                return
            if not cancelled:
                job.status = "queued"
            job.ready = True
        with self._slots:
            if job not in self._ready:
                self._ready.append(job)
        self._wake.set()

    # ── dispatcher: starts files as the limits allow ──
    def _dispatch_loop(self):
        while True:
            self._wake.wait()
            self._wake.clear()
            try:
                if self._dispatch():
                    self._persist()
            except Exception as e:
                console.print(f"[red]✗ Dispatcher: {type(e).__name__}: {e}[/red]")

    def _dispatch(self):
        """One pass over the waiting jobs, oldest first. A job whose site is
        full doesn't hold back the ones behind it. Returns whether anything
        changed."""
        changed = False
        limits = {}
        with self._slots:
            for job in list(self._ready):
                with job.lock:
                    if not job.ready:  # cancelled while it waited
                        self._ready.remove(job)
                        continue
                    if job.cancel_event.is_set():
                        # Items that never got their turn are cancelled too,
                        # so they show (and take) a retry like the ones that
                        # were interrupted mid-download.
                        for it in job.items:
                            if it["status"] == "queued":
                                it["status"] = "cancelled"
                    pending = [it for it in job.items if it["status"] == "queued"]
                    if not pending and not any(j is job for j, _ in self._active):
                        # Decided under the lock retry_job() takes: a retry
                        # either lands before this, or finds the job finished
                        # and re-queues it the normal way.
                        self._finish(job)
                        self._ready.remove(job)
                        changed = True
                        continue
                    if self.paused:
                        continue
                    # Direct files first (stable sort), so they don't wait for
                    # the proxies another file of the same job needs.
                    providers = {it["site"]: it["provider"] for it in pending}
                    proxied = {name: _job_uses_proxy(p, job.proxy_args()) for name, p in providers.items()}
                    for item in sorted(pending, key=lambda it: proxied[it["site"]]):
                        # Downloaded ones may still be optimizing their video;
                        # that doesn't take a slot.
                        busy = [it for _, it in self._active if it["status"] == "running"]
                        if len(busy) >= self.max_downloads:
                            break
                        site = item["site"]
                        if site not in limits:
                            limits[site] = self._site_limit(item["provider"])
                        if sum(it["site"] == site for it in busy) >= limits[site]:
                            continue
                        if any((it["site"], it["file_id"]) == (site, item["file_id"]) for _, it in self._active):
                            continue  # same file from another job: wait and it'll be on disk
                        if not item.get("replace"):
                            self._avoid_name_clash(item)
                        item["status"] = "running"
                        if job.status == "queued":
                            job.status = "running"
                            job.started_at = time.time()
                        self._active.append((job, item))
                        changed = True
                        threading.Thread(target=self._run_item, args=(job, item), daemon=True,
                                         name=f"download-{site}").start()
        return changed

    @staticmethod
    def _finish(job):
        if job.cancel_event.is_set():
            job.status = "cancelled"
        else:
            # needs_confirm counts as "not actually done" the same
            # way failed does -- an item still waiting on the user's
            # redownload/omitir choice (see resolve_item()) shouldn't
            # make the whole job read as a clean "done".
            failed = sum(1 for it in job.items if it["status"] in ("failed", "needs_confirm"))
            job.status = "done" if failed == 0 and not job.unresolved else "done_with_errors"
        job.finished_at = time.time()
        job.ready = False

    def _avoid_name_clash(self, item):
        """Renames a file that would be written over a different one with the
        same name: one downloading right now, or one that another link left
        there after this job looked at the folder."""
        name = item["hint_name"] or item["filename"]
        if not name:
            return  # known once the site answers, see _run_item()
        name = sanitize_filename(name)
        if self._name_taken(item, name):
            stem, ext, n = Path(name).stem, Path(name).suffix, 2
            while (self._name_taken(item, f"{stem} ({n}){ext}")
                   or Path(item["dest_dir"], f"{stem} ({n}){ext}").exists()):
                n += 1
            item["hint_name"] = item["filename"] = f"{stem} ({n}){ext}"

    def _name_taken(self, item, name):
        path = Path(item["dest_dir"], name)
        if any(it is not item and _dest_key(it) == str(path).lower() for _, it in self._active):
            return True
        if not path.exists():
            return False
        owner = download_history.owner_of(self.state_dir, path)
        return owner is not None and owner != (item["site"], item["file_id"])

    def _get_proxy_pool(self):
        """One pool for every job: they'd validate the same list on their own."""
        with self._pool_lock:
            source, error = proxy_sources.get_active_source(), None
            if self._shared_pool:
                old, used, pool = self._shared_pool
                if old == source and time.time() - used < POOL_IDLE:
                    self._shared_pool = (source, time.time(), pool)
                    return pool, None
            pool, error = proxy_sources.build_pool(str(self.state_dir / "working_proxies.json"))
            self._shared_pool = (source, time.time(), pool) if pool else None
            return pool, error

    def _ensure_proxy_pool(self, job):
        """Fetched at most once per job, and only when a file that wants a
        proxy comes up: a big public list takes a while to validate, and
        direct files shouldn't sit through it."""
        with job.proxy_lock:
            if job.proxy_pool_fetched:
                return job.proxy_pool
            with job.lock:
                if job.status == "running":
                    job.status = "fetching_proxies"
            self._persist()
            pool, error = self._get_proxy_pool()
            if error:
                job.log(error)
            with job.lock:
                if job.status == "fetching_proxies":
                    job.status = "running"
                job.proxy_pool, job.proxy_pool_fetched = pool, True
            self._persist()
            return pool

    def _run_item(self, job, item):
        try:
            with console.redirect(_JobLogWriter(job)):
                self._download_item(job, item)
        except Exception as e:
            job.log(f"FATAL: {type(e).__name__}: {e}")
            with job.lock:
                if item["status"] == "running":
                    item["status"] = "failed"
                    item["message"] = f"{type(e).__name__}: {e}"
        finally:
            with self._slots:
                self._active = [(j, it) for j, it in self._active if it is not item]
            self._persist()
            self._wake.set()

    def _download_item(self, job, item):
        replace, new_path = item.get("replace"), None
        # Another job may have just downloaded this same file.
        saved = None if replace else download_history.lookup(self.state_dir, item["site"], item["file_id"])
        if saved and Path(saved).is_file():
            with job.lock:
                self._apply_history(item)
            return
        provider = item["provider"]
        # Gone if the user deleted the folder (e.g. from Archivos)
        # between the original run and this retry.
        Path(item["dest_dir"]).mkdir(parents=True, exist_ok=True)
        wants_proxy = _job_uses_proxy(provider, job.proxy_args())
        use_aria2 = not wants_proxy and _wants_aria2(provider)
        with job.lock:
            item["mode"] = "proxy" if wants_proxy else "direct"
            # aria2 has no way to hop proxies mid-download, so the
            # proxy-rotation path stays on plain `requests` (see
            # core/downloader.py); the no-proxy path gets aria2
            # unless the site opted out (use_aria2_by_default=False,
            # e.g. Bunkr -- see sites/bunkr.py), in which case it's
            # also plain `requests`, just single-connection/no-pool.
            item["engine"] = "aria2" if use_aria2 else "requests"
        proxy_pool = self._ensure_proxy_pool(job) if wants_proxy else None
        self._persist()

        progress = self._make_progress_cb(job, item)
        clash = False

        def cb(status, **info):
            # A link without a known name turned out to be called like another
            # file: give the slot back, and the dispatcher starts it again
            # under another name.
            nonlocal clash, new_path
            if replace:  # what counts is the file it replaces, not the copy
                info.pop("filename", None)
                new_path = info.pop("path", None) or new_path
            if info.get("filename") and not item["hint_name"] and not item["filename"]:
                with self._slots:
                    clash = self._name_taken(item, info["filename"])
                    with job.lock:
                        item["filename"] = info["filename"]
                if clash:
                    raise Cancelled()
            progress(status, **info)

        def fetch():
            name = self._new_name(item) if replace else item["hint_name"]
            if proxy_pool is not None:
                return download_file(provider, item["file_id"], proxy_pool, item["dest_dir"], job.speed, name,
                                     progress_cb=cb, cancel_event=job.cancel_event)
            engine = download_direct if use_aria2 else download_direct_requests
            return engine(provider, item["file_id"], item["dest_dir"], name,
                          progress_cb=cb, cancel_event=job.cancel_event)

        if wants_proxy and proxy_pool is None:
            # site/job wanted a proxy but none are available — don't
            # silently fall back to the real IP.
            ok, code = False, None
            with job.lock:
                item["message"] = "No proxies available"
        else:
            ok, code = fetch() if item["file_id"] else (False, None)
            if replace and not ok and code != "cancelled" and self._find_by_name(item):
                ok, code = fetch()
        if replace and ok:
            os.replace(new_path, replace)
            with job.lock:
                item["path"], item["message"] = replace, None
            # The link it had before, if it was found by name.
            before = download_history.find_file(self.state_dir, replace)
            if before and before["path"] == replace and before["file_id"] != item["file_id"]:
                download_history.delete(self.state_dir, before["key"])

        with job.lock:
            if code == "cancelled":
                item["status"] = "queued" if clash and not job.cancel_event.is_set() else "cancelled"
            else:
                item["status"] = "done" if ok else "failed"
                # The last "downloading" progress report is throttled
                # to once/second, so the final bytes written after
                # that tick never get reflected — snap to 100%.
                if ok and item["total"]:
                    item["bytes_done"] = item["total"]
            item["code"] = code

        if ok and code != "cancelled":
            if item.get("path"):
                download_history.record(self.state_dir, item["site"], item["file_id"], item["path"], item.get("folder_id"))
            self._maybe_optimize(job, item)

    def _maybe_optimize(self, job, item):
        """Best-effort faststart remux right after a successful download —
        never fails the download itself; a video that couldn't be
        optimized (no ffmpeg, weird container, whatever) is still a
        perfectly good download, just maybe slower to start streaming."""
        path = item.get("path")
        if not path or not video_optimize.is_optimizable(Path(path).name):
            return
        with job.lock:
            item["phase"] = "optimizing"
        self._wake.set()  # its slot is free already
        try:
            with self._optimize_lock:  # one at a time: it rewrites the whole file
                video_optimize.optimize_video(path)
        except video_optimize.OptimizeError as e:
            console.print(f"[yellow]⚠  No se pudo optimizar para streaming ({Path(path).name}): {e}[/yellow]")
        except Exception as e:
            console.print(f"[yellow]⚠  Error inesperado optimizando {Path(path).name}: {e}[/yellow]")
        finally:
            with job.lock:
                item["phase"] = "done"

    def _make_progress_cb(self, job, item):
        def cb(status, **info):
            with job.lock:
                item["phase"] = status
                if info.get("attempt"):
                    item["attempt"] = info["attempt"]
                if info.get("filename"):
                    item["filename"] = info["filename"]
                if "bytes_done" in info:
                    item["bytes_done"] = info["bytes_done"]
                if "total" in info:
                    item["total"] = info["total"]
                if "speed_kb" in info:
                    item["speed_kb"] = info["speed_kb"]
                if info.get("message"):
                    item["message"] = info["message"]
                if info.get("path"):
                    item["path"] = info["path"]
        return cb

    def _mk_item(self, provider, file_id, hint_name, dest_dir, folder_id=None, replace=None):
        """`folder_id`: the remote folder it's listed in. `replace`: path of
        the file on disk to download again, see redownload_files()."""
        wants_proxy = provider.use_proxy_by_default
        engine = "requests" if wants_proxy else ("aria2" if _wants_aria2(provider) else "requests")
        item = {
            "provider": provider,
            "site": provider.name,
            "file_id": file_id,
            "hint_name": hint_name,
            "filename": hint_name,
            "dest_dir": str(dest_dir),
            "status": "queued",
            "mode": "proxy" if wants_proxy else "direct",
            "engine": engine,
            "phase": None,
            "bytes_done": 0,
            "total": 0,
            "speed_kb": 0,
            "message": None,
            "code": None,
            "path": None,
            "folder_id": folder_id,
        }
        if replace:
            item["replace"] = replace
        else:
            self._apply_history(item)
        return item

    def _again(self, item, provider):
        """A fresh copy of an item the user asked to download (again). Their
        choice stands: a stale history record doesn't ask them once more."""
        fresh = self._mk_item(provider, item["file_id"], item.get("hint_name"), item["dest_dir"],
                              item.get("folder_id"), item.get("replace"))
        fresh.update({k: item[k] for k in ("folders", "names") if k in item})
        if fresh["status"] == "needs_confirm":
            fresh["status"] = "queued"
            fresh["message"] = None
        return fresh

    def _apply_history(self, item):
        """Checks this item's (site, file_id) against download_history --
        already downloaded and the file is still there: skip it outright
        (no proxy fetch, no network request, nothing). Already downloaded
        but the file is gone (moved/deleted since): don't silently
        re-download OR silently skip -- leave it for the user to decide,
        via the "needs_confirm" item actions in the UI."""
        prev_path = download_history.lookup(self.state_dir, item["site"], item["file_id"])
        if not prev_path:
            return
        p = Path(prev_path)
        try:
            exists = p.is_file()
        except OSError:
            exists = False
        if exists:
            item["status"] = "skipped"
            item["message"] = "Ya descargado antes — omitido"
            item["path"] = prev_path
            item["filename"] = p.name
            try:
                item["total"] = item["bytes_done"] = p.stat().st_size
            except OSError:
                pass
        else:
            item["status"] = "needs_confirm"
            item["message"] = "Se descargó antes pero el archivo ya no está — ¿descargar de nuevo?"

    def _folder_items(self, job, provider, folder_id, out_dir, link):
        """Items of one folder/album. A folder that can't be read is noted in
        job.unresolved instead of raising, so the rest of a batch still runs."""
        try:
            raw_items, sub_dir = _resolve_folder_jobs(provider, folder_id, out_dir)
        except PasswordRequired as e:
            job.log(f"⚠  {link}: {e}")
            job.unresolved.append(f"{link} ({e})")
            return []
        except Exception as e:
            job.log(f"⚠  No se pudo leer {link}: {type(e).__name__}: {e}")
            job.unresolved.append(link)
            return []
        if not raw_items:
            # _resolve_folder_jobs() only hands back a folder once the
            # site listed files, so an empty result there means "all of them
            # are already on disk" rather than "couldn't read it".
            if sub_dir is not None:
                job.already_complete = True
            else:
                job.unresolved.append(link)
        return [self._mk_item(p, fid, fname, dest, folder_id) for p, fid, fname, _orig, dest in raw_items]

    def _build_items(self, job):
        out_dir = Path(job.output_dir)
        value = job.raw_input
        items = []

        if job.kind == "file":
            provider = registry.detect(value)
            if not provider:
                job.error = "No se reconoce el sitio para ese ID/URL"
                return items
            fid = provider.extract_file_id(value)
            if not fid:
                job.error = "ID o URL inválida"
                return items
            items.append(self._mk_item(provider, fid, None, out_dir))

        elif job.kind == "folder":
            provider = registry.detect(value) or registry.default_provider()
            if not provider:
                job.error = "No se reconoce el sitio para esa carpeta"
                return items
            folder_id = provider.extract_folder_id(value) or value.strip()
            items.extend(self._folder_items(job, provider, folder_id, out_dir, value))

        elif job.kind == "auto":
            # Same precedence as the CLI's interactive/batch auto-detect:
            # try folder first, fall back to a single file.
            provider = registry.detect(value)
            if not provider:
                job.error = "No se reconoce el sitio para ese ID/URL"
                return items
            folder_id = provider.extract_folder_id(value)
            if folder_id:
                items.extend(self._folder_items(job, provider, folder_id, out_dir, value))
            else:
                fid = provider.extract_file_id(value)
                if not fid:
                    job.error = "ID o URL inválida"
                    return items
                items.append(self._mk_item(provider, fid, None, out_dir))

        elif job.kind == "batch":
            current_dir = out_dir
            for line in value.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                label = FOLDER_LABEL_RE.match(line)
                if label:
                    name = label.group(1).split("#", 1)[0].strip()
                    current_dir = (out_dir / sanitize_filename(name)) if name else out_dir
                    current_dir.mkdir(parents=True, exist_ok=True)
                    continue
                provider = registry.detect(line)
                if not provider:
                    job.log(f"⚠  Sitio no reconocido, se ignora: {line}")
                    continue
                folder_id = provider.extract_folder_id(line)
                if folder_id:
                    items.extend(self._folder_items(job, provider, folder_id, current_dir, line))
                    continue
                fid = provider.extract_file_id(line)
                if fid:
                    items.append(self._mk_item(provider, fid, None, current_dir))
                else:
                    job.log(f"⚠  No se pudo interpretar el link ({provider.name}), se ignora: {line}")

        return items
