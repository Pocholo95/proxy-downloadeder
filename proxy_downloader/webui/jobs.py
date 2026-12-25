"""Background job manager for the web UI.

Reuses the exact same site providers, proxy pool and download engine as the
CLI (proxy_downloader/core, proxy_downloader/proxy, proxy_downloader/sites) —
this module is just an alternate front-end that runs jobs on a background
worker thread instead of blocking a terminal, and reports progress through
`progress_cb` instead of a live rich console.

Jobs run one at a time, in submission order, on a single worker thread —
same as running the CLI repeatedly. That keeps the shared `console` redirect
below (needed so rich's colored/live output doesn't corrupt itself across
concurrent jobs) trivially safe, and matches the CLI's own behavior of
downloading one file after another.

Job history (including logs) is persisted to state_dir/jobs.json after every
meaningful state change, so it survives container restarts/redeploys — any
job still mid-flight when the process died is reconciled to "error" on the
next load, since the worker thread that owned it is gone (the partial .part
file on disk is untouched, so retrying/resubmitting just resumes it). Jobs that
were still waiting in the queue are simply queued again.
"""
import json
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
from ..core import registry
from ..core.downloader import download_file, download_direct, download_direct_requests
from .. import proxy_sources
from ..ui import console
from ..utils import sanitize_filename
from . import download_history
from . import video_optimize

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

TERMINAL_STATUSES = {"done", "done_with_errors", "error", "cancelled"}
INFLIGHT_STATUSES = {"queued", "resolving", "fetching_proxies", "running", "cancelling"}
MAX_HISTORY = 300


def _wants_aria2(provider):
    """Same override-then-default precedence as _job_uses_proxy(), for
    use_aria2_by_default -- only meaningful on the no-proxy/direct path
    (aria2 has no way to hop proxies mid-download, so the proxy-rotation
    path is always plain `requests` regardless of this)."""
    override = site_prefs.get_aria2_override(provider.name)
    return provider.use_aria2_by_default if override is None else override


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
        d["log"] = list(self.log_lines)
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

        self._ensure_config_files()
        self._load_persisted_jobs()

        self._worker = threading.Thread(target=self._worker_loop, daemon=True, name="job-worker")
        self._worker.start()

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
            if job.status == "queued":
                # Never started: put it back in the queue instead of failing
                # it. Items are only there for a retry/preset job; anything
                # else gets resolved from its link as usual.
                if job.items:
                    self._preset_items[job.id] = job.items
                self._queue.put(job.id)
            elif job.status in INFLIGHT_STATUSES:
                msg = "Interrumpido (el servidor se reinició)"
                job.status = "error"
                job.error = f"{job.error}; {msg}" if job.error else msg
                job.finished_at = job.finished_at or time.time()
                for it in job.items:
                    if it.get("status") in ("queued", "running"):
                        it["status"] = "failed"
                        it["message"] = it.get("message") or "Interrumpido"
            self.jobs[job.id] = job
            self.order.append(job.id)

    def _persist(self):
        with self._meta_lock:
            self._prune_locked()
            try:
                payload = [self.jobs[i].to_persist_dict() for i in self.order if i in self.jobs]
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
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, "folder", value.strip(), str(out_dir), proxy_mode, MIN_SPEED_KB)
        for _p, _fid, _fname, dest in entries:
            Path(dest).mkdir(parents=True, exist_ok=True)
        preset = [self._mk_item(p, fid, fname, dest) for p, fid, fname, dest in entries]
        job.items = preset  # persisted, so a restart while queued doesn't lose them
        with self._meta_lock:
            self.jobs[job_id] = job
            self.order.append(job_id)
            self._preset_items[job_id] = preset
        self._persist()
        self._queue.put(job_id)
        return job

    def redownload_from_history(self, key):
        """Forces a fresh download of one "Historial" entry, regardless of
        whether its file still exists -- used by the history view's
        "Redescargar" button, unlike resolve_item()'s redownload action
        (which only ever fires when the file is already known-missing).

        A same-named file already on disk is renamed aside to "<name>.old"
        (numbered if that's also taken) rather than deleted outright: this
        is a deliberate, possibly mistaken user action from a history list,
        not a resume/dedupe decision the app is confident about, so losing
        the old file if the redownload itself fails would be a bad trade
        for reclaiming a few hundred KB. A stray .part from a prior
        interrupted attempt is just discarded -- it was never a complete
        file to protect. The history record is removed before queuing so
        _mk_item()'s _apply_history() doesn't immediately re-mark the new
        item as skipped/needs_confirm."""
        entry = download_history.get_entry(self.state_dir, key)
        if not entry:
            raise ValueError("No se encontró ese elemento en el historial")
        provider = registry.get(entry["site"])
        if not provider:
            raise ValueError(f"Sitio '{entry['site']}' ya no está disponible")

        path = entry.get("path")
        dest_dir = Path(path).parent if path else self.base_output_dir
        hint_name = Path(path).name if path else None

        if path:
            p = Path(path)
            Path(str(p) + ".part").unlink(missing_ok=True)
            if p.exists():
                backup, i = p.with_name(p.name + ".old"), 1
                while backup.exists():
                    backup = p.with_name(f"{p.name}.old{i}")
                    i += 1
                p.rename(backup)

        download_history.delete(self.state_dir, key)
        return self.create_preset_job(f"Redescarga: {hint_name or entry['file_id']}", str(dest_dir),
                                       [(provider, entry["file_id"], hint_name, dest_dir)])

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
            preset.append(self._mk_item(provider, it["file_id"], it.get("hint_name"), it["dest_dir"]))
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
        succeeded stays untouched in job.items, and _run_job()'s main loop
        skips any item still marked "done" instead of redownloading it."""
        src = self.jobs.get(job_id)
        if not src:
            raise ValueError("Job not found")
        with src.lock:
            if item_index is not None and src.status in ("queued", "fetching_proxies", "running"):
                # The job is still going (some other file is downloading):
                # swap just this failed item for a fresh queued one in
                # place -- _run_job re-reads its queue every pass, so the
                # worker picks it up without re-queueing the whole job.
                if not 0 <= item_index < len(src.items):
                    raise ValueError("Item not found")
                it = src.items[item_index]
                if it["status"] not in ("failed", "cancelled"):
                    raise ValueError("Este archivo no está fallido")
                provider = registry.get(it["site"])
                if not provider:
                    raise ValueError("Sitio no reconocido")
                src.items[item_index] = self._mk_item(provider, it["file_id"], it.get("hint_name"), it["dest_dir"])
                self._persist()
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
                        new_items.append(self._mk_item(provider, it["file_id"], it.get("hint_name"), it["dest_dir"]))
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
            if job.status not in TERMINAL_STATUSES:
                raise ValueError("Espera a que termine el trabajo antes de reintentar este ítem")
            provider = registry.get(item["site"])
            if not provider:
                raise ValueError("Sitio no reconocido")
            fresh = self._mk_item(provider, item["file_id"], item.get("hint_name"), item["dest_dir"])
            # _apply_history() inside _mk_item() would just flag this exact
            # same stale record as needs_confirm all over again -- the user
            # already made that call, force it to actually run this time.
            fresh["status"] = "queued"
            fresh["message"] = None
            job.items[item_index] = fresh
            job.status = "queued"
            job.error = None
            job.finished_at = None
            job.cancel_event.clear()

        with self._meta_lock:
            self._preset_items[job.id] = job.items
        self._persist()
        self._queue.put(job.id)
        return job

    # ── worker ──
    def _worker_loop(self):
        while True:
            job_id = self._queue.get()
            job = self.jobs.get(job_id)
            if not job:
                continue
            with job.lock:
                # Cancelled meanwhile, or a stale duplicate entry (cancelled
                # and retried before the first one was picked up).
                if job.status != "queued":
                    continue
                job.status = "resolving"
                job.started_at = time.time()
            self._persist()
            try:
                self._run_job(job)
            except Exception as e:
                job.log(f"FATAL: {type(e).__name__}: {e}")
                with job.lock:
                    job.status = "error"
                    job.error = f"{type(e).__name__}: {e}"
                    job.finished_at = time.time()
                    _fail_stranded_items(job)
                self._persist()

    def _run_job(self, job):
        writer = _JobLogWriter(job)
        old_file = console.file
        console.file = writer
        try:
            Path(job.output_dir).mkdir(parents=True, exist_ok=True)

            with self._meta_lock:
                preset = self._preset_items.pop(job.id, None)
            items = preset if preset is not None else self._build_items(job)

            with job.lock:
                job.items = items
                if job.unresolved:
                    job.error = "No se pudo leer: " + ", ".join(job.unresolved)
            self._persist()
            if not items:
                with job.lock:
                    if job.cancel_event.is_set():
                        job.status = "cancelled"
                    elif job.already_complete and not job.error:
                        job.status = "done"
                    else:
                        job.status = "error"
                        job.error = job.error or "No se encontraron archivos para descargar"
                    job.finished_at = time.time()
                self._persist()
                return

            # A cancel that arrived while resolving wins over the hold: it
            # falls through to the main loop, which marks everything cancelled.
            if job.hold and not job.cancel_event.is_set():
                with job.lock:
                    job.status = "held"
                    job.hold = False
                self._persist()
                return

            args = SimpleNamespace(no_proxy=(job.proxy_mode == "no-proxy"),
                                    proxy=(job.proxy_mode == "proxy"))

            with job.lock:
                job.status = "running"
            self._persist()

            # Fetched at most once per job, lazily -- only the first time an
            # item that actually wants a proxy comes up, not eagerly for the
            # whole job. A big public proxy list takes a while to fetch and
            # validate; a batch that mixes a direct site (Bunkr) with a
            # proxy-by-default one (Pixeldrain/Gofile/Filester) shouldn't
            # make the direct one sit through that wait it never needed.
            proxy_pool = None
            proxy_pool_fetched = False

            def ensure_proxy_pool():
                nonlocal proxy_pool, proxy_pool_fetched
                if proxy_pool_fetched:
                    return
                proxy_pool_fetched = True
                with job.lock:
                    job.status = "fetching_proxies"
                self._persist()
                proxy_pool, error = proxy_sources.build_pool(str(self.state_dir / "working_proxies.json"))
                if error:
                    job.log(error)
                with job.lock:
                    job.status = "running"
                self._persist()

            # Items kept as-is across a retry/resolve (already done/skipped)
            # or reloaded from jobs.json lost their live `provider` object
            # (to_dict() strips it before persisting) -- reattach it here,
            # once, for every path that hands _run_job a preset list.
            for it in items:
                if it.get("provider") is None:
                    it["provider"] = registry.get(it["site"])
                    if it["provider"] is None and it["status"] not in ("done", "skipped"):
                        it["status"] = "failed"
                        it["message"] = f"El sitio '{it['site']}' ya no está disponible"

            # Re-read the queue each pass instead of iterating one fixed
            # snapshot: retry_job(item_index=...) can rebuild a failed item
            # as "queued" while this job is still running (the per-file
            # retry icon), and it has to be picked up here. The "nothing
            # left" check and the terminal status are set under the same
            # lock that retry takes, so a retry either lands before this
            # sees it or finds the job already finished (and re-queues it
            # the normal way) -- never stranded in between.
            while True:
                with job.lock:
                    pending = [it for it in job.items if it["status"] == "queued"]
                    if job.cancel_event.is_set() or not pending:
                        if job.cancel_event.is_set():
                            job.status = "cancelled"
                            # Items that never got their turn are cancelled
                            # too, so they show (and take) a retry like the
                            # one that was interrupted mid-download.
                            for it in job.items:
                                if it["status"] == "queued":
                                    it["status"] = "cancelled"
                        else:
                            # needs_confirm counts as "not actually done" the same
                            # way failed does -- an item still waiting on the user's
                            # redownload/omitir choice (see resolve_item()) shouldn't
                            # make the whole job read as a clean "done".
                            failed = sum(1 for it in job.items if it["status"] in ("failed", "needs_confirm"))
                            job.status = "done" if failed == 0 and not job.unresolved else "done_with_errors"
                        job.finished_at = time.time()
                        break
                # Direct items process first within this same run (stable sort:
                # relative order among items that agree on wants_proxy is kept)
                # so they're never stuck waiting behind a proxy fetch/validation
                # a *different* item in the same job triggers.
                ordered_items = sorted(pending, key=lambda it: bool(it["provider"]) and _job_uses_proxy(it["provider"], args))
                for item in ordered_items:
                    if job.cancel_event.is_set():
                        break
                    if item["status"] in ("done", "skipped", "needs_confirm", "failed", "cancelled"):
                        # done/failed/cancelled: an in-place retry_job() only
                        # rebuilds the items it was asked to retry (all the
                        # failed ones, or just one) -- everything else stays in
                        # this same list as it was and shouldn't run again.
                        # skipped: _apply_history() already found this exact
                        # file on disk. needs_confirm: _apply_history() found a
                        # stale record for a file that's now missing -- left
                        # for the user to resolve via the item's own actions in
                        # the UI (see resolve_item()) rather than downloaded or
                        # skipped automatically either way.
                        continue
                    provider = item["provider"]
                    # Gone if the user deleted the folder (e.g. from Archivos)
                    # between the original run and this retry.
                    Path(item["dest_dir"]).mkdir(parents=True, exist_ok=True)
                    wants_proxy = _job_uses_proxy(provider, args)
                    if wants_proxy:
                        ensure_proxy_pool()
                    use_proxy = proxy_pool is not None and wants_proxy
                    use_aria2 = not use_proxy and not wants_proxy and _wants_aria2(provider)
                    with job.lock:
                        item["status"] = "running"
                        item["mode"] = "proxy" if wants_proxy else "direct"
                        # aria2 has no way to hop proxies mid-download, so the
                        # proxy-rotation path stays on plain `requests` (see
                        # core/downloader.py); the no-proxy path gets aria2
                        # unless the site opted out (use_aria2_by_default=False,
                        # e.g. Bunkr -- see sites/bunkr.py), in which case it's
                        # also plain `requests`, just single-connection/no-pool.
                        item["engine"] = "aria2" if use_aria2 else "requests"
                    self._persist()

                    cb = self._make_progress_cb(job, item)
                    if use_proxy:
                        ok, code = download_file(provider, item["file_id"], proxy_pool,
                                                  item["dest_dir"], job.speed, item["hint_name"],
                                                  progress_cb=cb, cancel_event=job.cancel_event)
                    elif wants_proxy:
                        # site/job wanted a proxy but none are available — don't
                        # silently fall back to the real IP.
                        ok, code = False, None
                        with job.lock:
                            item["message"] = "No proxies available"
                    elif use_aria2:
                        ok, code = download_direct(provider, item["file_id"], item["dest_dir"],
                                                    item["hint_name"], progress_cb=cb,
                                                    cancel_event=job.cancel_event)
                    else:
                        ok, code = download_direct_requests(provider, item["file_id"], item["dest_dir"],
                                                              item["hint_name"], progress_cb=cb,
                                                              cancel_event=job.cancel_event)

                    with job.lock:
                        if code == "cancelled":
                            item["status"] = "cancelled"
                        else:
                            item["status"] = "done" if ok else "failed"
                            # The last "downloading" progress report is throttled
                            # to once/second, so the final bytes written after
                            # that tick never get reflected — snap to 100%.
                            if ok and item["total"]:
                                item["bytes_done"] = item["total"]
                        item["code"] = code
                    self._persist()

                    if ok and code != "cancelled":
                        if item.get("path"):
                            download_history.record(self.state_dir, item["site"], item["file_id"], item["path"])
                        self._maybe_optimize(item)

            self._persist()
        finally:
            console.file = old_file

    def _maybe_optimize(self, item):
        """Best-effort faststart remux right after a successful download —
        never fails the download itself; a video that couldn't be
        optimized (no ffmpeg, weird container, whatever) is still a
        perfectly good download, just maybe slower to start streaming."""
        path = item.get("path")
        if not path or not video_optimize.is_optimizable(Path(path).name):
            return
        try:
            video_optimize.optimize_video(path)
        except video_optimize.OptimizeError as e:
            console.print(f"[yellow]⚠  No se pudo optimizar para streaming ({Path(path).name}): {e}[/yellow]")
        except Exception as e:
            console.print(f"[yellow]⚠  Error inesperado optimizando {Path(path).name}: {e}[/yellow]")

    def _make_progress_cb(self, job, item):
        def cb(status, **info):
            with job.lock:
                item["phase"] = status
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

    def _mk_item(self, provider, file_id, hint_name, dest_dir):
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
        }
        self._apply_history(item)
        return item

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
        except Exception as e:
            job.log(f"⚠  No se pudo leer {link}: {type(e).__name__}: {e}")
            job.unresolved.append(link)
            return []
        if not raw_items:
            # _resolve_folder_jobs() only hands back a subfolder once the
            # site listed files, so an empty result there means "all of them
            # are already on disk" rather than "couldn't read it".
            if sub_dir != out_dir:
                job.already_complete = True
            else:
                job.unresolved.append(link)
        return [self._mk_item(p, fid, fname, dest) for p, fid, fname, _orig, dest in raw_items]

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
