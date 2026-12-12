#!/usr/bin/env python3
"""
deep_sweep.py - one site, escalated through every technique we have, in order.

The rules of this file:

  * never give up because a site "looks hard" - give up only when a specific,
    named blocker is hit, and record which one
  * try the cheap techniques before the expensive ones, but always try the
    expensive ones (real browser, JS-intercepted network, obfuscated params)
  * judge download links by the *label* the site shows a human, not by whether
    the URL happens to contain "hubcloud" - that mistake is why 16 real links on
    4khdhub were missed by three earlier sweeps

Ladder (each rung records its own outcome):

  l0 http      plain request: alive? challenge? what does it redirect to?
  l1 search    find the site's search: form, WP REST API, or /search/<q> paths
  l2 movie     locate the movie page from the search results
  l3 anchors   parse every <a> by visible text -> "Download HubCloud", "1080p"...
  l4 browser   drive real Chrome: click those anchors, capture every request the
               site makes, follow popups and mediator pages, decode base64/hex
  l5 hub       if a hub host was reached (hubcloud/gdflix/...), click Generate
  l6 verify    Range-fetch the first 1 MiB of any file URL and check the bytes

Output: one JSON per site, with `verdict`, `blocker`, and the full ladder.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from urllib.parse import quote, quote_plus, urljoin, urlparse

from curl_cffi import requests as http

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")

FILE_RE = re.compile(r"\.(mkv|mp4|avi|m4v|mov)(\?|#|$)", re.I)
# ad/analytics/player CDNs: they serve real video bytes (a 1 MiB ad passes a Range
# magic check and looks exactly like a hit), so they must be excluded by host, not
# by content. Without this, an interstitial's preroll reads as "DIRECT FILE".
AD_HOSTS = ("2mdn.net", "doubleclick", "googlevideo", "google-analytics", "googletagmanager",
            "gstatic", "vidverto", "adservice", "adsystem", "imasdk", "amazon-adsystem",
            "adnxs", "criteo", "taboola", "outbrain", "popads", "propellerads", "hilltopads")
ASSET_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|css|js|woff2?)($|\?)", re.I)


def is_noise(u: str) -> bool:
    """True for URLs that can never be the film."""
    ul = u.lower()
    if any(h in ul for h in AD_HOSTS):
        return True
    if ASSET_RE.search(ul):
        return True
    return "/collect?v=" in ul or "/pagead/" in ul
HUB_HOSTS = ("hubcloud", "gdflix", "filepress", "hubdrive", "katdrive", "akmfiles", "hblinks",
             "instantlinks", "gdlink", "filebee", "hubcdn", "gpdl")
# direct-ish hosts that a plain HTTPS client can pull without any account
FREE_HOSTS = ("pixeldrain", "buzzheavier", "gofile", "workupload", "1fichier", "krakenfiles",
              "fileditch", "mega.nz", "drive.google", "r2.dev", "cloudflarestorage", "workers.dev",
              "dropbox", "archive.org")
CHALLENGE = ("just a moment", "attention required", "checking your browser", "ddos-guard",
             "verifying you are human", "perform security verification", "enable javascript and cookies")
DEAD = ("domain for sale", "buy this domain", "site not found", "account suspended",
        "this domain is parked", "404 not found")

BTN_TEXT = re.compile(r"(download|hubcloud|hubdrive|gdflix|filepress|1080p|2160p|720p|480p|4k|"
                      r"generate|get link|watch now|continue|click here)", re.I)
NAV_NOISE = re.compile(r"(official site|movies$|^4k movies|telegram|join|category|"
                       r"home$|contact|dmca|privacy|request|trending|^downloadhub$|^home)", re.I)
STRONG = re.compile(r"(hubcloud|hubdrive|gdflix|filepress|gdrive|gdlink|katdrive|akmfiles|"
                    r"download\s*(link|now|1080p|720p|480p|2160p|4k)|\[download\]|"
                    r"direct\s*link|fast\s*link|link\s*\(fast\)|watch\s*online|"
                    r"^\W*link\b|instant|instant\s*dl)", re.I)

SEARCH_INPUT = re.compile(r"<input[^>]*(?:name|id)=[\"']([a-z0-9_]{1,20})[\"']", re.I)
FORM_RE = re.compile(r"<form[^>]*action=[\"']([^\"']*)[\"'][^>]*>(.*?)</form>", re.S | re.I)
ANCHOR_RE = re.compile(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.S | re.I)


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


PW_ARGS = ["--no-sandbox", "--disable-dev-shm-usage",
           "--disable-blink-features=AutomationControlled", "--disable-gpu",
           "--no-first-run", "--no-default-browser-check"]


def launch(pw):
    """Start a browser, preferring an installed Chrome channel over a download.

    Runners have google-chrome preinstalled; a dev box usually has Chrome too.
    PW_CHANNEL= (empty) forces bundled chromium.
    """
    want = os.environ.get("PW_CHANNEL", "chrome")
    tried = []
    for ch in ([want] if want else []) + ["chrome", ""]:
        if ch in tried:
            continue
        tried.append(ch)
        try:
            kw = {"headless": True, "args": PW_ARGS}
            if ch:
                kw["channel"] = ch
            br = pw.chromium.launch(**kw)
            print(f"  [browser] launched channel={ch or 'bundled-chromium'}",
                  file=sys.stderr, flush=True)
            return br
        except Exception as e:
            print(f"  [browser] channel={ch or 'bundled'} failed: {type(e).__name__}",
                  file=sys.stderr, flush=True)
    raise RuntimeError("no_usable_browser")


FLARE = os.environ.get("FLARE_URL", "").rstrip("/")
_flare_cache = {}


def flare_solution(url, timeout=90):
    """Clear the site's Cloudflare challenge once per host and keep the cookies.

    A runner's plain Chrome cannot pass these interstitials, so without this the
    13 challenge-protected sites would all die at l0. Returns (cookies, ua).
    """
    if not FLARE:
        return None
    host = urlparse(url).netloc.lower()
    if host in _flare_cache:
        return _flare_cache[host]
    import urllib.request as ur
    payload = json.dumps({"cmd": "request.get", "url": url,
                          "maxTimeout": timeout * 1000}).encode()
    req = ur.Request(FLARE + "/v1", data=payload,
                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        sol = json.loads(ur.urlopen(req, timeout=timeout + 60).read()).get("solution") or {}
    except Exception:
        sol = {}
    ck = "; ".join(f"{c['name']}={c['value']}" for c in sol.get("cookies") or [])
    val = (ck, sol.get("userAgent") or UA) if ck else None
    _flare_cache[host] = val
    return val


class _FSResponse:
    """Minimal stand-in for a requests response, filled from a solved page."""

    def __init__(self, text, status, url, headers=None):
        self.text = text
        self.content = (text or "").encode("utf-8", "ignore")
        self.status_code = status or 0
        self.url = url or ""
        self.headers = headers or {}


def flare_get(url, timeout=90):
    """Fetch a page *through* the solver instead of borrowing its cookie.

    Cloudflare binds cf_clearance to the TLS/HTTP2 fingerprint that earned it, so a
    curl_cffi request holding a valid cookie from FlareSolverr's Chrome still gets
    403 -- measured from the same runner, same IP. Only the solver's own browser can
    reuse its clearance, so challenged sites must be fetched by it end to end.
    """
    if not FLARE:
        return None
    import urllib.request as ur
    payload = json.dumps({"cmd": "request.get", "url": url,
                          "maxTimeout": int(timeout * 1000)}).encode()
    req = ur.Request(FLARE + "/v1", data=payload,
                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        d = json.loads(ur.urlopen(req, timeout=timeout + 90).read())
    except Exception:
        return None
    sol = d.get("solution") or {}
    if not sol:
        return None
    return _FSResponse(sol.get("response") or "", sol.get("status"),
                       sol.get("url") or url, sol.get("headers") or {})


def http_get(url, timeout=25, referer=None, cookie=None):
    if FLARE and os.environ.get("FLARE_ALL", "1") != "0":
        r = flare_get(url, timeout=max(timeout, 60))
        if r is not None:
            return r
    ua = UA
    if FLARE and not cookie:
        f = flare_solution(url)
        if f:
            cookie, ua = f
    h = {"User-Agent": ua, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    if referer:
        h["Referer"] = referer
    if cookie:
        h["Cookie"] = cookie
    return http.get(url, impersonate="chrome", timeout=timeout, headers=h, allow_redirects=True)


class Run:
    def __init__(self, site):
        self.site = site
        self.rec = {
            "site": site.get("name"), "domain": site["domain"], "url": site["url"],
            "ladder": {}, "blocker": None, "verdict": None,
            "movie_page": None, "search_url": None,
            "download_buttons": [], "hubs": [], "files": [], "hosts": [],
            "hops": [], "verify": None, "notes": [],
        }

    def rung(self, name, status, detail, **extra):
        self.rec["ladder"][name] = {"status": status, "detail": str(detail)[:300], **extra}
        print(f"  [{name}] {status}: {str(detail)[:150]}", file=sys.stderr, flush=True)

    def block(self, reason):
        self.rec["blocker"] = reason
        return self.rec

    # ---------------------------------------------------------------- l0
    def l0_http(self):
        try:
            r = http_get(self.site["url"], timeout=20)
        except Exception as e:
            self.rung("l0_http", "fail", f"{type(e).__name__}: {e}")
            return self.block(f"unreachable: {type(e).__name__}")
        body = (r.text or "")[:200000]
        low = body.lower()
        self.rec["resolved"] = str(r.url)
        self.rec["http_status"] = r.status_code
        if any(m in low for m in CHALLENGE) or (r.status_code in (403, 503) and r.headers.get("cf-ray")):
            self.rung("l0_http", "challenge", f"HTTP {r.status_code}, Cloudflare interstitial",
                      cf_ray=r.headers.get("cf-ray"), server=r.headers.get("server"))
            if FLARE:
                self.rung("l0_http", "challenge-solved-attempt", "retrying through solver")
                r2 = flare_get(self.site["url"], timeout=90)
                if r2 is not None and r2.status_code == 200 and not any(
                        m in (r2.text or "").lower()[:4000] for m in CHALLENGE):
                    self.html = r2.text
                    self.base = r2.url or self.site["url"]
                    self.rec["resolved"] = self.base
                    self.rec["http_status"] = 200
                    self.rung("l0_http", "ok-via-solver", f"{len(r2.content)}B cleared by solver")
                    return None
            self.rec["verdict"] = "cf_challenge"
            return self.block("cloudflare_interstitial")
        if r.status_code >= 400:
            self.rung("l0_http", "fail", f"HTTP {r.status_code}")
            return self.block(f"http_{r.status_code}")
        if any(m in low for m in DEAD):
            self.rung("l0_http", "dead", "parked/suspended page")
            return self.block("dead_or_parked")
        self.rung("l0_http", "ok", f"HTTP {r.status_code}, {len(r.content)}B, title="
                                   f"{clean_text(re.search(r'<title[^>]*>(.*?)</title>', body, re.S).group(1))[:60] if re.search(r'<title[^>]*>(.*?)</title>', body, re.S) else '-'}")
        self.html = body
        self.base = str(r.url)
        return None

    # ---------------------------------------------------------------- l1
    def l1_search(self, query):
        home = self.html or ""
        self.home_sig = (len(home), clean_text(re.search(r"<title[^>]*>(.*?)</title>", home, re.S)
                                              .group(1)) if re.search(r"<title", home) else "")
        platform = ("wp" if "wp-content" in home else
                    "joomla" if ("com_search" in home or "option=com_" in home) else "generic")
        self.rung("l1_search", "probe", f"platform={platform}")
        cands = []
        for m in FORM_RE.finditer(self.html):
            inner = m.group(2) or ""
            nm = SEARCH_INPUT.search(inner)
            if nm and re.search(r"type=[\"']text[\"']", inner, re.I):
                cands.append(urljoin(self.base, m.group(1) or "") +
                             f"{'&' if '?' in (m.group(1) or '') else '?'}{nm.group(1)}={quote_plus(query)}")
        # Joomla/WordPress/plain-laravel shapes
        for pat in ("/index.php?option=com_search&searchword={q}", "/search/{p}", "/?s={q}",
                    "/search?q={q}", "/?q={q}", "/find/{p}", "/?search={q}", "/search/{q}",
                    "/search.php?q={q}", "/movies/search/{p}?q={q}"):
            cands.append(urljoin(self.base, pat.format(q=quote_plus(query), p=quote(query))))
        # WordPress REST API is a different surface entirely - try it first
        wp = urljoin(self.base, f"/wp-json/wp/v2/search?search={quote_plus(query)}&per_page=10")
        try:
            r = http_get(wp, timeout=20)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                data = r.json()
                if isinstance(data, list) and data:
                    self.rung("l1_search", "ok", f"WP REST API: {len(data)} result(s)", kind="wp_api")
                    self.rec["search_url"] = wp
                    return data[0].get("url") or data[0].get("link")
        except Exception:
            pass

        ok = 0
        for c in dict.fromkeys(cands):
            try:
                r = http_get(c, timeout=18)
            except Exception:
                continue
            if r.status_code >= 400 or len(r.content) < 500:
                continue
            body = r.text or ""
            if any(m in body.lower() for m in CHALLENGE):
                continue
            body_low = body.lower()
            words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 3]
            if not any(w in body_low for w in words):
                continue           # not a results page for this query
            if (len(body), clean_text(re.search(r"<title[^>]*>(.*?)</title>", body, re.S).group(1))
                    if re.search(r"<title", body) else (0, "")) == self.home_sig:
                continue           # route ignored the query and served the homepage
            ok += 1
            slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
            word = query.split()[0].lower()
            for href, text in ANCHOR_RE.findall(body):
                full = urljoin(str(r.url), href)
                if not full.startswith("http"):
                    continue
                # a movie page is usually *on* the same host; only skip other hosts'
                # bare homepages and obvious non-article links
                if full.rstrip("/") in (self.base.rstrip("/"), "https://" + HOST_OF(self.base)):
                    continue
                if re.search(r"/(category|tag|page|author|feed|wp-|#|about|contact|dmca|privacy)",
                             full, re.I):
                    continue
                if re.search(r"(search|find|\?s=|option=com_|query)", full, re.I):
                    continue
                if slug in full.lower() or slug.replace("-", " ") in clean_text(text).lower() \
                        or (word in full.lower() and len(clean_text(text)) > 12):
                    self.rung("l1_search", "ok", f"search {c[:70]} -> result {full[:80]}", kind="form")
                    self.rec["search_url"] = c
                    return full
        if ok:
            self.rung("l1_search", "no_result", f"searched {ok} endpoint(s), no matching movie link")
            return self.block("search_returns_nothing")
        self.rung("l1_search", "no_surface", "no form, no WP API, no working /search path")
        return self.block("no_search_surface")

    # ---------------------------------------------------------------- l2
    def l2_movie(self, movie_url, query):
        try:
            r = http_get(movie_url, timeout=25, referer=self.rec.get("search_url"))
        except Exception as e:
            self.rung("l2_movie", "fail", f"{type(e).__name__}")
            return self.block("movie_page_unreachable")
        if r.status_code >= 400:
            self.rung("l2_movie", "fail", f"HTTP {r.status_code}")
            return self.block(f"movie_page_http_{r.status_code}")
        self.movie_html = r.text or ""
        self.rec["movie_page"] = str(r.url)
        title = re.search(r"<title[^>]*>(.*?)</title>", self.movie_html, re.S)
        t = clean_text(title.group(1))[:90] if title else ""
        word = query.split()[0].lower()
        self.rung("l2_movie", "ok", f"{len(r.content)}B title={t}", hosted_movie=word in t.lower())
        self.rec["movie_title"] = t
        return None

    # ---------------------------------------------------------------- l3
    def l3_anchors(self):
        anchors = [(urljoin(self.rec["movie_page"], h), clean_text(txt))
                   for h, txt in ANCHOR_RE.findall(self.movie_html)]
        labelled = [(h, t) for h, t in anchors if BTN_TEXT.search(t)]
        self.rec["download_buttons"] = [{"text": t[:60], "href": h[:200],
                                         "kind": classify(h, t)} for h, t in labelled[:20]]
        hubs = [(h, t) for h, t in labelled if classify(h, t) in ("hub", "free_host")]
        files = [(h, t) for h, t in anchors if FILE_RE.search(h)]
        self.rec["hubs"] = [h for h, _ in hubs][:10]
        self.rec["files"] = [h for h, _ in files][:10]
        self.rung("l3_anchors", "ok" if labelled else "none",
                  f"{len(labelled)} labelled button(s), {len(hubs)} to a host, {len(files)} file link(s)")
        return None

    # ---------------------------------------------------------------- l4/l5
    def _browser_search(self, pg, query):
        """Type the film into the site's own search box and open the best hit.

        Half of these sites answer /?s= with nothing because their search is a POST
        or a JS widget; a human gets results anyway. This is that human, minus the
        guessing: fill the first text input, submit, score the results by tokens.
        """
        rec = self.rec
        try:
            pg.goto(self.base, wait_until="domcontentloaded", timeout=35000)
            pg.wait_for_timeout(1800)
        except Exception as e:
            rec["hops"].append({"search_home_fail": type(e).__name__})
            return False
        box = None
        for sel in ("input[type='search']", "input[name='s']", "input[name='q']",
                    "input[type='text']", "input[placeholder*='earch']"):
            try:
                loc = pg.locator(sel).first
                if loc.count() and loc.is_visible(timeout=800):
                    box = loc
                    break
            except Exception:
                continue
        if box is None:
            # many themes hide the field behind an icon/modal: open it, then look again
            for sel in ("[class*='search'] button", "[class*='search'] a", "a[href*='search']",
                        "[aria-label*='earch']", ".search-toggle", "#search-toggle",
                        "svg[class*='search']", "[data-toggle='search']"):
                try:
                    loc = pg.locator(sel).first
                    if loc.count():
                        loc.click(timeout=2500, no_wait_after=True)
                        pg.wait_for_timeout(1200)
                        cand = pg.locator("input[type='text'], input[type='search'], input[name='s']").first
                        if cand.count() and cand.is_visible(timeout=800):
                            box = cand
                            break
                except Exception:
                    continue
        if box is None:
            # last resort: let the browser render the search URL itself
            try:
                pg.goto(self.base.rstrip("/") + "/?s=" + quote_plus(query),
                        wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(2500)
                links = pg.eval_on_selector_all(
                    "a", "els=>els.map(e=>({t:(e.innerText||'').trim(),h:e.href}))")
                words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
                best, best_sc = None, 0
                for a in links:
                    h, txt = a["h"] or "", (a["t"] or "").lower()
                    if not h.startswith("http") or len(txt) < 4:
                        continue
                    if FILE_RE.search(h) or any(x in h.lower() for x in HUB_HOSTS + FREE_HOSTS):
                        continue
                    sc = sum(2 for w in words if w in h.lower()) + sum(3 for w in words if w in txt)
                    if sc > best_sc:
                        best, best_sc = h, sc
                if best and best_sc >= 4:
                    rec["search_url"] = pg.url
                    rec["movie_page"] = best
                    self.rung("l4_browser", "search-ok",
                              f"rendered ?s= in the browser, picked {best[:80]}")
                    return True
            except Exception:
                pass
            rec["hops"].append({"search": "no_visible_input"})
            return False
        try:
            box.fill(query, timeout=5000)
            box.press("Enter")
            pg.wait_for_timeout(4000)
        except Exception as e:
            rec["hops"].append({"search_fill_fail": type(e).__name__})
            return False
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        try:
            links = pg.eval_on_selector_all(
                "a", "els=>els.map(e=>({t:(e.innerText||'').trim(),h:e.href}))")
        except Exception:
            links = []
        rec["hops"].append({"searched": pg.url[:120], "results": len(links)})
        best, best_sc = None, 0
        for a in links:
            h, txt = a["h"] or "", (a["t"] or "").lower()
            if not h.startswith("http") or len(txt) < 4:
                continue
            sc = sum(2 for w in words if w in h.lower()) + sum(3 for w in words if w in txt)
            if FILE_RE.search(h) or any(x in h.lower() for x in HUB_HOSTS + FREE_HOSTS):
                continue
            if sc > best_sc:
                best, best_sc = h, sc
        if best and best_sc >= 4:
            rec["search_url"] = pg.url
            rec["movie_page"] = best
            rec["hops"].append({"picked": best[:120], "score": best_sc})
            self.rung("l4_browser", "search-ok", f"typed query, picked {best[:80]} (score {best_sc})")
            return True
        rec["hops"].append({"search": "no_result_above_threshold", "best_score": best_sc})
        return False

    def l4_browser(self, query):
        """Bounded crawl through the site's own click path.

        A DDL site typically hides the link two clicks deep:
            movie page -> quality page (same host) -> links page -> hub -> file
        So we follow same-host navigations up to depth 3, click the labelled
        buttons a human would, and watch every request from every page
        (including popups) for hub hosts and file URLs.
        """
        from playwright.sync_api import sync_playwright
        rec = self.rec
        rec.setdefault("hubs", []); rec.setdefault("files", []); rec.setdefault("hosts", [])
        deadline = time.time() + 150
        start_url = rec.get("movie_page") or self.base
        # stay on this film's own click path: its slug, or an explicitly link-ish page
        seg = [x for x in urlparse(start_url).path.split("/") if x]
        hint = re.sub(r"[^a-z0-9]+", "-", (seg[-1] if seg else "").lower())[:14]
        title_words = [w for w in re.findall(r"[a-z0-9]+",
                        (rec.get("movie_title") or "").lower()) if len(w) > 4][:3]

        def on_path(u):
            ul = u.lower()
            if re.search(r"/(category|tag|genre|page|author|label|movies|series|year|quality)/", ul):
                return False
            if hint and hint in ul:
                return True
            if any(w in ul for w in title_words):
                return True
            return bool(re.search(r"(/download|/link|watch-online|/file)", ul))

        try:
            with sync_playwright() as pw:
                br = launch(pw)
                ua = UA
                cookies = None
                if FLARE:
                    f = flare_solution(self.base)
                    if f:
                        cookies, ua = f
                ctx = br.new_context(user_agent=ua, viewport={"width": 1366, "height": 900},
                                     extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
                if cookies:
                    jar = []
                    for part in cookies.split("; "):
                        if "=" in part:
                            k, v = part.split("=", 1)
                            jar.append({"name": k, "value": v,
                                        "domain": "." + urlparse(self.base).netloc.lower(),
                                        "path": "/"})
                    try:
                        ctx.add_cookies(jar)
                        rec["notes"].append(f"injected {len(jar)} flare cookies into browser")
                    except Exception as e:
                        rec["notes"].append(f"cookie inject failed: {type(e).__name__}")
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                    "window.chrome={runtime:{}};")
                pages = []

                def watch(pg):
                    pages.append(pg)

                    def on_req(r):
                        u = r.url
                        if is_noise(u):
                            return
                        if FILE_RE.search(u) and not re.search(r"\.(css|js|png|jpg|gif|svg|woff)", u, re.I):
                            rec["files"].append(u)
                        if any(h in u.lower() for h in HUB_HOSTS):
                            rec["hubs"].append(u)
                        if any(h in u.lower() for h in FREE_HOSTS):
                            rec["hosts"].append(u)
                    pg.on("request", on_req)

                ctx.on("page", watch)
                pg = ctx.new_page(); watch(pg)

                if not rec.get("movie_page"):
                    self._browser_search(pg, query)
                    start_url = rec.get("movie_page") or self.base
                queue = [(start_url, 0)]
                visited = set()
                while queue and time.time() < deadline and not (rec["files"] or rec["hosts"]):
                    url, depth = queue.pop(0)
                    if url in visited:
                        continue
                    visited.add(url)
                    try:
                        pg.goto(url, wait_until="domcontentloaded", timeout=35000)
                        pg.wait_for_timeout(2200)
                    except Exception as e:
                        rec["hops"].append({"goto_fail": url[:120], "err": type(e).__name__})
                        continue
                    if any(m in (pg.content() or "").lower()[:4000] for m in CHALLENGE):
                        rec["hops"].append({"challenge_on": url[:120]})
                        continue
                    try:
                        live = pg.eval_on_selector_all(
                            "a,button",
                            "els=>els.map((e,i)=>({i,t:(e.innerText||'').trim().slice(0,60),"
                            "h:e.getAttribute('href')||''}))")
                    except Exception:
                        live = []
                    if depth == 0:
                        rec["live_buttons"] = [{"text": b["t"][:50], "href": b["h"][:160]}
                                               for b in live if BTN_TEXT.search(b["t"])][:20]
                    btns = [b for b in live if len(b["t"]) > 1 or b["h"]]
                    btns.sort(key=lambda b: -score_btn(b["t"], urljoin(url, b["h"]) if b["h"] else ""))
                    for b in btns[:12]:
                        if score_btn(b["t"], b["h"]) >= 6:
                            rec.setdefault("ranked_buttons", []).append(
                                {"text": b["t"][:50], "href": b["h"][:150]})
                    # some sites put the player/links in an iframe
                    try:
                        for src in pg.eval_on_selector_all("iframe", "e=>e.map(x=>x.src)"):
                            if src and any(h in src.lower() for h in HUB_HOSTS + FREE_HOSTS):
                                rec["hubs"].append(src)
                    except Exception:
                        pass
                    self.rung("l4_browser", "probe",
                              f"depth {depth}: {len(btns)} button(s) on {url[:60]}")

                    clicked = 0
                    for b in btns:
                        if time.time() > deadline or clicked >= 6:
                            break
                        if score_btn(b["t"], b["h"]) < 4:
                            break
                        href = urljoin(url, b["h"]) if b["h"] else ""
                        kind = classify(href, b["t"]) if href else "js"
                        if kind in ("hub", "free_host", "file"):
                            (rec["hubs"] if kind == "hub" else
                             rec["hosts"] if kind == "free_host" else rec["files"]).append(href)
                        elif href.startswith("http") and HOST_OF(href) == HOST_OF(url) \
                                and depth < 2 and on_path(href) \
                                and href.rstrip("/") != url.rstrip("/"):
                            queue.append((href, depth + 1))
                        before = len(pages)
                        try:
                            loc = pg.locator("a,button").nth(b["i"])
                            if not loc.is_visible(timeout=400):
                                continue
                            loc.click(timeout=3000, no_wait_after=True)
                            clicked += 1
                            pg.wait_for_timeout(2000)
                            for extra in pages[before:]:
                                if extra is not pg:
                                    try:
                                        extra.wait_for_timeout(2000)
                                        rec["hops"].append({"click": b["t"][:30],
                                                            "popup": extra.url[:150]})
                                        if depth < 2 and extra.url.startswith("http") \
                                                and HOST_OF(extra.url) == HOST_OF(url) \
                                                and on_path(extra.url):
                                            queue.append((extra.url, depth + 1))
                                        extra.close()
                                    except Exception:
                                        pass
                            if pg.url != url:
                                rec["hops"].append({"click": b["t"][:30], "nav": pg.url[:150]})
                                if HOST_OF(pg.url) == HOST_OF(url) and depth < 2 and on_path(pg.url):
                                    queue.append((pg.url, depth + 1))
                                pg.goto(url, wait_until="domcontentloaded", timeout=25000)
                                pg.wait_for_timeout(1000)
                        except Exception:
                            continue

                for k in ("files", "hubs", "hosts"):
                    rec[k] = list(dict.fromkeys(rec[k]))
                rec["decoded"] = decode_candidates(rec["hops"])
                ctx.close(); br.close()
        except Exception as e:
            self.rung("l4_browser", "fail", f"{type(e).__name__}: {str(e)[:120]}")
            return self.block(f"browser_failed: {type(e).__name__}")

        self.rung("l4_browser", "ok",
                  f"{len(rec['files'])} file url(s), {len(rec['hubs'])} hub url(s), "
                  f"{len(rec['hosts'])} free-host url(s) captured; visited {len(visited)} page(s)")
        return None

    def l5_hub(self):
        """Open the hub pages the site pointed at and press its Generate button.

        hubcloud/gdlink hand a plain HTTPS file URL to whoever clicks Generate, so
        this rung is what turns "two hub URLs" into "a downloadable .mkv".
        """
        hubs = [u for u in dict.fromkeys(self.rec["hubs"])][:3]
        if not hubs:
            self.rung("l5_hub", "skip", "no hub URL captured")
            return None
        from playwright.sync_api import sync_playwright
        found = []
        try:
            with sync_playwright() as pw:
                br = launch(pw)
                ctx = br.new_context(user_agent=UA, viewport={"width": 1366, "height": 900},
                                     extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
                pg = ctx.new_page()

                def on_req(r):
                    u = r.url
                    if is_noise(u):
                        return
                    if any(h in u.lower() for h in HUB_HOSTS):
                        self.rec["hubs"].append(u)
                    if FILE_RE.search(u):
                        self.rec["files"].append(u); found.append(u)
                    host = urlparse(u).netloc.lower().removeprefix("www.")
                    if (any(h in u.lower() for h in FREE_HOSTS)
                            and host and not host.endswith(urlparse(self.base).netloc.lower())):
                        self.rec["hosts"].append(u); found.append(u)

                pg.on("request", on_req)
                for hub in hubs:
                    try:
                        pg.goto(hub, wait_until="domcontentloaded", timeout=30000)
                        pg.wait_for_timeout(2500)
                        for _round in range(3):
                            hit = False
                            for sel in ("button:has-text('Generate')", "text=Generate",
                                        "#submit", "button:has-text('Download')",
                                        "text=Download Now", "a:has-text('Download')"):
                                try:
                                    loc = pg.locator(sel).first
                                    if loc.count():
                                        loc.click(timeout=3000, no_wait_after=True); hit = True
                                        break
                                except Exception:
                                    continue
                            pg.wait_for_timeout(2500)
                            for h in pg.eval_on_selector_all("a", "els=>els.map(e=>e.href)"):
                                if h and (FILE_RE.search(h) or any(x in h.lower() for x in FREE_HOSTS)):
                                    self.rec["files"].append(h); found.append(h)
                            if found or not hit:
                                break
                    except Exception as e:
                        self.rec["notes"].append(f"hub {hub[:40]}: {type(e).__name__}")
                br.close()
        except Exception as e:
            self.rung("l5_hub", "fail", f"{type(e).__name__}: {str(e)[:80]}")
            return None
        self.rec["hubs"] = list(dict.fromkeys(self.rec["hubs"]))
        self.rec["files"] = list(dict.fromkeys(self.rec["files"]))
        self.rung("l5_hub", "ok" if found else "empty",
                  f"{len(found)} link(s) from {len(hubs)} hub(s): {found[:2]}")
        return None

    # ---------------------------------------------------------------- l6
    def l6_verify(self):
        pool = [u for u in self.rec["files"] + self.rec["hosts"]
                if u.startswith("http") and not is_noise(u)]
        pool = [u for u in pool if not any(bad in u.lower() for bad in
                                           (".css", ".js", ".png", ".jpg", ".gif", ".svg", "sprite"))]
        if not pool:
            self.rung("l6_verify", "skip", "no candidate file URL to test")
            return None
        ref = self.rec.get("movie_page") or self.base
        for u in pool[:5]:
            try:
                r = http_get(u, timeout=40, referer=ref)
                rng = http.get(u, impersonate="chrome", timeout=60,
                               headers={"User-Agent": UA, "Range": "bytes=0-1048575",
                                        "Referer": ref, "Accept": "*/*"})
                head = rng.content[:16]
                magic = {"matroska": head.startswith(b"\x1aE\xdf\xa3"),
                         "mp4": b"ftyp" in head[:16], "avi": head.startswith(b"RIFF")}
                self.rec["verify"] = {"url": u[:200], "status": rng.status_code, "bytes": len(rng.content),
                                      "content_type": rng.headers.get("content-type"),
                                      "magic": {k: v for k, v in magic.items() if v}}
                ok = rng.status_code in (200, 206) and len(rng.content) > 20000 and any(magic.values())
                self.rung("l6_verify", "ok" if ok else "bad",
                          f"{rng.status_code} {len(rng.content)}B ct={rng.headers.get('content-type')} "
                          f"magic={magic}")
                if ok:
                    return None
            except Exception as e:
                self.rung("l6_verify", "fail", f"{type(e).__name__}: {str(e)[:80]}")
        return self.block("file_urls_found_but_not_downloadable")

    # ---------------------------------------------------------------- verdict
    def finish(self):
        rec = self.rec
        if rec["verify"] and rec["verify"]["magic"]:
            rec["verdict"] = "DIRECT FILE"
        elif rec["files"]:
            rec["verdict"] = "file url seen (unverified)"
        elif rec["hubs"]:
            rec["verdict"] = "hub reached"
        elif rec["hosts"]:
            rec["verdict"] = "free host seen"
        elif rec["download_buttons"]:
            rec["verdict"] = "buttons only"
        elif rec["movie_page"]:
            rec["verdict"] = "movie page only"
        elif not rec["verdict"]:
            rec["verdict"] = "blocked"
        if not rec["blocker"] and rec["verdict"] in ("buttons only", "movie page only"):
            rec["blocker"] = "links_need_interaction_we_could_not_complete"
        return rec


def HOST_OF(u):
    try:
        return urlparse(u).netloc.lower().removeprefix("www.")
    except Exception:
        return ""


def score_btn(text, href):
    """How likely is a human to click this to get the film?"""
    sc = 0
    t = text or ""
    if STRONG.search(t): sc += 6
    if re.search(r"download", t, re.I): sc += 4
    if FILE_RE.search(href or ""): sc += 6
    if any(h in (href or "").lower() for h in HUB_HOSTS): sc += 6
    if any(h in (href or "").lower() for h in FREE_HOSTS): sc += 5
    if re.search(r"(1080p|720p|2160p|480p|4k)", t, re.I): sc += 2
    if (href or "") in ("#", "", "javascript:void(0)", "javascript:;") and STRONG.search(t): sc += 3
    if NAV_NOISE.search(t): sc -= 8
    return sc


def classify(href, text):
    blob = (href + " " + text).lower()
    if FILE_RE.search(href):
        return "file"
    if any(h in blob for h in HUB_HOSTS):
        return "hub"
    if any(h in blob for h in FREE_HOSTS):
        return "free_host"
    if re.search(r"(short|link|go|redirect|ad|mediator)", blob):
        return "redirect"
    return "other"


def decode_candidates(hops):
    """Obfuscated params (?id=, ?c=, ?url=) are usually base64, sometimes twice."""
    out = []
    for h in hops:
        u = h.get("url", "")
        for m in re.finditer(r"[?&](id|c|url|r|link|go)=([A-Za-z0-9+/=%]{16,})", u):
            raw = m.group(2)
            tries = [raw, raw.replace("%3D", "="), raw.replace("%2F", "/").replace("%2B", "+")]
            for t in tries:
                cur = t
                for depth in range(2):
                    try:
                        dec = base64.b64decode(cur + "=" * (-len(cur) % 4), validate=False)
                    except Exception:
                        break
                    s = dec.decode("utf-8", "replace")
                    printable = sum(c.isprintable() for c in s) / max(1, len(s))
                    if printable > 0.9 and re.search(r"https?://", s):
                        for mm in re.finditer(r"https?://[^\s'\"&]+", s):
                            out.append({"param": m.group(1), "depth": depth + 1, "value": mm.group(0)[:200]})
                        break
                    if printable > 0.85:
                        cur = s.strip()
                        continue
                    break
    return out[:10]


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--sites", default="dlsites.json")
    ap.add_argument("--domain", help="only this domain (for the matrix workflow)")
    ap.add_argument("--query", default="Thunderbolts 2025")
    ap.add_argument("--budget", type=int, default=200, help="seconds per site")
    ap.add_argument("-o", "--out", default="sweep.json")
    a = ap.parse_args()

    sites = json.load(open(a.sites))
    if a.domain:
        sites = [s for s in sites if s["domain"] == a.domain]
        if not sites:
            print(f"no site {a.domain}", file=sys.stderr)
            return
    results = []
    for site in sites:
        t0 = time.time()
        print(f"\n=== {site['domain']}", file=sys.stderr, flush=True)
        run = Run(site)
        try:
            if not run.l0_http():
                movie = run.l1_search(a.query)
                if isinstance(movie, str) and movie:
                    run.l2_movie(movie, a.query)
                if run.rec.get("movie_page") and getattr(run, "movie_html", None):
                    run.l3_anchors()
                # a browser now goes out even when the static search found nothing:
                # POST/JS search boxes are the single largest blocker category
                if time.time() - t0 < a.budget + 30:
                    run.l4_browser(a.query)
                if run.rec["hubs"] and time.time() - t0 < a.budget + 90:
                    run.l5_hub()
                run.l6_verify()
        except Exception as e:
            run.rec["blocker"] = f"harness_error: {type(e).__name__}: {str(e)[:120]}"
        rec = run.finish()
        rec["elapsed_s"] = round(time.time() - t0, 1)
        results.append(rec)
        print(f"  => {rec['verdict']}  blocker={rec['blocker']}  ({rec['elapsed_s']}s)",
              file=sys.stderr, flush=True)

    json.dump(results if not a.domain else results[0], open(a.out, "w"), indent=1)
    print(f"wrote {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
