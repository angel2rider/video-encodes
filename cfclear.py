#!/usr/bin/env python3
"""
cfclear.py - obtain a Cloudflare `cf_clearance` cookie for p.111477.xyz
using a real Chrome instance driven over the DevTools protocol (CDP).

Why: a.111477.xyz serves a plain directory index (no challenge), but every
file request 307-redirects to https://p.111477.xyz/bulk?u=<file>, and that
host sits behind a Cloudflare *managed challenge*. Plain HTTP clients get
403 + "Just a moment..." no matter how good their TLS fingerprint is, because
the challenge needs JS + Turnstile to run.

So we let the real Chrome pass the challenge once, harvest the cookies, and
cache them (bound to the user-agent and our public IP) for reuse by curl.

Usage:
    python3 cfclear.py                 # get/refresh cookie cache
    python3 cfclear.py --force         # ignore cache
    python3 cfclear.py --headed        # show the browser window (default: offscreen)
"""

import argparse
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CACHE = HERE / ".cf_state.json"
# A profile dir is single-owner: on CI (or when shared between machines) use a
# throwaway one, otherwise keep the persistent profile for faster solving.
PROFILE = pathlib.Path(
    os.environ.get("CF_PROFILE")
    or (__import__("tempfile").mkdtemp(prefix="cfprof-") if os.environ.get("CI") else HERE / ".cf_chrome_profile")
)
PROBE = "https://p.111477.xyz/bulk"


def find_chrome():
    """Locate Chrome/Chromium on macOS, Linux and CI images."""
    env = os.environ.get("CHROME_BIN") or os.environ.get("CHROME_PATH")
    if env and os.path.exists(env):
        return env
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/opt/google/chrome/chrome",
        "google-chrome-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
    ]
    for c in candidates:
        if c.startswith("/"):
            if os.path.exists(c):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    return ""


CHROME = find_chrome()
IS_LINUX = sys.platform.startswith("linux")
CI = bool(os.environ.get("CI"))


# --------------------------------------------------------------------------- #
# tiny CDP client
# --------------------------------------------------------------------------- #
class CDP:
    def __init__(self, ws_url, timeout=60):
        from websockets.sync.client import connect

        self.ws = connect(ws_url, open_timeout=timeout, max_size=64 << 20)
        self.n = 0

    def send(self, method, params=None):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params or {}}))
        return self.n

    def call(self, method, params=None, timeout=60):
        mid = self.send(method, params)
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(self.ws.recv(timeout=max(0.1, deadline - time.time())))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(method)

    def js(self, expr, timeout=30):
        r = self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _http_json(url, timeout=20):
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _wait_devtools(port, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            return _http_json(f"http://127.0.0.1:{port}/json/version", 3)
        except Exception:
            time.sleep(0.25)
    logf = PROFILE / ".cf_chrome.log"
    tail = ""
    if logf.exists():
        lines = [l for l in logf.read_text(errors="replace").splitlines() if l.strip()]
        interesting = [l for l in lines if "ERROR" in l and "dbus" not in l and "DevTools listening" not in l]
        tail = "\n".join((interesting or lines)[-12:])
    raise RuntimeError(f"Chrome DevTools endpoint never came up on :{port}.\n"
                       f"chrome binary: {CHROME!r}\n{tail[-1200:]}")


def _new_tab(port, url):
    # Chrome >= 111 only accepts PUT on /json/new
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{url}", method="PUT")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def launch_chrome(port, headed=False):
    if not os.path.exists(CHROME):
        raise SystemExit(f"Google Chrome not found at {CHROME}")
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = [
        CHROME,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        # an off-screen/occluded window gets its timers throttled, which stops
        # the Turnstile challenge from ever finishing -- these four flags are
        # what make the solver work on CI at all
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-ipc-flooding-protection",
        "--disable-blink-features=AutomationControlled",
        "--no-service-autorun",
        "--password-store=basic",
        "--use-mock-keychain",
        "--disable-features=Translate,MediaRouter,OptimizationHints,IsolateOrigins,site-per-process",
        "--window-size=1100,860",
    ]
    if not headed:
        # offscreen: a plain off-screen window passes managed challenges far
        # more reliably than true headless mode does.
        args.insert(1, "--window-position=-2400,-2400")
    if IS_LINUX or CI:
        # containers/CI: no sandbox, no /dev/shm, no GPU, and (typically) run
        # under Xvfb so the window still exists from Chrome's point of view
        args += [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]
        if not os.environ.get("DISPLAY"):
            args.insert(1, "--headless=new")
    args.append("about:blank")
    if not CHROME:
        raise SystemExit("Chrome/Chromium not found. Set CHROME_BIN to the executable.")
    logfile = PROFILE / ".cf_chrome.log"
    lf = open(logfile, "ab")
    return subprocess.Popen(args, stdout=lf, stderr=lf)


def _solved_title(title, body_text, cookies):
    """Decide whether the challenge page has been passed."""
    names = {c.get("name") for c in cookies}
    if "cf_clearance" not in names:
        return False
    if title and "just a moment" in title.lower():
        return False
    return True



def _turnstile_box(cdp):
    """Bounding box of the Cloudflare Turnstile iframe, if one is on the page."""
    return cdp.js("""(() => {
      const frames = [...document.querySelectorAll('iframe')];
      const t = frames.find(f => (f.src||'').includes('challenges.cloudflare.com'));
      if (!t) return null;
      const r = t.getBoundingClientRect();
      if (!r.width || !r.height) return null;
      return {x: r.x, y: r.y, w: r.width, h: r.height};
    })()""")


def _click(cdp, x, y):
    for kind, extra in (("mouseMoved", {}),
                        ("mousePressed", {"button": "left", "clickCount": 1}),
                        ("mouseReleased", {"button": "left", "clickCount": 1})):
        cdp.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "buttons": 1 if "Pressed" in kind else 0, **extra})


def try_solve_turnstile(cdp):
    """Managed challenges often render a checkbox that only a real click clears.
    CDP mouse events are trusted, so clicking the widget's checkbox works."""
    box = _turnstile_box(cdp)
    if not box:
        return False
    # the checkbox sits at the vertical centre of the left edge
    x, y = box["x"] + 30, box["y"] + box["h"] / 2
    _click(cdp, x, y)
    time.sleep(1.5)
    _click(cdp, box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)  # widget fallback
    return True


def save_debug(cdp, tag="cf_debug"):
    """Screenshot + DOM text so a failed solve is diagnosable from CI logs."""
    try:
        shot = cdp.call("Page.captureScreenshot", {"format": "png"}).get("data")
        if shot:
            import base64
            out = HERE / f"{tag}.png"
            out.write_bytes(base64.b64decode(shot))
            print(f"  debug screenshot: {out}", file=sys.stderr)
        text = cdp.js("document.body ? document.body.innerText.slice(0,600) : ''") or ""
        boxes = cdp.js("""[...document.querySelectorAll('iframe')].map(f => f.src).slice(0,5)""")
        print(f"  debug page text: {text[:300]!r}", file=sys.stderr)
        print(f"  debug iframes: {boxes}", file=sys.stderr)
    except Exception as e:
        print(f"  debug capture failed: {e}", file=sys.stderr)


def get_clearance(target_url=PROBE, headed=False, timeout=90, verbose=True):
    """Return dict {cookies, user_agent, ts, origin}. Raises on failure."""
    port = _free_port()
    proc = launch_chrome(port, headed=headed)
    try:
        _wait_devtools(port)
        tab = _new_tab(port, "about:blank")
        cdp = CDP(tab["webSocketDebuggerUrl"])
        try:
            cdp.call("Network.enable")
            cdp.call("Page.enable")
            try:
                cdp.call("Page.bringToFront")
            except Exception:
                pass
            cdp.call("Page.navigate", {"url": target_url})

            end = time.time() + timeout
            last = ""
            clicked = 0
            while time.time() < end:
                time.sleep(2.5)
                title = cdp.js("document.title") or ""
                body = (cdp.js("document.body ? document.body.innerText.slice(0,400) : ''") or "")
                try:
                    cookies = cdp.call("Network.getCookies", {"urls": [target_url]}).get("cookies", [])
                except Exception:
                    cookies = []
                if _solved_title(title, body, cookies):
                    ua = cdp.js("navigator.userAgent") or ""
                    return {
                        "origin": "https://p.111477.xyz",
                        "cookies": [
                            {"name": c["name"], "value": c["value"], "domain": c["domain"], "path": c["path"]}
                            for c in cookies
                        ],
                        "user_agent": ua,
                        "ts": int(time.time()),
                    }
                if verbose and title != last:
                    print(f"  ... waiting on challenge (title={title!r})", file=sys.stderr)
                    last = title
                # interactive Turnstile: click the checkbox, trusted event
                if "just a moment" in title.lower():
                    if try_solve_turnstile(cdp):
                        clicked += 1
                        if verbose:
                            print(f"  ... clicked turnstile widget (#{clicked})", file=sys.stderr)
            save_debug(cdp)
            raise SystemExit("Timed out waiting for the Cloudflare challenge to be solved.")
        finally:
            cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def load_cache(max_age=45 * 60):
    if not CACHE.exists():
        return None
    try:
        state = json.loads(CACHE.read_text())
    except Exception:
        return None
    if time.time() - state.get("ts", 0) > max_age:
        return None
    return state


def save_cache(state):
    CACHE.write_text(json.dumps(state, indent=2))
    os.chmod(CACHE, 0o600)


def cookie_header(state):
    return "; ".join(f"{c['name']}={c['value']}" for c in state["cookies"])


def ensure_clearance(force=False, headed=False, verbose=True, url=None):
    if os.environ.get("CF_A111477_FORCE"):
        force = True
    solver = (os.environ.get("CF_SOLVER") or "chrome").lower()
    if solver == "flaresolverr":
        if not force and load_cache():
            return load_cache()
        return get_clearance_flaresolverr(url or PROBE)
    if not force:
        state = load_cache()
        if state:
            if verbose:
                age = int(time.time() - state["ts"])
                print(f"Using cached cf_clearance ({age}s old).", file=sys.stderr)
            return state
    if verbose:
        print("Solving Cloudflare challenge with Chrome...", file=sys.stderr)
    state = get_clearance(headed=headed, verbose=verbose)
    save_cache(state)
    if verbose:
        print("cf_clearance obtained and cached.", file=sys.stderr)
    return state



# --------------------------------------------------------------------------- #
# optional second solver: FlareSolverr (undetected-chromedriver)
# --------------------------------------------------------------------------- #
def get_clearance_flaresolverr(url=PROBE, endpoint=None, max_timeout_ms=120000):
    """Ask a running FlareSolverr for a solved session.

    FlareSolverr drives a patched Chromium via undetected-chromedriver, which
    survives managed challenges that plain Chrome automation fails (datacenter
    IPs especially). Returns the same state dict shape as get_clearance().
    """
    import urllib.error

    endpoint = (endpoint or os.environ.get("FLARESOLVERR_URL") or "http://127.0.0.1:8191").rstrip("/")
    payload = json.dumps(
        {"cmd": "request.get", "url": url, "maxTimeout": max_timeout_ms}
    ).encode()
    req = urllib.request.Request(
        endpoint + "/v1", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=max_timeout_ms / 1000 + 30) as r:
        res = json.loads(r.read() or b"{}")
    try:  # egress IP matters: cf_clearance is bound to it
        import subprocess as _sp
        ip = _sp.run(["bash", "-c", "curl -s --max-time 8 https://ifconfig.me || true"],
                     capture_output=True, text=True).stdout.strip()
        print(f"  solve egress IP: {ip or '?'}  (target: {url[:60]})", file=sys.stderr)
    except Exception:
        pass
    sol = res.get("solution") or {}
    cookies = [
        {"name": c["name"], "value": c["value"], "domain": c.get("domain", ".111477.xyz"), "path": c.get("path", "/")}
        for c in sol.get("cookies", [])
    ]
    if not any(c["name"] == "cf_clearance" for c in cookies):
        raise SystemExit(
            f"FlareSolverr did not produce cf_clearance (status={res.get('status')}, "
            f"message={str(res.get('message'))[:200]})"
        )
    st = {"origin": "https://p.111477.xyz", "cookies": cookies,
          "user_agent": sol.get("userAgent") or UA_DEFAULT_FALLBACK, "ts": int(time.time()),
          "solver": "flaresolverr"}
    save_cache(st)
    return st


UA_DEFAULT_FALLBACK = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)


def main():
    ap = argparse.ArgumentParser(description="Grab a cf_clearance cookie for p.111477.xyz")
    ap.add_argument("--force", action="store_true", help="ignore cache, solve again")
    ap.add_argument("--headed", action="store_true", help="show the Chrome window")
    ap.add_argument("--timeout", type=int, default=90, help="seconds to wait for the challenge")
    a = ap.parse_args()
    st = get_clearance(headed=a.headed, timeout=a.timeout) if a.timeout != 90 else ensure_clearance(force=a.force, headed=a.headed)
    save_cache(st)
    print(json.dumps({"cookies": [c["name"] for c in st["cookies"]], "user_agent": st["user_agent"]}, indent=2))


if __name__ == "__main__":
    main()
