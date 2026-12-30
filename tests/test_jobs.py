import json

from proxy_downloader.webui import jobs

from conftest import ALBUM, FILE, finished, wait_for


def test_cancel_while_resolving_a_held_job_stays_cancelled(make_manager, monkeypatch, gate):
    m = make_manager()
    build = m._build_items
    monkeypatch.setattr(m, "_build_items", lambda job: (gate.wait(5), build(job))[1])
    job = m.create_job("auto", FILE, hold=True)
    wait_for(lambda: job.status == "resolving")
    m.cancel(job.id)
    gate.set()
    wait_for(lambda: job.status in ("held", "cancelled"))
    assert job.status == "cancelled"


def test_broken_folder_does_not_stop_the_batch(make_manager, monkeypatch, bunkr, downloads):
    def boom(_):
        raise RuntimeError("HTTP 503")
    monkeypatch.setattr(bunkr, "resolve_folder", boom)
    m = make_manager()
    job = m.create_job("batch", f"{ALBUM}\n{FILE}")
    wait_for(finished(job))
    assert downloads == [FILE]
    assert job.status == "done_with_errors"
    assert ALBUM in job.error


def test_retry_resolves_again_when_the_link_was_never_read(make_manager, monkeypatch, bunkr, downloads):
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [])
    m = make_manager()
    job = m.create_job("auto", ALBUM)
    wait_for(finished(job))
    assert job.status == "error"

    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [("f1", "uno.jpg")])
    m.retry_job(job.id)
    wait_for(finished(job))
    assert job.status == "done" and downloads == ["f1"]


def test_folder_already_on_disk_is_done_not_error(make_manager, monkeypatch, bunkr, downloads):
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [("f1", "uno.jpg")])
    monkeypatch.setattr(bunkr, "check_size", lambda _: 3)
    m = make_manager()
    sub = m.base_output_dir / bunkr.extract_folder_id(ALBUM).replace(":", "_")
    monkeypatch.setattr(jobs, "_resolve_folder_jobs", lambda *a: ([], sub))
    job = m.create_job("auto", ALBUM)
    wait_for(finished(job))
    assert job.status == "done" and downloads == []


def test_queued_job_survives_a_restart(make_manager, tmp_path, downloads):
    pending = jobs.Job("q1", "file", FILE, str(tmp_path / "dl"), "auto", 100)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "jobs.json").write_text(json.dumps([pending.to_persist_dict()]))
    job = make_manager().get("q1")
    wait_for(finished(job))
    assert job.status == "done" and downloads == [FILE]


def test_clearing_only_done_keeps_failed_jobs(make_manager, monkeypatch, bunkr):
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [])
    m = make_manager()
    good, bad = m.create_job("auto", FILE), m.create_job("auto", ALBUM)
    wait_for(finished(bad))
    assert good.status == "done"
    m.clear_finished(only_done=True)
    assert m.list_jobs() == [bad]


def test_gofile_folders_use_their_name_and_never_mix(make_manager, monkeypatch, downloads):
    remote = {"type": "folder", "id": "uuid", "code": "AbC123", "name": "Vacaciones",
              "children": {"f1": {"type": "file", "id": "f1", "name": "uno.jpg", "size": 3}}}
    gofile = jobs.registry.get("gofile")
    monkeypatch.setattr(gofile, "_get_content", lambda *a, **k: remote)
    monkeypatch.setattr(gofile, "check_size", lambda _: 3)
    m = make_manager()

    def folder():
        job = m.create_job("auto", "https://gofile.io/d/AbC123", proxy_mode="no-proxy")
        wait_for(finished(job))
        assert job.status == "done"
        return job.items[0]["dest_dir"] if job.items else None

    base = m.base_output_dir
    assert folder() == str(base / "Vacaciones")
    (base / "Vacaciones" / "uno.jpg").write_text("otro archivo")
    assert folder() == str(base / "Vacaciones (2)")
    remote["name"] = "AbC123"
    assert folder() == str(base)


def test_downloads_at_once_respect_the_total_and_each_site(make_manager, monkeypatch, gate):
    running, peak = [], []

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        running.append(provider.name)
        peak.append(sorted(running))
        gate.wait(5)
        running.remove(provider.name)
        return True, None
    monkeypatch.setattr(jobs, "download_direct", fake)
    monkeypatch.setattr(jobs, "download_direct_requests", fake)
    gofile = jobs.registry.get("gofile")
    monkeypatch.setattr(gofile, "resolve_folder", lambda _: [(f"g{i}", f"{i}.jpg") for i in range(5)])
    m = make_manager()
    m.set_max_downloads(4)
    m.set_site_max_downloads("gofile", 2)
    made = [m.create_job("auto", "https://gofile.io/d/AbC123", proxy_mode="no-proxy"),
            m.create_job("file", FILE), m.create_job("file", FILE + "2")]
    wait_for(lambda: len(running) == 3)          # bunkr's default is one
    assert sorted(running) == ["bunkr", "gofile", "gofile"]
    m.set_site_max_downloads("bunkr", 5)         # applies right away
    wait_for(lambda: len(running) == 4)
    gate.set()
    wait_for(lambda: all(finished(j)() for j in made))
    assert {j.status for j in made} == {"done"} and max(map(len, peak)) == 4


def test_same_name_from_two_links_is_not_overwritten(make_manager, monkeypatch, gate):
    names = []

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        try:
            progress_cb("downloading", filename=hint or "video.mp4")
        except jobs.Cancelled:
            return False, "cancelled"
        names.append(hint or "video.mp4")
        gate.wait(5)
        return True, None
    monkeypatch.setattr(jobs, "download_direct_requests", fake)
    m = make_manager()
    m.set_site_max_downloads("bunkr", 2)
    made = [m.create_job("file", FILE), m.create_job("file", FILE + "2")]
    wait_for(lambda: len(names) == 2)
    gate.set()
    wait_for(lambda: all(finished(j)() for j in made))
    assert sorted(names) == ["video (2).mp4", "video.mp4"]


def test_missing_file_can_be_queued_while_the_job_runs(make_manager, monkeypatch, bunkr, gate):
    outcome = {"f1": (False, 500), "f2": (True, None)}

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        gate.wait(5)
        return outcome[file_id]
    monkeypatch.setattr(jobs, "download_direct_requests", fake)
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [("f1", "uno.jpg"), ("f2", "dos.jpg")])
    m = make_manager()
    jobs.download_history.record(m.state_dir, "bunkr", "f1", m.base_output_dir / "perdido.jpg")
    job = m.create_job("auto", ALBUM)
    wait_for(lambda: job.status == "running")
    assert job.items[0]["status"] == "needs_confirm"
    m.resolve_item(job.id, 0, "redownload")
    assert job.items[0]["status"] == "queued"
    gate.set()
    wait_for(finished(job))
    assert [it["status"] for it in job.items] == ["failed", "done"]
    outcome["f1"] = (True, None)
    m.retry_job(job.id)                          # doesn't ask all over again
    wait_for(finished(job))
    assert job.status == "done"


def test_jobs_share_one_proxy_list_and_save_together(make_manager, monkeypatch):
    built, saved = [], []
    monkeypatch.setattr(jobs.proxy_sources, "build_pool", lambda _: (built.append(1) or object(), None))
    monkeypatch.setattr(jobs, "download_file", lambda *a, **k: (True, None))
    monkeypatch.setattr(jobs, "SAVE_EVERY", 0.2)
    real = jobs.Job.to_persist_dict
    monkeypatch.setattr(jobs.Job, "to_persist_dict", lambda self: saved.append(self.id) or real(self))
    m = make_manager()
    made = [m.create_job("file", FILE + str(i), proxy_mode="proxy") for i in range(4)]
    wait_for(lambda: all(finished(j)() for j in made))
    assert len(built) == 1
    wait_for(lambda: m._jobs_file.exists() and [j["status"] for j in json.loads(m._jobs_file.read_text())] == ["done"] * 4)
    assert len(saved) <= 12                      # three saves at most, not one per change


def test_corrupt_files_are_replaced_by_link_or_name(make_manager, monkeypatch, bunkr):
    gone = {"viejo", "perdido"}

    def fake(provider, file_id, dest, hint, progress_cb=None, cancel_event=None):
        if file_id in gone:
            progress_cb("failed", message="HTTP 404")
            return False, 404
        new = jobs.Path(dest, hint)
        new.write_text(f"bueno {file_id}")
        progress_cb("done", filename=hint, path=str(new))
        return True, None
    monkeypatch.setattr(jobs, "download_direct_requests", fake)
    monkeypatch.setattr(bunkr, "resolve_folder", lambda _: [("f1", "uno.jpg"), ("nuevo", "dos.jpg")])
    m = make_manager()
    folder = m.base_output_dir / "album"
    folder.mkdir()
    paths = [folder / n for n in ("uno.jpg", "dos.jpg", "tres.jpg", "ajeno.jpg")]
    for path, file_id in zip(paths, ("f1", "viejo", "perdido", None)):
        path.write_text("roto")
        if file_id:
            jobs.download_history.record(m.state_dir, "bunkr", file_id, path, "bunkr.si:xyz")
    job, unknown = m.redownload_files(paths)
    wait_for(finished(job))
    assert unknown == ["ajeno.jpg"]
    assert [it["status"] for it in job.items] == ["done", "done", "failed"]
    assert [p.read_text() for p in paths] == ["bueno f1", "bueno nuevo", "roto", "roto"]
    assert "Ya no está en el sitio" in job.items[2]["message"]
    assert len(list(folder.iterdir())) == 4
    assert jobs.download_history.lookup(m.state_dir, "bunkr", "nuevo") == str(paths[1])
    assert jobs.download_history.lookup(m.state_dir, "bunkr", "viejo") is None


def test_records_follow_moved_and_renamed_files(tmp_path):
    history = jobs.download_history
    history.record(tmp_path, "bunkr", "f1", tmp_path / "a" / "uno.jpg")
    history.moved(tmp_path, tmp_path / "a", tmp_path / "b" / "a")
    history.moved(tmp_path, tmp_path / "b" / "a" / "uno.jpg", tmp_path / "b" / "a" / "otro.jpg")
    entry = history.find_file(tmp_path, tmp_path / "b" / "a" / "otro.jpg")
    assert (entry["file_id"], entry["name"]) == ("f1", "uno.jpg")


def test_a_paused_queue_starts_nothing_until_resumed(make_manager, downloads):
    m = make_manager()
    m.set_paused(True)
    job = m.create_job("auto", FILE)
    wait_for(lambda: job.ready)
    after = make_manager()  # still paused after a restart
    assert after.paused and downloads == []
    m.set_paused(False)
    wait_for(finished(job))
    assert downloads == [FILE]


def test_a_download_cut_by_a_restart_goes_on(make_manager, tmp_path, bunkr, downloads):
    m = make_manager()
    cut = jobs.Job("c1", "folder", ALBUM, str(tmp_path / "dl"), "auto", 100)
    cut.status = "running"
    cut.items = [m._mk_item(bunkr, f, f"{f}.jpg", tmp_path / "dl") for f in ("listo", "medias", "falta")]
    cut.items[0]["status"], cut.items[1]["status"] = "done", "running"
    (tmp_path / "state" / "jobs.json").write_text(json.dumps([cut.to_persist_dict()]))
    job = make_manager().get("c1")
    wait_for(finished(job))
    assert job.status == "done" and sorted(downloads) == ["falta", "medias"]
