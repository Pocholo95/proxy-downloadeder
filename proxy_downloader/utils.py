"""Generic helpers with no site-specific or proxy-specific knowledge."""
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import unquote

from .config import IP_PORT_RE, INVALID_CHARS
from .ui import console


def normalize_proxy(line):
    line = line.strip().split("#")[0].strip()
    if not line:
        return None
    m = IP_PORT_RE.match(line)
    if not m:
        return None
    scheme = (m.group("scheme") or "http").lower()
    return f"{scheme}://{m.group('host')}:{m.group('port')}"


def folder_dir_name(folder_id):
    """Directory name for a remote folder id. Bunkr ids look like
    "bunkr.si:abc", which Windows rejects; elsewhere the id is kept as is so
    folders downloaded by earlier versions are still found."""
    folder_id = folder_id.partition("?password=")[0]
    return sanitize_filename(folder_id) if os.name == "nt" else folder_id


def is_same_file(path, size):
    """Whether a file on disk can be the remote one of that size. Videos get
    some margin: they're remuxed after downloading, which changes it a bit."""
    margin = 0.02 * (size or 0) if path.suffix.lower() in (".mp4", ".m4v", ".mov") else 0
    return bool(size) and abs(path.stat().st_size - size) <= margin


def folder_dir(provider, folder_id, base):
    """Where the files of a folder just listed go. Never one that holds
    different files under the same names, since they'd be taken for corrupt
    copies and overwritten."""
    by_id = base / folder_dir_name(folder_id)
    info = provider.folder_info(folder_id)
    if info is None or by_id.is_dir():  # started by an earlier version
        return by_id
    name, sizes = info
    name = sanitize_filename(name).strip(" .") if name else ""

    def free(path):
        files = ((path / sanitize_filename(f), size) for f, size in sizes.items())
        return all(size is None or is_same_file(f, size) for f, size in files if f.exists())

    if not name:
        return base if free(base) else by_id
    path, n = base / name, 1
    while not free(path):
        n += 1
        path = base / f"{name} ({n})"
    return path


def sanitize_filename(name, max_len=150):
    if not name:
        return "download.bin"
    clean = INVALID_CHARS.sub("", name)
    clean = "".join(c for c in clean if ord(c) >= 32)
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) > max_len:
        base, ext = os.path.splitext(clean)
        clean = base[:max_len - len(ext)] + ext
    return clean or "download.bin"


def filename_from_header(header):
    if not header:
        return None
    for pat in [r'filename\*=(?:UTF-8\'\')?([^;]+)',
                r'filename\s*=\s*"([^"]+)"',
                r'filename\s*=\s*([^;\s]+)']:
        m = re.search(pat, header, re.I)
        if m:
            val = unquote(m.group(1).strip().strip('"').strip("'"))
            if val:
                return val
    return None


def matches_hash(path, expected):
    """Whether a file has that hash, SHA-256 or MD5 (told apart by length)."""
    h = hashlib.md5() if len(expected) == 32 else hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest() == expected.lower()


def comment_batch_line(batch_file, original_line, status="OK"):
    try:
        lines = Path(batch_file).read_text(encoding="utf-8").splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.strip() == original_line and not line.strip().startswith("#"):
                lines[i] = f"# [{status}] {original_line}\n"
                break
        Path(batch_file).write_text("".join(lines), encoding="utf-8")
    except Exception as e:
        console.print(f"[yellow]⚠  Could not update {batch_file}: {e}[/yellow]")
