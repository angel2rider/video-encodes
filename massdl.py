#!/usr/bin/env python3
"""
massdl.py - queue-based bulk downloader for a.111477.xyz

Pipeline:  discover movies  ->  filter releases  ->  queue (SQLite)
           ->  resolve proxy URLs  ->  download (aria2c or built-in engine)
           ->  verify sizes, resume, retry, refresh Cloudflare cookie

Why a queue and not a loop over URLs:
  * the site rate-limits (429 + Retry-After) -- a single polite client wins
  * cf_clearance is IP+UA bound and expires (~45 min) -- runs must outlive it
  * releases are 2-50 GB each and runs get interrupted -- everything must resume
  * you want to add 500 titles now and let it chew through them for days

Commands
    add     queue movies/releases        (--movie/--movie-file/--search/--all)
    run     download everything queued   (aria2c if present, else built-in)
    status  queue dashboard
    retry   un-fail failed entries
    reset   empty the queue (or just failed/done rows)

Typical use
    python3 massdl.py add --search "thunderbolts" --pick best
    python3 massdl.py add --all --match '2160p.*(REMUX|BluRay)' --min-gb 8 --limit 20
    python3 massdl.py run --parallel 3 --conns 16
    python3 massdl.py run --dry-run            # just show what would run

Layout:  <out>/<Movie (Year)>/<release>.mkv   +  queue.db  +  .part/.seg leftovers
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import quote_plus, unquote, urljoin

try:
    from curl_cffi import requests as http
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency. Run:  python3 -m venv .venv && .venv/bin/pip install curl_cffi websockets")

import queue as queue_mod

import cfclear

HERE = pathlib.Path(__file__).resolve().parent
BASE = "https://a.111477.xyz"
PROXY = "https://p.111477.xyz/bulk?u="
DB_PATH = pathlib.Path(os.environ.get("MASSDB") or (HERE / "queue.db"))
DEFAULT_DEST = HERE / "downloads"
UA_DEFAULT = cfclear.__dict__.get("UA_DEFAULT") or (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

MCAP = 1 << 20
G = 1 << 30


def log(msg, end="\n"):
    sys.stderr.write(msg + end)
    sys.stderr.flush()


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return str(n)


def safe_name(s: str) -> str:
    s = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "-", s).strip(" .")
    return s[:200] or "untitled"


def resolve_proxy(file_url: str) -> str:
    """a.111477.xyz file link -> p.111477.xyz/bulk?u=<form-encoded>"""
    if "p.111477.xyz/bulk" in file_url:
        return file_url
    if not file_url.startswith("http"):
        file_url = urljoin(BASE, file_url)
    host = file_url.split("/")[2] if "//" in file_url else ""
    if host.endswith("111477.xyz"):
        return PROXY + quote_plus(unquote(file_url), safe="/:")
    return file_url  # already direct (e.g. a CDN or a test server)


# --------------------------------------------------------------------------- #
# Cloudflare clearance shared by every worker
# --------------------------------------------------------------------------- #
class Keeper:
    """One cf_clearance for the whole run: thread-safe, auto-refreshing.

    On 403 we re-solve once (single-flight), on 429 every worker parks until
    the server's Retry-After has passed -- so a 16-connection run behaves
    itself instead of triggering a ban.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.state = cfclear.ensure_clearance()
        self.cooldown_until = 0.0
        self.generation = 0

    # -- headers ---------------------------------------------------------- #
    def headers(self, referer=BASE + "/"):
        with self.lock:
            cookie = cfclear.cookie_header(self.state)
            ua = self.state["user_agent"] or UA_DEFAULT
        return {
            "User-Agent": ua,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer,
            "Cookie": cookie,
        }

    # -- throttling ------------------------------------------------------- #
    def wait_cooldown(self):
        while True:
            delay = self.cooldown_until - time.time()
            if delay <= 0:
                return
            time.sleep(min(delay, 2.0))

    def penalise(self, retry_after: float):
        self.cooldown_until = max(self.cooldown_until, time.time() + min(retry_after, 120))
        log(f"  [throttle] sleeping {min(retry_after, 120):.0f}s (429)")

    # -- refresh ---------------------------------------------------------- #
    def refresh(self, stale_generation, url=None):
        """Called when a worker sees a challenge page. Only one worker re-solves."""
        with self.lock:
            if self.generation != stale_generation:
                return  # somebody already fixed it
            log(f"  [cf] clearance expired -> solving again{(' for ' + url[:70]) if url else ''}")
            try:
                self.state = cfclear.ensure_clearance(force=True, url=url)
            except SystemExit:
                raise
            self.generation += 1
            log("  [cf] new cf_clearance in place")

    def gen(self):
        with self.lock:
            return self.generation


# --------------------------------------------------------------------------- #
# queue
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS movies(
    id        INTEGER PRIMARY KEY,
    title     TEXT UNIQUE NOT NULL,
    page_url  TEXT NOT NULL,
    fetched_at INTEGER
);
CREATE TABLE IF NOT EXISTS files(
    id        INTEGER PRIMARY KEY,
    movie_id  INTEGER REFERENCES movies(id),
    name      TEXT NOT NULL,
    size      INTEGER NOT NULL DEFAULT 0,
    proxy_url TEXT NOT NULL,
    dirname   TEXT NOT NULL,
    status    TEXT NOT NULL DEFAULT 'pending',
    attempts  INTEGER NOT NULL DEFAULT 0,
    bytes     INTEGER NOT NULL DEFAULT 0,
    err       TEXT,
    updated   INTEGER,
    UNIQUE(name, size)
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
"""


class Queue:
    def __init__(self, path=DB_PATH):
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.commit()

    def q(self, sql, args=()):
        with self.lock:
            return list(self.db.execute(sql, args))

    def x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.rowcount

    # -- adds ------------------------------------------------------------- #
    def add_movie(self, title, page_url):
        self.x("INSERT OR IGNORE INTO movies(title, page_url) VALUES(?,?)", (title, page_url))
        row = self.q("SELECT id FROM movies WHERE title=?", (title,))[0]
        return row["id"]

    def add_file(self, movie_id, name, size, dirname, file_url) -> bool:
        """True if newly queued, False if already known."""
        cur = self.x(
            "INSERT OR IGNORE INTO files(movie_id,name,size,proxy_url,dirname,status,updated)"
            " VALUES(?,?,?,?,?,'pending',?)",
            (movie_id, name, size, resolve_proxy(file_url), dirname, int(time.time())),
        )
        return cur > 0

    def pending(self, limit=None, retry_failed=False):
        # 'downloading' rows are leftovers from an interrupted run: resumable
        statuses = ("pending", "downloading") + (("failed",) if retry_failed else ())
        ph = ",".join("?" * len(statuses))
        sql = f"SELECT * FROM files WHERE status IN ({ph}) ORDER BY size DESC"
        rows = self.q(sql, statuses)
        return rows[:limit] if limit else rows

    def mark(self, file_id, status, bytes_done=None, err=None):
        sets, args = ["status=?", "updated=?"], [status, int(time.time())]
        if bytes_done is not None:
            sets.append("bytes=?")
            args.append(int(bytes_done))
        if err is not None:
            sets.append("err=?")
            args.append(str(err)[:400])
        if status == "failed":
            sets.append("attempts=attempts+1")
        args.append(file_id)
        self.x(f"UPDATE files SET {', '.join(sets)} WHERE id=?", args)

    def counts(self):
        rows = self.q("SELECT status, COUNT(*) n, SUM(size) sz, SUM(bytes) b FROM files GROUP BY status")
        return {r["status"]: (r["n"], r["sz"] or 0, r["b"] or 0) for r in rows}

    def search_titles(self, pattern, year=None, limit=None):
        rx = re.compile(pattern, re.I)
        sql = "SELECT title, page_url FROM movies"
        if year:
            sql += f" AND title LIKE '%({year})%'"
        rows = self.q(sql)
        hits = [r for r in rows if rx.search(r["title"])]
        hits.sort(key=lambda r: r["title"])
        return hits[:limit] if limit else hits


# --------------------------------------------------------------------------- #
# discovery: the master index and per-movie listings
# --------------------------------------------------------------------------- #
ROW_RE = re.compile(
    r'<tr[^>]*data-entry="true"[^>]*data-name="(?P<name>[^"]*)"[^>]*data-url="(?P<url>[^"]*)"'
    r'.*?<td class="size"[^>]*data-sort="(?P<size>\d+)"',
    re.S,
)


def _import_html():
    import html as _h

    return _h


def _proxy():
    """Optional upstream proxy: lets a runner exit through a residential IP
    (needed because cf_clearance is bound to the solving IP)."""
    raw = os.environ.get("MASS_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if not raw:
        return None
    return {"http": raw, "https": raw}


SOLVED_HOSTS = set()


def ensure_host(url, keeper, verbose=True):
    """Cloudflare scopes cf_clearance per host. Solving against the proxy host
    leaves a.111477.xyz (the listing) still challenged, so solve for the host we
    are about to query -- once per process per host."""
    host = url.split("/")[2]
    if host in SOLVED_HOSTS:
        return
    if (os.environ.get("CF_SOLVER") or "chrome").lower() == "flaresolverr":
        keeper.state = cfclear.ensure_clearance(force=True, url=url, verbose=verbose)
    SOLVED_HOSTS.add(host)


def get_html(url, keeper, timeout=60, attempts=4):
    """GET an unchallenged page, honouring 429/403 from the listing host."""
    r = None
    for i in range(attempts):
        keeper.wait_cooldown()
        gen = keeper.gen()
        try:
            # the cookie is UA-bound: always send the UA that minted it
            ua = (keeper.state.get("user_agent") if keeper and keeper.state else None) or UA_DEFAULT
            r = http.get(url, impersonate="chrome", timeout=timeout, proxies=_proxy(),
                         headers={"User-Agent": ua, "Accept": "text/html,*/*"})
        except Exception as e:  # network hiccup -> backoff
            if i + 1 == attempts:
                raise
            log(f"  [net] {type(e).__name__}; retry {i + 2}/{attempts}")
            time.sleep(3 * (i + 1))
            continue
        if r.status_code == 200:
            return r
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("retry-after") or 15)
            except ValueError:
                wait = 15.0
            log(f"  [429] throttled on {url[:60]} - cooling down {wait:.0f}s")
            keeper.penalise(wait)
            if i + 1 >= attempts:
                log("  [429] repeated - re-solving clearance")
                keeper.refresh(gen, url=url)
            continue
        if r.status_code == 403:
            body = (r.content or b"")[:200].decode("utf-8", "replace").replace("\n", " ")
            log(f"  [cf] 403 on {url[:70]} | ua={(keeper.state or {}).get('user_agent','?')[:40]} | body={body[:90]!r}")
        if r.status_code == 403 and b"just a moment" in r.content[:4096].lower():
            keeper.refresh(gen, url=url)
            continue
        if i + 1 < attempts:
            time.sleep(2 * (i + 1))
    return r


def fetch_index(keeper, max_age=12 * 3600, force=False):
    """All 21k movie folders from https://a.111477.xyz/movies/ (disk cached)."""
    import json

    cache = HERE / ".massdl_index.json"
    if not force and cache.exists() and time.time() - cache.stat().st_mtime < max_age:
        try:
            raw = json.loads(cache.read_text())
            return [
                {"title": m.get("title") or m.get("name", ""),
                 "page_url": m.get("page_url") or m.get("url", "")}
                for m in raw
            ]
        except Exception:
            pass
    log("Fetching /movies/ index (~11 MB)...")
    r = get_html(BASE + "/movies/", keeper, timeout=180)
    if r.status_code != 200:
        raise SystemExit(f"index fetch failed: HTTP {r.status_code}")
    H = _import_html()
    out = [
        {"title": H.unescape(n), "page_url": BASE + H.unescape(u)}
        for n, u in re.findall(
            r'<tr[^>]*data-entry="true"[^>]*data-name="([^"]*)"[^>]*data-url="([^"]*)"', r.text
        )
    ]
    try:
        cache.write_text(json.dumps(out))
        q = Queue()
        for m in out:
            q.add_movie(m["title"], m["page_url"])
    except Exception:
        pass
    return out


def fetch_releases(page_url, keeper):
    """[{name,size,url}] for one movie folder."""
    H = _import_html()
    r = get_html(page_url, keeper)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    out = []
    for m in ROW_RE.finditer(r.text):
        out.append(
            {
                "name": H.unescape(m.group("name")),
                "size": int(m.group("size")),
                "url": BASE + H.unescape(m.group("url")),
            }
        )
    return out


def select_releases(releases, args):
    """Apply --match / size window / --pick to one movie's release list."""
    out = releases
    if args.match:
        rxs = [re.compile(p, re.I) for p in args.match]
        out = [x for x in out if all(rx.search(x["name"]) for rx in rxs)]
    if args.not_match:
        rx = re.compile(args.not_match, re.I)
        out = [x for x in out if not rx.search(x["name"])]
    if args.min_gb:
        out = [x for x in out if x["size"] >= args.min_gb * G]
    if args.max_gb:
        out = [x for x in out if x["size"] <= args.max_gb * G]
    if not out:
        return []
    if args.pick == "best":
        out = [max(out, key=lambda x: x["size"])]
    elif args.pick == "smallest":
        out = [min(out, key=lambda x: x["size"])]
    return out


def cmd_add(args):
    keeper = Keeper()
    ensure_host(BASE + "/movies/", keeper)   # solve for the listing host first
    q = Queue()
    targets = []  # (title, page_url)

    if args.all:
        targets += [(m["title"], m["page_url"]) for m in fetch_index(keeper, force=args.refresh_index)]
    if args.search:
        idx = {m["title"]: m["page_url"] for m in fetch_index(keeper)}
        rx = re.compile(args.search, re.I)
        targets += [(t, u) for t, u in idx.items() if rx.search(t)]
    if args.year and not (args.all or args.search):
        idx = {m["title"]: m["page_url"] for m in fetch_index(keeper)}
        targets += [(t, u) for t, u in idx.items() if f"({args.year})" in t]
    for one in args.movie or []:
        if "/movies/" in one and one.rstrip("/").count("/") > 3:
            url = one
        else:
            url = one if one.startswith("http") else urljoin(BASE, one)
        title = unquote(url.rstrip("/").rsplit("/", 1)[-1]).replace("_", " ")
        targets.append((title, url))
    for path in args.movie_file or []:
        for line in pathlib.Path(path).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                url = line if line.startswith("http") else urljoin(BASE, line)
                title = unquote(url.rstrip("/").rsplit("/", 1)[-1]).replace("_", " ")
                targets.append((title, url))

    # de-dupe, keep order
    seen, uniq = set(), []
    for t, u in targets:
        if u not in seen:
            seen.add(u)
            uniq.append((t, u))
    if not uniq:
        raise SystemExit("Nothing to add: pass --movie, --movie-file, --search or --all")

    if args.limit:
        uniq = uniq[: args.limit]
    log(f"Checking {len(uniq)} movie folder(s)...")

    added = dup = empty = bad = 0
    total_bytes = 0
    for n, (title, page) in enumerate(uniq, 1):
        try:
            rel = fetch_releases(page, keeper)
        except Exception as e:
            bad += 1
            log(f"  [{n}/{len(uniq)}] {title}: {e}")
            continue
        picked = select_releases(rel, args)
        if not picked:
            empty += 1
            log(f"  [{n}/{len(uniq)}] {title}: {len(rel)} release(s), none matched filters")
            continue
        mid = q.add_movie(title, page)
        dirname = safe_name(title)
        got = 0
        for r in picked:
            if q.add_file(mid, r["name"], r["size"], dirname, r["url"]):
                got += 1
                total_bytes += r["size"]
            else:
                dup += 1
        added += got
        q.x("UPDATE movies SET fetched_at=? WHERE id=?", (int(time.time()), mid))
        log(f"  [{n}/{len(uniq)}] {title}: +{got} release(s)  {human(sum(r['size'] for r in picked))}")

    log(f"\nQueued {added} new file(s), {human(total_bytes)} total. "
        f"Duplicate {dup}, filtered-out {empty}, errors {bad}.")
    status_line(q)


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
def status_line(q, full=False):
    c = q.counts()
    total_n = sum(v[0] for v in c.values())
    if not total_n:
        log("Queue is empty. Use `add` first.")
        return c
    log("\nQueue:")
    for st in ("pending", "downloading", "done", "failed", "skipped"):
        if st in c:
            n, sz, b = c[st]
            log(f"  {st:<12} {n:>6} file(s)  {human(sz):>9}  ({human(b)} on disk)")
    done_b = c.get("done", (0, 0, 0))[1]
    pending_b = c.get("pending", (0, 0, 0))[1] + c.get("failed", (0, 0, 0))[1]
    log(f"  {'TOTAL':<12} {total_n:>6} file(s)  {human(done_b + pending_b):>9}"
        f"  remaining {human(pending_b)}")
    if full:
        rows = q.q("SELECT * FROM files WHERE status IN ('pending','failed','downloading')"
                   " ORDER BY size DESC LIMIT 40")
        for r in rows:
            log(f"    - [{r['status']}] {human(r['size']):>9}  {r['dirname']}/{r['name']}")
    return c


# --------------------------------------------------------------------------- #
# engine 1: aria2c (fast, multi-connection, resumable, battle tested)
# --------------------------------------------------------------------------- #
ARIA_FLAGS = [
    "-s16", "-k4M",           # 16 segments/file, 4 MB chunks
    "-c",                     # always resume
    "--file-allocation=none",  # no long stall on 50 GB files
    "--auto-file-renaming=false",
    "--allow-overwrite=false",
    "--max-tries=5",
    "--retry-wait=10",
    "--connect-timeout=30",
    "--timeout=60",
    "--summary-interval=20",
    "--console-log-level=warn",
    "--show-console-readout=true",
    "--check-certificate=true",
    "--remote-time=true",
]


def aria_input(rows, dest_root):
    """aria2 -i file content: per-URI dir/out options."""
    lines = []
    for r in rows:
        d = os.path.join(dest_root, r["dirname"])
        os.makedirs(d, exist_ok=True)
        size = r["size"]
        lines.append(r["proxy_url"])
        lines.append(f"  dir={d}")
        lines.append(f"  out={r['name']}")
        if size:
            lines.append(f"  max-file-not-found=1")
    return "\n".join(lines) + "\n"


def aria_cycle(rows, args, keeper, cycle):
    """One aria2c pass over the given rows. Returns set of ids it attempted."""
    dest_root = os.path.expanduser(args.dest)
    inp = HERE / f".aria-{cycle}.txt"
    inp.write_text(aria_input(rows, dest_root))
    hdrs = keeper.headers()
    conns = args.conns or 16
    cmd = [shutil.which("aria2c") or "aria2c", "-i", str(inp), f"-x{conns}"]
    cmd += ARIA_FLAGS
    cmd += [f"--max-concurrent-downloads={args.parallel}",
            f"--user-agent={hdrs['User-Agent']}",
            f"--header=Cookie: {hdrs['Cookie']}",
            f"--header=Referer: {hdrs['Referer']}",
            f"--save-session={HERE / '.aria-session.txt'}",
            f"--save-session-interval=30",
            f"--log={HERE / '.aria.log'}", "--log-level=warn"]
    (HERE / ".aria.log").unlink(missing_ok=True)
    if args.dry_run:
        print(" ".join(cmd))
        print("\n--- input file ---")
        print(inp.read_text())
        inp.unlink(missing_ok=True)
        return set()
    log(f"  aria2c: {len(rows)} file(s), {args.parallel} parallel, "
        f"{args.conns or 16} conns each")
    proc = subprocess.Popen(cmd)
    _CURRENT["proc"] = proc
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
        raise
    _CURRENT["proc"] = None
    inp.unlink(missing_ok=True)

    # caller classifies results; we report why aria2 may have stopped early
    logfile = HERE / ".aria.log"
    if not logfile.exists():
        return None
    logtext = logfile.read_text(errors="replace")[-8000:]
    if "status=429" in logtext or "429 Too Many" in logtext:
        return "throttle"
    if "status=403" in logtext or "client challenge" in logtext.lower():
        return "auth"
    return None


def cmd_run_aria2(q, args, keeper):
    dest_root = os.path.expanduser(args.dest)
    os.makedirs(dest_root, exist_ok=True)
    rows = q.pending(limit=args.limit, retry_failed=args.retry_failed)
    if not rows:
        log("Nothing pending.")
        return 0
    for cycle in range(args.max_cycles):
        pending = [r for r in rows if _not_done(r, dest_root)]
        if not pending:
            break
        if cycle:
            log(f"  cycle {cycle + 1}: {len(pending)} file(s) still queued"
                f" -> refreshing Cloudflare cookie first")
            keeper.state = cfclear.ensure_clearance(force=True)
            keeper.generation += 1
        for r in pending:
            q.mark(r["id"], "downloading")
        reason = aria_cycle(pending, args, keeper, cycle)
        if reason == "throttle":
            pause = min(30 * (cycle + 1), 300)
            log(f"  [throttle] proxy said 429 -> pausing {pause}s before retrying")
            time.sleep(pause)
        # classify
        left = []
        for r in pending:
            path = os.path.join(dest_root, r["dirname"], r["name"])
            have = os.path.getsize(path) if os.path.exists(path) else 0
            if r["size"] and have == r["size"]:
                q.mark(r["id"], "done", have)
                log(f"  done: {r['dirname']}/{r['name']}  {human(have)}")
            elif have and r["size"] and have > r["size"]:
                q.mark(r["id"], "failed", have, "size overflow")
            else:
                if reason:
                    q.mark(r["id"], "pending", have, reason)
                    left.append(r)
                else:
                    q.mark(r["id"], "failed", have, "aria2 incomplete")
        if not left:
            break
        rows = left
    status_line(q, full=True)
    return 0


def _not_done(r, dest_root):
    path = os.path.join(dest_root, r["dirname"], r["name"])
    if not r["size"]:
        return not os.path.exists(path)
    return not os.path.exists(path) or os.path.getsize(path) != r["size"]


_CURRENT = {"proc": None}


# --------------------------------------------------------------------------- #
# engine 2: built-in segmented engine (no aria2c needed)
# --------------------------------------------------------------------------- #
class PyEngine:
    """Downloads `parallel` files at once, segmenting each into Range requests.

    Every segment is its own file on disk (<name>.segNNN), so an interrupted
    run resumes exactly where it stopped, and a finished segment is never
    re-fetched. A shared worker pool of `conns` threads serves segments from
    all active files, which keeps total connections inside the polite budget.
    """

    def __init__(self, q, args, keeper):
        self.q, self.args, self.keeper = q, args, keeper
        self.dest_root = os.path.expanduser(args.dest)
        self.seg_size = int(args.seg_size * MCAP)
        self.conns = args.conns or 16
        self.tasks = queue_mod.Queue()
        self.bytes_done = 0
        self.bytes_total = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()

    # -- one segment ------------------------------------------------------ #
    def fetch_segment(self, row, idx, start, end, seg_path):
        need = end - start + 1
        pos = os.path.getsize(seg_path) if os.path.exists(seg_path) else 0
        if pos >= need:
            with self.lock:
                self.bytes_done += 0  # already counted on registration
            return True
        start += pos
        for attempt in range(6):
            if self.stop.is_set():
                return False
            self.keeper.wait_cooldown()
            gen = self.keeper.gen()
            try:
                r = http.get(
                    row["proxy_url"],
                    headers={**self.keeper.headers(),
                             "Range": f"bytes={start}-{end}"},
                    impersonate="chrome",
                    timeout=90,
                    stream=True,
                    proxies=_proxy(),
                )
            except Exception as e:
                log(f"  [net] {row['name'][:40]} seg{idx}: {type(e).__name__}")
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                try:
                    wait = float(r.headers.get("retry-after") or 10)
                except ValueError:
                    wait = 10.0
                r.close()
                self.keeper.penalise(wait)
                continue
            if r.status_code == 403:
                body = r.content[:2048].lower()
                r.close()
                if b"just a moment" in body or b"challenge" in body:
                    self.keeper.refresh(gen)
                    continue
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code not in (200, 206):
                r.close()
                time.sleep(2 * (attempt + 1))
                continue
            mode = "ab" if start > 0 and r.status_code == 206 else "wb"
            if mode == "wb":
                start = 0  # server ignored Range
            try:
                with open(seg_path, mode) as f:
                    for chunk in r.iter_content(256 * 1024):
                        if self.stop.is_set():
                            r.close()
                            return False
                        if not chunk:
                            continue
                        f.write(chunk)
                        with self.lock:
                            self.bytes_done += len(chunk)
            finally:
                r.close()
            if os.path.getsize(seg_path) >= need:
                return True
        return False

    # -- one file --------------------------------------------------------- #
    def plan(self, row):
        """Split a file into segment tasks; skip ones already on disk."""
        d = os.path.join(self.dest_root, row["dirname"])
        os.makedirs(d, exist_ok=True)
        final = os.path.join(d, row["name"])
        size = row["size"]
        if not size:
            return []
        nsegs = max(1, min(int(self.args.max_segments), -(-size // self.seg_size)))
        bounds = []
        for i in range(nsegs):
            s = i * (size // nsegs)
            e = size - 1 if i == nsegs - 1 else (i + 1) * (size // nsegs) - 1
            bounds.append((i, s, e))
        tasks = []
        have = 0
        for i, s, e in bounds:
            seg = f"{final}.seg{i:03d}"
            got = min(os.path.getsize(seg), e - s + 1) if os.path.exists(seg) else 0
            have += got
            tasks.append((row, i, s, e, seg, got))
        return tasks, final, size, have

    def run(self, rows):
        self.bytes_total = sum(r["size"] for r in rows)
        # register every file's segments up-front (cheap: no HTTP)
        plans = {}
        for row in rows:
            p = self.plan(row)
            if not p:
                log(f"  skip (unknown size): {row['name']}")
                continue
            tasks, final, size, have = p
            plans[row["id"]] = (tasks, final, size, have)
            with self.lock:
                self.bytes_done += have
            self.q.mark(row["id"], "downloading", have)
        workers = [threading.Thread(target=self.worker, daemon=True) for _ in range(self.conns)]
        for w in workers:
            w.start()
        remaining = set(plans)
        prog = threading.Thread(target=self.progress, daemon=True)
        prog.start()
        try:
            for fid, (tasks, final, size, have) in plans.items():
                for t in tasks:
                    self.tasks.put(t)
            while remaining or not self.tasks.empty():
                time.sleep(0.5)
                for fid in list(remaining):
                    tasks, final, size, have = plans[fid]
                    if all(os.path.exists(t[4]) and os.path.getsize(t[4]) >= (t[3] - t[2] + 1)
                           for t in tasks):
                        if self.merge(final, tasks, size):
                            self.q.mark(fid, "done", size)
                            log(f"  done: {os.path.basename(final)}  {human(size)}")
                        else:
                            self.q.mark(fid, "failed", 0, "merge/size mismatch")
                        remaining.discard(fid)
                if self.stop.is_set():
                    break
        except KeyboardInterrupt:
            self.stop.set()
            log("\n  interrupting: segments already on disk are kept")
            raise
        finally:
            self.tasks.put(None)
            self.stop.set()
        return remaining

    def worker(self):
        while True:
            task = self.tasks.get()
            if task is None or self.stop.is_set():
                self.tasks.put(None) if task is not None else None
                return
            row, i, s, e, seg, got = task
            try:
                ok = self.fetch_segment(row, i, s, e, seg)
            except Exception as ex:  # never kill the pool
                log(f"  [err] seg{i} {row['name'][:30]}: {ex}")
                ok = False
            if not ok and not self.stop.is_set():
                self.q.mark(row["id"], "failed", None, f"segment {i} failed")

    def merge(self, final, tasks, size):
        tmp = final + ".part"
        try:
            with open(tmp, "wb") as out:
                for row, i, s, e, seg, _ in tasks:
                    with open(seg, "rb") as f:
                        shutil.copyfileobj(f, out, 1 << 20)
            if os.path.getsize(tmp) != size:
                return False
            os.replace(tmp, final)
            for t in tasks:
                pathlib.Path(t[4]).unlink(missing_ok=True)
            return True
        except Exception as e:
            log(f"  [merge] {type(e).__name__}: {e}")
            return False

    def progress(self):
        last, last_t = 0, time.time()
        while not self.stop.wait(3):
            with self.lock:
                done = self.bytes_done
            now = time.time()
            speed = (done - last) / max(1e-6, now - last_t)
            last, last_t = done, now
            pct = 100.0 * done / self.bytes_total if self.bytes_total else 0
            log(f"  {pct:5.1f}%  {human(done)}/{human(self.bytes_total)}  {human(speed)}/s")


def cmd_run_py(q, args, keeper):
    rows = q.pending(limit=args.limit, retry_failed=args.retry_failed)
    if not rows:
        log("Nothing pending.")
        return 0
    if args.dry_run:
        for r in rows:
            log(f"  would fetch {human(r['size']):>9}  {r['dirname']}/{r['name']}")
        return 0
    os.makedirs(os.path.expanduser(args.dest), exist_ok=True)
    eng = PyEngine(q, args, keeper)
    eng.run(rows)
    status_line(q, full=True)
    return 0


# --------------------------------------------------------------------------- #
# commands: run / status / retry / reset
# --------------------------------------------------------------------------- #
def cmd_run(args):
    keeper = Keeper()
    q = Queue()
    # anything left mid-flight by a previous interruption is resumable
    q.x("UPDATE files SET status='pending' WHERE status='downloading'")
    engine = args.engine if args.engine != "auto" else "py"
    if engine == "aria2" and not shutil.which("aria2c"):
        log("aria2c not found -> falling back to the built-in engine")
        engine = "py"
    if engine == "aria2":
        return cmd_run_aria2(q, args, keeper)
    return cmd_run_py(q, args, keeper)


def cmd_status(args):
    q = Queue()
    c = status_line(q, full=args.files)
    if args.json:
        import json
        print(json.dumps({k: {"files": v[0], "bytes": v[1], "done": v[2]} for k, v in c.items()}, indent=2))
    return 0


def cmd_retry(args):
    q = Queue()
    n = q.x("UPDATE files SET status='pending', attempts=0, err=NULL WHERE status='failed'")
    log(f"Re-queued {n} failed file(s).")
    status_line(q)
    return 0


def cmd_reset(args):
    q = Queue()
    what = "failed" if args.failed else "done" if args.done else None
    if what:
        n = q.x("DELETE FROM files WHERE status=?", (what,))
        log(f"Removed {n} {what} row(s) from the queue.")
    else:
        if not args.yes:
            raise SystemExit("Refusing to wipe the whole queue without --yes")
        q.x("DELETE FROM files")
        q.x("DELETE FROM movies")
        log("Queue emptied.")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        prog="massdl",
        description="Bulk downloader for a.111477.xyz (queue + resumable, cookie-aware)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    # ---- add -------------------------------------------------------------
    p = sub.add_parser("add", help="queue movies/releases")
    src = p.add_argument_group("what to queue")
    src.add_argument("--movie", action="append", help="movie folder URL (repeatable)")
    src.add_argument("--movie-file", action="append", help="file with one URL per line")
    src.add_argument("--search", help="regex on the 21k-title index, e.g. '^Dune'")
    src.add_argument("--year", help="limit --search/--all to one release year")
    src.add_argument("--all", action="store_true", help="every movie in the index (huge)")
    src.add_argument("--refresh-index", action="store_true", help="re-download the /movies/ index")
    flt = p.add_argument_group("release filters")
    flt.add_argument("--match", action="append", help="regex a release must match (repeatable, ANDed), e.g. 2160p")
    flt.add_argument("--not-match", help="regex to exclude, e.g. 'CAM|HDTS|x265'")
    flt.add_argument("--min-gb", type=float, help="minimum release size in GB")
    flt.add_argument("--max-gb", type=float, help="maximum release size in GB")
    flt.add_argument("--pick", choices=["best", "smallest", "all"], default="all",
                     help="best=largest matching, smallest=smallest, all=everything (default)")
    flt.add_argument("-n", "--limit", type=int, help="max movie folders to inspect")
    p.set_defaults(func=cmd_add)

    # ---- run -------------------------------------------------------------
    p = sub.add_parser("run", help="download queued files")
    p.add_argument("-o", "--dest", default=str(DEFAULT_DEST), help="destination root (default ./downloads)")
    p.add_argument("-p", "--parallel", type=int, default=2, help="files downloaded at once (default 2)")
    p.add_argument("-x", "--conns", type=int, default=16, help="connections/segments total (default 16)")
    p.add_argument("--seg-size", type=float, default=32, help="MB per segment, built-in engine (default 32)")
    p.add_argument("--max-segments", type=int, default=64, help="cap on segments per file (default 64)")
    p.add_argument("-n", "--limit", type=int, help="only the N largest pending files")
    p.add_argument("--retry-failed", action="store_true", help="also retry rows marked failed")
    p.add_argument("--engine", choices=["auto", "aria2", "py"], default="auto",
                   help="auto = built-in engine (handles 429/403 + cookie refresh); "
                        "aria2 = faster when the proxy is not throttling")
    p.add_argument("--max-cycles", type=int, default=12, help="cookie-refresh/restart cycles (aria2)")
    p.add_argument("--dry-run", action="store_true", help="print the plan, download nothing")
    p.set_defaults(func=cmd_run)

    # ---- status / retry / reset -----------------------------------------
    p = sub.add_parser("status", help="queue dashboard")
    p.add_argument("-f", "--files", action="store_true", help="list pending/failed rows")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("retry", help="re-queue failed rows")
    p.set_defaults(func=cmd_retry)

    p = sub.add_parser("reset", help="clean the queue")
    p.add_argument("--failed", action="store_true", help="drop failed rows only")
    p.add_argument("--done", action="store_true", help="drop completed rows only")
    p.add_argument("--yes", action="store_true", help="confirm full wipe")
    p.set_defaults(func=cmd_reset)
    return ap


def main():
    args = build_parser().parse_args()
    try:
        rc = args.func(args)
    except KeyboardInterrupt:
        log("\nInterrupted. Progress on disk is kept; rerun to resume.")
        rc = 130
    sys.exit(rc or 0)


if __name__ == "__main__":
    main()
