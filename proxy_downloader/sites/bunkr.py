"""Bunkr site provider: https://bunkr.si and its many mirror domains
(bunkr.sk, .ph, .cr, .is, .to, ...) — Bunkr rotates/adds TLDs over time to
dodge blocking, so `owns()` is overridden to match any host whose
second-level domain is "bunkr", rather than a fixed domains list that would
go stale.

Reverse-engineered from https://github.com/Lysagxra/BunkrDownloader
(verified live against real album/file/archive pages while building this,
since Bunkr doesn't publish an API):

  - An album page (`/a/<id>`) lists item pages (`/f|i|v/<slug>`) as anchor
    tags, plus an optional pagination nav for more pages.
  - Each item page usually embeds `var jsCDN = "https://<node>.cdn.cr/storage
    /media/<file>"` in an inline <script> — that's the real (unsigned) CDN
    path. Some asset types (seen on .zip archives in testing) don't have
    that var; those instead carry a `data-file-id` on a <script> tag, which
    resolves via `POST https://dl.bunkr.cr/api/_001_v2 {"id": file_id}` ->
    `{"mediafiles": base_url, "path": path}`.
  - Either way, the resulting path then needs signing:
    `GET <signUrl>?path=<path>` -> `{"token", "ex"}`,
    appended as `?token=...&ex=...` to the CDN URL. That signed link is
    short-lived, so (like Mediafire/FileDitch) it's resolved fresh on every
    download attempt rather than cached. Bunkr moves the signing host (the
    old glb-apisign.cdn.cr started answering 403 to everything in December
    2026); the item page says the current one in `var signUrl`, so that one
    wins and SIGN_API is only for pages that don't carry it.
  - A pasted batch can also contain links copied straight off a CDN node
    (`cdn.bunkr.ru`, `cdn3.bunkr.ru`, `cdn4.bunkr.ru`, ...) instead of an
    item page — e.g. right-click "copy video address" on the page's
    <video>/<img>, or a "direct link" button some clients expose. These are
    a different CDN namespace from the `*.cdn.cr` nodes jsCDN/the sign API
    deal in above, and are already the final link — nothing to scrape or
    sign, download_url() below just uses them verbatim.
  - An album page's item cards only link to the item page
    (`/f|i|v/<slug>`) — the slug is an opaque id, NOT the real filename
    (confirmed against Lysagxra/BunkrDownloader: it fetches every item page
    and reads a `<h1 class="...text-subs...">` tag for the real name,
    there's no shortcut in that listing). But the album's advanced view
    (`?advanced=1`) carries every file, of all its pages, in a
    `window.albumFiles` script with real name, size and slug, so
    resolve_folder() reads that. The item-by-item way is only its fallback.

None of this is bypassing real security — same access a browser gets for a
public link, just automated; no anti-bot/PoW/CAPTCHA was hit in testing.
"""
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse, urlunparse

import requests

from ..config import TIMEOUT
from ..core.base import SiteProvider, FileUnavailable
from ..core.registry import register
from ..ui import console

SIGN_API         = "https://sign-1sze5u7f.cdn.cr/sign"
DOWNLOAD_API     = "https://dl.bunkr.cr/api/_001_v2"
DOWNLOAD_REFERER = "https://dl.bunkrr.cr/"
USER_AGENT       = "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0"

# Captures the whole URL (scheme optional) so download_url can re-fetch the
# exact same mirror domain the user linked to.
FILE_URL_RE   = re.compile(r'(?:https?://)?[a-z0-9.-]*bunkr[a-z0-9.-]*\.\w+/(?:f|i|v)/[^\s?#]+', re.I)
# A raw CDN link (see module docstring) — same bunkr* host, but the path is
# NOT one of the item-page prefixes above. Checked only after FILE_URL_RE
# fails to match, so an actual item page never gets mistaken for one of
# these. download_url() tells the two apart by re-checking this same shape.
# Unlike FILE_URL_RE, the query string is kept (up to "?...") -- a direct
# link's token/expiry, when present, lives there and is the whole reason
# the link works at all, so it can't be stripped the way an item page's
# irrelevant query params are.
DIRECT_CDN_RE = re.compile(r'(?:https?://)?[a-z0-9.-]*bunkr[a-z0-9.-]*\.\w+/(?!a/|f/|i/|v/)[^\s#]+', re.I)
# Domain and album id captured separately: folder_id ends up as "domain:id"
# (see extract_folder_id) rather than a raw URL, since the engine joins
# folder_id onto the output path as a subdirectory name — a URL full of "/"
# would explode into a nested "https:/host/a/id" directory tree.
FOLDER_URL_RE = re.compile(r'(?:https?://)?([a-z0-9.-]*bunkr[a-z0-9.-]*\.\w+)/a/([^\s?#]+)', re.I)

JS_CDN_RE     = re.compile(r'var\s+jsCDN\s*=\s*"([^"]+)"')
SIGN_URL_RE   = re.compile(r'var\s+signUrl\s*=\s*["\']([^"\']+)["\']')
FILE_ID_RE    = re.compile(r'<script[^>]*\bdata-file-id="(\d+)"')
ITEM_LINK_RE  = re.compile(r'<a[^>]*class="after:absolute after:z-10 after:inset-0"[^>]*href="([^"]+)"')
# The item page's real filename -- see module docstring. Matched loosely
# (class attr just has to contain "text-subs") since Tailwind's exact class
# list on this tag has already changed once between Bunkr revisions.
ITEM_TITLE_RE = re.compile(r'<h1\b[^>]*\btext-subs\b[^>]*>(.*?)</h1>', re.I | re.S)
TAG_RE        = re.compile(r'<[^>]+>')
ITEM_NAME_THREADS = 12
VALID_HREF_RE = re.compile(r'^/[fiv]/[^\s?#]+$')
ALBUM_FILE_RE = re.compile(
    r'\boriginal:\s*"(?P<name>(?:\\.|[^"\\])*)",\s*slug:\s*"(?P<slug>[^"]+)".*?\bsize:\s*(?P<size>\d+)', re.S)
TITLE_RE      = re.compile(r'property="og:title" content="([^"]*)"')
PAGINATION_RE = re.compile(r'<nav[^>]*class="[^"]*pagination[^"]*"[^>]*>(.*?)</nav>', re.S)
PAGE_NUM_RE   = re.compile(r'\d+')


def _full_url(u):
    return u if u.startswith(("http://", "https://")) else f"https://{u}"


def _js_string(raw):
    """The text of a JS string literal: undoes `\\/`, `\\u0026`, etc."""
    try:
        return json.loads('"' + raw.replace(r"\'", "'") + '"', strict=False)
    except ValueError:
        return raw.replace(r"\/", "/")


class BunkrProvider(SiteProvider):
    name    = "bunkr"
    # Representative examples only — owns()/extract_*_id() actually accept
    # any "bunkr<anything>.<tld>" host, see module docstring.
    domains = ["bunkr.si", "bunkr.sk", "bunkr.ph", "bunkr.cr", "bunkr.is", "bunkr.to"]

    # Signed CDN links, no per-IP throttling observed in testing — same
    # reasoning as Mediafire.
    use_proxy_by_default = False

    # aria2's --split opens several simultaneous connections against the
    # same signed link -- suspected (not conclusively proven, no real file
    # to test end-to-end against) of being why Bunkr downloads kept failing
    # even off the gallery-dl engine: a token this specific about being
    # short-lived/re-resolved-per-attempt (see module docstring) plausibly
    # doesn't tolerate more than one connection using it at once. Single
    # connection is the safer default here; can revisit if it turns out
    # not to be the actual cause.
    use_aria2_by_default = False

    # The last signing address a page gave, for the pages that carry none.
    _sign_url = SIGN_API

    def owns(self, line):
        low = line.strip().lower()
        netloc = urlparse(low if "://" in low else f"//{low}").netloc
        host = netloc.split("@")[-1].split(":")[0]
        labels = host.split(".")
        return len(labels) >= 2 and re.fullmatch(r"bunkr+", labels[-2]) is not None

    def extract_file_id(self, line):
        line = line.strip()
        if not line or line.startswith("#") or not self.owns(line):
            return None
        m = FILE_URL_RE.search(line)
        if m:
            return _full_url(m.group(0))
        m = DIRECT_CDN_RE.search(line)
        return _full_url(m.group(0)) if m else None

    def extract_folder_id(self, line):
        line = line.strip()
        if not line or line.startswith("#") or not self.owns(line):
            return None
        m = FOLDER_URL_RE.search(line)
        return f"{m.group(1)}:{m.group(2)}" if m else None

    def resolve_folder(self, folder_id):
        try:
            domain, album_id = folder_id.split(":", 1)
            host_page = f"https://{domain}"
            url = f"{host_page}/a/{album_id}"
            r = requests.get(f"{url}?advanced=1", headers=self.request_headers(folder_id), timeout=TIMEOUT)
            r.raise_for_status()
            _, found, album = r.text.partition("window.albumFiles")
            files = [(f"{host_page}/f/{m['slug']}", _js_string(m["name"]), int(m["size"]))
                     for m in ALBUM_FILE_RE.finditer(album)] if found else []
            if files:
                title = TITLE_RE.search(r.text)
                # Escaped twice on the page.
                name = html.unescape(html.unescape(title.group(1))).strip() if title else ""
                return self._listed(folder_id, name, files)

            items = []
            page = 1
            max_page = 1

            while page <= max_page:
                page_url = url if page == 1 else f"{url}?page={page}"
                r = requests.get(page_url, headers=self.request_headers(folder_id), timeout=TIMEOUT)
                r.raise_for_status()
                page_html = r.text

                if page == 1:
                    nav = PAGINATION_RE.search(page_html)
                    if nav:
                        nums = [int(n) for n in PAGE_NUM_RE.findall(nav.group(1))]
                        if nums:
                            max_page = max(nums)

                for href in ITEM_LINK_RE.findall(page_html):
                    if VALID_HREF_RE.match(href):
                        item_url = f"{host_page}{href}"
                        slug = href.rsplit("/", 1)[-1]
                        items.append((item_url, slug))

                page += 1

            return self._resolve_real_names(items, folder_id)
        except Exception as e:
            console.print(f"[red]✗ Error resolving Bunkr album {folder_id}: {e}[/red]")
            return []

    def _resolve_real_names(self, items, folder_id):
        """Fetches every item page (in parallel) to replace its meaningless
        slug with the real filename+extension from the page's <h1> title --
        see module docstring for why the album listing alone can't give us
        this. An item whose page fails to load or doesn't match keeps its
        slug rather than dropping the file from the album."""
        if not items:
            return items
        headers = self.request_headers(folder_id)

        def fetch_name(item_url):
            r = requests.get(item_url, headers=headers, timeout=TIMEOUT)
            r.raise_for_status()
            m = ITEM_TITLE_RE.search(r.text)
            if not m:
                return None
            title = html.unescape(TAG_RE.sub("", m.group(1))).strip()
            return title or None

        resolved = list(items)
        with ThreadPoolExecutor(max_workers=min(ITEM_NAME_THREADS, len(items))) as ex:
            futures = {ex.submit(fetch_name, url): i for i, (url, _slug) in enumerate(items)}
            for future in as_completed(futures):
                i = futures[future]
                try:
                    real_name = future.result()
                except Exception:
                    real_name = None
                if real_name:
                    resolved[i] = (items[i][0], real_name)
        return resolved

    def download_url(self, file_id, proxies=None):
        # A raw CDN link (DIRECT_CDN_RE) IS the download URL already —
        # nothing to scrape or sign. Only an item page (/f|i|v/) goes
        # through the fetch-page -> extract -> sign pipeline below.
        if not re.search(r'/(?:f|i|v)/', urlparse(file_id).path, re.I):
            return file_id

        r = requests.get(file_id, headers=self.request_headers(file_id), proxies=proxies, timeout=TIMEOUT)
        if r.status_code == 404:
            raise FileUnavailable("Archivo no encontrado en Bunkr (borrado o link inválido)")
        r.raise_for_status()
        html = r.text

        sign_match = SIGN_URL_RE.search(html)
        if sign_match:
            self._sign_url = _js_string(sign_match.group(1))

        cdn_match = JS_CDN_RE.search(html)
        if cdn_match:
            cdn_url = _js_string(cdn_match.group(1))
            media_path = urlparse(cdn_url).path
        else:
            id_match = FILE_ID_RE.search(html)
            if not id_match:
                return None  # unexpected page shape — let the engine retry with another proxy

            dl = requests.post(DOWNLOAD_API, json={"id": id_match.group(1)},
                                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"},
                                proxies=proxies, timeout=TIMEOUT)
            if dl.status_code != 200:
                return None
            data = dl.json()
            base_url, path = data.get("mediafiles"), data.get("path")
            if not base_url or not path:
                return None
            cdn_url = urlunparse(urlparse(base_url)._replace(path=path))
            media_path = path

        sign = requests.get(self._sign_url, params={"path": media_path},
                             headers={"User-Agent": USER_AGENT}, proxies=proxies, timeout=TIMEOUT)
        if sign.status_code == 429 or sign.status_code >= 500:
            sign.raise_for_status()  # busy: worth asking again
        if sign.status_code != 200:
            return None
        sig = sign.json()
        token, expires = sig.get("token"), sig.get("ex")
        if not token or not expires:
            return cdn_url  # signing failed but we still have a (maybe-unsigned) link
        return f"{cdn_url}?token={token}&ex={expires}"

    def file_url(self, file_id):
        return file_id  # already an address

    def request_headers(self, file_id):
        return {"User-Agent": USER_AGENT, "Referer": DOWNLOAD_REFERER}

    def suggest_filename(self, file_id):
        name = urlparse(file_id).path.rsplit("/", 1)[-1]
        return name or None


register(BunkrProvider())
