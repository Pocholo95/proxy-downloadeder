"""Per-site config files: config/<site>.json, one independent file per site.

A stub file gets created for every registered site the first time it's
needed, so `config/` is discoverable and directly editable — open
config/mediafire.json and flip "use_proxy" to true/false. Editing by hand and
using --enable-proxy/--disable-proxy/--reset-proxy end up in the same place.

`use_proxy`, `use_aria2` and `max_downloads` (files at once, web UI only)
are the real settings today; the file is a plain dict so more keys can be added later (per-site timeout, retry
tuning, etc.) without a format change. "_site_default_use_proxy"/
"_site_default_use_aria2" are informational only — refreshed on every run
to show what "null" currently resolves to, never read back as a setting.
"""
import json
from pathlib import Path

CONFIG_DIR = Path("config")

_DEFAULTS = {"use_proxy": None, "use_aria2": None, "max_downloads": None}


def _path(name):
    return CONFIG_DIR / f"{name}.json"


def _load(name):
    path = _path(name)
    try:
        if path.exists():
            data = json.loads(path.read_text())
            return {**_DEFAULTS, **data}
    except Exception:
        pass
    return dict(_DEFAULTS)


def _save(name, data):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _path(name).write_text(json.dumps(data, indent=2) + "\n")
    except Exception:
        pass


def sync_config_file(name, site_default_use_proxy, site_default_use_aria2=None):
    """Create config/<name>.json if missing, and always refresh its
    "_site_default_use_proxy"/"_site_default_use_aria2" info fields —
    without ever touching whatever the user has actually set (including
    null). site_default_use_aria2=None (the CLI's call site, which has no
    concept of aria2 at all) leaves that field untouched entirely rather
    than stamping a misleading default over it."""
    data = _load(name)
    data["_site_default_use_proxy"] = site_default_use_proxy
    if site_default_use_aria2 is not None:
        data["_site_default_use_aria2"] = site_default_use_aria2
    _save(name, data)


def get_override(name):
    """True/False if config/<name>.json sets use_proxy explicitly, None
    if the file is missing or has it set to null (= site's own default)."""
    return _load(name).get("use_proxy")


def set_override(name, enabled):
    data = _load(name)
    data["use_proxy"] = enabled
    _save(name, data)


def clear_override(name):
    data = _load(name)
    data["use_proxy"] = None
    _save(name, data)


def get_aria2_override(name):
    """Same as get_override(), for use_aria2 (see core/base.py's
    use_aria2_by_default -- only meaningful on the no-proxy/direct path,
    aria2 vs. a single plain-requests connection)."""
    return _load(name).get("use_aria2")


def set_aria2_override(name, enabled):
    data = _load(name)
    data["use_aria2"] = enabled
    _save(name, data)


def clear_aria2_override(name):
    data = _load(name)
    data["use_aria2"] = None
    _save(name, data)


def get_max_downloads(name):
    """How many files of this site to download at once, or None for the
    site's own default."""
    value = _load(name).get("max_downloads")
    return value if isinstance(value, int) and value > 0 else None


def set_max_downloads(name, value):
    data = _load(name)
    data["max_downloads"] = value
    _save(name, data)


# ── upload account credentials (webui only — CLI never reads/writes this) ──
# Stored in the same config/<name>.json file, under "upload_account". Kept
# out of _DEFAULTS/sync_config_file on purpose: unlike use_proxy, most sites
# don't have one, and we don't want a stub {} written for sites that don't
# support uploads at all.

def get_upload_account(name):
    """The saved credentials dict for this site's upload account, or None."""
    return _load(name).get("upload_account")


def set_upload_account(name, creds):
    data = _load(name)
    data["upload_account"] = creds
    _save(name, data)


def clear_upload_account(name):
    data = _load(name)
    data.pop("upload_account", None)
    _save(name, data)
