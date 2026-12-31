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


@pytest.mark.parametrize("cuts", [1, 99])
def test_a_server_that_cannot_be_reached_is_asked_again(tmp_path, monkeypatch, cuts):
    asked, reports = [], []

    def head(*args, **kwargs):
        asked.append(1)
        if len(asked) <= cuts:
            raise downloader.requests.exceptions.ConnectionError("Failed to resolve")
        return SimpleNamespace(status_code=200, headers={"Content-Length": "4"})

    def fetch(url, dest, **kwargs):
        dest.write_bytes(b"hola")
        return "done", None
    monkeypatch.setattr(downloader.requests, "head", head)
    monkeypatch.setattr(downloader.aria2, "fetch", fetch)
    monkeypatch.setattr(downloader.time, "sleep", lambda _: None)
    site = SimpleNamespace(download_url=lambda *a, **k: "https://x/f", request_headers=lambda _: {},
                           expected_hash=lambda _: None, postprocess=lambda *a: True)

    ok, _ = downloader.download_direct(site, "id", tmp_path, "a.bin",
                                       progress_cb=lambda status, **info: reports.append((status, info.get("message"))))

    assert ok is (cuts == 1)
    assert len(asked) == (2 if ok else len(downloader.REACH_WAITS) + 1)
    assert reports[-1] == (("done", None) if ok else ("failed", downloader.UNREACHABLE))


def test_an_error_page_is_not_taken_for_the_file(tmp_path, monkeypatch):
    """A busy server's 503 says 166 bytes: that's its page, not the file."""
    mine = tmp_path / "a.bin"
    mine.write_bytes(b"ya estaba aqui")
    answers = [SimpleNamespace(status_code=503, headers={"Content-Length": "5"}),
               SimpleNamespace(status_code=200, headers={"Content-Length": "14"})]
    waits = []
    monkeypatch.setattr(downloader.requests, "head", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(downloader.time, "sleep", waits.append)
    site = SimpleNamespace(download_url=lambda *a, **k: "https://x/f", request_headers=lambda _: {})

    assert downloader.download_direct(site, "id", tmp_path, "a.bin") == (True, None)
    assert waits == [downloader.REACH_WAITS[0]]
    assert mine.read_bytes() == b"ya estaba aqui"


def test_a_part_left_by_aria2_is_not_continued_as_if_it_had_no_gaps(tmp_path, monkeypatch):
    data = b"0123456789"
    (tmp_path / "a.bin.part").write_bytes(b"01\0\0\0\0\0\0")  # split download: gaps inside
    (tmp_path / "a.bin.part.aria2").write_bytes(b"control")

    def get(*args, headers, **kwargs):
        start = int(headers.get("Range", "bytes=0-")[6:-1])
        return SimpleNamespace(status_code=206 if start else 200, headers={},
                               iter_content=lambda chunk_size: [data[start:]], close=lambda: None)
    monkeypatch.setattr(downloader.requests, "head", lambda *a, **k: SimpleNamespace(
        status_code=200, headers={"Content-Length": str(len(data))}))
    monkeypatch.setattr(downloader.requests, "get", get)
    site = SimpleNamespace(download_url=lambda *a, **k: "https://x/f", request_headers=lambda _: {},
                           expected_hash=lambda _: None, postprocess=lambda *a: True)

    assert downloader.download_direct_requests(site, "id", tmp_path, "a.bin")[0]
    assert (tmp_path / "a.bin").read_bytes() == data
    assert [f.name for f in tmp_path.iterdir()] == ["a.bin"]
