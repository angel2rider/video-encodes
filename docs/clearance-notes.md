# Cloudflare clearance notes

The proxy host (`p.111477.xyz`) sits behind a Cloudflare **managed challenge**, so every
download needs a valid `cf_clearance` cookie plus the exact User-Agent that minted it.
These are measurements from this project, not guesses.

## 1. `cf_clearance` is bound to the solving IP

Experiment (`clearance-portability` workflow): mint a cookie on a residential connection,
then replay it from a GitHub-hosted runner with the identical UA.

| where | cookie | result |
|---|---|---|
| laptop (residential IP) | freshly minted | `206` + `Content-Range`, Matroska bytes |
| runner `172.134.211.71` | same cookie, same UA | `403`, `text/html` challenge page |
| runner `20.169.67.53` | none | `403`, `text/html` challenge page |

Conclusion: a clearance minted on a home machine **cannot** be reused by a runner. The
clearance must be minted from the same IP that downloads.

## 2. What a runner sees

With runner Chrome (158, same build as the laptop) under `xvfb-run`, the challenge page
renders as *"Performing security verification"* with **no Turnstile iframe** in the DOM —
Cloudflare's stricter managed variant used for datacenter ranges. Plain CDP-driven Chrome
never clears it, even with anti-throttling flags and trusted clicks. The click path only
matters when a Turnstile widget is actually present; `cfclear.py` handles both cases and
saves `cf_debug.png` + page text on timeout.

Datacenter IPs are the problem, not the browser flags.

## 3. Working options

| approach | clearance minted on | downloads happen on | status |
|---|---|---|---|
| run locally | laptop | laptop | works (proven) |
| FlareSolverr in CI | runner IP | runner | wired as a fallback in `download-test.yml` |
| tunnel runner traffic through a residential IP | laptop | runner | `scripts/laptop_proxy.py` + `MASS_PROXY` |

For the tunnel route the runner sets `MASS_PROXY=http://<tunnel>` so `curl_cffi` exits via
the laptop's IP; then the laptop-minted cookie is valid and no browser is needed in CI.
Keep the proxy loopback-only, or behind auth plus a tunnel (`cloudflared tunnel --url ...`).

## 4. Cookie lifetime

Roughly 45 minutes in practice, IP+UA bound. `cfclear.py` caches to `.cf_state.json` and
re-solves on `403 cf-mitigated: challenge`; `massdl.py` funnels all threads through one
refresh (`Keeper`) so a stale cookie costs a single re-solve, not one per connection.
