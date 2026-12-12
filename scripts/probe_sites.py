#!/usr/bin/env python3
"""
probe_sites.py - test each candidate download site on its own.

No site is treated like another: this only measures the generic facts that
decide whether an adapter is worth writing.

  * is it alive, and what does it answer with
  * is it behind Cloudflare / DDoS-Guard / a JS interstitial
  * does it expose a search form, and what is the resulting query URL
  * does a search for a known title actually return candidate links

Usage:
    python3 scripts/probe_sites.py --sites dlsites.json -o probe.json \
        --query "Thunderbolts 2025" --threads 12
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote_plus, urljoin

from curl_cffi import requests as http

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")

CHALLENGE_MARKERS = (
    "just a moment", "attention required", "checking your browser",
    "ddos-guard", "verifying you are human", "perform security verification",
    "enable javascript and cookies to continue",
)
PARKED_MARKERS = ("domain for sale", "buy this domain", "parked", "site not found")

FORM_RE = re.compile(r"<form[^>]*action=[\"'](?P<action>[^\"']*)[\"'][^>]*>(?P<body>.*?)</form>", re.S | re.I)
# any text input counts: sites name the search box q, s, search, query, kw, "searchbox"...
INPUT_RE = re.compile(
    r"<input[^>]*(?:name|id)=[\"'](?P<name>[a-z0-9_]{1,20})[\"'][^>]*>", re.I)
TEXT_INPUT_RE = re.compile(r"<input[^>]*type=[\"']text[\"']", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
FILE_LINK_RE = re.compile(r"href=[\"'][^\"']*\.(mkv|mp4|avi)\b", re.I)
# where the actual bytes tend to live behind a download page
HUB_RE = re.compile(r"(hubcloud|gdflix|filepress|gofile|pixeldrain|1fichier|buzzheavier|"
                    r"drive\.google|workupload|mega\.nz|akmfiles|hubdrive|katdrive|"
                    r"magnet:\?|instadp|drive\.usercontent)", re.I)

# most sites have no <form>: the search lives on a path. Try the usual shapes.
SEARCH_PATTERNS = (
    "/search/{q}", "/search/{q}/", "/?s={q}", "/index.php?s={q}", "/?q={q}",
    "/search.php?q={q}", "/find/{q}", "/search/?q={q}", "/?search={q}",
    "/search?keyword={q}", "/?key={q}", "/movies/search/{q}",
)


def get(url, timeout=20, **kw):
    return http.get(url, impersonate="chrome", timeout=timeout,
                    headers={"User-Agent": UA, "Accept": "text/html,*/*"}, **kw)


def probe(site, query):
    rec = {"name": site.get("name"), "domain": site.get("domain"), "url": site["url"], "desc": site.get("desc")}
    t0 = time.time()
    try:
        r = get(site["url"])
    except Exception as e:
        rec.update(status=None, error=f"{type(e).__name__}: {str(e)[:120]}", verdict="unreachable")
        return rec
    body = r.text or ""
    low = body[:40000].lower()
    title = (TITLE_RE.search(body).group(1).strip()[:90] if TITLE_RE.search(body) else "")
    rec.update(
        status=r.status_code,
        final_url=str(r.url),
        bytes=len(r.content),
        title=title,
        server=r.headers.get("server"),
        cf_ray=bool(r.headers.get("cf-ray")),
        ms=int((time.time() - t0) * 1000),
    )
    rec["challenge"] = any(m in low for m in CHALLENGE_MARKERS) or (r.status_code in (403, 503) and rec["cf_ray"])
    rec["parked"] = any(m in low for m in PARKED_MARKERS)

    # search surface
    rec["search_url"] = None
    candidates = []
    for m in FORM_RE.finditer(body):
        inner = m.group("body") or ""
        if not TEXT_INPUT_RE.search(inner):
            continue
        nm = INPUT_RE.search(inner)
        if not nm:
            continue
        action = urljoin(rec["final_url"] or site["url"], m.group("action") or "")
        if not action.startswith("http"):
            continue
        candidates.append(f"{action}{'&' if '?' in action else '?'}{nm.group('name')}={quote_plus(query)}")
        if len(candidates) >= 3:
            break
    rec["search_candidates"] = candidates
    rec["search_url"] = candidates[0] if candidates else None

    word = query.split()[0].lower()
    for cand in candidates if not rec["challenge"] else []:
        try:
            s = get(cand)
            sbody = s.text or ""
            hits = sbody.lower().count(word)
            rec.update(search_url=cand, search_status=s.status_code, search_hits=hits,
                       search_file_links=len(FILE_LINK_RE.findall(sbody)), search_bytes=len(s.content))
            if hits:
                break
        except Exception as e:
            rec["search_error"] = f"{type(e).__name__}: {str(e)[:100]}"

    # no form found? try the well-known search paths (each site is different)
    if not rec.get("search_hits") and not rec["challenge"]:
        from urllib.parse import quote
        for pat in SEARCH_PATTERNS:
            cand = urljoin(rec["final_url"] or site["url"], pat.format(q=quote(query)))
            try:
                s2 = get(cand)
            except Exception:
                continue
            if s2.status_code >= 400:
                continue
            body2 = s2.text or ""
            hits = body2.lower().count(word)
            if hits:
                rec.update(search_url=cand, search_status=s2.status_code, search_hits=hits,
                           search_file_links=len(FILE_LINK_RE.findall(body2)),
                           search_hubs=sorted({h.lower() for h in HUB_RE.findall(body2)})[:4],
                           search_pattern=pat, search_bytes=len(s2.content))
                break

    # verdict
    if rec["challenge"]:
        rec["verdict"] = "challenge"
    elif rec["parked"] or r.status_code >= 400:
        rec["verdict"] = "dead"
    elif rec.get("search_hits"):
        rec["verdict"] = "searchable"
    elif rec["search_url"]:
        rec["verdict"] = "search-no-hits"
    else:
        rec["verdict"] = "no-search"
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sites", required=True)
    ap.add_argument("--query", default="Thunderbolts 2025")
    ap.add_argument("--threads", type=int, default=10)
    ap.add_argument("-o", "--out", default="probe.json")
    a = ap.parse_args()

    sites = json.load(open(a.sites))
    print(f"probing {len(sites)} sites, {a.threads} at a time, query={a.query!r}", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=a.threads) as ex:
        results = list(ex.map(lambda s: probe(s, a.query), sites))
    results.sort(key=lambda r: (r.get("verdict") != "searchable", -(r.get("search_hits") or 0)))

    json.dump(results, open(a.out, "w"), indent=1)
    print(f"{'verdict':<16}{'status':<8}{'hits':<6}{'files':<7}{'domain':<30}title", file=sys.stderr)
    for r in results:
        print(f"{r.get('verdict','?'):<16}{str(r.get('status')):<8}{str(r.get('search_hits','-')):<6}"
              f"{str(r.get('search_file_links','-')):<7}{r['domain'][:29]:<30}{r.get('title','')[:40]}",
              file=sys.stderr)
    counts = {}
    for r in results:
        counts[r.get("verdict")] = counts.get(r.get("verdict"), 0) + 1
    print("\nsummary:", json.dumps(counts), file=sys.stderr)


if __name__ == "__main__":
    main()
