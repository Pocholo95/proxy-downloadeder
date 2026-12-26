import pytest

from proxy_downloader.webui import files


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "dl"
    (root / "Viajes" / "Playa").mkdir(parents=True)
    (root / "Viajes" / "Playa" / "atardecer 01.jpg").write_text("x")
    (root / "notas.txt").write_text("x")
    return root


def test_search_finds_files_in_subfolders_by_words(root):
    found, truncated = files.search(root, "", "01 ATARDECER")
    assert [(e["rel"], e["kind"]) for e in found] == [("Viajes/Playa/atardecer 01.jpg", "image")]
    assert not truncated
    with pytest.raises(files.UnsafePath):
        files.search(root, "../", "x")


def test_thumbnail_is_made_once_per_version(root, tmp_path, monkeypatch):
    runs = []

    def ffmpeg(cmd, **_):
        runs.append(cmd)
        with open(cmd[-1], "wb") as f:
            f.write(b"jpg")
    monkeypatch.setattr(files.subprocess, "run", ffmpeg)
    rel = "Viajes/Playa/atardecer 01.jpg"
    first = files.thumbnail(root, rel, tmp_path / "thumbs")
    assert files.thumbnail(root, rel, tmp_path / "thumbs") == first and len(runs) == 1
    (root / rel).write_text("otra versión")
    assert files.thumbnail(root, rel, tmp_path / "thumbs") != first


def test_typed_folders_always_land_inside_downloads(root, tmp_path):
    for typed in ("series/uno", "/series/uno", str(root / "series" / "uno")):
        assert files.download_dir(root, typed) == str(root / "series" / "uno")
    assert files.download_dir(root, "") == str(root)
    with pytest.raises(ValueError):
        files.download_dir(root, "../fuera")
    saved = tmp_path / "jobs.json"
    saved.write_text('[{"output_dir": "series", "items": [{"dest_dir": "series/uno"}]}]')
    files.fix_saved_dirs(root, tmp_path)
    assert files.json.loads(saved.read_text()) == [
        {"output_dir": str(root / "series"), "items": [{"dest_dir": str(root / "series" / "uno")}]}]
