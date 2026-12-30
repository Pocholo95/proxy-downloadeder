import hashlib
from types import SimpleNamespace

import pytest

from proxy_downloader.core import downloader


@pytest.mark.parametrize("good", [True, False])
def test_a_file_that_fails_its_hash_is_not_kept(tmp_path, monkeypatch, good):
    data = b"contenido"
    gets = []

    def get(*args, **kwargs):
        gets.append(1)
        return SimpleNamespace(status_code=200, headers={}, iter_content=lambda chunk_size: [data], close=lambda: None)
    monkeypatch.setattr(downloader.requests, "head", lambda *a, **k: SimpleNamespace(
        status_code=200, headers={"Content-Length": str(len(data))}))
    monkeypatch.setattr(downloader.requests, "get", get)
    monkeypatch.setattr(downloader.time, "sleep", lambda _: None)
    site = SimpleNamespace(download_url=lambda *a, **k: "https://x/f", request_headers=lambda _: {},
                           expected_hash=lambda _: hashlib.md5(data if good else b"otro").hexdigest(),
                           postprocess=lambda *a: True)

    ok, _ = downloader.download_direct_requests(site, "id", tmp_path, "a.bin")

    assert ok is good
    assert [f.name for f in tmp_path.iterdir()] == (["a.bin"] if good else [])
    assert len(gets) == (1 if good else downloader.MAX_BAD_HASHES)
