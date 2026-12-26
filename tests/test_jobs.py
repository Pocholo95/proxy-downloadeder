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
