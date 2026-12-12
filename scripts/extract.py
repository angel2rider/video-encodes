#!/usr/bin/env python3
"""
extract.py - a generic, per-site-free link extractor.

Most of the FMHY download sites do not put the file link in the HTML: they render
it from JavaScript, or hide it behind a "generate" step on a hub page
(hubcloud / gdflix / filepress / ...). Writing 76 parsers is the wrong shape.

So instead: drive a real browser, and watch where it goes.

    1. open the site, run its own search
    2. open the first matching result
    3. click quality/download buttons
    4. note every request/redirect that looks like a file or a hub
    5. if a hub was reached, click its Generate button and note the final URL

Everything observed is reported as JSON; the winning URLs are then handed to a
plain HTTP downloader (aria2/curl), so the heavy transfer never runs in a browser.

    python3 scripts/extract.py --url https://site/ --query "Thunderbolts 2025" \\
        --site name -o out.json [--headed] [--wait 25]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time

FILE_RE = re.compile(r"\.(mkv|mp4|avi|m4v)(\?|$)", re.I)
HUB_RE = re.compile(r"(hubcloud|gdflix|filepress|hubdrive|katdrive|akmfiles|hblinks|"
                    r"instantlinks|gdlink|filebee)", re.I)
DIRECTISH_RE = re.compile(r"(cloudflarestorage|r2\.dev|workers\.dev|pixeldrain|"
                          r"buzzheavier|gofile|workupload|1fichier|mega\.nz|"
                          r"drive\.google|dl\.|download)", re.I)
QUALITY_RE = re.compile(r"\b(2160p|1080p|720p|480p|4k|hdr)\b", re.I)
# sites that hate automation either redirect to this or embed it to detect a driver
BLOCK_RE = re.compile(r"(disable-devtool|/404\.html\?h=|doubleclick|googletagmanager|"
                      r"popads|propellerads|onclickads|histats|cloudflareinsights)", re.I)


def run(url, query, wait=25, headed=False, click_quality="1080p", log=print):
    from playwright.sync_api import sync_playwright

    seen: list[dict] = []
    rec = {"site_url": url, "query": query, "steps": [], "candidates": [], "files": [], "hubs": []}

    def note(kind, u, extra=""):
        r = {"kind": kind, "url": u, "extra": extra, "t": round(time.time() - t0, 1)}
        seen.append(r)
        if FILE_RE.search(u):
            rec["files"].append(u)
        elif HUB_RE.search(u):
            rec["hubs"].append(u)

    t0 = time.time()
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not headed,
            channel="chrome",
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/158.0.0.0 Safari/537.36",
        )
        # look like a normal browser: hide webdriver, never load anti-automation traps
        ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        ctx.route("**/*", lambda route: route.abort() if BLOCK_RE.search(route.request.url) else route.continue_())
        page = ctx.new_page()
        page.on("request", lambda r: note("request", r.url, r.resource_type))
        page.on("response", lambda r: note("response", r.url, str(r.status)))

        # 1. site + its search box (if it has one)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=wait * 1000)
            page.wait_for_timeout(2500)
            rec["steps"].append(f"opened {url} -> {page.url} ({page.title()[:60]})")
        except Exception as e:
            rec["error"] = f"goto: {type(e).__name__}: {str(e)[:120]}"
            browser.close()
            return rec

        box = None
        for sel in ('input[type="search"]', 'input[name*="s" i]', 'input[name*="q" i]',
                    'input[type="text"]', 'input[placeholder*="search" i]'):
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    box = loc
                    break
            except Exception:
                continue
        if box is not None:
            try:
                box.fill(query)
                box.press("Enter")
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                page.wait_for_timeout(2500)
                rec["steps"].append(f"searched in-site -> {page.url}")
            except Exception as e:
                rec["steps"].append(f"search failed: {type(e).__name__}")
        else:
            rec["steps"].append("no search box found")

        # 2. first result that mentions the title and is not the search page itself
        word = query.split()[0].lower()
        try:
            links = page.eval_on_selector_all(
                "a", "els => els.map(e => ({href: e.href, text: (e.innerText||'').trim().slice(0,90)}))")
        except Exception:
            links = []
        slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
        pick, pick_score = None, 0
        for l in links:
            h, tx = (l.get("href") or ""), (l.get("text") or "").lower()
            if not h.startswith("http") or h.rstrip("/") == page.url.rstrip("/"):
                continue
            if BLOCK_RE.search(h):
                continue
            score = 0
            if slug and slug in h.lower():
                score = 3
            elif word in tx:
                score = 2
            elif word in h.lower():
                score = 1
            if score > pick_score:
                pick, pick_score = h, score
        if pick and pick_score < 2:
            rec["steps"].append(f"weak result match (score {pick_score}): {pick[:70]}")
        if pick:
            try:
                page.goto(pick, wait_until="domcontentloaded", timeout=wait * 1000)
                page.wait_for_timeout(3000)
                rec["steps"].append(f"result page -> {page.url}")
                rec["result_page"] = page.url
            except Exception as e:
                rec["steps"].append(f"result goto failed: {type(e).__name__}")
        else:
            rec["steps"].append("no matching result link")
            rec["result_page"] = page.url

        # 3. click the quality / download buttons on the result page
        clicked = 0
        rx = re.compile(rf"(download|{re.escape(click_quality)}|2160p|1080p|generate|get link)", re.I)
        try:
            btns = page.eval_on_selector_all(
                "a,button", "els => els.map((e,i) => ({i, text:(e.innerText||'').trim().slice(0,60)}))")
        except Exception:
            btns = []
        for b in btns:
            if not rx.search(b["text"] or ""):
                continue
            try:
                loc = page.locator("a,button").nth(b["i"])
                if not loc.is_visible(timeout=500):
                    continue
                loc.click(timeout=3000, no_wait_after=True)
                clicked += 1
                page.wait_for_timeout(1800)
                if clicked >= 4:
                    break
            except Exception:
                continue
        rec["steps"].append(f"clicked {clicked} candidate button(s)")

        # 4. follow a hub whose page has a Generate button
        for hub in dict.fromkeys(rec["hubs"]):
            try:
                page.goto(hub, wait_until="domcontentloaded", timeout=wait * 1000)
                page.wait_for_timeout(2500)
                for sel in ("#submit", "button:has-text('Generate')", "button:has-text('Click Here')",
                            "a:has-text('Generate')"):
                    try:
                        loc = page.locator(sel).first
                        if loc.count():
                            loc.click(timeout=4000, no_wait_after=True)
                            page.wait_for_timeout(3500)
                            rec["steps"].append(f"hub generate clicked on {hub[:60]}")
                            break
                    except Exception:
                        continue
                page.wait_for_timeout(2000)
            except Exception as e:
                rec["steps"].append(f"hub visit failed: {type(e).__name__}")
                continue

        rec["final_url"] = page.url
        try:
            rec["final_title"] = page.title()[:80]
            rec["body_text"] = re.sub(r"\s+", " ", page.inner_text("body"))[:600]
        except Exception:
            pass
        browser.close()

    # rank candidates
    text_urls = [s["url"] for s in seen if s["kind"] in ("request", "response")]
    rec["files"] = list(dict.fromkeys(rec["files"]))[:8]
    rec["hubs"] = list(dict.fromkeys(rec["hubs"]))[:8]
    direct = [u for u in text_urls if DIRECTISH_RE.search(u) and not HUB_RE.search(u)]
    rec["candidates"] = list(dict.fromkeys(direct))[:12]
    rec["verdict"] = ("file" if rec["files"] else
                      "maybe" if rec["candidates"] else
                      "hub" if rec["hubs"] else "nothing")
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True, help="site root or a movie page")
    ap.add_argument("--query", default="Thunderbolts 2025")
    ap.add_argument("--site", default="")
    ap.add_argument("--wait", type=int, default=25)
    ap.add_argument("--click-quality", default="1080p")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("-o", "--out", default="extract.json")
    a = ap.parse_args()

    rec = run(a.url, a.query, wait=a.wait, headed=a.headed, click_quality=a.click_quality)
    rec["site"] = a.site
    json.dump(rec, open(a.out, "w"), indent=1)
    print(f"=== {a.site or a.url} -> {rec['verdict']} ===", file=sys.stderr)
    for s in rec["steps"]:
        print("  step:", s, file=sys.stderr)
    print(f"  files({len(rec['files'])}):", rec["files"][:3], file=sys.stderr)
    print(f"  hubs({len(rec['hubs'])}):", rec["hubs"][:3], file=sys.stderr)
    print(f"  candidates({len(rec['candidates'])}):", rec["candidates"][:3], file=sys.stderr)


if __name__ == "__main__":
    main()
