import json
import sys

import pytest

from proxy_downloader.webui import duplicates, files

from conftest import wait_for

# Stands in for vdf-cli: writes the JSON it was given to --output.
FAKE = """
import sys
sys.stderr.write("[scan] File enumeration complete.\\n\\r[ 50%] 1/2  ETA 0m01s  a.mp4    \\r[100%] 2/2  ETA ...    ")
if {fail}:
    sys.exit("disco lleno")
open(sys.argv[sys.argv.index("--output") + 1], "w").write({out!r})
"""


def item(path, frame, bitrate):
    return {"Path": str(path), "SizeLong": path.stat().st_size, "Similarity": 99.61, "Duration": "01:00:02.5000000",
            "FrameSize": frame, "Format": "h264", "BitRateKbs": bitrate}


@pytest.fixture
def finder(tmp_path, monkeypatch):
    root = tmp_path / "dl"
    (root / "sub").mkdir(parents=True)
    for name in ("chico.mp4", "sub/grande.mkv", "torrent.mp4"):
        (root / name).write_text(name)
    root = root.resolve()
    raw = [{"GroupId": "g", "Items": [item(root / "chico.mp4", "640x360", 900), item(root / "sub/grande.mkv", "1920x1080", 800),
                                      item(root / "torrent.mp4", "1920x1080", 9000)]}]
    f = duplicates.DuplicateFinder(root, tmp_path / "state", lambda: [root / "torrent.mp4"])
    monkeypatch.setattr(duplicates, "VDF_BIN", sys.executable)
    real = f._command

    def use(fail=False):
        code = FAKE.format(fail=fail, out=json.dumps(raw))
        f._command = lambda *a: [sys.executable, "-c", code, *real(*a)]
    use()
    f.use = use
    return f


def test_scan_reports_groups_best_copy_first(finder):
    finder.start()
    wait_for(lambda: finder.status()["status"] != "running")
    assert finder.status() == {"status": "done", "error": None, "path": "", "percent": 100, "done": 2, "total": 2}
    group, = finder.results()["groups"]
    # The torrent still downloading is left out.
    assert [i["path"] for i in group["items"]] == ["sub/grande.mkv", "chico.mp4"]
    assert group["items"][0]["duration"] == 3602.5
    (finder.root / "chico.mp4").unlink()
    assert finder.results()["groups"] == []


def test_failed_scan_keeps_the_last_results(finder):
    finder.start()
    wait_for(lambda: finder.status()["status"] == "done")
    finder.use(fail=True)
    finder.start()
    wait_for(lambda: finder.status()["status"] == "error")
    assert "disco lleno" in finder.status()["error"]
    assert len(finder.results()["groups"]) == 1
    with pytest.raises(files.UnsafePath):
        finder.start("../")


def test_deep_scan_turns_the_ai_on_only_when_asked(finder):
    seen = []
    command = finder._command
    finder._command = lambda *a: seen.append(command(*a)) or seen[-1]
    for deep in (False, True):
        finder.start(deep=deep)
        wait_for(lambda: finder.status()["status"] == "done")
    assert ["--ai-matching" in cmd for cmd in seen] == [False, True]
    assert finder.status()["deep"]
