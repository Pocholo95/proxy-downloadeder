"""Flask web UI for the proxy downloader — a thin HTTP front-end over the
same core/proxy/sites engine the CLI uses. See jobs.py for the job manager
that actually drives downloads on a background thread.
"""
import json
import mimetypes
import os
import shutil
import uuid
from pathlib import Path

from flask import Flask, jsonify, request, render_template, send_file, after_this_request
from werkzeug.utils import secure_filename

from .. import sites  # noqa: F401  (import triggers site provider registration)
from .. import proxy_sources
from ..core import registry
from ..core.torrent import MAX_TORRENT_SIZE, TorrentError
from ..utils import sanitize_filename
from . import files as files_api
from . import upload_sites
from . import video_optimize
from .jobs import JobManager
from .upload_jobs import UploadManager
from .ytdlp_jobs import YtdlpManager
from .torrent_jobs import TorrentManager
from .extension_jobs import ExtensionJobManager
from .watchers import WatcherManager
from .duplicates import DuplicateFinder, DuplicatesError
from . import download_history
from . import download_router

OUTPUT_DIR = os.environ.get("DOWNLOAD_DIR", "/downloads")
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
UPLOAD_TMP_DIR = os.path.join(STATE_DIR, "upload_tmp")

# Windows can have .js registered as text/plain, which browsers refuse to run
# as a module.
mimetypes.add_type("text/javascript", ".js")

app = Flask(__name__)
files_api.fix_saved_dirs(OUTPUT_DIR, STATE_DIR)
manager = JobManager(base_output_dir=OUTPUT_DIR, state_dir=STATE_DIR)
upload_manager = UploadManager(state_dir=STATE_DIR, tmp_dir=UPLOAD_TMP_DIR)
ytdlp_manager = YtdlpManager(base_output_dir=OUTPUT_DIR, state_dir=STATE_DIR, running=manager.running)
torrent_manager = TorrentManager(base_output_dir=OUTPUT_DIR, state_dir=STATE_DIR, running=manager.running)
extension_manager = ExtensionJobManager(base_output_dir=OUTPUT_DIR, state_dir=STATE_DIR)
watcher_manager = WatcherManager(state_dir=STATE_DIR, job_manager=manager)


def _unfinished_torrents():
    """Torrents write straight to the final names, so half a video would look
    like a finished one."""
    return [Path(j.output_dir, j.name) for j in torrent_manager.list_jobs()
            if j.name and j.status not in ("done", "seeding")]


duplicate_finder = DuplicateFinder(OUTPUT_DIR, STATE_DIR, _unfinished_torrents)


def _stage_upload_path(filename):
    """Where a device-uploaded file is staged before its upload job runs.
    Each file gets its own uuid *directory* and keeps its real name inside
    it, because every upload_sites uploader sends Path(source).name as the
    remote filename -- a uuid prefix on the file itself (the old scheme,
    for collision safety) ended up in the name on Gofile/Bunkr/etc."""
    d = Path(UPLOAD_TMP_DIR) / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    return d / (secure_filename(filename) or "upload.bin")


def _discard_staged(path):
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass


def _target_dir(data):
    """output_dir plus the optional `folder` subfolder (the "folder: name"
    label a link had above it in the paste box)."""
    base = files_api.download_dir(OUTPUT_DIR, data.get("output_dir"))
    folder = (data.get("folder") or "").strip()
    return str(Path(base) / sanitize_filename(folder)) if folder else base


def _only_done():
    """clear-finished body: {"only_done": true} leaves failed/cancelled jobs
    in the list, since those can still be retried."""
    return bool((request.get_json(silent=True) or {}).get("only_done"))


@app.get("/")
def index():
    return render_template("index.html", default_output_dir=OUTPUT_DIR)


@app.get("/api/sites")
def api_list_sites():
    return jsonify(manager.list_sites())


@app.post("/api/sites/<name>/proxy")
def api_set_site_proxy(name):
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    try:
        manager.set_site_proxy(name, action)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@app.post("/api/sites/<name>/max-downloads")
def api_set_site_max_downloads(name):
    """{"max": n}, or null for the site's own default."""
    try:
        manager.set_site_max_downloads(name, (request.get_json(silent=True) or {}).get("max"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@app.route("/api/downloads/settings", methods=["GET", "POST"])
def api_download_settings():
    """{"max": n}: files downloaded at once, counting every site.
    {"speed_kb": n}: speed limit for all downloads together, 0 for none.
    {"paused": bool}: whether the queue stops starting downloads."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        try:
            if "max" in data:
                manager.set_max_downloads(data["max"])
            if "speed_kb" in data:
                manager.set_speed_limit(data["speed_kb"])
            if "paused" in data:
                manager.set_paused(data["paused"] is True)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    return jsonify({"max": manager.max_downloads, "speed_kb": manager.speed_limit_kb, "paused": manager.paused})


@app.get("/api/history")
def api_list_history():
    entries = download_history.list_all(STATE_DIR)
    out_root = Path(OUTPUT_DIR)
    for e in entries:
        p = Path(e["path"]) if e.get("path") else None
        e["name"] = p.name if p else None
        provider = registry.get(e["site"])
        e["url"] = provider.file_url(e["file_id"]) if provider else None
        e["exists"] = bool(p and p.is_file())
        try:
            e["size"] = p.stat().st_size if e["exists"] else None
        except OSError:
            e["size"] = None
        e["kind"] = files_api.media_kind(p.name) if p else None
        try:
            e["rel_path"] = p.relative_to(out_root).as_posix() if p else None
        except ValueError:
            e["rel_path"] = None  # saved outside OUTPUT_DIR -- no preview route can reach it
    return jsonify(entries)


@app.post("/api/history/delete")
def api_delete_history():
    data = request.get_json(silent=True) or {}
    key = data.get("key")
    if not key:
        return jsonify({"error": "Falta key"}), 400
    download_history.delete(STATE_DIR, key)
    return jsonify({"ok": True})


@app.post("/api/history/clear")
def api_clear_history():
    download_history.clear_all(STATE_DIR)
    return jsonify({"ok": True})


@app.post("/api/history/redownload")
def api_redownload_history():
    data = request.get_json(silent=True) or {}
    key = data.get("key")
    if not key:
        return jsonify({"error": "Falta key"}), 400
    try:
        job = manager.redownload_from_history(key)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.get("/api/watchers")
def api_list_watchers():
    return jsonify(watcher_manager.list())


@app.post("/api/watchers")
def api_create_watcher():
    data = request.get_json(silent=True) or {}
    try:
        w = watcher_manager.add(
            data.get("url"),
            24 if data.get("interval_hours") is None else data.get("interval_hours"),
            files_api.download_dir(OUTPUT_DIR, data.get("output_dir")),
            data.get("name") or None,
            data.get("join") or None,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(w), 201


@app.patch("/api/watchers/<wid>")
def api_update_watcher(wid):
    data = request.get_json(silent=True) or {}
    try:
        w = watcher_manager.update(wid, data.get("interval_hours"), data.get("enabled"), data.get("url"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(w)


@app.post("/api/watchers/<wid>/check")
def api_check_watcher(wid):
    try:
        watcher_manager.check_now(wid)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"ok": True})


@app.get("/api/watchers/<wid>/finds")
def api_watcher_finds(wid):
    try:
        batches = watcher_manager.finds(wid)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    for f in (f for b in batches for f in b["files"]):
        f["kind"] = files_api.media_kind(f["name"])
    return jsonify(batches)


@app.delete("/api/watchers/<wid>")
def api_delete_watcher(wid):
    try:
        watcher_manager.delete(wid)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"ok": True})


@app.get("/api/proxy-sources")
def api_list_proxy_sources():
    return jsonify(proxy_sources.list_sources())


@app.post("/api/proxy-sources")
def api_add_proxy_source():
    data = request.get_json(silent=True) or {}
    kind = data.get("type")
    try:
        if kind == "list":
            source_id = proxy_sources.add_list_source(data.get("name"), data.get("url"))
        elif kind == "gateway":
            source_id = proxy_sources.add_gateway_source(
                data.get("name"), data.get("host"), data.get("port"),
                data.get("username"), data.get("password"), data.get("scheme", "http"),
            )
        else:
            return jsonify({"error": "type debe ser 'list' o 'gateway'"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"id": source_id}), 201


@app.post("/api/proxy-sources/<source_id>/activate")
def api_activate_proxy_source(source_id):
    try:
        proxy_sources.set_active(source_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@app.delete("/api/proxy-sources/<source_id>")
def api_delete_proxy_source(source_id):
    try:
        proxy_sources.delete_source(source_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@app.get("/api/jobs")
def api_list_jobs():
    return jsonify([j.to_dict() for j in manager.list_jobs()])


@app.post("/api/jobs")
def api_create_job():
    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    value = data.get("value", "")
    proxy_mode = data.get("proxy_mode", "auto")
    speed = data.get("speed")
    hold = bool(data.get("hold"))
    try:
        speed = int(speed) if speed not in (None, "") else None
        job = manager.create_job(kind, value, output_dir=files_api.download_dir(OUTPUT_DIR, data.get("output_dir")),
                                  proxy_mode=proxy_mode, speed=speed, hold=hold)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.post("/api/downloads")
def api_create_download():
    """Single entry point for the 'Agregar' UI: takes the same shape as
    POST /api/jobs (kind/value/output_dir/proxy_mode/speed/hold), but a
    line matching no registered SiteProvider comes back in "unsupported"
    instead of failing the whole submission. See download_router.py."""
    data = request.get_json(silent=True) or {}
    value = data.get("value", "")
    kind = data.get("kind")
    proxy_mode = data.get("proxy_mode", "auto")
    speed = data.get("speed")
    hold = bool(data.get("hold"))
    try:
        speed = int(speed) if speed not in (None, "") else None
        result = download_router.route_and_create(value, kind, files_api.download_dir(OUTPUT_DIR, data.get("output_dir")),
                                                   proxy_mode, speed, hold, manager)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not result["jobs"]:
        msg = "Ningún sitio reconocido" if result["unsupported"] else "Falta la URL/ID"
        return jsonify({"error": msg, **result}), 400
    return jsonify(result), 201


@app.get("/api/jobs/<job_id>")
def api_get_job(job_id):
    job = manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job.to_dict())


@app.get("/api/jobs/<job_id>/log")
def api_get_job_log(job_id):
    job = manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return job.log_text(), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.post("/api/jobs/<job_id>/cancel")
def api_cancel_job(job_id):
    ok = manager.cancel(job_id)
    if not ok:
        return jsonify({"error": "job not cancellable (already finished, or not found)"}), 409
    return jsonify({"ok": True})


@app.post("/api/jobs/<job_id>/retry")
def api_retry_job(job_id):
    item = (request.get_json(silent=True) or {}).get("item")
    try:
        job = manager.retry_job(job_id, int(item) if item is not None else None)
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.post("/api/jobs/<job_id>/start")
def api_start_held_job(job_id):
    try:
        job = manager.start_held_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict())


@app.post("/api/jobs/<job_id>/items/<int:item_index>/resolve")
def api_resolve_job_item(job_id, item_index):
    """Resolves a "needs_confirm" item -- a link download_history.py
    recognizes as downloaded before, whose file is now missing -- per the
    user's choice: {"action": "skip"} or {"action": "redownload"}."""
    data = request.get_json(silent=True) or {}
    try:
        job = manager.resolve_item(job_id, item_index, data.get("action"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict())


@app.delete("/api/jobs/<job_id>")
def api_delete_job(job_id):
    try:
        ok = manager.delete_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/jobs/clear-finished")
def api_clear_finished():
    removed = manager.clear_finished(_only_done())
    return jsonify({"ok": True, "removed": removed})


@app.get("/api/files")
def api_list_files():
    """?path=, plus ?q= to search below it or ?folders=1 for just its
    subfolders."""
    rel = request.args.get("path", "")
    query = request.args.get("q", "").strip()
    try:
        if request.args.get("folders"):
            return jsonify(files_api.list_folders(OUTPUT_DIR, rel))
        if query:
            found, truncated = files_api.search(OUTPUT_DIR, rel, query)
            return jsonify({"path": rel, "entries": found, "truncated": truncated})
        rel_norm, entries = files_api.list_dir(OUTPUT_DIR, rel)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except (FileNotFoundError, NotADirectoryError):
        return jsonify({"error": "not found"}), 404
    return jsonify({"path": rel_norm, "entries": entries, "free": shutil.disk_usage(OUTPUT_DIR).free})


@app.get("/api/files/thumb")
def api_file_thumb():
    try:
        path = files_api.thumbnail(OUTPUT_DIR, request.args.get("path", ""), os.path.join(STATE_DIR, "thumbs"))
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except files_api.ThumbsBusy:
        return jsonify({"error": "busy"}), 503
    except (FileNotFoundError, ValueError):
        return jsonify({"error": "not found"}), 404
    # The address carries the file's date, so a new version is a new address.
    return send_file(path, mimetype="image/jpeg", max_age=30 * 86400)


@app.delete("/api/files")
def api_delete_file():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    try:
        files_api.delete_path(OUTPUT_DIR, rel)
    except files_api.UnsafePath as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


def _partial_in_use():
    """Tells whether a download that is going on or waiting needs that file."""
    jobs = [job for m in (ytdlp_manager, extension_manager) for job in m.list_jobs()
            if job.status not in ("done", "done_with_errors", "error", "cancelled")]
    needed = manager.unfinished() + [(job.output_dir, None) for job in jobs]  # those don't tell their files
    norm = lambda *parts: os.path.normcase(os.path.normpath(os.path.join(*map(str, parts))))
    folders = {norm(folder) for folder, name in needed if not name}
    files = {norm(folder, name) for folder, name in needed if name}
    return lambda path: norm(path.parent) in folders or norm(path.parent, files_api.partial_of(path.name)) in files


@app.route("/api/files/partials", methods=["GET", "DELETE"])
def api_partials():
    """What unfinished downloads left in a folder and its subfolders.
    DELETE {"path", "files": [...]}: only those, and only if still unused."""
    try:
        if request.method == "DELETE":
            data = request.get_json(silent=True) or {}
            return jsonify({"deleted": files_api.delete_partials(OUTPUT_DIR, data.get("path", ""),
                                                                 data.get("files") or [], _partial_in_use())})
        found, in_use = files_api.find_partials(OUTPUT_DIR, request.args.get("path", ""), _partial_in_use())
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except (FileNotFoundError, NotADirectoryError):
        return jsonify({"error": "not found"}), 404
    return jsonify({"files": found, "in_use": in_use})


@app.post("/api/files/rename")
def api_rename_file():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    new_name = data.get("new_name", "")
    try:
        new_rel, clean_name = files_api.rename_path(OUTPUT_DIR, rel, new_name)
    except files_api.UnsafePath as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    except FileExistsError as e:
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    download_history.moved(STATE_DIR, _abs_path(rel), Path(OUTPUT_DIR, new_rel))
    return jsonify({"ok": True, "path": new_rel, "name": clean_name})


def _abs_path(rel):
    """Path of a file as the downloads record it: under OUTPUT_DIR as given."""
    return Path(OUTPUT_DIR) / files_api.safe_path(OUTPUT_DIR, rel).relative_to(Path(OUTPUT_DIR).resolve())


@app.post("/api/files/redownload")
def api_redownload_files():
    data = request.get_json(silent=True) or {}
    try:
        paths = [_abs_path(rel) for rel in data.get("paths") or []]
        paths = [p for p in paths if p.is_file() and p.suffix != ".part"]
        if not paths:
            return jsonify({"error": "Elige al menos un archivo"}), 400
        job, unknown = manager.redownload_files(paths, watcher_manager.folders())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"job": job.to_dict(), "unknown": unknown}), 201


@app.post("/api/files/mkdir")
def api_mkdir_file():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    name = data.get("name", "")
    try:
        new_rel, clean_name = files_api.mkdir_path(OUTPUT_DIR, rel, name)
    except files_api.UnsafePath as e:
        return jsonify({"error": str(e)}), 400
    except NotADirectoryError:
        return jsonify({"error": "not found"}), 404
    except FileExistsError as e:
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "path": new_rel, "name": clean_name})


@app.post("/api/files/move")
def api_move_file():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    dest = data.get("dest", "")
    try:
        new_rel, name = files_api.move_path(OUTPUT_DIR, rel, dest)
    except files_api.UnsafePath as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    except NotADirectoryError:
        return jsonify({"error": "destino inválido"}), 400
    except FileExistsError as e:
        return jsonify({"error": str(e)}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    download_history.moved(STATE_DIR, _abs_path(rel), Path(OUTPUT_DIR, new_rel))
    return jsonify({"ok": True, "path": new_rel, "name": name})


@app.get("/api/files/download")
def api_download_file():
    rel = request.args.get("path", "")
    try:
        path, name, is_temp = files_api.prepare_download(OUTPUT_DIR, rel)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404

    if is_temp:
        @after_this_request
        def _cleanup(response):
            try:
                os.remove(path)
            except OSError:
                pass
            return response

    return send_file(path, as_attachment=True, download_name=name)


@app.get("/api/files/preview")
def api_preview_file():
    rel = request.args.get("path", "")
    try:
        path, kind = files_api.prepare_preview(OUTPUT_DIR, rel)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 415
    # conditional=True (Flask's default) enables Range requests, needed for
    # video/audio seeking — inline, not attachment, so it renders in-page.
    return send_file(path, as_attachment=False, conditional=True)


@app.post("/api/files/optimize")
def api_optimize_file():
    data = request.get_json(silent=True) or {}
    rel = data.get("path", "")
    try:
        target = files_api.safe_path(OUTPUT_DIR, rel)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    if not target.is_file():
        return jsonify({"error": "not found"}), 404
    try:
        video_optimize.optimize_video(target)
    except video_optimize.OptimizeError as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.get("/api/duplicates")
def api_duplicates():
    """State of the scan, plus the last results with ?groups=1."""
    out = {"scan": duplicate_finder.status()}
    if request.args.get("groups"):
        out["results"] = duplicate_finder.results()
    return jsonify(out)


@app.post("/api/duplicates/scan")
def api_scan_duplicates():
    data = request.get_json(silent=True) or {}
    try:
        duplicate_finder.start(data.get("path", ""), deep=data.get("deep") is True)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    except DuplicatesError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"scan": duplicate_finder.status()}), 201


@app.post("/api/duplicates/cancel")
def api_cancel_duplicates():
    return jsonify({"ok": duplicate_finder.cancel()})


@app.get("/api/uploads/sites")
def api_list_upload_sites():
    return jsonify(upload_manager.list_upload_sites())


@app.post("/api/uploads/account/<site>")
def api_set_upload_account(site):
    data = request.get_json(silent=True) or {}
    try:
        label = upload_manager.set_account(site, data.get("token"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except upload_sites.UploadError as e:
        # Covers both "el token no sirve" and "no se pudo conectar con el
        # sitio" (upload_sites.py now converts network failures into this
        # same exception type) -- same 502 convention as
        # /api/uploads/folders/<site> below for "the upstream site is the
        # problem, not what you sent".
        return jsonify({"error": str(e)}), 502
    return jsonify({"ok": True, "label": label})


@app.delete("/api/uploads/account/<site>")
def api_clear_upload_account(site):
    upload_manager.clear_account(site)
    return jsonify({"ok": True})


@app.get("/api/uploads/folders/<site>")
def api_list_upload_folders(site):
    try:
        folders = upload_manager.list_folders(site)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except upload_sites.UploadError as e:
        return jsonify({"error": str(e)}), 502
    return jsonify(folders)


@app.post("/api/uploads/folders/<site>")
def api_create_upload_folder(site):
    data = request.get_json(silent=True) or {}
    try:
        folder = upload_manager.create_folder(site, data.get("name"), data.get("parent_id"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except upload_sites.UploadError as e:
        return jsonify({"error": str(e)}), 502
    return jsonify(folder), 201


@app.get("/api/uploads/jobs")
def api_list_upload_jobs():
    return jsonify([j.to_dict() for j in upload_manager.list_jobs()])


@app.get("/api/uploads/jobs/<job_id>")
def api_get_upload_job(job_id):
    job = upload_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job.to_dict())


@app.post("/api/uploads/jobs")
def api_create_upload_job():
    site = request.form.get("site") or (request.get_json(silent=True) or {}).get("site")
    folder_id = request.form.get("folder_id") or (request.get_json(silent=True) or {}).get("folder_id")
    folder_name = request.form.get("folder_name") or (request.get_json(silent=True) or {}).get("folder_name")

    try:
        if "file" in request.files:
            f = request.files["file"]
            if not f.filename:
                return jsonify({"error": "no file"}), 400
            tmp_path = _stage_upload_path(f.filename)
            f.save(tmp_path)
            job = upload_manager.create_job(site, tmp_path, f.filename,
                                             dest_folder_id=folder_id, dest_folder_name=folder_name,
                                             is_temp_source=True)
        else:
            rel = (request.get_json(silent=True) or {}).get("path", "")
            source_path = files_api.safe_path(OUTPUT_DIR, rel)
            if not source_path.is_file():
                return jsonify({"error": "not found"}), 404
            job = upload_manager.create_job(site, source_path, source_path.name,
                                             dest_folder_id=folder_id, dest_folder_name=folder_name,
                                             is_temp_source=False)
    except files_api.UnsafePath:
        return jsonify({"error": "invalid path"}), 400
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify(job.to_dict()), 201


@app.post("/api/uploads/folder-jobs")
def api_create_upload_folder_jobs():
    """Uploads several local files to one or more sites at once, all
    landing in a single destination folder per site instead of the N
    independent one-file uploads the per-file endpoint above would
    produce. For a site with an account configured, that's an existing/
    newly-created folder the same way the single-file flow already
    supports; for a site whose account is optional (only Gofile) and none
    is configured, a throwaway anonymous folder is created for the whole
    batch (see UploadManager.create_guest_folder) -- a temp folder on the
    host with no login involved, same idea as a downloaded folder staying
    grouped locally.

    Three ways to pick the files, same result either way: `path` (every
    file directly inside a downloaded folder), `paths` (an explicit
    hand-picked list, e.g. a multi-select in the Archivos view -- not
    necessarily everything in one folder, or even all from the same one),
    or raw `files` picked straight from the device -- that last one only
    arrives as multipart/form-data (FormData can't carry files any other
    way), so `sites`/`folder_name` ride along as form fields instead of a
    JSON body in that case."""
    uploaded_files = request.files.getlist("files")
    is_temp_source = False
    # Only populated for the raw-upload branch below -- tmp_path's name is
    # the secure_filename()'d version, not the original the UI/job record
    # should show as the source filename.
    source_names = {}

    if uploaded_files:
        try:
            sites_payload = json.loads(request.form.get("sites") or "[]")
        except ValueError:
            return jsonify({"error": "invalid sites payload"}), 400
        folder_name_raw = request.form.get("folder_name", "")

        Path(UPLOAD_TMP_DIR).mkdir(parents=True, exist_ok=True)
        local_files = []
        for f in uploaded_files:
            if not f.filename:
                continue
            tmp_path = _stage_upload_path(f.filename)
            f.save(tmp_path)
            local_files.append(tmp_path)
            source_names[tmp_path] = f.filename
        if not local_files:
            return jsonify({"error": "no file"}), 400
        is_temp_source = True
        default_name = f"{len(local_files)} archivos"
    else:
        data = request.get_json(silent=True) or {}
        sites_payload = data.get("sites") or []
        folder_name_raw = data.get("folder_name") or ""

        explicit_paths = data.get("paths")
        if explicit_paths:
            try:
                local_files = []
                for rel in explicit_paths:
                    p = files_api.safe_path(OUTPUT_DIR, rel)
                    if p.is_file() and p.suffix != ".part":
                        local_files.append(p)
            except files_api.UnsafePath:
                return jsonify({"error": "invalid path"}), 400
            if not local_files:
                return jsonify({"error": "Ningún archivo válido en la selección"}), 400
            default_name = f"{len(local_files)} archivos"
        else:
            try:
                folder_path = files_api.safe_path(OUTPUT_DIR, data.get("path", ""))
            except files_api.UnsafePath:
                return jsonify({"error": "invalid path"}), 400
            if not folder_path.is_dir():
                return jsonify({"error": "not found"}), 404
            local_files = sorted(p for p in folder_path.iterdir() if p.is_file() and p.suffix != ".part")
            if not local_files:
                return jsonify({"error": "La carpeta está vacía"}), 400
            default_name = folder_path.name

    if not sites_payload:
        return jsonify({"error": "Marca al menos un sitio destino"}), 400

    # Defaults to the local folder's own name (or "N archivos" for an
    # explicit/device selection), but the UI lets the user override it --
    # this is only what gets used for a *newly created* destination folder
    # (guest or real-account); a site where an existing folder was picked
    # instead (choice["folder_id"] below) ignores it.
    new_folder_name = folder_name_raw.strip() or default_name

    configured = {s["site"]: s["configured"] for s in upload_manager.list_upload_sites()}
    # Every job from this one request shares this batch id/label -- the N
    # files are N different source_names, which on their own would each
    # start their own separate group in the UI (that grouping is by
    # source_name, for the *other* case of one file going to several
    # sites); this is what lets the UI cluster them into one group instead.
    batch_id = uuid.uuid4().hex[:12]
    batch_label = new_folder_name

    created = []
    errors = []
    for choice in sites_payload:
        site = choice.get("site")
        info = upload_sites.SITES.get(site)
        if not info:
            errors.append(f"{site}: sitio desconocido")
            continue
        folder_id = choice.get("folder_id")
        folder_name = choice.get("folder_name")
        guest_token = None
        try:
            if info["has_folders"] and not folder_id:
                if info.get("create_guest_token") and not configured.get(site):
                    guest = upload_manager.create_guest_folder(site, new_folder_name)
                    guest_token, folder_id, folder_name = guest["token"], guest["folder_id"], guest["folder_name"]
                else:
                    created_folder = upload_manager.create_folder(site, new_folder_name)
                    folder_id, folder_name = created_folder["id"], created_folder["name"]
        except (ValueError, upload_sites.UploadError) as e:
            errors.append(f"{info['label']}: {e}")
            continue

        for f in local_files:
            job_source = f
            if is_temp_source:
                # A temp source gets deleted by the job that owns it once
                # that job finishes -- can't let two jobs (one per site)
                # share the same on-disk file, so each site gets its own
                # independent copy instead of reusing the just-uploaded one.
                job_source = Path(UPLOAD_TMP_DIR) / uuid.uuid4().hex / f.name
                job_source.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, job_source)
            job = upload_manager.create_job(site, job_source, source_names.get(f, f.name), dest_folder_id=folder_id,
                                             dest_folder_name=folder_name, guest_token=guest_token,
                                             batch_id=batch_id, batch_label=batch_label,
                                             is_temp_source=is_temp_source)
            created.append(job.to_dict())

    if is_temp_source:
        # local_files here are the staging copies saved straight from the
        # request above -- every job got its own independent copy instead
        # (see job_source above), so these were never any job's source_path
        # and won't get cleaned up by a job finishing.
        for f in local_files:
            _discard_staged(f)

    if not created and errors:
        return jsonify({"error": "; ".join(errors)}), 400
    return jsonify({"jobs": created, "errors": errors}), 201


@app.post("/api/uploads/jobs/<job_id>/retry")
def api_retry_upload_job(job_id):
    try:
        job = upload_manager.retry_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.delete("/api/uploads/jobs/<job_id>")
def api_delete_upload_job(job_id):
    try:
        ok = upload_manager.delete_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/uploads/clear-finished")
def api_clear_finished_uploads():
    removed = upload_manager.clear_finished(_only_done())
    return jsonify({"ok": True, "removed": removed})


@app.get("/api/ytdlp/jobs")
def api_list_ytdlp_jobs():
    return jsonify([j.to_dict() for j in ytdlp_manager.list_jobs()])


@app.post("/api/ytdlp/jobs")
def api_create_ytdlp_job():
    data = request.get_json(silent=True) or {}
    try:
        job = ytdlp_manager.create_job(data.get("url", ""), output_dir=_target_dir(data),
                                        proxy_mode=data.get("proxy_mode", "auto"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.get("/api/ytdlp/jobs/<job_id>")
def api_get_ytdlp_job(job_id):
    job = ytdlp_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job.to_dict())


@app.get("/api/ytdlp/jobs/<job_id>/log")
def api_get_ytdlp_job_log(job_id):
    job = ytdlp_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return job.log_text(), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.post("/api/ytdlp/jobs/<job_id>/cancel")
def api_cancel_ytdlp_job(job_id):
    ok = ytdlp_manager.cancel(job_id)
    if not ok:
        return jsonify({"error": "job not cancellable (already finished, or not found)"}), 409
    return jsonify({"ok": True})


@app.post("/api/ytdlp/jobs/<job_id>/retry")
def api_retry_ytdlp_job(job_id):
    try:
        job = ytdlp_manager.retry_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.delete("/api/ytdlp/jobs/<job_id>")
def api_delete_ytdlp_job(job_id):
    try:
        ok = ytdlp_manager.delete_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/ytdlp/clear-finished")
def api_clear_finished_ytdlp():
    removed = ytdlp_manager.clear_finished(_only_done())
    return jsonify({"ok": True, "removed": removed})


@app.get("/api/torrents/jobs")
def api_list_torrent_jobs():
    return jsonify([j.to_dict() for j in torrent_manager.list_jobs()])


@app.post("/api/torrents/jobs")
def api_create_torrent_job():
    """JSON {"url": magnet or .torrent URL} or multipart with a .torrent in
    "file"; both take output_dir, folder, hold and proxy_mode."""
    upload = request.files.get("file")
    data = request.form if upload else (request.get_json(silent=True) or {})
    if data.get("proxy_mode") == "proxy":
        # Never fall back to the real IP when a proxy was asked for.
        return jsonify({"error": "Los torrents no pueden usar proxy. Cambia la opción Proxy para descargarlo con tu IP"}), 400
    content = upload.read(MAX_TORRENT_SIZE + 1) if upload else None
    if content and len(content) > MAX_TORRENT_SIZE:
        return jsonify({"error": "El archivo .torrent es demasiado grande"}), 400
    try:
        job = torrent_manager.create_job(data.get("url"), content, _target_dir(data),
                                         hold=str(data.get("hold")).lower() == "true")
    except TorrentError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.get("/api/torrents/jobs/<job_id>")
def api_get_torrent_job(job_id):
    """Files, peers and metadata. ?dir= asks for the free space there."""
    try:
        return jsonify(torrent_manager.details(job_id, request.args.get("dir")))
    except KeyError:
        return jsonify({"error": "not found"}), 404


@app.get("/api/torrents/jobs/<job_id>/log")
def api_get_torrent_job_log(job_id):
    job = torrent_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return job.log_text(), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.post("/api/torrents/jobs/<job_id>/<any(start, retry):action>")
def api_requeue_torrent_job(job_id, action):
    """start takes {"files": [1-based indexes], "output_dir", "limits"}, all
    optional."""
    data = request.get_json(silent=True) or {}
    try:
        if action == "start":
            chosen = data.get("output_dir")
            job = torrent_manager.start_job(job_id, data.get("files"),
                                            files_api.download_dir(OUTPUT_DIR, chosen) if chosen else None,
                                            data.get("limits"))
        else:
            job = torrent_manager.retry_job(job_id)
    except (ValueError, TorrentError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict())


@app.post("/api/torrents/jobs/<job_id>/limits")
def api_set_torrent_limits(job_id):
    """Any of torrent_jobs.LIMITS; applies right away to a running torrent."""
    try:
        return jsonify(torrent_manager.set_limits(job_id, request.get_json(silent=True) or {}).to_dict())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.get("/api/torrents/settings")
def api_get_torrent_settings():
    return jsonify(torrent_manager.defaults)


@app.post("/api/torrents/settings")
def api_set_torrent_settings():
    """Limits that new torrents start with."""
    try:
        return jsonify(torrent_manager.set_defaults(request.get_json(silent=True) or {}))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.post("/api/torrents/jobs/<job_id>/cancel")
def api_cancel_torrent_job(job_id):
    if not torrent_manager.cancel(job_id):
        return jsonify({"error": "job not cancellable (already finished, or not found)"}), 409
    return jsonify({"ok": True})


@app.delete("/api/torrents/jobs/<job_id>")
def api_delete_torrent_job(job_id):
    """{"discard": true} also stops it if it's running."""
    discard = (request.get_json(silent=True) or {}).get("discard")
    try:
        ok = torrent_manager.discard(job_id) if discard else torrent_manager.delete_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/torrents/clear-finished")
def api_clear_finished_torrents():
    return jsonify({"ok": True, "removed": torrent_manager.clear_finished(_only_done())})


_EXTENSION_HEADER_ALLOWLIST = {"referer", "origin", "user-agent", "cookie"}


@app.post("/api/extension/download")
def api_extension_download():
    """For the companion browser extension (extras/browser-extension/) —
    its background script watches real network traffic in the user's own
    real browser and, once they pick a detected video from its popup,
    posts it here. No "sniffing" happens server-side at all: this
    goes straight to downloading the one candidate the user already
    picked. No auth (same trust model as the rest of this app —
    Tailscale/LAN only), but headers are still filtered server-side to a
    small allowlist regardless of what the client sends, since this is
    the one endpoint here that takes a client-supplied header dict at
    all."""
    data = request.get_json(silent=True) or {}
    raw_headers = data.get("headers") or {}
    headers = {k: v for k, v in raw_headers.items() if k.lower() in _EXTENSION_HEADER_ALLOWLIST}
    try:
        job = extension_manager.create_job(
            data.get("page_url", ""), data.get("url", ""),
            headers=headers, filename=data.get("filename") or None,
            page_title=data.get("page_title") or None,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(job.to_dict()), 201


@app.get("/api/extension/jobs")
def api_list_extension_jobs():
    return jsonify([j.to_dict() for j in extension_manager.list_jobs()])


@app.get("/api/extension/jobs/<job_id>")
def api_get_extension_job(job_id):
    job = extension_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job.to_dict())


@app.get("/api/extension/jobs/<job_id>/log")
def api_get_extension_job_log(job_id):
    job = extension_manager.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return job.log_text(), 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.post("/api/extension/jobs/<job_id>/cancel")
def api_cancel_extension_job(job_id):
    ok = extension_manager.cancel(job_id)
    if not ok:
        return jsonify({"error": "job not cancellable (already finished, or not found)"}), 409
    return jsonify({"ok": True})


@app.delete("/api/extension/jobs/<job_id>")
def api_delete_extension_job(job_id):
    try:
        ok = extension_manager.delete_job(job_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if not ok:
        return jsonify({"error": "not found"}), 404
    return jsonify({"ok": True})


@app.post("/api/extension/clear-finished")
def api_clear_finished_extension():
    removed = extension_manager.clear_finished(_only_done())
    return jsonify({"ok": True, "removed": removed})


def main():
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
