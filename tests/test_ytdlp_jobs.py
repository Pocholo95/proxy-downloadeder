from proxy_downloader.webui import ytdlp_jobs

from conftest import wait_for


def test_failed_video_can_be_retried(tmp_path, monkeypatch):
    runs = []

    def run(self, job):
        runs.append(job.id)
        if len(runs) == 1:
            raise RuntimeError("caído")
        job.status = "done"

    monkeypatch.setattr(ytdlp_jobs.YtdlpManager, "_run_job", run)
    m = ytdlp_jobs.YtdlpManager(tmp_path / "dl", tmp_path / "state")
    job = m.create_job("https://example.com/v")
    wait_for(lambda: job.status == "error")
    m.retry_job(job.id)
    wait_for(lambda: job.status == "done")
    assert len(runs) == 2
