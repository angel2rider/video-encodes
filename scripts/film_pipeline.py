#!/usr/bin/env python3
"""
film_pipeline.py - one film, end to end, direct-download only.

    catalogue title  ->  DDL site search  ->  movie page  ->  quality buttons
                     ->  mediator         ->  FilePress id  ->  HTTPS file

Every stage is a function that can be run and inspected on its own
(`--stage anchors|resolve|meta|probe`), so a failure names the exact hop that
broke instead of "it didn't work".

Usage:
    film_pipeline.py "Thunderbolts 2025"                     # plan only
    film_pipeline.py "Thunderbolts 2025" --stage anchors      # list qualities
    film_pipeline.py "Thunderbolts 2025" --stage resolve --pick 1080p
    film_pipeline.py "Thunderbolts 2025" --stage probe --pick 1080p   # 64 MiB check
"""

from __future__ import annotations

import argparse
import html as htmlmod
import json
import re
import subprocess
import sys
import time
from urllib.parse import quote, urljoin, urlparse

from curl_cffi import requests as http

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")

# 4KHDHub is the confirmed-working DDL site (link buttons are encrypted, mediator resolves them)
DDL_SITE = "https://4khdhub.one"
MEDIATOR_HOST = "greenmotors"
EXTRALINK_HOSTS = ("extralink.ink", "extralink.")
FILEPRESS_RE = re.compile(r"https?://(?:new\d*\.)?filepress\.[a-z]+/file/([a-f0-9]{24})", re.I)
QUALITY_RE = re.compile(r"(\d{3,4}p|4k|2160p)", re.I)


def get(url, **kw):
    h = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    h.update(kw.pop("headers", {}))
    return http.get(url, impersonate="chrome", timeout=kw.pop("timeout", 30),
                    headers=h, allow_redirects=True, **kw)


# --------------------------------------------------------------------------- stage 1
def find_movie(query: str, site: str = DDL_SITE) -> dict:
    """Search the site, return {movie_page, title}. Raises on a real blocker."""
    s = http.Session(impersonate="chrome")
    r = s.get(f"{site}/?s={quote(query)}", headers={"User-Agent": UA}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"search_http_{r.status_code}")
    body = r.text
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 3]
    if not any(w in body.lower() for w in words):
        raise RuntimeError("search_returned_nothing")
    best = None
    for href, txt in re.findall(r"<a[^>]+href=\"([^\"]+)\"[^>]*>(.*?)</a>", body, re.S | re.I):
        href = urljoin(site + "/", href)
        if urlparse(href).netloc.lower() != urlparse(site).netloc.lower():
            continue
        if re.search(r"/(category|tag|page|wp-|#)|\?s=", href):
            continue
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt)).strip()
        score = sum(1 for w in words if w in (href + text).lower())
        if score and (best is None or score > best[0]):
            best = (score, href, text)
    if not best:
        raise RuntimeError("no_result_link")
    return {"movie_page": best[1], "title": htmlmod.unescape(best[2])[:90],
            "search_url": f"{site}/?s={quote(query)}"}


STOP = {"the", "a", "an", "of", "and", "or", "in", "on", "for", "to", "with", "movie", "film"}


def title_matches(query: str, page_title: str, min_cover: float = 0.6) -> tuple[bool, str]:
    """Is this the film we asked for, or a same-name remake / a different cut?

    DDL sites are full of near-duplicates, so a mass run must refuse a page that
    does not carry the requested year or most of the requested title words.
    """
    q, pt = htmlmod.unescape(query).lower(), htmlmod.unescape(page_title).lower()
    qy = re.search(r"\((19|20)\d{2}\)", q)
    py = re.findall(r"(19|20)\d{2}", pt)
    if qy and qy.group(0) not in pt and not re.search(r"\b" + qy.group(0)[1:5] + r"\b", pt):
        return False, f"year_mismatch(want {qy.group(0)[1:5]}, page has {py[:2]})"
    qwords = [w for w in re.findall(r"[a-z0-9]+", re.sub(r"\((19|20)\d{2}\)", " ", q))
              if len(w) > 2 and w not in STOP]
    if not qwords:
        return True, "no_significant_words"
    cover = sum(1 for w in qwords if w in pt) / len(qwords)
    if cover < min_cover:
        return False, f"title_mismatch(cover {cover:.0%} of {qwords[:6]})"
    return True, f"cover {cover:.0%}"


# --------------------------------------------------------------------------- stage 2
def parse_anchors(movie_html: str, base: str) -> list[dict]:
    """One entry per *file* offered on the page.

    4KHDHub wraps each file in `<div id="content-fileNNNN">` with a
    `div.file-title` holding the real filename (quality, codec, languages, often
    the size) and a grid of `<a>` buttons under it - usually one HubCloud and one
    HubDrive. So the file title, not the button text, is the truth about quality.
    """
    out = []
    blocks = re.split(r'(?=<div id="content-file)', movie_html)
    for blk in blocks[1:]:
        title_m = re.search(r'class="file-title"[^>]*>(.*?)</div>', blk, re.S)
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", title_m.group(1))).strip() if title_m else ""
        qual = QUALITY_RE.search(title)
        size_m = (re.search(r"<!--\s*<span[^>]*>\s*([\d.]+\s*[GM]B)\s*<", blk)
                  or re.search(r">\s*([\d.]+\s*[GM]B)\s*<", blk))
        lang = re.search(r"\[([^\]]*?(?:Hindi|English|Tamil|Telugu)[^\]]*)\]", title)
        for href, txt in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S | re.I):
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt)).strip()
            host = urlparse(href).netloc.lower()
            if "greenmotors" in host or "hubcloud" in host or "hubdrive" in host \
                    or "filepress" in host or re.search(r"download|hubcloud|drive", text, re.I):
                kind = ("mediator" if MEDIATOR_HOST in host else
                        "filepress" if "filepress" in host else "hub")
                out.append({
                    "file_title": title[:110],
                    "quality": qual.group(1).lower() if qual else None,
                    "size": size_m.group(1) if size_m else None,
                    "languages": lang.group(1)[:50] if lang else None,
                    "server": ("HubDrive" if re.search(r"drive", text, re.I) else
                               "HubCloud" if re.search(r"cloud", text, re.I) else None),
                    "href": urljoin(base, href), "kind": kind,
                })
    return out


# --------------------------------------------------------------------------- stage 3
def resolve_mediator(mediator_url: str, hop_budget: int = 5) -> dict:
    """greenmotors ?id=<blob>  ->  hub file page, in pure HTTP.

    The blob is an opaque handle; greenmotors swaps it server-side for a session
    token which the redirect page ships as s('o','<TOKEN>'). That token is
    encrypted with a static scheme (nested base64 + ROT13), so the destination
    needs one GET and no browser. See scripts/gmdecrypt.py.

    Falls back to a browser walk only if the static decode fails.
    """
    try:
        import gmdecrypt
        det = gmdecrypt.decode_details(
            mediator_url.split("id=", 1)[1] if "id=" in mediator_url else mediator_url)
        dest = det.get("destination")
        if dest:
            return {"destination": dest, "landing": det.get("landing"),
                    "wait": det.get("wait"), "method": "static",
                    "filepress": [dest] if "filepress" in dest else [],
                    "hops": [{"kind": "mediator", "url": mediator_url[:120]},
                             {"kind": "decoded", "url": dest}]}
    except Exception as e:
        fallback_reason = f"{type(e).__name__}: {e}"
    else:
        fallback_reason = "decode_returned_no_destination"

    from playwright.sync_api import sync_playwright

    hops, filepress = [{"kind": "static_failed", "why": fallback_reason}], []
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True, channel="chrome",
                                args=["--no-sandbox", "--disable-dev-shm-usage",
                                      "--disable-blink-features=AutomationControlled"])
        ctx = br.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})
        ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")

        def watch(page):
            def on_req(req):
                m = FILEPRESS_RE.search(req.url)
                if m:
                    filepress.append(m.group(0))
            page.on("request", on_req)

        pg = ctx.new_page()
        watch(pg)
        ctx.on("page", watch)
        pg.goto(mediator_url, wait_until="domcontentloaded", timeout=40000)
        pg.wait_for_timeout(6000)
        for _ in range(hop_budget):
            if filepress:
                break
            for page in list(ctx.pages):
                try:
                    page.get_by_text("CONTINUE", exact=False).first.click(timeout=2500)
                    page.wait_for_timeout(4000)
                    hops.append({"kind": "click", "url": page.url[:140]})
                except Exception:
                    continue
        ctx.close()
        br.close()
    return {"filepress": list(dict.fromkeys(filepress)), "hops": hops,
            "method": "browser", "destination": filepress[0] if filepress else None}


def extralink_to_filepress(extralink_url: str) -> str | None:
    """The short-link page carries the FilePress URL in its HTML (proven)."""
    r = get(extralink_url, timeout=40)
    m = FILEPRESS_RE.search(r.text)
    return m.group(0) if m else None


# --------------------------------------------------------------------------- stage 4
def filepress_meta(file_id: str) -> dict:
    for host in ("new5.filepress.lat", "new2.filepress.baby"):
        try:
            r = get(f"https://{host}/api/file/get/{file_id}", timeout=25)
            if r.headers.get("content-type", "").startswith("application/json"):
                d = r.json().get("data") or {}
                if d.get("name"):
                    return {"host": host, "name": d["name"],
                            "size": int(d.get("size") or 0), "mime": d.get("mimeType")}
        except Exception:
            continue
    raise RuntimeError("filepress_meta_failed")


def plan(query: str, pick: str | None) -> dict:
    found = find_movie(query)
    r = get(found["movie_page"])
    tm = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
    page_title = ""
    if tm:
        page_title = re.sub(r"\s+", " ", tm.group(1)).strip()
        found["title"] = htmlmod.unescape(page_title)[:90]
    ok, why = title_matches(query, page_title or found["title"])
    if not ok:
        raise RuntimeError(f"wrong_film: {why}")
    found["match"] = why
    anchors = parse_anchors(r.text, found["movie_page"])
    if not anchors:
        raise RuntimeError("no_download_anchors_on_movie_page")
    want = (pick or "").lower()
    chosen = [a for a in anchors if want and (a["quality"] or "").startswith(want[:3])] or anchors
    chosen = sorted(chosen, key=lambda a: (a["server"] != "HubCloud", a["quality"] or ""))
    return {"query": query, "movie": found, "anchors": anchors, "pick": chosen[0] if chosen else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--stage", default="plan",
                    choices=["plan", "anchors", "resolve", "meta", "probe"])
    ap.add_argument("--pick", default=None, help="720p | 1080p | 2160p")
    ap.add_argument("--href", default=None, help="explicit mediator URL to resolve")
    ap.add_argument("--file-id", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--probe-mb", type=int, default=64)
    a = ap.parse_args()

    try:
        if a.stage in ("plan", "anchors"):
            p = plan(a.query, a.pick)
            if a.stage == "anchors":
                for x in p["anchors"]:
                    print(f"{x['quality'] or '-':>6}  {x['server'] or '-':<9} {x['kind']:<9} {x['href'][:110]}")
                return
            print(json.dumps(p, indent=1))
            return

        if a.stage == "resolve":
            href = a.href
            if not href:
                p = plan(a.query, a.pick)
                href = (p["pick"] or {}).get("href")
                if not href:
                    raise RuntimeError("no_anchor_selected")
            print(f"resolving {href[:110]}", file=sys.stderr)
            res = resolve_mediator(href)
            for h in res["hops"]:
                print(" hop:", json.dumps(h)[:150], file=sys.stderr)
            if not res["filepress"]:
                for h in res["hops"]:
                    if h["kind"] == "extralink":
                        fp = extralink_to_filepress(h["url"])
                        if fp:
                            res["filepress"].append(fp)
                            break
            print(json.dumps(res, indent=1)[:3000])
            return

        if a.stage == "meta":
            fid = a.file_id
            if not fid:
                raise RuntimeError("--file-id required")
            print(json.dumps(filepress_meta(fid), indent=1))
            return

        if a.stage == "probe":
            fid = a.file_id
            if not fid:
                raise RuntimeError("--file-id required")
            sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
            from filepress import direct_url  # provided by the filepress module
            url = direct_url(fid)
            meta = filepress_meta(fid)
            print(f"file: {meta['name']} ({meta['size'] / 2**20:.1f} MiB)")
            print(f"url : {url[:150]}")
            n = a.probe_mb * 2**20
            r = get(url, headers={"Range": f"bytes=0-{n - 1}"}, timeout=180)
            head = r.content[:16]
            ok = (r.status_code in (200, 206) and len(r.content) > 1_000_000
                  and (head.startswith(b"\x1aE\xdf\xa3") or b"ftyp" in head))
            print(f"GET  : {r.status_code} {len(r.content)/2**20:.1f} MiB ct={r.headers.get('content-type')}")
            print(f"magic: {head!r} -> {'MATROSKA' if head.startswith(b'\x1aE\xdf\xa3') else 'ftyp' if b'ftyp' in head else 'NOT A VIDEO'}")
            if a.out:
                open(a.out, "wb").write(r.content)
                p = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                    "format=duration,size:stream=codec_name,width,height",
                                    "-of", "json", a.out], capture_output=True, text=True)
                print(p.stdout[:800] or p.stderr[:400])
            raise SystemExit(0 if ok else 1)
    except RuntimeError as e:
        print(f"BLOCKED at {a.stage}: {e}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
