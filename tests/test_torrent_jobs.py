import pytest

from proxy_downloader.core import torrent
from proxy_downloader.webui.torrent_jobs import TorrentManager

from conftest import wait_for

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=demo"
ALBUM = b"d4:infod5:filesld6:lengthi3e4:pathl5:a.txteed6:lengthi4e4:pathl3:sub5:b.txteee4:name5:album6:pieces0:ee"


def test_magnet_downloads_and_reports_its_content(tmp_path, monkeypatch):
    def download(file, dest, dht, cancel, on_progress, log):
        assert file.read_bytes() == ALBUM
        on_progress(5, 7, 100, 2)
        return True
    monkeypatch.setattr(torrent, "fetch_metadata", lambda *a: ALBUM)
    monkeypatch.setattr(torrent, "download", download)
    m = TorrentManager(tmp_path / "dl", tmp_path / "state")
    job = m.create_job(MAGNET, hold=True)
    assert job.name == "demo"
    wait_for(lambda: job.status == "held")
    m.start_job(job.id)
    wait_for(lambda: job.status == "done")
    assert (job.name, job.file_count, job.bytes_done, job.total) == ("album", 2, 7, 7)


def test_rejects_files_outside_the_download_folder():
    with pytest.raises(torrent.TorrentError):
        torrent.parse(ALBUM.replace(b"3:sub", b"2:.."))


def test_does_not_overwrite_an_unrelated_file(tmp_path, monkeypatch):
    monkeypatch.setattr(torrent, "fetch_metadata", lambda *a: ALBUM)
    mine = tmp_path / "dl" / "album" / "a.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("contenido mío")
    job = TorrentManager(tmp_path / "dl", tmp_path / "state").create_job(MAGNET)
    wait_for(lambda: job.status == "error")
    assert "album/a.txt" in job.error
