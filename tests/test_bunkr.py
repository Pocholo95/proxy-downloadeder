from types import SimpleNamespace

from proxy_downloader.sites import bunkr


def test_signs_with_the_address_the_page_gives(monkeypatch):
    page = (r'<script>var jsCDN = "https:\/\/node.cdn.cr\/storage\/media\/a\u002db.mp4";'
            r'var signUrl = "https:\/\/sign-new.cdn.cr\/sign";</script>')
    signed = []

    def get(url, params=None, **kwargs):
        if params is None:
            return SimpleNamespace(status_code=200, text=page, raise_for_status=lambda: None)
        signed.append((url, params["path"]))
        return SimpleNamespace(status_code=200, json=lambda: {"token": "T", "ex": 9})

    monkeypatch.setattr(bunkr.requests, "get", get)

    url = bunkr.BunkrProvider().download_url("https://bunkr.cr/f/abc")

    assert signed == [("https://sign-new.cdn.cr/sign", "/storage/media/a-b.mp4")]
    assert url == "https://node.cdn.cr/storage/media/a-b.mp4?token=T&ex=9"


def test_album_is_read_from_a_single_page(monkeypatch):
    page = r'''<meta property="og:title" content="Perros &amp;amp; gatos"><script>window.albumFiles = [
{ id: 1 , name: "x-1.jpg", original: "It\'s \"uno\".jpg", slug: "aaa", type: "image", size: 10 , cdnEndpoint: "/x" },
{ id: 2 , name: "x-2.mp4", original: "dos.mp4", slug: "bbb", type: "video", size: 20 , cdnEndpoint: "/y" },
];</script>'''
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        return SimpleNamespace(status_code=200, text=page, raise_for_status=lambda: None)
    monkeypatch.setattr(bunkr.requests, "get", get)
    site = bunkr.BunkrProvider()

    files = site.resolve_folder("bunkr.cr:xyz")

    assert files == [("https://bunkr.cr/f/aaa", 'It\'s "uno".jpg'), ("https://bunkr.cr/f/bbb", "dos.mp4")]
    assert site.folder_info("bunkr.cr:xyz") == ("Perros & gatos", {'It\'s "uno".jpg': 10, "dos.mp4": 20})
    assert len(asked) == 1
