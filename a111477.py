#!/usr/bin/env python3
"""
a111477.py - get direct download URLs for movies on a.111477.xyz

How the site works (verified 2026-12):

    https://a.111477.xyz/movies/<Title>-<space>(YYYY)/    <- plain directory index
        |
        |  each file row carries data-url="/movies/.../Name.mkv"
        v
    https://a.111477.xyz/movies/<...>/Name.mkv            <- 307 redirect
        |
        v
    https://p.111477.xyz/bulk?u=<urlencoded file url>     <- real file bytes,
                                                              behind a Cloudflare
                                                              managed challenge

So the "download URL" is the p.111477.xyz/bulk?u=... form (the a.111477.xyz
link on its own only redirects). Browsers pass the challenge automatically;
this tool solves it once in a real Chrome (cfclear.py), caches the
cf_clearance cookie, and then the proxy URL works from plain curl too.

Commands:
    list   <movie-page-url>            print every file with size + both URLs
    urls   <movie-page-url>            just the download URLs (pipe friendly)
    probe  <file-url> [--bytes N]      Range-request a few bytes to confirm 200/206
    get    <file-url|movie-url> [...]  actually download (needs -o / -q)

Examples:
    python3 a111477.py list "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/"
    python3 a111477.py urls "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/" -q 1080p
    python3 a111477.py probe "https://p.111477.xyz/bulk?u=..."
    python3 a111477.py get  "<movie page url>" -q AV1 -o ~/Movies

Note: `probe`/`get` need the cf_clearance cookie; it is fetched automatically
(and re-fetched when Cloudflare starts returning 403 again).
"""

from __future__ import annotations

import argparse
import html
import json
import pathlib
import os
import re
import sys
import time
from urllib.parse import quote_plus, unquote, urljoin

try:
    from curl_cffi import requests as http
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency. Run:  python3 -m venv .venv && .venv/bin/pip install curl_cffi websockets")

import cfclear

HERE = pathlib.Path(__file__).resolve().parent
BASE = "https://a.111477.xyz"
PROXY = "https://p.111477.xyz/bulk?u="
UA_DEFAULT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# scraping the directory index
# --------------------------------------------------------------------------- #
ROW_RE = re.compile(
    r'<tr[^>]*data-entry="true"[^>]*data-name="(?P<name>[^"]*)"[^>]*data-url="(?P<url>[^"]*)"'
    r'.*?<td class="size"[^>]*data-sort="(?P<size>\d+)"[^>]*>(?P<human>[^<]*)</td>',
    re.S,
)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return str(n)


def _proxy():
    raw = os.environ.get("MASS_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    return {"http": raw, "https": raw} if raw else None


def get_html(url: str, timeout=60, attempts=4):
    """GET a page from the (unchallenged) listing host, honouring 429s."""
    r = None
    for i in range(attempts):
        ua = None
        try:
            st = cfclear.load_cache()
            ua = st.get("user_agent") if st else None
        except Exception:
            ua = None
        r = http.get(url, impersonate="chrome", timeout=timeout, proxies=_proxy(),
                     headers={"User-Agent": ua or UA_DEFAULT, "Accept": "text/html,*/*"})
        if r.status_code != 429:
            return r
        try:
            wait = float(r.headers.get("retry-after") or 10)
        except ValueError:
            wait = 10.0
        if i + 1 < attempts:
            print(f"Rate limited (429); waiting {wait:.0f}s and retrying...", file=sys.stderr)
            time.sleep(min(wait + 1, 120))
    return r


def fetch_listing(page_url: str, timeout=60) -> list[dict]:
    r = get_html(page_url, timeout=timeout)
    if r.status_code != 200:
        raise SystemExit(f"Listing fetch failed: HTTP {r.status_code} for {page_url}")
    text = r.text
    entries = []
    for m in ROW_RE.finditer(text):
        size = int(m.group("size"))
        entries.append(
            {
                "name": html.unescape(m.group("name")),
                "path": html.unescape(m.group("url")),
                "size": size,
                "size_human": m.group("human").strip() or human(size),
            }
        )
    if not entries:
        # pages with no .mkv rows (e.g. a season folder of subfolders)
        subs = re.findall(r'<a href="(/[^"]*/)">(?:&lt;)?\.\./', text)
        hint = " It looks like a folder index - try a subfolder." if subs else ""
        raise SystemExit(f"No files found on {page_url}.{hint}")
    for e in entries:
        e["origin_url"] = BASE + e["path"]
        e["proxy_url"] = resolve(e["origin_url"])
    return entries


# --------------------------------------------------------------------------- #
# download session (with automatic clearance refresh)
# --------------------------------------------------------------------------- #
class Session:
    """curl_cffi session carrying the Cloudflare cookies + matching UA."""

    def __init__(self, force_clearance=False, headed=False):
        self.state = cfclear.ensure_clearance(force=force_clearance, headed=headed)
        self.s = http.Session(impersonate="chrome")
        for c in self.state["cookies"]:
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain") or "p.111477.xyz")
        self.headers = {
            "User-Agent": self.state["user_agent"] or UA_DEFAULT,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": BASE + "/",
        }

    def refresh(self):
        self.state = cfclear.ensure_clearance(force=True)
        self.s = http.Session(impersonate="chrome")
        for c in self.state["cookies"]:
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain") or "p.111477.xyz")
        self.headers["User-Agent"] = self.state["user_agent"] or UA_DEFAULT

    def request(self, url, method="GET", extra_headers=None, timeout=60, attempts=4, **kw):
        """Request with automatic handling of the two failure modes:
        429 (rate limit -> honour Retry-After) and 403 + challenge page
        (cf_clearance expired -> solve again)."""
        for i in range(attempts):
            hdrs = dict(self.headers)
            if extra_headers:
                hdrs.update(extra_headers)
            r = self.s.request(method, url, headers=hdrs, timeout=timeout, **kw)

            if r.status_code == 429 or (
                r.status_code == 403 and b"just a moment" in r.content[:4096].lower()
            ):
                wait = r.headers.get("retry-after")
                try:
                    wait_s = float(wait) if wait else 10.0
                except ValueError:
                    wait_s = 10.0
                if r.status_code == 403:
                    print("Cloudflare cookie expired -> solving challenge again...", file=sys.stderr)
                    self.refresh()
                elif i + 1 < attempts:
                    print(f"Rate limited (429); waiting {wait_s:.0f}s and retrying...", file=sys.stderr)
                if i + 1 < attempts:
                    time.sleep(min(wait_s + 1, 120))
                    continue
            return r
        return r


def resolve(url: str) -> str:
    """Turn an a.111477.xyz file link into the proxy download URL.

    The site itself builds this with `origin + path` then percent-encodes it,
    and the server normalises to form encoding (`%20` -> `+`). We reproduce
    that exactly: percent-decode, then quote_plus with `/` and `:` kept raw.
    """
    if url.startswith(PROXY) or "p.111477.xyz/bulk" in url:
        return url
    if not url.startswith("http"):
        url = urljoin(BASE, url)
    return PROXY + quote_plus(unquote(url), safe="/:")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_list(args):
    entries = fetch_listing(args.page)
    sel = pick(entries, args)
    if args.json:
        print(json.dumps(sel, indent=2))
        return
    print(f"{len(sel)} file(s) - {args.page}\n")
    for i, e in enumerate(sel, 1):
        print(f"[{i}] {e['name']}")
        print(f"    size   : {e['size_human']} ({e['size']})")
        print(f"    direct : {e['origin_url']}")
        print(f"    proxy  : {e['proxy_url']}")
        print()


def cmd_urls(args):
    entries = pick(fetch_listing(args.page), args)
    for e in entries:
        print(e["proxy_url"] if not args.origin else e["origin_url"])


def fetch_index(max_age=6 * 3600, force=False) -> list[dict]:
    """All movie folders from https://a.111477.xyz/movies/ (cached on disk)."""
    cache = HERE / ".movies_index.json"
    if not force and cache.exists() and time.time() - cache.stat().st_mtime < max_age:
        try:
            return json.loads(cache.read_text())
        except Exception:
            pass
    print("Fetching /movies/ index (~11 MB)...", file=sys.stderr)
    r = get_html(BASE + "/movies/", timeout=120)
    if r.status_code != 200:
        raise SystemExit(f"Index fetch failed: HTTP {r.status_code}")
    out = [
        {"name": html.unescape(n), "url": BASE + html.unescape(u)}
        for n, u in re.findall(
            r'<tr[^>]*data-entry="true"[^>]*data-name="([^"]*)"[^>]*data-url="([^"]*)"', r.text
        )
    ]
    try:
        cache.write_text(json.dumps(out))
    except Exception:
        pass
    return out


def cmd_search(args):
    items = fetch_index(force=args.refresh)
    rx = re.compile(args.pattern, re.I)
    hits = [i for i in items if rx.search(i["name"])]
    if args.year:
        hits = [i for i in hits if f"({args.year})" in i["name"]]
    hits.sort(key=lambda i: i["name"])
    if not hits:
        raise SystemExit(f"No movie folder matching {args.pattern!r} (index of {len(items)}).")
    lim = args.limit or 25
    for i in hits[:lim]:
        print(f"{i['name']}\n  {i['url']}")
    if len(hits) > lim:
        print(f"... and {len(hits) - lim} more", file=sys.stderr)


def pick(entries, args):
    out = entries
    for pat in (args.q or []):
        rx = re.compile(pat, re.I)
        out = [e for e in out if rx.search(e["name"])]
    if not args.biggest and args.q:
        pass
    out = sorted(out, key=lambda e: -e["size"]) if args.biggest else out
    if not out:
        raise SystemExit("Nothing matched that filter.")
    if getattr(args, "limit", None):
        out = out[: args.limit]
    return out


def cmd_probe(args):
    url = resolve(args.url)
    sess = Session()
    n = max(1, args.bytes)
    r = sess.request(url, extra_headers={"Range": f"bytes=0-{n - 1}", "Accept": "*/*"},
                     timeout=60, stream=True)
    ctype = r.headers.get("content-type", "")
    print(f"HTTP {r.status_code}  content-type={ctype}")
    for k in ("content-length", "content-range", "accept-ranges", "content-disposition"):
        if r.headers.get(k):
            print(f"{k}: {r.headers[k]}")
    ok = r.status_code in (200, 206) and not ctype.startswith("text/html")
    if ok:
        head = r.iter_content(64)
        chunk = next(iter(head), b"")
        print(f"first bytes: {chunk[:32]!r}")
        print("\nOK - this URL streams real file data.")
    else:
        print("\nFAILED - not a file response.")
    r.close()
    sys.exit(0 if ok else 2)


def cmd_get(args):
    entries = pick(fetch_listing(args.page), args)
    if args.index:
        entries = [entries[args.index - 1]]
    out_dir = os.path.expanduser(args.out or "downloads")
    os.makedirs(out_dir, exist_ok=True)
    sess = Session()
    rc = 0
    for e in entries:
        dest = os.path.join(out_dir, e["name"])
        part = dest + ".part"
        print(f"Downloading {e['name']} ({e['size_human']}) -> {dest}", file=sys.stderr)
        have = os.path.getsize(part) if (args.resume and os.path.exists(part)) else 0
        if have and e["size"] and have >= e["size"]:
            os.replace(part, dest)
            print("  already complete, renamed .part", file=sys.stderr)
            continue
        extra = {"Range": f"bytes={have}-"} if have else None
        if have:
            print(f"  resuming at {human(have)}", file=sys.stderr)
        r = sess.request(e["proxy_url"], timeout=90, stream=True, extra_headers=extra)
        if have and r.status_code == 200:  # server ignored Range
            have = 0
        if r.status_code not in (200, 206):
            print(f"  HTTP {r.status_code}; skipping", file=sys.stderr)
            rc = 1
            r.close()
            continue
        done = have
        t0 = time.time()
        with open(part, "ab" if have else "wb") as f:
            for chunk in r.iter_content(1 << 20):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                if e["size"]:
                    pct = 100.0 * done / e["size"]
                    mbps = done / 1e6 / max(1e-6, time.time() - t0)
                    sys.stderr.write(f"\r  {pct:5.1f}%  {human(done)}  {mbps:6.1f} MB/s")
                    sys.stderr.flush()
        r.close()
        sys.stderr.write("\n")
        if e["size"] and done != e["size"]:
            print(f"  size mismatch ({done} != {e['size']}); left as {part}", file=sys.stderr)
            rc = 1
        else:
            os.replace(part, dest)
    sys.exit(rc)


def main():
    ap = argparse.ArgumentParser(
        description="List / resolve / download movie files from a.111477.xyz",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="show files with sizes and URLs")
    p.add_argument("page")
    p.add_argument("-q", action="append", help="regex filter on filename (repeatable), e.g. -q 2160p -q AV1")
    p.add_argument("-n", "--limit", type=int, help="max results")
    p.add_argument("-b", "--biggest", action="store_true", help="sort largest first")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("urls", help="print only download URLs")
    p.add_argument("page")
    p.add_argument("-q", action="append", help="regex filter on filename (repeatable)")
    p.add_argument("-n", "--limit", type=int)
    p.add_argument("-b", "--biggest", action="store_true")
    p.add_argument("--origin", action="store_true", help="print a.111477.xyz links instead of proxy links")
    p.set_defaults(func=cmd_urls)

    p = sub.add_parser("search", help="find movie folders by name in the /movies/ index")
    p.add_argument("pattern", help="regex on the folder name, e.g. '^Thunderbolts'")
    p.add_argument("--year", help="restrict to a year, e.g. 2025")
    p.add_argument("-n", "--limit", type=int, help="max hits (default 25)")
    p.add_argument("--refresh", action="store_true", help="re-download the index")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("probe", help="range-request a few bytes to verify a link works")
    p.add_argument("url", help="proxy URL, or any file/page link")
    p.add_argument("--bytes", type=int, default=1024)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("get", help="download a file for real")
    p.add_argument("page", help="movie page URL")
    p.add_argument("-q", action="append", help="regex filter on filename (repeatable)")
    p.add_argument("-i", "--index", type=int, help="1-based number from `list`")
    p.add_argument("-o", "--out", help="output directory (default: ./downloads)")
    p.add_argument("-r", "--resume", action="store_true", help="resume an existing .part file")
    p.set_defaults(func=cmd_get)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
