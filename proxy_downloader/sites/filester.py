"""Filester site provider: https://filester.me / https://filester.gg
(same platform, filester.gg's own share pages redirect through filester.me).

Previously evaluated and rejected (see README) because the *v1* download-
resolve endpoint (`/api/public/download`) hands out a link on filester's
storage CDN (`fsc1.cdn.cr/d/<signed-token>`) that's gated by DataDome — a
commercial anti-bot WAF, not something solvable with local computation the
way e.g. FileDitch's proof-of-work is.

Revisited after finding https://github.com/sintaxx/filester-downloader,
which uses a *v2* endpoint (`/v2/api/public/download`) instead. It hands
out a link on the same CDN host but shaped differently
(`fsc1.cdn.cr/v2/<file>?token=...&download=true`) that is **not** behind
DataDome at all — verified live end-to-end against a real uploaded file
(HEAD, plain GET, and a Range GET all returned real bytes with no
challenge).

A folder (`/f/<slug>`) lists 24 files per page and repeats its subfolders on
every page. Checked against real public folders, with and without subfolders.

Protected content (`?password=...` in the link) shows a form on every page
until it's answered; from then on the session's cookies give access, to the
download API too.
"""
import base64
import html
import re
import time
from urllib.parse import quote

import requests

from ..config import TIMEOUT
from ..core.base import SiteProvider, FileUnavailable, PasswordRequired, keep_password, split_password
from ..core.registry import register
from ..ui import console

BASE   = "https://filester.me"
API_V2 = f"{BASE}/v2/api/public/download"
USER_AGENT = "Mozilla/5.0"

FILE_URL_RE   = re.compile(r'filester\.(?:me|gg|si)/d/([A-Za-z0-9]+)', re.I)
FOLDER_URL_RE = re.compile(r'filester\.(?:me|gg|si)/f/([A-Za-z0-9]+)', re.I)

# A folder page lists each file as an element carrying data-name/data-size
# plus either a click handler or an inline redirect exposing the file's own
# /d/<slug>.
FILE_ITEM_RE = re.compile(
    r'data-name="(?P<name>[^"]+)"[^>]*data-size="(?P<size>\d+)".*?'
    r"(?:window\.location\.href='/d/(?P<slug1>[^']+)'|downloadFile\('(?P<slug2>[^']+)'\))",
    re.S,
)
PAGE_LINK_RE = re.compile(r'\?page=(\d+)"[^>]*class="page-link"')
SUBFOLDER_RE = re.compile(r'href="/f/([A-Za-z0-9]+)"[^>]*class="subfolder-item"')
SHA256_RE    = re.compile(r'SHA-256</span>\s*<span[^>]*>\s*([0-9a-f]{64})', re.I)
PASSWORD_FORM_RE = re.compile(
    r'<form[^>]*id="password-form"[^>]*action="(?P<action>/[^"]+)".*?id="nonce"[^>]*value="(?P<nonce>[^"]+)"', re.S)
TITLE_RE     = re.compile(r'property="og:title" content="([^"]*)"')


class FilesterProvider(SiteProvider):
    name    = "filester"
    domains = ["filester.me", "filester.gg", "filester.si"]

    # No confirmed evidence either way for per-IP throttling on the v2 CDN
    # path — erring toward proxy-on like the other guest/free-tier cloud
    # hosts (Gofile, Pixeldrain, Mega) rather than Mediafire-style CDN.
    use_proxy_by_default = True

    def __init__(self):
        self._name_cache = {}

    def extract_file_id(self, line):
        line = line.strip()
        if not line or line.startswith("#"):
            return None
        m = FILE_URL_RE.search(line)
        return keep_password(m.group(1), line) if m else None

    def extract_folder_id(self, line):
        line = line.strip()
        if not line or line.startswith("#"):
            return None
        m = FOLDER_URL_RE.search(line)
        return keep_password(m.group(1), line) if m else None

    @staticmethod
    def _open(site_id):
        """(http, slug, password): protected content needs its own cookies."""
        slug, password = split_password(site_id)
        return requests.Session() if password else requests, slug, password

    def _page(self, http, path, password, page=1, proxies=None):
        """HTML of a file's or folder's page, giving the password if asked."""
        def get():
            r = http.get(BASE + path, params={"page": page} if page > 1 else None,
                         headers={"User-Agent": USER_AGENT}, proxies=proxies, timeout=TIMEOUT)
            r.raise_for_status()
            return r.text

        text = get()
        form = PASSWORD_FORM_RE.search(text)
        if not form:
            return text
        if not password:
            raise PasswordRequired()
        answer = f"{password}|{int(time.time() * 1000)}|{form['nonce']}"
        r = http.post(BASE + form["action"], proxies=proxies, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT},
                      data={"nonce": form["nonce"], "password": base64.urlsafe_b64encode(answer.encode()).decode()})
        r.raise_for_status()
        if PASSWORD_FORM_RE.search(r.text):
            raise PasswordRequired(wrong=True)
        return get()

    def resolve_folder(self, folder_id):
        try:
            http, slug, password = self._open(folder_id)
            title, files = self._list(http, slug, password, None, {slug})
        except PasswordRequired:
            raise
        except Exception as e:
            # Nothing rather than half of it: it would pass for the whole folder.
            console.print(f"[red]✗ Error resolving Filester folder {folder_id}: {e}[/red]")
            return []
        added = folder_id[len(slug):]  # the files need the password as well
        return self._listed(folder_id, title, [(fid + added, name, size) for fid, name, size in files])

    def _list(self, http, slug, password, prefix, seen):
        """(title, [(slug, name, size)]) of a folder with its subfolders,
        whose name goes in front of the files' like on Gofile."""
        files, subfolders, title, page = [], [], "", 1
        while True:
            text = self._page(http, f"/f/{slug}", password, page)
            if page == 1:
                m = TITLE_RE.search(text)
                title = html.unescape(m.group(1)).strip() if m else ""
                subfolders = SUBFOLDER_RE.findall(text)
                here = "" if prefix is None else f"{prefix} - {title}" if prefix else title
            for m in FILE_ITEM_RE.finditer(text):
                name = html.unescape(m.group("name"))
                files.append((m.group("slug1") or m.group("slug2"),
                              f"{here} - {name}" if here else name, int(m.group("size"))))
            # Every page also links back to the previous one.
            if not any(int(n) > page for n in PAGE_LINK_RE.findall(text)):
                break
            page += 1
        for sub in subfolders:
            if sub not in seen:
                seen.add(sub)
                files += self._list(http, sub, password, here, seen)[1]
        return title, files

    def download_url(self, file_id, proxies=None):
        http, slug, password = self._open(file_id)
        if password:
            self._page(http, f"/d/{slug}", password, proxies=proxies)
        r = http.post(API_V2, json={"file_slug": slug},
                           headers={**self.request_headers(file_id),
                                    "Accept": "application/json", "Content-Type": "application/json"},
                           proxies=proxies, timeout=TIMEOUT)
        if r.status_code == 404:
            raise FileUnavailable("Archivo no encontrado en Filester (borrado o link inválido)")
        if r.status_code == 403 and "E2007" in r.text:  # its code for protected files
            raise PasswordRequired()
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            return None  # unexpected shape — let the engine retry with another proxy

        server = str(data.get("server") or "").rstrip("/")
        file_path = str(data.get("file") or "")
        token = str(data.get("token") or "")
        if not (server and file_path and token):
            return None
        if data.get("name"):
            self._name_cache[file_id] = data["name"]
        return f"{server}/v2/{quote(file_path)}?token={quote(token)}&download=true"

    def expected_hash(self, file_id):
        try:
            http, slug, password = self._open(file_id)
            m = SHA256_RE.search(self._page(http, f"/d/{slug}", password))
        except (requests.RequestException, PasswordRequired):
            return None
        return m.group(1) if m else None

    def file_url(self, file_id):
        return f"https://filester.me/d/{file_id}"

    def request_headers(self, file_id):
        return {"User-Agent": USER_AGENT, "Referer": f"https://filester.me/d/{file_id}"}

    def suggest_filename(self, file_id):
        return self._name_cache.get(file_id)


register(FilesterProvider())
