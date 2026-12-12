"""Turn a HubCloud / HubDrive page into a plain HTTPS file URL. No browser, no JS.

The DDL sites (4KHDHub and its many clones) publish a "Download HubCloud" button
whose href is an encrypted redirect.  ``scripts/gmdecrypt.py`` turns that into a
hub page:

    https://hubcloud.mov/drive/<id>          # "HubCloud" server
    https://hubdrive.blog/file/<id>          # "HubDrive" server

This module finishes the job -- it walks the hub page to a signed object URL.

Verified chain (status codes from live runs, 2026-12-12)::

    GET https://hubcloud.mov/drive/<id>                              200  (20 KB)
        -> page holds <a href="https://gamerxyt.com/hubcloud.php?host=hubcloud&id=<id>&token=<b64>">
    GET https://gamerxyt.com/hubcloud.php?host=hubcloud&id=<id>&token=<b64>   200  (21 KB)
        -> page holds <a id="fsl" href="https://<acct>.r2.cloudflarestorage.com/hub/<key>?X-Amz-...">
           and <span id="size">16.38 GB</span> / <span id="sharelink">...</span>
    GET <that r2 URL>      Range: bytes=0-3145727                   206  3 MiB
        content-range: bytes 0-3145727/17588539549, magic b'\\x1aE\\xdf\\xa3'  (Matroska)

So the "generate" step that the UI implies is just a second HTML page that already
contains the signature.  There is no captcha, no cookie handshake, no POST: the
AWS SigV4 query string is pre-minted server-side and valid for 8 hours
(``X-Amz-Expires=28800``).

HubDrive is not a separate file host -- it is a landing page that links back to
the matching HubCloud drive id, so it is handled by one extra hop:

    GET https://hubdrive.blog/file/<id>                              200
        -> <a href="https://hubcloud.mov/drive/<other-id>">[HubCloud Server]</a>
        -> recurse into resolve()

Only ``curl_cffi`` is used.  A browser fallback exists for emergencies but is not
needed for any link tested here; it is deliberately last-resort.

CLI::

    python scripts/hubcloud.py https://hubcloud.mov/drive/o29o266m2bikvs9
    python scripts/hubcloud.py https://hubdrive.blog/file/43993754189 --verify
    python scripts/hubcloud.py --page https://4khdhub.one/thunderbolts-movie-2134/
"""

from __future__ import annotations

import argparse
import html
import re
import sys
import urllib.parse
from dataclasses import dataclass, field

try:
    from curl_cffi import requests as cffi
except ImportError:  # pragma: no cover - curl_cffi is a hard dependency in practice
    cffi = None

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")
REFERER = "https://4khdhub.one/"

# hosts that hand out signed object URLs directly
R2_RE = re.compile(r'https://[a-z0-9]+\.r2\.cloudflarestorage\.com/[^"\'\s<>\\)]+', re.I)
# the intermediate "generate" page on a DDL-ish ad domain
GENERATE_RE = re.compile(r'https://gamerxyt\.com/hubcloud\.php\?[^"\'\s<>]+', re.I)
# hub drive pages, either flavour
DRIVE_RE = re.compile(r"https://hubcloud\.[a-z]+/drive/[A-Za-z0-9]+", re.I)
HUBDRIVE_RE = re.compile(r"https://hubdrive\.[a-z]+/file/[A-Za-z0-9]+", re.I)
# a link from a hubdrive page back to the hubcloud server
HUB_SERVER_RE = re.compile(r'<a[^>]+href="(https://hubcloud\.[a-z]+/drive/[A-Za-z0-9]+)"[^>]*>', re.I)
SIZE_ID_RE = re.compile(r'id="size"[^>]*>(.*?)</', re.S)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)

MKV_MAGIC = b"\x1aE\xdf\xa3"


class HubCloudError(RuntimeError):
    """Raised when a hub page does not lead to a file."""


@dataclass
class Result:
    host: str                 # "hubcloud" | "hubdrive"
    filename: str
    size: int | None          # bytes, from Content-Range/Content-Length when known
    direct_url: str
    page_url: str
    key: str = ""             # object key / drive id
    requires: str = "plain-http"
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "host": self.host,
            "filename": self.filename,
            "size": self.size,
            "direct_url": self.direct_url,
            "page_url": self.page_url,
            "key": self.key,
            "requires": self.requires,
            "notes": self.notes,
        }


def _session():
    if cffi is None:
        raise HubCloudError("curl_cffi is required")
    s = cffi.Session(impersonate="chrome")
    # Keep a browser-ish referer: some hubs 403 anything that looks unattended.
    s.headers.update({"User-Agent": UA, "Referer": REFERER,
                      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                      "Accept-Language": "en-US,en;q=0.9"})
    return s


def _get(session, url, *, allow_redirects=True, timeout=40):
    r = session.get(url, allow_redirects=allow_redirects, timeout=timeout)
    if r.status_code >= 400:
        raise HubCloudError(f"GET {url} -> {r.status_code}")
    return r


def _human_size_to_bytes(text: str) -> int | None:
    m = re.search(r"([\d.]+)\s*([KMGT]i?B)", text or "", re.I)
    if not m:
        return None
    n = float(m.group(1))
    mult = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}[m.group(2)[0].upper()]
    return int(n * mult)


def _pick_object_url(candidates: list[str]) -> str:
    """Prefer the URL whose object key is the human filename (nicer, same bytes)."""
    if not candidates:
        raise HubCloudError("no signed object URL on the generate page")
    named = [u for u in candidates if "%" in urllib.parse.urlsplit(u).path]
    return (named or candidates)[0]


def _probe_size(session, url: str) -> tuple[int | None, bytes]:
    """Cheap authoritative size + magic: one range GET, never the whole file."""
    r = session.get(url, headers={"Range": "bytes=0-4095"}, timeout=60)
    total = None
    cr = r.headers.get("content-range") or ""
    m = re.search(r"/(\d+)$", cr)
    if m:
        total = int(m.group(1))
    elif r.headers.get("content-length"):
        total = int(r.headers["content-length"])
    return total, r.content[:4096]


def _walk_hubcloud(session, drive_url: str) -> Result:
    page = _get(session, drive_url)
    body = page.text

    gen = GENERATE_RE.search(body)
    if not gen:
        # some links already sit on the signed page
        direct = R2_RE.findall(body)
        if direct:
            return _finish(session, "hubcloud", drive_url, drive_url, _pick_object_url(
                [html.unescape(u) for u in direct]))
        raise HubCloudError(f"{drive_url}: no generate link and no signed URL found")

    gen_url = html.unescape(gen.group(0))
    gen_page = _get(session, gen_url)
    gbody = gen_page.text

    if "Token Expired" in gbody and not R2_RE.search(gbody):
        raise HubCloudError("token expired - re-run gmdecrypt.py to mint a fresh drive link")

    urls = [html.unescape(u) for u in R2_RE.findall(gbody)]
    direct = _pick_object_url(list(dict.fromkeys(urls)))
    return _finish(session, "hubcloud", drive_url, gen_url, direct)


def _walk_hubdrive(session, file_url: str) -> Result:
    page = _get(session, file_url)
    body = page.text

    direct = R2_RE.findall(body)
    if direct:
        return _finish(session, "hubdrive", file_url, file_url,
                       _pick_object_url([html.unescape(u) for u in direct]))

    # HubDrive itself hosts nothing: it points at the twin HubCloud drive id.
    m = HUB_SERVER_RE.search(body) or DRIVE_RE.search(body)
    if m:
        target = html.unescape(m.group(1) if m.lastindex else m.group(0))
        res = resolve(target, session=session)
        res.host = "hubdrive"
        res.page_url = file_url
        res.notes.append(f"hubdrive forwards to {target}")
        return res

    raise HubCloudError(f"{file_url}: neither a signed URL nor a HubCloud forward found")


def _finish(session, host, page_url, mint_url, direct, *, verify=True) -> Result:
    path = urllib.parse.unquote(urllib.parse.urlsplit(direct).path)
    filename = path.rsplit("/", 1)[-1] or "download.bin"
    # Objects are sometimes keyed by an opaque hash; the pretty name then only
    # exists in the signed response-content-disposition parameter.
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(direct).query)
    disp = " ".join(q.get("response-content-disposition", []))
    m = re.search(r'filename="?([^";]+)"?', disp)
    if m and (re.fullmatch(r"[0-9a-f]{16,}", filename) or not filename.lower().endswith(
            (".mkv", ".mp4", ".avi", ".zip", ".rar", ".7z", ".srt", ".mka"))):
        filename = urllib.parse.unquote(m.group(1)).strip()
    key = path.rsplit("/", 1)[-1]
    size = None
    notes = []
    if verify:
        size, head = _probe_size(session, direct)
        if head.lstrip()[:15].lower().startswith(b"<!doctype html"):
            raise HubCloudError("signed URL returned HTML, not a file (link likely expired)")
        if head.startswith(MKV_MAGIC):
            notes.append("verified: Matroska magic")
        elif b"ftyp" in head[:64]:
            notes.append("verified: MP4 ftyp")
        else:
            notes.append(f"verified bytes but unknown magic {head[:8]!r}")
    return Result(host=host, filename=filename, size=size, direct_url=direct,
                  page_url=page_url, key=key, notes=notes)


def resolve(drive_url: str, *, session=None, verify: bool = True) -> Result:
    """Walk a hub page to a signed HTTPS file URL.

    ``drive_url`` may be a ``hubcloud.<tld>/drive/<id>`` or
    ``hubdrive.<tld>/file/<id>`` URL.  Returns a :class:`Result`; use
    ``.as_dict()`` for the dict form.
    """
    if DRIVE_RE.match(drive_url):
        return _walk_hubcloud(session or _session(), drive_url)
    if HUBDRIVE_RE.match(drive_url):
        return _walk_hubdrive(session or _session(), drive_url)
    raise HubCloudError(f"not a hub page: {drive_url}")


def direct_url(drive_url: str) -> str:
    """Just the file URL."""
    return resolve(drive_url).direct_url


def resolve_via_browser(drive_url: str) -> Result:
    """Last-resort fallback: render the page with Chrome and read the anchor.

    Not required for any link tested so far -- the signature is already in the
    HTML.  Kept so a layout change can be worked around without rewriting.
    """
    from playwright.sync_api import sync_playwright  # local import: only on demand

    r2 = re.compile(r"https://[a-z0-9]+\.r2\.cloudflarestorage\.com/\S+", re.I)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, channel="chrome", args=["--no-sandbox"])
        ctx = b.new_context(user_agent=UA)
        pg = ctx.new_page()
        pg.goto(drive_url, wait_until="domcontentloaded", timeout=45000)
        pg.wait_for_timeout(3000)
        try:
            pg.locator("text=Generate Direct Download Link").first.click(timeout=8000)
            pg.wait_for_timeout(4000)
        except Exception:
            pass
        found = r2.findall(pg.content())
        b.close()
    if not found:
        raise HubCloudError("browser fallback also found no signed URL")
    return _finish(_session(), "hubcloud", drive_url, drive_url, html.unescape(found[0]))


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="hubcloud/hubdrive -> direct HTTPS link")
    ap.add_argument("url", nargs="?", help="hubcloud.mov/drive/<id> or hubdrive.blog/file/<id>")
    ap.add_argument("--page", help="a 4khdhub-style movie page: decrypt every button, resolve the HubCloud ones")
    ap.add_argument("--verify", action="store_true", help="range-GET 4 KiB to confirm size and container")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    targets: list[str] = []
    if a.page:
        sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
        import gmdecrypt  # noqa: PLC0415  (sibling script)
        for row in gmdecrypt.decode_page(a.page):
            u = row.get("destination", "")
            if "hubcloud" in u:
                label = row.get("quality") or ""
                print(f"#{label:<6} {u}", file=sys.stderr)
                targets.append(u)
        targets = list(dict.fromkeys(targets))
    elif a.url:
        targets.append(a.url)
    else:
        ap.error("give a URL or --page")

    bad = 0
    for t in targets:
        try:
            res = resolve(t, verify=a.verify)
        except HubCloudError as e:
            bad += 1
            print(f"FAIL {t}: {e}", file=sys.stderr)
            continue
        if a.json:
            import json as _json
            print(_json.dumps(res.as_dict(), ensure_ascii=False))
        else:
            gb = f"{res.size/1073741824:.2f} GiB" if res.size else "?"
            print(f"{res.host:9} {gb:>10}  {res.filename[:60]}")
            print(f"          {t}  ->  {res.direct_url.split('?')[0]}")
            if res.notes:
                print(f"          {'; '.join(res.notes)}")
    return 1 if bad and bad == len(targets) else 0


if __name__ == "__main__":
    raise SystemExit(_main())
