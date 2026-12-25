import threading
import time

import pytest

from proxy_downloader import site_prefs, sites  # noqa: F401  (registers the providers)
from proxy_downloader.core import registry
from proxy_downloader.webui import jobs

FILE = "https://bunkr.si/f/abc"
ALBUM = "https://bunkr.si/a/xyz"


def wait_for(condition, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timeout esperando la condición")


def finished(job):
    return lambda: job.status in jobs.TERMINAL_STATUSES


@pytest.fixture
def downloads(monkeypatch):
    """Replaces the real engines: records the file ids, never hits the network."""
    seen = []

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        seen.append(file_id)
        return True, None

    monkeypatch.setattr(jobs, "download_direct", fake)
    monkeypatch.setattr(jobs, "download_direct_requests", fake)
    return seen


@pytest.fixture
def make_manager(tmp_path, monkeypatch, downloads):
    monkeypatch.setattr(site_prefs, "CONFIG_DIR", tmp_path / "config")
    return lambda: jobs.JobManager(tmp_path / "dl", tmp_path / "state")


@pytest.fixture
def bunkr():
    return registry.get("bunkr")


@pytest.fixture
def gate():
    return threading.Event()
