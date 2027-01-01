"""Browse/delete/download files under the web UI's output directory.

Every path that comes in from a request is a string relative to `root`
(the download dir) and MUST be resolved through `safe_path()` before any
filesystem operation — that's what stops `../../etc/passwd`-style requests
from ever touching anything outside the mounted downloads volume.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

from ..utils import sanitize_filename
from . import video_optimize

# Raster/binary media only — no .svg (can carry scripts) and no formats a
# browser would try to render as markup. Whitelisted server-side too, not
# just client-side, since this gates what gets served with an *inline*
# Content-Disposition (rendered/played in-page) instead of forced download.
VIDEO_EXTS = {".mp4", ".webm", ".ogv", ".mov", ".m4v", ".mkv", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac"}
THUMB_WIDTH = 360
THUMB_TIMEOUT = 20
MAX_THUMBS = 5000
MAX_SEARCH_RESULTS = 300
# Each one runs ffmpeg and holds one of the server's few threads.
_thumb_slots = threading.BoundedSemaphore(3)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


# What an unfinished download leaves behind: ours, yt-dlp's (with its pieces
# and its notes) and the control file aria2 kept next to a .part.
_PARTIAL_RE = re.compile(r"\.(part|part\.aria2|part-Frag\d+(\.part)?|ytdl)$")


class UnsafePath(ValueError):
    pass


class ThumbsBusy(Exception):
    pass


def media_kind(name):
    """"video"/"audio"/"image" for a previewable file, else None."""
    ext = Path(name).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in IMAGE_EXTS:
        return "image"
    return None


def safe_path(root, rel):
    """Resolve `rel` (untrusted, relative) against `root` and guarantee the
    result is `root` itself or somewhere underneath it. Raises UnsafePath
    otherwise (absolute escapes, `..` traversal, symlinks pointing out)."""
    root = Path(root).resolve()
    rel = (rel or "").strip().strip("/\\")
    target = (root / rel).resolve() if rel else root
    if target != root and root not in target.parents:
        raise UnsafePath(f"Path escapes the download directory: {rel!r}")
    return target


def download_dir(root, value):
    """Where to save, from what the user typed: always inside `root`, whether
    they wrote "series", "/series" or "/downloads/series"."""
    root, value = Path(root), Path((value or "").strip())
    rel = str(value.relative_to(root) if value.is_relative_to(root) else value).strip("/\\")
    try:
        safe_path(root, rel)
    except UnsafePath:
        raise ValueError("La carpeta tiene que estar dentro de la de descargas")
    return os.path.normpath(root / rel)


def fix_saved_dirs(root, state_dir):
    """Folders typed without the root used to be saved as they were, so those
    tasks and watched folders wrote outside of it. Points them inside."""
    def fix(obj):
        for key in ("output_dir", "dest_dir"):
            value = obj.get(key)
            if isinstance(value, str) and value and not os.path.isabs(value):
                obj[key] = download_dir(root, value)
        return obj

    for name in ("jobs", "ytdlp", "torrents", "extension", "watchers"):
        path = Path(state_dir) / f"{name}.json"
        try:
            old = json.loads(path.read_text())
            new = json.loads(path.read_text(), object_hook=fix)
            if new != old:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(new))
                os.replace(tmp, path)
        except (OSError, ValueError):
            continue  # missing or unreadable: its manager deals with it


def _entry(p):
    try:
        st = p.stat()
    except OSError:
        return None
    is_dir = p.is_dir()
    return {
        "name": p.name,
        "is_dir": is_dir,
        "size": None if is_dir else st.st_size,
        "mtime": st.st_mtime,
        "partial": p.suffix == ".part",
        "kind": None if is_dir else media_kind(p.name),
    }


def _count_items(folder):
    try:
        with os.scandir(folder) as it:
            return sum(1 for _ in it)
    except OSError:
        return None


def list_folders(root, rel):
    """Names of the subfolders, each with whether it has subfolders itself."""
    target = safe_path(root, rel)
    out = []
    with os.scandir(target) as it:
        for e in it:
            if not e.is_dir():
                continue
            try:
                with os.scandir(e.path) as inner:
                    more = any(x.is_dir() for x in inner)
            except OSError:
                more = False
            out.append({"name": e.name, "more": more})
    return sorted(out, key=lambda d: d["name"].lower())


def search(root, rel, query):
    """Entries anywhere under `rel` whose name contains every word of
    `query`, each with its path in "rel". Returns (entries, truncated)."""
    target = safe_path(root, rel)
    if not target.is_dir():
        raise NotADirectoryError(str(target))
    root = Path(root).resolve()
    words = query.lower().split()
    found = []
    for folder, dirs, names in os.walk(target):  # doesn't follow links out
        dirs.sort(key=str.lower)
        for name in dirs + sorted(names, key=str.lower):
            if not all(w in name.lower() for w in words):
                continue
            if len(found) >= MAX_SEARCH_RESULTS:
                return found, True
            path = Path(folder) / name
            entry = _entry(path)
            if entry:
                found.append({**entry, "rel": path.relative_to(root).as_posix()})
    return found, False


def thumbnail(root, rel, cache_dir):
    """Path of a small JPEG of a video or image, made with ffmpeg once per
    version of the file. ValueError if there's nothing to show of it."""
    path, kind = prepare_preview(root, rel)
    if kind == "audio":
        raise ValueError("Audio has no thumbnail")
    st = path.stat()
    key = hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()
    cache_dir = Path(cache_dir)
    out = cache_dir / f"{key}.jpg"
    if out.exists():
        return out
    if not _thumb_slots.acquire(timeout=2):
        raise ThumbsBusy()
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f"{key}.{threading.get_ident()}.tmp.jpg"
        # A few seconds in, past the usual black opening; short videos have
        # nothing there and fall back to the first frame.
        for seek in (["-ss", "5"], []) if kind == "video" else ([],):
            subprocess.run(["ffmpeg", "-v", "error", "-y", *seek, "-i", str(path), "-frames:v", "1",
                            "-vf", f"scale='min({THUMB_WIDTH},iw)':-2", "-q:v", "5", str(tmp)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=THUMB_TIMEOUT)
            if tmp.exists() and tmp.stat().st_size:
                tmp.replace(out)
                _prune_thumbs(cache_dir)
                return out
        raise ValueError("No thumbnail")
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("No thumbnail") from None
    finally:
        _thumb_slots.release()


def _prune_thumbs(cache_dir):
    thumbs = list(cache_dir.glob("*.jpg"))
    if len(thumbs) > MAX_THUMBS:
        for old in sorted(thumbs, key=lambda p: p.stat().st_mtime)[:MAX_THUMBS // 10]:
            old.unlink(missing_ok=True)


def list_dir(root, rel):
    target = safe_path(root, rel)
    if not target.is_dir():
        raise NotADirectoryError(str(target))
    root = Path(root).resolve()
    entries = []
    for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        entry = _entry(p)
        if entry is None:
            continue
        # needs_optimization() short-circuits on the extension check
        # before touching the file, so this is cheap for non-video entries.
        entry["optimizable"] = (not entry["is_dir"]) and video_optimize.needs_optimization(p)
        if entry["is_dir"]:
            entry["items"] = _count_items(p)
        entries.append(entry)
    rel_norm = "" if target == root else target.relative_to(root).as_posix()
    return rel_norm, entries


def partial_of(name):
    """The name the file will have once it's finished."""
    return _PARTIAL_RE.sub("", name)


def find_partials(root, rel, in_use):
    """Unfinished files at `rel` and below it that no download is going to
    continue. `in_use(path)` says which ones are still needed. Returns
    ([{path, size}], how many are in use)."""
    target = safe_path(root, rel)
    if not target.is_dir():
        raise NotADirectoryError(str(target))
    base = Path(root).resolve()
    found, kept = [], 0
    for folder, dirs, names in os.walk(target):
        dirs.sort(key=str.lower)
        for name in sorted(names, key=str.lower):
            if not _PARTIAL_RE.search(name):
                continue
            path = Path(folder, name)
            inside = path.relative_to(base)
            if in_use(Path(root, inside)):
                kept += 1
                continue
            try:
                found.append({"path": inside.as_posix(), "size": path.stat().st_size})
            except OSError:
                continue  # gone meanwhile
    return found, kept


def delete_partials(root, rel, paths, in_use):
    """Deletes those of `paths` that are still unfinished and unused. Returns
    how many."""
    wanted, deleted = set(paths), 0
    for entry in find_partials(root, rel, in_use)[0]:
        if entry["path"] in wanted:
            safe_path(root, entry["path"]).unlink(missing_ok=True)
            deleted += 1
    return deleted


def delete_path(root, rel):
    target = safe_path(root, rel)
    root = Path(root).resolve()
    if target == root:
        raise UnsafePath("Refusing to delete the download directory itself")
    if not target.exists():
        raise FileNotFoundError(str(target))
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def mkdir_path(root, rel, name):
    """Create a new subdirectory named `name` under `rel`. Returns
    (new_rel_path, clean_name)."""
    parent = safe_path(root, rel)
    root = Path(root).resolve()
    if not parent.is_dir():
        raise NotADirectoryError(str(parent))

    raw = (name or "").strip()
    if not raw:
        raise ValueError("Falta el nombre de la carpeta")
    clean_name = sanitize_filename(raw)
    if clean_name == "download.bin" and raw != "download.bin":
        raise ValueError("El nombre no tiene caracteres válidos")
    if clean_name in (".", ".."):
        raise ValueError("Nombre inválido")

    target = parent / clean_name
    if target.exists():
        raise FileExistsError(f'Ya existe algo llamado "{clean_name}" ahí')
    target.mkdir()
    return target.relative_to(root).as_posix(), clean_name


def move_path(root, rel, dest_rel):
    """Move the file/folder at `rel` into the directory at `dest_rel`,
    keeping its current name. Returns (new_rel_path, name)."""
    target = safe_path(root, rel)
    dest_dir = safe_path(root, dest_rel)
    root = Path(root).resolve()
    if target == root:
        raise UnsafePath("Refusing to move the download directory itself")
    if not target.exists():
        raise FileNotFoundError(str(target))
    if not dest_dir.is_dir():
        raise NotADirectoryError(str(dest_dir))
    if target.suffix == ".part":
        raise ValueError("No se puede mover una descarga en curso")
    if target.is_dir() and (dest_dir == target or target in dest_dir.parents):
        raise ValueError("No se puede mover una carpeta dentro de sí misma")

    new_target = dest_dir / target.name
    if new_target == target:
        return target.relative_to(root).as_posix(), target.name  # already there
    if new_target.exists():
        raise FileExistsError(f'Ya existe algo llamado "{target.name}" ahí')
    shutil.move(str(target), str(new_target))
    return new_target.relative_to(root).as_posix(), target.name


def rename_path(root, rel, new_name):
    """Rename the file/folder at `rel` to `new_name`. `new_name` is always
    treated as a bare filename, never a path: sanitize_filename() strips
    any "/" it contains, and "."/".." are rejected explicitly — otherwise
    a rename could be (ab)used to move a file into a parent directory
    (Path.rename() doesn't stop ".." from working the way the OS normally
    would). Returns (new_rel_path, new_name)."""
    target = safe_path(root, rel)
    root = Path(root).resolve()
    if target == root:
        raise UnsafePath("Refusing to rename the download directory itself")
    if not target.exists():
        raise FileNotFoundError(str(target))
    if target.suffix == ".part":
        raise ValueError("No se puede renombrar una descarga en curso")

    raw = (new_name or "").strip()
    if not raw:
        raise ValueError("Falta el nombre nuevo")
    clean_name = sanitize_filename(raw)
    if clean_name == "download.bin" and raw != "download.bin":
        raise ValueError("El nombre no tiene caracteres válidos")
    if clean_name in (".", ".."):
        raise ValueError("Nombre inválido")

    new_target = target.parent / clean_name
    if new_target == target:
        return target.relative_to(root).as_posix(), clean_name  # no-op, same name
    if new_target.exists():
        raise FileExistsError(f'Ya existe algo llamado "{clean_name}" ahí')

    target.rename(new_target)
    return new_target.relative_to(root).as_posix(), clean_name


def prepare_preview(root, rel):
    """Returns (path, kind) for a previewable file — never a directory, and
    only for the video/audio/image extensions in media_kind()."""
    target = safe_path(root, rel)
    if not target.is_file():
        raise FileNotFoundError(str(target))
    kind = media_kind(target.name)
    if kind is None:
        raise ValueError(f"Unsupported file type for preview: {target.name!r}")
    return target, kind


def prepare_download(root, rel):
    """Returns (path_to_send, download_name, is_temp). For a directory, zips
    it into a temp file first — caller is responsible for deleting it
    (is_temp=True) once the response has been sent."""
    target = safe_path(root, rel)
    if not target.exists():
        raise FileNotFoundError(str(target))
    if target.is_file():
        return target, target.name, False

    fd, tmp_path = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as zf:
        for f in target.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(target))
    return Path(tmp_path), f"{target.name}.zip", True
