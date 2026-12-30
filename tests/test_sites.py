"""What each site module makes of the site's answers, without the network."""
import hashlib
from types import SimpleNamespace

import pytest

from proxy_downloader.sites import filester, gofile, mediafire
from proxy_downloader.core import PasswordRequired, registry


def answer(text="", data=None, status=200):
    return SimpleNamespace(status_code=status, text=text, url="", json=lambda: data, raise_for_status=lambda: None)


def test_filester_reads_every_page_and_subfolder_once(monkeypatch):
    def file(slug, name):
        return f'<div class="file-item" data-name="{name}" data-size="5" onclick="window.location.href=\'/d/{slug}\'">'

    def link(n):
        return f'<a href="?page={n}" class="page-link">x</a>'
    title = '<meta property="og:title" content="{}">'
    sub = '<a href="/f/sub" class="subfolder-item">'
    pages = {("top", 1): title.format("Perros &amp; gatos") + file("a", "1.jpg") + sub + link(2),
             ("top", 2): file("b", "2.jpg") + sub + link(1),
             ("sub", 1): title.format("Fotos") + file("c", "1.jpg")}
    monkeypatch.setattr(filester.requests, "get", lambda url, params=None, **k: answer(
        pages[url.rsplit("/", 1)[1], (params or {}).get("page", 1)]))

    site = filester.FilesterProvider()

    assert site.resolve_folder("top") == [("a", "1.jpg"), ("b", "2.jpg"), ("c", "Fotos - 1.jpg")]
    assert site.folder_info("top") == ("Perros & gatos", {"1.jpg": 5, "2.jpg": 5, "Fotos - 1.jpg": 5})


def test_mediafire_includes_subfolders(monkeypatch):
    content = {("top", "files"): [{"quickkey": "a", "filename": "1.zip", "size": "7"}],
               ("top", "folders"): [{"folderkey": "sub", "name": "Extra"}],
               ("sub", "files"): [{"quickkey": "b", "filename": "2.zip", "size": "8"}], ("sub", "folders"): []}

    def get(url, params, **kwargs):
        if url.endswith("get_info.php"):
            return answer(data={"response": {"result": "Success", "folder_info": {"name": "Cosas"}}})
        kind = params["content_type"]
        return answer(data={"response": {"result": "Success", "folder_content": {
            kind: content[params["folder_key"], kind], "more_chunks": "no"}}})
    monkeypatch.setattr(mediafire.requests, "get", get)

    site = mediafire.MediafireProvider()

    assert site.resolve_folder("top") == [("a", "1.zip"), ("b", "Extra - 2.zip")]
    assert site.folder_info("top") == ("Cosas", {"1.zip": 7, "Extra - 2.zip": 8})


@pytest.mark.parametrize("button", ['href="https://dl/x.zip"',
                                    'href="javascript:void(0)" data-scrambled-url="aHR0cHM6Ly9kbC94LnppcA=="'])
def test_mediafire_link_of_the_button(monkeypatch, button):
    site = mediafire.MediafireProvider()
    monkeypatch.setattr(site, "_get_info", lambda _: None)
    monkeypatch.setattr(mediafire.requests, "get", lambda *a, **k: answer(f'<a {button} id="downloadButton">'))
    assert site.download_url("x") == "https://dl/x.zip"


def test_gofile_renews_its_account_and_reads_every_page(monkeypatch):
    tokens = iter(["viejo", "nuevo"])
    monkeypatch.setattr(gofile.requests, "post", lambda *a, **k: answer(
        data={"status": "ok", "data": {"token": next(tokens)}}))

    def get(url, params, headers, **kwargs):
        if headers["Authorization"] == "Bearer viejo":
            return answer(status=401)
        n = params["page"]
        return answer(data={"status": "ok", "metadata": {"hasNextPage": n < 2}, "data": {
            "type": "folder", "id": "u", "name": "Fotos",
            "children": {f"f{n}": {"type": "file", "id": f"f{n}", "name": f"{n}.jpg", "size": n}}}})
    monkeypatch.setattr(gofile.requests, "get", get)

    assert gofile.GofileProvider().resolve_folder("AbC") == [("f1", "1.jpg"), ("f2", "2.jpg")]


@pytest.mark.parametrize("url, site, file_id", [
    ("https://pixeldrain.net/u/abc", "pixeldrain", "abc"),
    ("https://pixeldra.in/u/abc", "pixeldrain", "abc"),
    ("https://filester.si/d/abc", "filester", "abc"),
    ("https://www.mediafire.com/?abc", "mediafire", "abc"),
    ("https://bunkrrr.org/f/abc", "bunkr", "https://bunkrrr.org/f/abc"),
])
def test_other_addresses_of_the_same_sites(url, site, file_id):
    provider = registry.detect(url)
    assert (provider.name, provider.extract_file_id(url)) == (site, file_id)


def test_gofile_password_goes_with_the_link(monkeypatch):
    asked = []

    def get(url, params, **kwargs):
        asked.append((url.rsplit("/", 1)[1], params.get("password")))
        status = "passwordOk" if params.get("password") else "passwordRequired"
        return answer(data={"status": "ok", "data": {
            "type": "folder", "id": "u", "name": "Fotos", "passwordStatus": status,
            "children": {"f1": {"type": "file", "id": "f1", "name": "1.jpg", "size": 1}}}})
    monkeypatch.setattr(gofile.requests, "get", get)
    site = gofile.GofileProvider()
    site._token = "t"

    folder = site.extract_folder_id("https://gofile.io/d/AbC?password=hola")

    assert site.resolve_folder(folder) == [("f1?password=hola", "1.jpg")]
    assert asked == [("AbC", hashlib.sha256(b"hola").hexdigest())]
    with pytest.raises(PasswordRequired):
        site.resolve_folder(site.extract_folder_id("https://gofile.io/d/AbC"))
