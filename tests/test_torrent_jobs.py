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


def test_downloads_only_the_chosen_files(tmp_path, monkeypatch):
    asked = {}

    def download(file, dest, dht, cancel, on_progress, log, select=None):
        asked.update(dest=dest, select=select)
        for name in ("a.txt", "sub/b.txt"):  # a shared piece touches both
            path = tmp_path / "otra" / "album" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        return True
    monkeypatch.setattr(torrent, "download", download)
    m = TorrentManager(tmp_path / "dl", tmp_path / "state")
    job = m.create_job(data=ALBUM, hold=True)
    assert [f["path"] for f in m.details(job.id)["files"]] == ["album/a.txt", "album/sub/b.txt"]
    m.start_job(job.id, files=[1], output_dir=str(tmp_path / "otra"))
    wait_for(lambda: job.status == "done")
    assert asked == {"dest": str(tmp_path / "otra"), "select": [1]}
    assert (job.total, job.file_count, job.all_files) == (3, 1, 2)
    assert [p.name for p in (tmp_path / "otra" / "album").iterdir()] == ["a.txt"]


def test_shares_until_the_ratio_is_reached(tmp_path, monkeypatch):
    sent = {"bytes": 0}

    def download(file, dest, dht, cancel, on_progress, log, **options):
        assert options == {"up_kb": 50}
        while not on_progress(7, 7, 0, 1, uploaded=sent["bytes"], complete=True):
            cancel.wait(0.01)
        return True
    monkeypatch.setattr(torrent, "download", download)
    m = TorrentManager(tmp_path / "dl", tmp_path / "state")
    m.set_defaults({"up_limit_kb": 50, "seed": True, "seed_ratio": 2})
    job = m.create_job(data=ALBUM)
    wait_for(lambda: job.status == "seeding")
    sent["bytes"] = 13                          # ratio 1.86 of 7 bytes
    wait_for(lambda: job.uploaded == 13)
    assert job.status == "seeding"
    m.set_limits(job.id, {"seed_ratio": 1.5})   # changed along the way
    wait_for(lambda: job.status == "done")


def test_idle_torrents_do_not_block_the_queue(tmp_path, monkeypatch):
    monkeypatch.setattr("proxy_downloader.webui.torrent_jobs.IDLE_SECS", 0.05)
    monkeypatch.setattr("proxy_downloader.webui.torrent_jobs.WORKERS", 1)

    def download(file, dest, dht, cancel, on_progress, log, **options):
        while "vivo" not in str(dest) and not cancel.wait(0.01):
            on_progress(0, 7, 0, 0)     # nobody shares it
        return not cancel.is_set()
    monkeypatch.setattr(torrent, "download", download)
    m = TorrentManager(tmp_path / "dl", tmp_path / "state")
    stuck = m.create_job(data=ALBUM)
    alive = m.create_job(data=ALBUM, output_dir=str(tmp_path / "vivo"))
    wait_for(lambda: alive.status == "done")
    assert stuck.status == "running"
    m.cancel(stuck.id)
    wait_for(lambda: stuck.status == "cancelled")
