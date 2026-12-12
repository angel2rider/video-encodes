# a.111477.xyz — how to get the download URLs

## What the site actually is

`a.111477.xyz` is not a streaming site — it is a **plain autoindex** (an "Index of /" file
browser) with `.mkv` files laid out per movie:

```
https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/     <- folder listing, no challenge
    data-url="/movies/Thunderbolts-%20%282025%29/<Name>.mkv"
```

`https://a.111477.xyz/movies/` is the master index: **21,757 movie folders**, all plain HTML.

## The one catch: files go through a Cloudflare-protected proxy

Requesting any file from the listing host returns a **307 redirect**:

```
GET https://a.111477.xyz/movies/<...>/<file>.mkv
  -> 307 Location: https://p.111477.xyz/bulk?u=<form-encoded file url>
       -> 403 + "Just a moment..."   (Cloudflare managed challenge)
```

So:

| URL form | Who can use it |
|---|---|
| `https://a.111477.xyz/movies/.../file.mkv` | any browser — it redirects, the browser solves the challenge, download starts. `curl`/`wget` bounce off the challenge. |
| `https://p.111477.xyz/bulk?u=<encoded file url>` | the real byte stream. Needs a valid `cf_clearance` cookie (+ matching UA/IP). Supports `Range`, returns `206` + `application/octet-stream`. |

Encoding rule (matches what the server itself emits): take the listing URL, **percent-decode it,
then re-encode with form encoding** (`quote_plus`, keeping `/` and `:` raw). Note `%20` becomes `+`.

## Tool

`a111477.py` scrapes the index and builds the URLs; `cfclear.py` solves the Cloudflare
challenge once in a real (off-screen) Chrome over CDP and caches `cf_clearance` to
`.cf_state.json`, so plain `curl_cffi` requests work afterwards.

Setup (once):

```bash
python3 -m venv .venv && .venv/bin/pip install curl_cffi websockets
```

Commands:

```bash
# find a movie folder in the 21k-entry index
.venv/bin/python a111477.py search thunderbolts --year 2025

# every file + size + both URL forms
.venv/bin/python a111477.py list "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/"

# just the download URLs (pipe-friendly)
.venv/bin/python a111477.py urls "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/"
.venv/bin/python a111477.py urls "<page>" -q 2160p -q REMUX -b   # filter by regex, largest first

# confirm a link really streams a file, reading only N bytes
.venv/bin/python a111477.py probe "<proxy url>" --bytes 512

# and only if you actually want the bytes
.venv/bin/python a111477.py get "<page>" -q AV1 -o ~/Movies -r
```

`probe` uses an HTTP `Range` request, so it verifies a link in a fraction of a second without
pulling gigabytes. Flags: `-q` regex filter (repeatable), `-n` limit, `-b` biggest-first,
`--json` for `list`.

## Thunderbolts (2025) — resolved URLs

9 releases on the page (verified with range probes: `206`, EBML/Matroska magic, correct totals):

| # | Release | Size |
|---|---|---|
| 1 | Thunderbolts 2025 1080p HFR BluRay H265 10bit HDR-Robo29 | 2.5 GB |
| 2 | Thunderbolts.2025.1080p.BDRip.DDP7.1.x265-Vialle | 6.8 GB |
| 3 | Thunderbolts.2025.1080p.Blu-ray.Remux.AVC.TrueHD.Atmos.7.1-CiNEPHiLES | 33.8 GB |
| 4 | Thunderbolts.2025.1080p.BluRay.AV1.DDP.5.1-dAV1nci | 2.4 GB |
| 5 | Thunderbolts.2025.1080p.WEBRip.DS4K.AV1.DDP.5.1-dAV1nci | 2.0 GB |
| 6 | Thunderbolts.2025.2160p.UHD.BluRay.REMUX.HEVC.TrueHD.7.1.Atmos-UnKn0wn | 50.0 GB |
| 7 | Thunderbolts.2025.Hybrid.1080p.BluRay.DDP7.1.x264-ZoroSenpai | 16.0 GB |
| 8 | Thunderbolts.2025.iNTERNAL.BluRay.1080p.MULTi.REMUX.AVC.DTS-HD.MA.7.1-Aish | 34.9 GB |
| 9 | Thunderbolts.2025.UHD.BluRay.2160p.TrueHD.Atmos.7.1.DV.HDR10P.HEVC.HYBRID.REMUX-FraMeSToR | 49.8 GB |

Regenerate with:

```bash
.venv/bin/python a111477.py list "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/"
```

## Practical notes

- **Cookie lifetime**: `cf_clearance` is IP + UA bound and typically good for ~30–60 min. The
  script caches it for 45 min and auto re-solves on `403` + challenge body. `CF_A111477_FORCE=1`
  (or `python3 cfclear.py --force`) re-solves immediately.
- **Rate limits**: both hosts answer `429` with `Retry-After` when you hammer them. The client
  honours it and retries (up to 4 attempts), so probes/listing are safe; don't parallelise hard.
- **Chrome** is required for the challenge (JS + Turnstile) — headless mode is deliberately not
  used; the window is just parked off-screen. Profile stays in `.cf_chrome_profile/`.
- Only URLs are cached in the repo; media goes to `downloads/` (git-ignored). `get` writes
  `<name>.part` and renames on completion, and `-r` resumes with a `Range` header.

---

# Mass downloading (`massdl.py`)

Single-URL resolving (`a111477.py`) is fine for one movie. For a library you want a
queue: the site rate-limits, `cf_clearance` expires, and every release is 2–50 GB that
must survive interruptions. `massdl.py` is that queue.

```
discover (/movies/ index, 21.7k titles)
   -> filter releases (regex, size window, best/smallest)
       -> SQLite queue (queue.db, deduped by name+size)
           -> download (built-in range engine, or aria2c)
               -> verify size, unlink .seg parts, mark done
```

## Commands

```bash
# queue: one movie, the best release only
.venv/bin/python massdl.py add --movie "https://a.111477.xyz/movies/Thunderbolts-%20%282025%29/" --pick best

# queue: by title search, 4K remuxes only, 20–80 GB each
.venv/bin/python massdl.py add --search "Dune|Sinners" --match 2160p --match "REMUX" --min-gb 20 --max-gb 80

# queue: everything in the index matching a rule (219 GB of new releases, say)
.venv/bin/python massdl.py add --all --match "1080p" --not-match "CAM|HDTS|x265" --limit 50

# pull it down: 2 files at a time, 16 connections of budget
.venv/bin/python massdl.py run --parallel 2 --conns 16

# what is queued / how far along
.venv/bin/python massdl.py status --files
.venv/bin/python massdl.py run --dry-run          # show the plan, fetch nothing
```

`add` filters: `--match` (regex, repeatable = AND), `--not-match`, `--min-gb`, `--max-gb`,
`--pick best|smallest|all`, `-n/--limit` (max folders inspected). Sources: `--movie`,
`--movie-file` (one URL per line), `--search`, `--year`, `--all`. Requeue failures with
`retry`, wipe with `reset --yes`, drop rows with `reset --done` / `reset --failed`.

## Why it survives a long unattended run

| Risk | Handling |
|---|---|
| `cf_clearance` expires (~45 min) | shared `Keeper`; a worker that sees the challenge re-solves once (single-flight) and every thread picks up the new cookie |
| `429 Too Many Requests` | global cooldown honouring `Retry-After` (capped at 120 s); all workers park, then continue |
| interrupted run / Ctrl-C | every segment is a file (`<name>.segNNN`); restarted runs fetch only the missing tail of each segment |
| `downloading` rows left by a crash | reset to `pending` on the next `run` |
| partial/failed file | size verified before `os.replace()`; mismatches stay as `.part`, row marked `failed` |
| disk full / bad release | that one file fails, the queue keeps going |

Layout is `<dest>/<Movie (Year)>/<release>.mkv`, so a 500-title queue lands in a sane tree.

## Engines

- **built-in (default)** — `curl_cffi` + `Range` segments, `--conns` total connection
  budget shared across files, `--seg-size` MB per segment. Understands 429/403 and the
  challenge page, which is what makes unattended runs work. Measured ~3.3 MB/s with 8
  connections from this network.
- **aria2c** (`--engine aria2`) — faster per file (`-x16 -s16 -k4M -c`) and it owns
  `.aria2` control files, but it treats `429` as fatal (error 22), so the supervisor
  restarts it with a backoff and a fresh cookie. Use it when the proxy is not throttling;
  the queue/DB layer is identical either way.

Both are resumable and both go through the same SQLite queue, so you can switch engines
mid-library without losing progress.

## Measured behaviour (2026-12-12)

- queueing 4 folders with a `2160p && !REMUX && <20 GB` rule → 1 hit, 3 filtered out, 1 rate-limit pause
- built-in engine: 8 conns → ~3.3 MB/s, one 429 handled and resumed
- interrupted at 82 MB, rerun continued 82 → 152 MB without refetching
- full-path test against a local range-capable server: 40 MB in 10 segments, sha256
  identical after merge, `.seg*` files removed
- `--dry-run` prints the exact aria2 command line + input file for auditing
