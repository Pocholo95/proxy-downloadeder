"""Tracks every file this app has ever successfully downloaded, keyed by
(site, file_id) -- so a link pasted again (e.g. an old batch re-pasted by
mistake, or a folder re-added because a new file was seen) doesn't
re-download something already on disk, and so a link whose file was later
moved/deleted doesn't just silently sit un-flagged.

Stored as one JSON file, same lightweight read-whole/write-whole pattern as
site_prefs.py. Several downloads can finish at once, so every change goes
under one lock.
"""
import json
import threading
import time
from pathlib import Path

_lock = threading.Lock()
_cache = {}  # path -> (mtime and size, content), since it's read once per file


def _path(state_dir):
    return Path(state_dir) / "download_history.json"


def _key(site, file_id):
    return f"{site}:{file_id}"


def _load(state_dir):
    """Shared with every caller: copy it before changing it."""
    path = _path(state_dir)
    try:
        stat = path.stat()
        version = (stat.st_mtime_ns, stat.st_size)
        cached = _cache.get(path)
        if not cached or cached[0] != version:
            cached = _cache[path] = (version, json.loads(path.read_text()))
        return cached[1]
    except Exception:
        pass
    return {}


def _save(state_dir, data):
    try:
        path = _path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
    except Exception:
        pass


def lookup(state_dir, site, file_id):
    """Returns the path this (site, file_id) was saved to last time it
    downloaded successfully, or None if it's never been seen before."""
    entry = _load(state_dir).get(_key(site, file_id))
    return entry.get("path") if entry else None


def owner_of(state_dir, path):
    """The (site, file_id) that was last saved to `path`, or None."""
    owned = [k for k, v in _load(state_dir).items() if v.get("path") == str(path)]
    return tuple(owned[-1].split(":", 1)) if owned else None


def record(state_dir, site, file_id, path):
    with _lock:
        data = dict(_load(state_dir))
        data[_key(site, file_id)] = {"path": str(path), "recorded_at": time.time()}
        _save(state_dir, data)


def snapshot(state_dir):
    """{site:file_id -> recorded path} for every known download, loaded once
    so a caller checking hundreds of items (the folder watcher) doesn't
    re-read the whole file per lookup."""
    return {k: v.get("path") for k, v in _load(state_dir).items()}


def snapshot_key(site, file_id):
    return _key(site, file_id)


def list_all(state_dir):
    """Every recorded download as a flat list, newest first -- for the
    "Historial" web UI view. `key` on each entry round-trips to delete()/
    get_entry() below. Splitting the key back into (site, file_id) only on
    the first ":" is safe even though a file_id can itself be a full URL
    full of colons/slashes (e.g. Bunkr) -- site names never contain ":"."""
    out = []
    for key, entry in _load(state_dir).items():
        site, _, file_id = key.partition(":")
        out.append({
            "key": key,
            "site": site,
            "file_id": file_id,
            "path": entry.get("path"),
            "recorded_at": entry.get("recorded_at"),
        })
    out.sort(key=lambda e: e["recorded_at"] or 0, reverse=True)
    return out


def get_entry(state_dir, key):
    entry = _load(state_dir).get(key)
    if not entry:
        return None
    site, _, file_id = key.partition(":")
    return {"key": key, "site": site, "file_id": file_id,
            "path": entry.get("path"), "recorded_at": entry.get("recorded_at")}


def delete(state_dir, key):
    with _lock:
        data = dict(_load(state_dir))
        if key not in data:
            return False
        del data[key]
        _save(state_dir, data)
        return True


def clear_all(state_dir):
    with _lock:
        _save(state_dir, {})
