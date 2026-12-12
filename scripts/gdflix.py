#!/usr/bin/env python3
"""
gdflix.py - mint a direct download URL from a GDFlix file page (no login, no captcha).

GDFlix powers a whole family of Indian DDL sites (multishows, katmoviehd, gdlink.dev
redirects into it). Its page ships a `generate()` helper that looks captcha-gated:
it posts an `action_token` that the page fills from Cloudflare Turnstile. It is not.
The server accepts an EMPTY action_token as long as the right `action` goes to the
right endpoint, which is what the published plugins do:

    POST https://{host}/mfile/{fid}   action=instant  -> {"url": "...googleusercontent..."}
    POST https://{host}/file/{fid}    action=direct   -> {"url": "...drive.google.com..."}

Headers matter: `Referer: https://{host}/file/{fid}` and `x-token: {host}`.
The `key` is a 40-hex constant that also appears in the page, so it is scraped rather
than hardcoded (it rotates).

Also: `gdlink.dev/file/<id>` is only a redirector. Rewriting it to
`https://gdflix.dev/file/<id>` lands on whichever `newN.gdflix.io` host is live, so
gdlink needs no scraper of its own.

    gdflix.py <file-url-or-fid>
    gdflix.py --verify <file-url-or-fid>

Note on delivery: the minted URL is a Google Drive endpoint, which ignores Range
requests and just streams. So `probe()` streams and aborts after a few MiB instead of
asking for a byte range.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from urllib.parse import urlparse

from curl_cffi import requests as http

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")
FID_RE = re.compile(r"/(?:file|mfile)/([A-Za-z0-9]+)")
KEY_RE = re.compile(r"""["']key["']\s*,\s*["']([0-9a-f]{20,})["']""")
KEY_RE2 = re.compile(r"""append\(\s*["']key["']\s*,\s*["']([0-9a-f]{20,})["']""")
MIRROR = "https://gdflix.dev/file/{fid}"


class GdflixError(RuntimeError):
    pass


def _session() -> http.Session:
    s = http.Session(impersonate="chrome")
    s.headers.update({"User-Agent": UA})
    return s


def file_id(url_or_id: str) -> str:
    m = FID_RE.search(url_or_id)
    return m.group(1) if m else url_or_id.strip()


def page(fid: str, session: http.Session | None = None) -> tuple[str, str, str]:
    """Return (live_host, key, page_html) for a file id, via the stable mirror."""
    s = session or _session()
    r = s.get(MIRROR.format(fid=fid), timeout=40, allow_redirects=True)
    if r.status_code != 200:
        raise GdflixError(f"page_http_{r.status_code}")
    host = urlparse(r.url).netloc
    m = KEY_RE.search(r.text) or KEY_RE2.search(r.text)
    if not m:
        raise GdflixError("key_not_found_in_page")
    return host, m.group(1), r.text


def resolve(url_or_id: str, session: http.Session | None = None) -> dict:
    """Mint the direct URL. Tries the 'instant' endpoint first, then 'direct'."""
    s = session or _session()
    fid = file_id(url_or_id)
    host, key, _ = page(fid, s)
    referer = f"https://{host}/file/{fid}"
    headers = {"Referer": referer, "x-token": host, "Accept": "application/json",
               "Origin": f"https://{host}"}
    attempts = [(f"/mfile/{fid}", "instant"), (f"/file/{fid}", "direct")]
    errors = []
    for path, action in attempts:
        try:
            r = s.post(f"https://{host}{path}",
                       data={"action": action, "key": key, "action_token": ""},
                       headers=headers, timeout=45)
        except Exception as e:
            errors.append(f"{action}:{type(e).__name__}")
            continue
        try:
            d = r.json()
        except Exception:
            errors.append(f"{action}:not_json")
            continue
        if d.get("error") is False and d.get("url"):
            return {"file_id": fid, "host": host, "action": action,
                    "direct_url": d["url"], "key": key,
                    "expires_in": 21600, "delivery": "google_stream"}
        errors.append(f"{action}:{d.get('message') or 'no_url'}")
    raise GdflixError("; ".join(errors) or "no_url")


def probe(url: str, mib: int = 4, session: http.Session | None = None) -> dict:
    """The minted host ignores Range, so read a little and hang up."""
    s = session or _session()
    cap = mib * 2**20
    t0 = time.time()
    r = s.get(url, headers={"User-Agent": UA}, timeout=120, stream=True,
              allow_redirects=True)
    head = b""
    got = 0
    try:
        for chunk in r.iter_content(256 * 1024):
            if not chunk:
                continue
            head += chunk[:64]
            got += len(chunk)
            if got >= cap:
                break
    finally:
        r.close()
    kind = ("matroska" if head[:4] == b"\x1aE\xdf\xa3"
            else "mp4" if b"ftyp" in head[:16] else "unknown")
    clen = r.headers.get("content-length")
    return {"status": r.status_code, "got_bytes": got, "container": kind,
            "content_type": r.headers.get("content-type"),
            "total_bytes": int(clen) if clen and clen.isdigit() else None,
            "seconds": round(time.time() - t0, 1),
            "mib_per_s": round(got / max(time.time() - t0, 0.01) / 2**20, 1),
            "head": head[:12].hex()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="gdflix/gdlink file url or bare file id")
    ap.add_argument("--verify", action="store_true", help="stream-probe the minted url")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    # the minted Google URL is tied to the session that minted it, so keep one
    session = _session()
    try:
        res = resolve(a.url, session)
    except GdflixError as e:
        print(f"FAIL {a.url}: {e}")
        return 2
    if a.verify:
        res["probe"] = probe(res["direct_url"], session=session)
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"host   : {res['host']}  (action={res['action']})")
        print(f"direct : {res['direct_url'][:120]}")
        if a.verify:
            p = res["probe"]
            print(f"probe  : {p['status']} {p['got_bytes'] / 2**20:.1f} MiB "
                  f"{p['container']} {p['mib_per_s']} MiB/s "
                  f"total={p['total_bytes']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
