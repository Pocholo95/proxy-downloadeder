"""Folder watcher: remembers a folder/album URL and re-checks it on an
interval, downloading only what's new since last time.

A check resolves the folder itself (a cheap listing call, no downloads) and
compares it against download_history -- a file counts as already known if
it was ever downloaded (even if the user later deleted it: a watcher must
not resurrect files on purpose removed) or if it's already sitting complete
on disk. Only the rest becomes a normal download job (JobManager.
create_preset_job), so a check that finds nothing new leaves no trace in
Descargas at all instead of a daily row of skipped items. Files that failed
last time were never recorded in history, so they're retried automatically
on the next check.

What each check discovered is kept in the watcher's `batches` (newest first:
{at, initial, count, job_id, files: [{id, name}]}), so a later check without
news doesn't erase it. `known` holds the file names of the last listing: only
a name that wasn't there is a discovery; one that was and still isn't
downloaded is a retry. The very first listing is the `initial` batch.

Several watchers can share one local folder (same `dir_name`). A file whose
name is already there is the same one only if its size matches too: then its
id goes to `same` and it's never fetched, not even if the user deletes it. A
different file is saved as "name (2)". They take turns, so that each one sees
what the others downloaded.

One scheduler thread walks the watchers every SCHEDULER_TICK seconds; a
"check now" just wakes it early.
"""
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..core import PasswordRequired, registry
from ..ui import console
from ..utils import folder_dir, folder_dir_name, is_same_file, sanitize_filename
from . import download_history

DEFAULT_INTERVAL_HOURS = 24
MIN_INTERVAL_HOURS = 1
MAX_INTERVAL_HOURS = 24 * 30
SCHEDULER_TICK = 30
STARTUP_DELAY = 10
# A failed check (site down, album deleted/moved, layout changed) retries
# sooner than the normal interval a few times, then falls back to it so a
# permanently dead album isn't hammered forever.
ERROR_RETRY_SECONDS = 3600
ERROR_RETRY_STREAK = 5
MAX_BATCHES = 50
MAX_BATCH_FILES = 200


def _sub_dir(w):
    # A user-chosen name (dir_name) replaces the raw album id as the
    # subfolder; watchers made before names existed have neither key.
    return Path(w["output_dir"]) / (w.get("dir_name") or folder_dir_name(w["folder_id"]))


def _batch(at, files, initial=False, job_id=None):
    return {"at": at, "initial": initial, "count": len(files), "job_id": job_id, "files": files[:MAX_BATCH_FILES]}


def _batches_from_history(w, history):
    """Past discoveries of a watcher that predates `batches`, rebuilt from
    when its files were downloaded: a long enough gap starts another batch,
    and the oldest one is the initial download."""
    folder = _sub_dir(w)
    files = sorted((e["recorded_at"], e["file_id"], Path(e["path"]).name) for e in history
                   if e["site"] == w["site"] and e.get("path") and e.get("recorded_at")
                   and Path(e["path"]).parent == folder)
    gap = min(w["interval_hours"] / 2, 6) * 3600
    groups = []
    for at, fid, name in files:
        if not groups or at - groups[-1][-1][0] > gap:
            groups.append([])
        groups[-1].append((at, fid, name))
    out = [_batch(g[0][0], [{"id": fid, "name": name} for _, fid, name in g], initial=i == 0)
           for i, g in enumerate(groups)]
    return out[::-1][:MAX_BATCHES]


def _validate_interval(hours):
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        raise ValueError("El intervalo debe ser un número de horas")
    if hours < MIN_INTERVAL_HOURS or hours > MAX_INTERVAL_HOURS:
        raise ValueError(f"El intervalo debe estar entre {MIN_INTERVAL_HOURS} y {MAX_INTERVAL_HOURS} horas")
    return hours


class WatcherManager:
    def __init__(self, state_dir, job_manager):
        self.state_dir = Path(state_dir)
        self.jobs = job_manager
        self._file = self.state_dir / "watchers.json"
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._watchers = {}
        self._checking = set()
        self._load()
        threading.Thread(target=self._loop, daemon=True, name="folder-watcher").start()

    # ── persistence ──
    def _load(self):
        try:
            if self._file.exists():
                for w in json.loads(self._file.read_text()):
                    self._watchers[w["id"]] = w
        except Exception:
            pass
        old = [w for w in self._watchers.values() if "batches" not in w]
        if old:
            history = download_history.list_all(self.state_dir)
            for w in old:
                w["batches"] = _batches_from_history(w, history)
                w["known"] = [] if w["batches"] or w.get("remote_count") else None
            self._save_locked()

    def _save_locked(self):
        try:
            tmp = self._file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(list(self._watchers.values())))
            tmp.replace(self._file)
        except Exception:
            pass

    # ── public API ──
    def list(self):
        with self._lock:
            watchers = [dict(w) for w in self._watchers.values()]
        out = []
        for w in watchers:
            job = self.jobs.get(w.get("last_job_id")) if w.get("last_job_id") else None
            w["checking"] = w["id"] in self._checking
            w["job_status"] = job.status if job else None
            w["folder"] = str(_sub_dir(w))
            w.pop("known")
            w.pop("same", None)
            batches = w.pop("batches")
            found = [b for b in batches if not b["initial"]]
            w["latest"] = {"at": found[0]["at"], "count": found[0]["count"],
                           "names": [f["name"] for f in found[0]["files"][:3]]} if found else None
            w["initial_count"] = next((b["count"] for b in batches if b["initial"]), None)
            out.append(w)
        out.sort(key=lambda w: w["created_at"], reverse=True)
        return out

    def folders(self):
        """[(local folder, site, remote folder id)] of every watcher."""
        with self._lock:
            return [(_sub_dir(w), w["site"], w["folder_id"]) for w in self._watchers.values()]

    def finds(self, wid):
        """The watcher's batches, each file with what became of it: "done"
        (plus its path), "gone" (downloaded, no longer on disk), the status
        of its download while that job is listed, or "missing"."""
        with self._lock:
            w = self._watchers.get(wid)
            if not w:
                raise ValueError("Watcher no encontrado")
            site, folder = w["site"], _sub_dir(w)
            batches = [dict(b) for b in w["batches"]]
        history = download_history.snapshot(self.state_dir)
        provider = registry.get(site)
        for b in batches:
            job = self.jobs.get(b["job_id"]) if b.get("job_id") else None
            items = {it["file_id"]: it["status"] for it in job.to_dict()["items"]} if job else {}
            files = []
            for f in b["files"]:
                recorded = history.get(download_history.snapshot_key(site, f["id"]))
                path = Path(recorded) if recorded else folder / sanitize_filename(f["name"])
                # Another file with its name can be there while it downloads.
                pending = not recorded and items.get(f["id"], "done") != "done"
                status = "done" if path.is_file() and not pending else "gone" if recorded else items.get(f["id"], "missing")
                files.append({"name": f["name"], "status": status, "path": str(path) if status == "done" else None,
                              "url": provider.file_url(f["id"]) if provider else None})
            b["files"] = files
        return batches

    def add(self, url, interval_hours=DEFAULT_INTERVAL_HOURS, output_dir=None, name=None, join=None):
        """`join`: id of another watcher, to save in its same folder."""
        url = (url or "").strip()
        if not url:
            raise ValueError("Falta la URL de la carpeta")
        provider = registry.detect(url)
        if not provider:
            raise ValueError("No se reconoce el sitio de ese link")
        folder_id = provider.extract_folder_id(url)
        if not folder_id:
            raise ValueError("Solo se pueden vigilar carpetas/álbumes, no archivos sueltos")
        hours = _validate_interval(interval_hours)
        name = (name or "").strip()
        dir_name = sanitize_filename(name) if name else None
        if name and (not dir_name or not re.search(r"\w", name)):
            raise ValueError("Nombre de carpeta inválido")
        out_dir = str(Path(output_dir).expanduser()) if output_dir else str(self.jobs.base_output_dir)
        if join:
            with self._lock:
                other = self._watchers.get(join)
                if not other:
                    raise ValueError("Watcher no encontrado")
                if other["known"] is None and not other.get("dir_name"):
                    raise ValueError("Espera a que termine la primera revisión de esa carpeta")
                name, out_dir, hours = other.get("name"), other["output_dir"], other["interval_hours"]
                dir_name = other.get("dir_name") or folder_dir_name(other["folder_id"])

        with self._lock:
            for w in self._watchers.values():
                if w["site"] == provider.name and w["folder_id"] == folder_id and w["output_dir"] == out_dir:
                    raise ValueError("Esa carpeta ya está siendo vigilada")
            wid = uuid.uuid4().hex[:12]
            w = {
                "id": wid,
                "url": url,
                "site": provider.name,
                "folder_id": folder_id,
                "name": name or None,
                "dir_name": dir_name,
                "output_dir": out_dir,
                "interval_hours": hours,
                "enabled": True,
                "created_at": time.time(),
                "last_check": None,
                "next_check": time.time(),
                "last_status": "pending",
                "last_error": None,
                "last_new": 0,
                "remote_count": 0,
                "error_streak": 0,
                "last_job_id": None,
                "retrying": 0,
                "quiet_checks": 0,
                "known": None,
                "batches": [],
            }
            self._watchers[wid] = w
            self._save_locked()
        self._wake.set()
        return dict(w)

    def update(self, wid, interval_hours=None, enabled=None, url=None):
        """`url` re-points an existing watcher at a new link for the same
        folder -- e.g. Bunkr rotating its domain -- instead of forcing a
        remove-and-re-add that would spin up a fresh entry (losing the
        interval/name/history association) and, without a custom folder
        name, land files in a brand-new subfolder and redownload everything
        (the old folder_id, which embeds the domain, is baked into the
        subfolder name when there's no override). The new link only needs
        to resolve to a folder; it doesn't have to be the same site, since
        a site could in principle be re-detected differently, though in
        practice this exists for same-site domain changes."""
        with self._lock:
            w = self._watchers.get(wid)
            if not w:
                raise ValueError("Watcher no encontrado")
            if url is not None:
                url = url.strip()
                if not url:
                    raise ValueError("Falta la URL de la carpeta")
                provider = registry.detect(url)
                if not provider:
                    raise ValueError("No se reconoce el sitio de ese link")
                folder_id = provider.extract_folder_id(url)
                if not folder_id:
                    raise ValueError("Solo se pueden vigilar carpetas/álbumes, no archivos sueltos")
                for other in self._watchers.values():
                    if (other["id"] != wid and other["site"] == provider.name
                            and other["folder_id"] == folder_id and other["output_dir"] == w["output_dir"]):
                        raise ValueError("Esa carpeta ya está siendo vigilada")
                w["url"] = url
                w["site"] = provider.name
                w["folder_id"] = folder_id
                w["last_status"] = "pending"
                w["last_error"] = None
                w["error_streak"] = 0
                w["next_check"] = time.time()
            if interval_hours is not None:
                w["interval_hours"] = _validate_interval(interval_hours)
                if w["last_check"] and w["last_status"] != "error":
                    w["next_check"] = w["last_check"] + w["interval_hours"] * 3600
            if enabled is not None:
                w["enabled"] = bool(enabled)
                if w["enabled"] and w["next_check"] and w["next_check"] < time.time():
                    w["next_check"] = time.time()
            self._save_locked()
            result = dict(w)
        self._wake.set()
        return result

    def check_now(self, wid):
        with self._lock:
            w = self._watchers.get(wid)
            if not w:
                raise ValueError("Watcher no encontrado")
            w["next_check"] = time.time()
            w["enabled"] = True
            self._save_locked()
        self._wake.set()

    def delete(self, wid):
        with self._lock:
            if wid not in self._watchers:
                raise ValueError("Watcher no encontrado")
            del self._watchers[wid]
            self._save_locked()

    # ── scheduler ──
    def _loop(self):
        time.sleep(STARTUP_DELAY)
        while True:
            try:
                self._tick()
            except Exception as e:
                console.print(f"[red]✗ Folder watcher: {type(e).__name__}: {e}[/red]")
            self._wake.wait(SCHEDULER_TICK)
            self._wake.clear()

    def _tick(self):
        now = time.time()
        with self._lock:
            due = [w["id"] for w in self._watchers.values()
                   if w["enabled"] and (w["next_check"] or 0) <= now]
        for wid in due:
            self._check(wid)

    def _job_busy(self, w):
        """Whether something is still downloading into its folder, from this
        link or from another one that shares it."""
        folder = _sub_dir(w)
        with self._lock:
            ids = {o.get("last_job_id") for o in self._watchers.values() if _sub_dir(o) == folder}
        found = [self.jobs.get(i) for i in ids if i]
        return any(j and j.status not in ("done", "done_with_errors", "error", "cancelled", "held") for j in found)

    def _check(self, wid):
        with self._lock:
            w = self._watchers.get(wid)
            if not w:
                return
            w = dict(w)
        # The previous check's download job is still going (or queued
        # behind other work) -- checking again now would just queue the
        # same not-yet-downloaded files twice. Look again next tick.
        if self._job_busy(w):
            return

        self._checking.add(wid)
        try:
            result = self._resolve_new(w)
        except PasswordRequired as e:
            result = {"error": str(e)}
        except Exception as e:
            result = {"error": f"{type(e).__name__}: {e}"}
        finally:
            self._checking.discard(wid)

        job_id = w.get("last_job_id")
        error = result.get("error")
        if not error and result["new"]:
            try:
                job = self.jobs.create_preset_job(w["url"], w["output_dir"], [
                    (p, fid, result["save_as"].get(fid, name), dest) for p, fid, name, dest in result["new"]])
                job_id = job.id
            except Exception as e:
                error = f"No se pudo crear la descarga: {e}"

        now = time.time()
        with self._lock:
            cur = self._watchers.get(wid)
            if not cur:
                return
            cur["last_check"] = now
            cur["last_job_id"] = job_id
            if error:
                cur["last_status"] = "error"
                cur["last_error"] = error
                cur["error_streak"] = cur.get("error_streak", 0) + 1
                retry = ERROR_RETRY_SECONDS if cur["error_streak"] < ERROR_RETRY_STREAK else cur["interval_hours"] * 3600
                cur["next_check"] = now + min(retry, cur["interval_hours"] * 3600)
            else:
                cur["last_status"] = "ok"
                cur["last_error"] = None
                cur["error_streak"] = 0
                cur["dir_name"] = w.get("dir_name")
                cur["same"] = result["same"]
                self._record_locked(cur, result, now, job_id)
                cur["remote_count"] = result["total"]
                cur["next_check"] = now + cur["interval_hours"] * 3600
            self._save_locked()

    @staticmethod
    def _record_locked(w, result, now, job_id):
        initial = w["known"] is None
        known = set(w["known"] or [])
        found = [{"id": fid, "name": name} for _p, fid, name, _dest in result["new"] if name not in known]
        w["last_new"] = 0 if initial else len(found)
        w["retrying"] = len(result["new"]) - len(found)
        w["quiet_checks"] = 0 if found else w.get("quiet_checks", 0) + 1
        w["known"] = result["names"]
        if found:
            w["batches"] = [_batch(now, found, initial, job_id), *w["batches"]][:MAX_BATCHES]

    def _resolve_new(self, w):
        """Lists the folder and returns {"total": n, "names": [...], "new": [(provider,
        file_id, name, dest_dir), ...]} -- or {"error": msg} if the listing
        came back empty (resolve_folder() swallows its own errors and just
        returns [], so an empty album, a deleted one and a broken site are
        indistinguishable here; all are reported as a failed check rather
        than "nothing new", so a dead watcher shows up instead of looking
        healthy)."""
        provider = registry.get(w["site"])
        if not provider:
            return {"error": f"Sitio '{w['site']}' ya no está disponible"}
        files = provider.resolve_folder(w["folder_id"])
        if not files:
            return {"error": "No se pudieron leer archivos de la carpeta (vacía, borrada o el sitio falló)"}

        history = download_history.snapshot(self.state_dir)
        if w["known"] is None and not w.get("dir_name") and provider.folder_info(w["folder_id"]):
            # First listing: from here on it keeps the folder's real name.
            w["dir_name"] = str(folder_dir(provider, w["folder_id"], Path(w["output_dir"])).relative_to(w["output_dir"]))
        sub_dir = _sub_dir(w)
        new, taken = [], []
        same = set(w.get("same") or [])
        for fid, fname in files:
            if download_history.snapshot_key(provider.name, fid) in history:
                continue
            if fid in same:
                continue
            if (sub_dir / sanitize_filename(fname)).exists():
                taken.append((fid, fname))
                continue
            new.append((provider, fid, fname, sub_dir))

        save_as = {}
        sizes = self._sizes(provider, w["folder_id"], taken)
        for (fid, fname), size in zip(taken, sizes):
            if not size:
                continue  # can't tell: taken for the same, and asked again next time
            path = sub_dir / sanitize_filename(fname)
            stem, ext, n = path.stem, path.suffix, 1
            while path.exists() and not is_same_file(path, size) or path.name in save_as.values():
                n += 1
                path = sub_dir / f"{stem} ({n}){ext}"
            if path.exists():
                same.add(fid)
            else:
                save_as[fid] = path.name
                new.append((provider, fid, fname, sub_dir))
        listed = {fid for fid, _ in files}
        return {"total": len(files), "names": [fname for _fid, fname in files], "new": new,
                "save_as": save_as, "same": sorted(same & listed)}

    @staticmethod
    def _sizes(provider, folder_id, files):
        """Size on the site of each (id, name); 0 when it isn't known."""
        info = provider.folder_info(folder_id)
        listed = info[1] if info else {}

        def size(file):
            try:
                return listed.get(file[1]) or provider.check_size(file[0]) or 0
            except Exception:
                return 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(size, files))
