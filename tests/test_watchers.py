import json

import pytest

from proxy_downloader.webui import watchers

from conftest import ALBUM, finished, wait_for


@pytest.fixture
def watch(make_manager, monkeypatch):
    """A WatcherManager whose scheduler never runs: tests call _check()."""
    monkeypatch.setattr(watchers.WatcherManager, "_loop", lambda self: None)

    def build():
        jobs = make_manager()
        return watchers.WatcherManager(jobs.state_dir, jobs)
    return build


def test_discoveries_survive_checks_without_news(watch, monkeypatch, bunkr):
    remote = [("f1", "uno.jpg")]
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: list(remote))
    m = watch()
    wid = m.add(ALBUM)["id"]

    def check():
        m._check(wid)
        wait_for(finished(m.jobs.get(m._watchers[wid]["last_job_id"])))
        return m.list()[0]

    assert check()["latest"] is None            # the initial download isn't news
    remote.append(("f2", "dos.jpg"))
    assert check()["latest"]["names"] == ["dos.jpg"]
    # Nothing was written to disk, so both files are fetched again: retries,
    # not discoveries.
    w = check()
    assert (w["last_new"], w["retrying"], w["quiet_checks"]) == (0, 2, 1)
    assert w["latest"]["names"] == ["dos.jpg"]
    assert [b["initial"] for b in m.finds(wid)] == [False, True]


def test_old_watchers_get_their_past_discoveries_from_history(watch, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    folder = tmp_path / "dl" / "album"
    (state / "watchers.json").write_text(json.dumps([{
        "id": "w1", "url": ALBUM, "site": "bunkr", "folder_id": "bunkr.si:xyz", "dir_name": "album",
        "output_dir": str(tmp_path / "dl"), "interval_hours": 24, "enabled": True, "created_at": 1,
        "last_check": 1, "next_check": 9e9, "remote_count": 3, "last_job_id": None}]))
    day = 86400
    (state / "download_history.json").write_text(json.dumps({
        f"bunkr:{n}": {"path": str(folder / n), "recorded_at": at}
        for n, at in [("a", day), ("b", day + 60), ("c", 3 * day)]}))
    m = watch()
    w = m.list()[0]
    assert (w["initial_count"], w["latest"]["names"], w["latest"]["at"]) == (2, ["c"], 3 * day)
    assert m.finds("w1")[0]["files"][0]["status"] == "gone"


def test_finds_carry_the_link_of_each_file(watch, monkeypatch, bunkr):
    page = "https://bunkr.si/f/uno"
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [(page, "uno.jpg")])
    m = watch()
    wid = m.add(ALBUM)["id"]
    m._check(wid)
    assert m.finds(wid)[0]["files"][0]["url"] == page
    assert watchers.registry.get("gofile").file_url("abc") == "https://gofile.io/d/abc"


def test_two_links_share_a_folder_without_repeating_or_losing_files(watch, monkeypatch, bunkr):
    remote = {"bunkr.si:xyz": [("a1", "uno.jpg"), ("a2", "dos.jpg")],
              "bunkr.si:otro": [("b1", "uno.jpg"), ("b2", "dos.jpg"), ("b3", "tres.jpg")]}
    text = {"a1": "perro", "a2": "gato", "b1": "perro", "b2": "otro perro", "b3": "tres"}
    monkeypatch.setattr(bunkr, "resolve_folder", lambda fid: remote[fid])
    monkeypatch.setattr(bunkr, "check_size", lambda fid: len(text[fid]))
    fetched = []

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        path = watchers.Path(dest, hint)
        path.write_text(text[file_id])
        fetched.append(file_id)
        progress_cb("done", filename=hint, path=str(path))
        return True, None
    monkeypatch.setattr("proxy_downloader.webui.jobs.download_direct_requests", fake)
    m = watch()

    def check(wid):
        m._check(wid)
        wait_for(finished(m.jobs.get(m._watchers[wid]["last_job_id"])))
    first = m.add(ALBUM, name="Perritos")["id"]
    check(first)
    second = m.add("https://bunkr.si/a/otro", join=first)["id"]
    check(second)
    folder = m.jobs.base_output_dir / "Perritos"
    assert {p.name: p.read_text() for p in folder.iterdir()} == {
        "uno.jpg": "perro", "dos.jpg": "gato", "dos (2).jpg": "otro perro", "tres.jpg": "tres"}
    (folder / "uno.jpg").unlink()                # deleted on purpose: neither link brings it back
    check(first)
    check(second)
    assert sorted(fetched) == ["a1", "a2", "b2", "b3"]
