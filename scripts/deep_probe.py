#!/usr/bin/env python3
"""
deep_probe.py - take the sites that answered a search in probe_sites.py and follow
the first real result, to see what a download would actually cost.

per site: search page -> first matching result page(s) -> what is on it?
  direct   : href ending .mkv/.mp4/.avi            (one hop, easiest)
  hub      : hubcloud / gdflix / filepress / ...   (needs a generator step)
  magnet   : torrent, needs a BT client
  host     : pixeldrain / buzzheavier / gofile ... (direct HTTP, usually 1 hop)

Reads probe.json (output of probe_sites.py), writes deep.json.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

from curl_cffi import requests as http

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")

A_RE = re.compile(r'<a[^>]+href="(?P<href>[^"]+)"[^>]*>(?P<text>.*?)</a>', re.S | re.I)
QUALITY_RE = re.compile(r"\b(2160p|1080p|720p|480p|4K)\b", re.I)
SIZE_RE = re.compile(r"\b(\d{1,3}(?:\.\d+)?)\s?(GB|MB)\b", re.I)

DIRECT_RE = re.compile(r"\.(mkv|mp4|avi|m4v)(\?|$)", re.I)
HOSTS = {
    "hub": ("hubcloud", "gdflix", "filepress", "hubdrive", "katdrive", "akmfiles", "instantlinks"),
    "host": ("pixeldrain", "buzzheavier", "gofile", "workupload", "1fichier", "mega.nz",
             "drive.google", "dropbox", "archive.org"),
    "stream": ("streamtape", "dood", "voe", "mixdrop", "filemoon", "upstream", "luluvdo"),
}


def get(url, timeout=25, referer=None):
    h = {"User-Agent": UA, "Accept": "text/html,*/*"}
    if referer:
        h["Referer"] = referer
    return http.get(url, impersonate="chrome", timeout=timeout, headers=h)


def tags(text):
    q = sorted({m.group(1).lower() for m in QUALITY_RE.finditer(text)})
    sz = [f"{m.group(1)}{m.group(2)}" for m in SIZE_RE.finditer(text)][:3]
    return q, sz


def scan_page(url, referer=None):
    try:
        r = get(url, referer=referer)
    except Exception as e:
        return {"url": url, "error": f"{type(e).__name__}: {str(e)[:80]}"}
    body = r.text or ""
    q, sz = tags(body)
    found = {"url": url, "status": r.status_code, "bytes": len(r.content), "quality": q, "sizes": sz,
             "direct": [], "hub": [], "host": [], "stream": [], "magnet": []}
    for m in A_RE.finditer(body):
        href = m.group("href")
        low = href.lower()
        if DIRECT_RE.search(low):
            found["direct"].append(href)
            continue
        for kind, needles in HOSTS.items():
            if any(n in low for n in needles):
                found[kind].append(href)
                break
        if low.startswith("magnet:"):
            found["magnet"].append(href)
    for k in ("direct", "hub", "host", "stream", "magnet"):
        found[k] = found[k][:3]
    return found


def first_results(search_url, query):
    """Anchors on the search page that look like results for the query."""
    try:
        r = get(search_url)
    except Exception as e:
        return [], f"{type(e).__name__}: {str(e)[:80]}"
    if r.status_code >= 400:
        return [], f"search HTTP {r.status_code}"
    base = urlparse(str(r.url))
    word = query.split()[0].lower()
    out = []
    for m in A_RE.finditer(r.text or ""):
        href, text = m.group("href"), re.sub(r"<[^>]+>", "", m.group("text")).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full = urljoin(str(r.url), href)
        p = urlparse(full)
        if p.netloc != base.netloc:
            continue
        if word not in (text + " " + full).lower():
            continue
        if full.rstrip("/") == str(r.url).rstrip("/"):
            continue
        if full not in out:
            out.append(full)
        if len(out) >= 3:
            break
    return out, None


def probe(rec, query):
    site = {"domain": rec["domain"], "search_url": rec.get("search_url")}
    if not rec.get("search_url"):
        return {**site, "verdict": "no-search"}
    results, err = first_results(rec["search_url"], query)
    site["results"] = results
    if err:
        site.update(verdict="search-failed", error=err)
        return site
    if not results:
        site.update(verdict="no-results")
        return site
    pages = [scan_page(results[0], referer=rec["search_url"])]
    if len(results) > 1:
        pages.append(scan_page(results[1], referer=rec["search_url"]))
    site["pages"] = pages
    score = {"direct": 3, "host": 2, "hub": 2, "magnet": 1, "stream": 0}
    best = 0
    for p in pages:
        for kind, weight in score.items():
            if p.get(kind):
                best = max(best, weight)
    site["verdict"] = {3: "direct", 2: "hub-or-host", 1: "magnet", 0: "page-only"}[best]
    site["qualities"] = sorted({q for p in pages for q in p.get("quality", [])})
    site["sizes"] = [s for p in pages for s in p.get("sizes", [])][:4]
    return site


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default="probe.json")
    ap.add_argument("--query", default="Thunderbolts 2025")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("-o", "--out", default="deep.json")
    a = ap.parse_args()

    recs = [r for r in json.load(open(a.inp)) if r.get("search_hits")]
    print(f"deep-probing {len(recs)} searchable sites", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=a.threads) as ex:
        out = list(ex.map(lambda r: probe(r, a.query), recs))
    order = {"direct": 0, "hub-or-host": 1, "magnet": 2, "page-only": 3, "no-results": 4, "search-failed": 5, "no-search": 6}
    out.sort(key=lambda r: order.get(r["verdict"], 9))
    json.dump(out, open(a.out, "w"), indent=1)

    print(f"{'verdict':<13}{'quality':<12}{'sizes':<12}{'domain':<28}first result", file=sys.stderr)
    for r in out:
        print(f"{r['verdict']:<13}{','.join(r.get('qualities', []))[:11]:<12}"
              f"{','.join(r.get('sizes', []))[:11]:<12}{r['domain'][:27]:<28}"
              f"{(r.get('results') or ['-'])[0][:60]}", file=sys.stderr)


if __name__ == "__main__":
    main()
