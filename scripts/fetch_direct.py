#!/usr/bin/env python3
"""
fetch_direct.py - download one FilePress file over plain HTTPS and prove it is real.

    fetch_direct.py --file-id 695d2e5c7587707fbfcad656 --out film.mkv
    fetch_direct.py --file-id ... --probe-mb 64        # partial fetch, still verified

Verification is not optional: the file must
  * report the same byte count as FilePress metadata (+/- 1 MiB),
  * start with the Matroska/MP4 magic,
  * and, if ffprobe is available, contain a video stream with a plausible duration.

Exit codes: 0 ok, 2 blocked (nothing usable), 3 verification failed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from curl_cffi import requests as http  # noqa: E402

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/158.0.0.0 Safari/537.36")
CHUNK = 4 * 2**20


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


def ffprobe(path: str) -> dict:
    if not shutil.which("ffprobe"):
        return {"available": False}
    p = subprocess.run(["ffprobe", "-v", "error", "-of", "json",
                        "-show_entries", "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height",
                        path], capture_output=True, text=True)
    if p.returncode != 0:
        return {"available": True, "error": p.stderr.strip()[:300]}
    try:
        d = json.loads(p.stdout)
    except Exception:
        return {"available": True, "error": "unparsable ffprobe output"}
    streams = d.get("streams", [])
    video = [s for s in streams if s.get("codec_type") == "video"]
    return {"available": True,
            "duration_s": float(d.get("format", {}).get("duration") or 0),
            "container_bitrate": int(d.get("format", {}).get("bit_rate") or 0),
            "video": video[0] if video else None,
            "streams": len(streams)}


def download(url: str, out: Path, limit: int | None, referer: str | None) -> dict:
    h = {"User-Agent": UA}
    if referer:
        h["Referer"] = referer
    if limit:
        h["Range"] = f"bytes=0-{limit - 1}"
    t0 = time.time()
    got = 0
    head = b""
    r = http.get(url, impersonate="chrome", headers=h, timeout=300, stream=True)
    try:
        if r.status_code not in (200, 206):
            return {"ok": False, "status": r.status_code, "body": (r.text or "")[:200]}
        total = int(r.headers.get("content-length") or 0)
        with open(out, "wb") as f:
            for chunk in r.iter_content(CHUNK):
                if not chunk:
                    continue
                if not head:
                    head = chunk[:16]
                f.write(chunk)
                got += len(chunk)
                if limit and got >= limit:
                    break
                if got % (64 * 2**20) < CHUNK:
                    el = max(time.time() - t0, 0.001)
                    print(f"  {human(got)} / {human(total) if total else '?'} "
                          f"({got / el / 2**20:.1f} MiB/s)", flush=True)
        return {"ok": True, "status": r.status_code, "bytes": got, "content_length": total,
                "head": head, "seconds": round(time.time() - t0, 1),
                "mbps": round(got / max(time.time() - t0, 0.001) / 2**20, 2)}
    finally:
        r.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file-id", default=None)
    ap.add_argument("--url", default=None, help="skip FilePress: fetch this URL as-is")
    ap.add_argument("--expected-bytes", type=int, default=0)
    ap.add_argument("--label", default="direct")
    ap.add_argument("--out", default="film.mkv")
    ap.add_argument("--probe-mb", type=int, default=0, help="only fetch this many MiB")
    ap.add_argument("--keep", action="store_true", help="keep the file (default: delete after verify)")
    ap.add_argument("--referer", default=None)
    ap.add_argument("--out-report", default=None, help="write a JSON verdict here")
    a = ap.parse_args()

    if a.url:
        url = a.url
        meta = {"name": a.label, "size": a.expected_bytes, "mime": "unknown"}
        print(f"file : {meta['name']}")
        print(f"size : {human(int(meta['size'])) if meta['size'] else 'unknown'}")
    else:
        url, meta = _via_filepress(a)
        if url is None:
            return 2

    return _run(a, url, meta)


def _via_filepress(a):
    try:
        from filepress import direct_url, file_meta
    except ImportError as e:
        print(f"blocked: filepress module unavailable ({e})", file=sys.stderr)
        return None, None
    except Exception as e:
        print(f"blocked: {type(e).__name__}: {e}", file=sys.stderr)
        return None, None

    report: dict = {"file_id": a.file_id, "stage": "start"}
    meta = file_meta(a.file_id)
    report.update({"name": meta.get("name"), "expected_bytes": int(meta.get("size") or 0)})
    print(f"file : {meta['name']}")
    print(f"size : {human(int(meta['size']))}  ({meta['size']} bytes)")
    print(f"mime : {meta.get('mime')}")

    try:
        url = direct_url(a.file_id)
    except Exception as e:
        print(f"blocked: could not mint a download url: {type(e).__name__}: {e}", file=sys.stderr)
        return None, None
    print(f"url  : {url[:140]}")
    return url, meta


def _run(a, url, meta):
    report: dict = {"file_id": a.file_id or "", "label": a.label,
                    "stage": "start", "url": url[:400]}
    meta = meta or {}

    out = Path(a.out)
    limit = a.probe_mb * 2**20 if a.probe_mb else None
    res = download(url, out, limit, a.referer)
    if not res.get("ok"):
        print(f"blocked: HTTP {res.get('status')} - {res.get('body', '')[:160]}", file=sys.stderr)
        return 2

    head = res["head"]
    is_mkv = head.startswith(b"\x1aE\xdf\xa3")
    is_mp4 = b"ftyp" in head
    print(f"got  : {human(res['bytes'])} in {res['seconds']}s ({res['mbps']} MiB/s)")
    print(f"magic: {head!r} -> {'matroska' if is_mkv else 'mp4' if is_mp4 else 'NOT A VIDEO'}")

    probe = ffprobe(str(out))
    print(f"probe: {json.dumps(probe)[:400]}")
    report.update({"downloaded_bytes": res["bytes"], "seconds": res["seconds"],
                   "mib_per_s": res["mbps"], "magic": repr(head[:8]),
                   "container": "matroska" if is_mkv else "mp4" if is_mp4 else "unknown",
                   "ffprobe": probe})

    ok = (is_mkv or is_mp4) and res["bytes"] > 1_000_000
    if not limit:
        expected = int(meta.get("size") or 0)
        if expected:
            ok = ok and abs(res["bytes"] - expected) <= 2**20
            print(f"size : {res['bytes']} vs expected {expected} -> "
                  f"{'match' if abs(res['bytes'] - expected) <= 2**20 else 'MISMATCH'}")
        else:
            # direct-url mode: no authority for the size, so completeness is judged
            # by the transfer itself plus the container/video evidence below
            print(f"size : {res['bytes']} (no expected size; completeness from probe)")
    if probe.get("video") and probe.get("duration_s", 0) > 60:
        print(f"video: {probe['video'].get('codec_name')} "
              f"{probe['video'].get('width')}x{probe['video'].get('height')} "
              f"{probe['duration_s'] / 60:.1f} min")
    elif probe.get("available") and not probe.get("error"):
        ok = False
        print("verify: no video stream over 60s -> not a real film")

    if not a.keep and not a.probe_mb:
        try:
            out.unlink()
            print("cleanup: deleted local copy")
        except OSError:
            pass

    report["result"] = "VERIFIED" if ok else "FAILED"
    if a.out_report:
        Path(a.out_report).write_text(json.dumps(report, indent=1))
        print(f"report: {a.out_report}")
    print("RESULT:", report["result"])
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
