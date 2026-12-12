"""Decode 4KHDHub's obfuscated download links without a browser.

A movie page links to ``https://greenmotors.club/?id=<BLOB>`` with the label
"Download HubCloud" / "Download HubDrive".  The BLOB is *not* the ciphertext of
the destination -- it is an opaque handle that the greenmotors host exchanges
for a session token.  The token, however, is decoded entirely client-side with a
static scheme, which is what this module reproduces.

Chain (all verified against the live site):

    GET https://greenmotors.club/?id=<BLOB>          -> 302
    GET https://greenmotors.cc/?id=<BLOB>            -> 200, 1848-byte page
        <script> ... s('o','<TOKEN>', 180*1000); ... </script>
    TOKEN --base64--> S1 --base64--> S2 --ROT13(letters only)--> S3 --base64--> JSON
    JSON = {"w": <wait seconds>, "l": <landing page>, "o": <base64 destination>}

The destination decodes to a hub page, e.g. ``https://hubcloud.mov/drive/<id>``
or ``https://hubdrive.blog/file/<id>``.  Those pages are a second stage: they
hold the actual file link behind their own "generate" call.

The cipher is static (ROT13 over ``[A-Za-z]`` plus nested base64); there is no
per-session key.  The only server-derived value is TOKEN, which must be fetched
once per link -- hence :func:`decode` performs one small HTTP GET.

CLI:
    python scripts/gmdecrypt.py <BLOB-or-url>
    python scripts/gmdecrypt.py --page https://4khdhub.one/thunderbolts-movie-2134/
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sys

TOKEN_RE = re.compile(r"s\('o','([A-Za-z0-9+/=]+)'")
ANCHOR_RE = re.compile(r'greenmotors\.club/\?id=([A-Za-z0-9+/=]+)')
LABEL_RE = re.compile(r'<a[^>]+greenmotors\.club/\?id=[A-Za-z0-9+/=]+[^>]*>(.*?)</a>', re.S)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")


def _rot13_letters(s: str) -> str:
    """ROT13, but only letters move -- digits, punctuation and base64 padding stay."""
    out = []
    for c in s:
        if "A" <= c <= "Z":
            out.append(chr((ord(c) - 65 + 13) % 26 + 65))
        elif "a" <= c <= "z":
            out.append(chr((ord(c) - 97 + 13) % 26 + 97))
        else:
            out.append(c)
    return "".join(out)


def _b64(text: str) -> bytes:
    """Lenient base64 decode (the site emits standard padding, but be forgiving)."""
    t = text.strip()
    t += "=" * (-len(t) % 4)
    try:
        return base64.b64decode(t, validate=False)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"not base64: {text[:48]!r}") from exc


def token_to_json(token: str) -> dict:
    """TOKEN -> {'w': int, 'l': str, 'o': str} without touching the network."""
    s1 = _b64(token).decode("latin1")
    s2 = _b64(s1).decode("latin1")
    s3 = _rot13_letters(s2)
    payload = _b64(s3).decode("utf-8", "replace")
    return json.loads(payload)


def fetch_token(blob_b64: str, timeout: int = 30) -> str:
    """Exchange the movie-page handle for the session token (one GET, ~2 KB)."""
    from curl_cffi import requests

    url = blob_b64 if blob_b64.startswith("http") else f"https://greenmotors.club/?id={blob_b64}"
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, impersonate="chrome", timeout=timeout, allow_redirects=True)
            m = TOKEN_RE.search(r.text)
            if m:
                return m.group(1)
            last = f"no token in {r.status_code} response ({len(r.text)} bytes)"
        except Exception as exc:  # network hiccup, retry
            last = f"{type(exc).__name__}: {exc}"
    raise RuntimeError(f"could not obtain token: {last}")


def decode(blob_b64: str) -> str:
    """Return the destination URL for one movie-page link handle."""
    return base64.b64decode(token_to_json(fetch_token(blob_b64))["o"]).decode()


def decode_details(blob_b64: str) -> dict:
    """Same as :func:`decode` but keeps the metadata (wait, landing)."""
    data = token_to_json(fetch_token(blob_b64))
    return {
        "destination": base64.b64decode(data["o"]).decode(),
        "landing": data.get("l"),
        "wait": data.get("w"),
    }


def decode_page(page_url: str, limit: int | None = None) -> list[dict]:
    """Decode every download anchor on a 4KHDHub movie page (8 qualities x 2 hubs)."""
    from curl_cffi import requests

    r = requests.get(page_url, impersonate="chrome", timeout=45)
    r.raise_for_status()
    labels = [re.sub(r"<[^>]+>", "", m.group(1)).replace("&nbsp;", " ").strip()
              for m in LABEL_RE.finditer(r.text)]
    blobs = list(dict.fromkeys(ANCHOR_RE.findall(r.text)))

    # Quality names sit in the surrounding block; take them in document order.
    qualities = re.findall(r">\s*(\d{3,4}p|[48]K[^<]{0,12})<", r.text)
    out = []
    for i, blob in enumerate(blobs):
        if limit and i >= limit:
            break
        rec = {"index": i, "blob": blob[:28] + "…",
               "label": labels[i] if i < len(labels) else "",
               "quality": qualities[i // 2] if i // 2 < len(qualities) else ""}
        try:
            rec.update(decode_details(blob))
        except Exception as exc:
            rec["error"] = f"{type(exc).__name__}: {exc}"
        out.append(rec)
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    if argv[1] == "--page":
        rows = decode_page(argv[2], limit=int(argv[3]) if len(argv) > 3 else None)
        for r in rows:
            print(f"{r.get('quality', '?'):>10} {r['label'][:22]:<22} "
                  f"wait={str(r.get('wait')):<3} {r.get('destination') or r.get('error')}")
        ok = sum(1 for r in rows if r.get("destination"))
        print(f"\n{ok}/{len(rows)} decoded")
        return 0 if ok else 1
    for blob in argv[1:]:
        det = decode_details(blob)
        print(det["destination"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
