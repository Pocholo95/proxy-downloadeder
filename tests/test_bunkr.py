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
