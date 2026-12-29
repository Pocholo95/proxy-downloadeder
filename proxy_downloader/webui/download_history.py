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


def record(state_dir, site, file_id, path, folder_id=None):
    """`folder_id` is the remote folder it came from, if any."""
    with _lock:
        data = dict(_load(state_dir))
        entry = {"path": str(path), "recorded_at": time.time()}
        if folder_id:
            entry["folder_id"] = folder_id
        data[_key(site, file_id)] = entry
        _save(state_dir, data)


def moved(state_dir, old, new):
    """A file or folder was moved or renamed: its records follow it. A
    renamed file keeps the name it has on the site in "name"."""
    old, new = Path(old), Path(new)
    with _lock:
        data = dict(_load(state_dir))
        changed = False
        for key, entry in data.items():
            path = Path(entry.get("path") or "")
            if path == old or old in path.parents:
                entry = {**entry, "path": str(new / path.relative_to(old))}
                if path == old and old.name != new.name:
                    entry.setdefault("name", old.name)
                data[key] = entry
                changed = True
        if changed:
            _save(state_dir, data)


def find_file(state_dir, path):
    """The record of a file on disk: the one saved to that path or, for
    files moved before records followed them, the only one with that name
    whose file is missing."""
    path = Path(path)
    entries = _load(state_dir).items()
    keys = [k for k, v in entries if v.get("path") == str(path)][-1:]
    if not keys:
        keys = [k for k, v in entries if v.get("path") and Path(v["path"]).name == path.name
                and not Path(v["path"]).exists()]
    return get_entry(state_dir, keys[0]) if len(keys) == 1 else None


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
            "path": entry.get("path"), "recorded_at": entry.get("recorded_at"),
            "folder_id": entry.get("folder_id"), "name": entry.get("name")}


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
