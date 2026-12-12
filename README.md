# video-encodes — download test harness

CI playground for pulling a movie from `a.111477.xyz` on a GitHub runner and proving the
bytes on disk are the **real, complete, playable film** — then deleting it.

```
a.111477.xyz/movies/<Title (Year)>/        plain autoindex, 21.7k titles
        |
        +-- file link  --307-->  p.111477.xyz/bulk?u=<file>   Cloudflare managed challenge
                                        |
                                        +-- Range-capable stream, 206, Matroska
```

## Tools

| file | role |
|---|---|
| `a111477.py` | list a movie folder, resolve download URLs, byte-probe a link |
| `cfclear.py` | pass the proxy's Cloudflare challenge once in real Chrome (CDP), cache `cf_clearance` |
| `massdl.py` | SQLite queue: filter releases, download with segmented Range resume, 429/403 handling |
| `scripts/verify_movie.py` | ffprobe + decode-sampling + sha256 proof that a file is a valid feature film |
| `scripts/ci_summary.py` | renders the verify report into the job summary |

## Workflow

`.github/workflows/download-test.yml` (`workflow_dispatch`):

1. environment report (cores, disk, chrome)
2. solve the Cloudflare challenge with real Chrome under `xvfb-run`
3. queue one release for the given page + filter (`--pick smallest|best`, size cap)
4. download it with the segmented engine (auto re-solves the cookie if it expires)
5. verify: size == listing, Matroska container, video stream, runtime >= min minutes,
   decodes 45 s at intro/middle/ending, sha256
6. upload the JSON report, **delete the movie**, print free space

Run it:

```bash
gh workflow run download-test -f page="https://a.111477.xyz/movies/<Title>-%20%282025%29/" \
  -f match=1080p -f pick=smallest -f max_gb=9
gh run watch
```

Default inputs target a ≤9 GB 1080p release, which fits comfortably on a runner's disk.

## Local use

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python a111477.py list "<page>"           # what's available
.venv/bin/python massdl.py add --movie "<page>" --pick best
.venv/bin/python massdl.py run --parallel 2 --conns 12
python3 scripts/verify_movie.py downloads/*/*.mkv
```

The challenge solver needs Chrome (macOS/Linux); on a headless box run it under `xvfb-run`.
