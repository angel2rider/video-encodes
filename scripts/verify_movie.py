#!/usr/bin/env python3
"""
verify_movie.py - prove a downloaded file is a complete, playable movie.

Checks, cheapest first:
  1. size matches what the listing advertised (+ not absurdly small)
  2. container parses as Matroska and has a video stream
  3. duration is plausible for a feature (default >= 40 min)
  4. decodes cleanly: samples the first, middle and last 45 s of the file with
     ffmpeg -f null; any decode error fails the check
  5. moov/seekability: the last sample window must be reachable, which only
     works if the file's index survived the download
  6. sha256 of the whole file (for the run log / cache key)

Exit code 0 = verified real, playable, complete. Non-zero = bogus/partial.

Usage:
    python3 verify_movie.py <file> [--expected-size N] [--min-minutes 40] [--json out.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys


def run(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024.0


def sha256(path, chunk=8 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class Check:
    def __init__(self):
        self.items = []
        self.ok = True

    def add(self, name, passed, detail=""):
        self.items.append({"check": name, "pass": bool(passed), "detail": str(detail)})
        if not passed:
            self.ok = False
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}: {detail}")
        return passed


def probe(path):
    r = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path], timeout=180)
    if r.returncode != 0:
        return None, (r.stderr or "").strip()[:500]
    try:
        return json.loads(r.stdout), ""
    except Exception as e:
        return None, str(e)


def decode_window(path, start, dur, timeout=900):
    """Decode `dur` seconds from `start`; returns (ok, error_count, sample_err)."""
    r = run(["ffmpeg", "-v", "error", "-nostdin", "-ss", str(start), "-t", str(dur),
             "-i", path, "-map", "0:v:0", "-f", "null", "-"], timeout=timeout)
    err = (r.stderr or "").strip()
    return r.returncode == 0 and not err, (0 if not err else len(err.splitlines())), err[:400]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--expected-size", type=int, default=0)
    ap.add_argument("--min-minutes", type=float, default=40.0)
    ap.add_argument("--json", help="write a JSON report here")
    ap.add_argument("--skip-hash", action="store_true")
    a = ap.parse_args()

    path = a.file
    ck = Check()
    rep = {"file": path}

    # 1. existence + size ------------------------------------------------ #
    if not os.path.exists(path):
        print(f"  [FAIL] exists: {path} missing")
        sys.exit(2)
    size = os.path.getsize(path)
    rep["size"] = size
    rep["size_human"] = human(size)
    print(f"\nVerifying {os.path.basename(path)}  ({human(size)})")
    ck.add("file size", size > 100 << 20, human(size))
    if a.expected_size:
        ck.add("size matches listing", size == a.expected_size,
               f"{size} vs expected {a.expected_size}")

    # 2. container + streams --------------------------------------------- #
    meta, err = probe(path)
    if not meta:
        ck.add("ffprobe parses container", False, err)
        finish(ck, rep, a)
        sys.exit(1)
    fmt = meta.get("format", {})
    streams = meta.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    fmt_name = (fmt.get("format_name") or "").lower()
    ck.add("container is matroska", "matroska" in fmt_name, fmt_name or "?")
    ck.add("has video stream", len(vids) > 0, f"{len(vids)} video, {len(auds)} audio, {len(subs)} sub")

    if vids:
        v = vids[0]
        rep.update(
            video_codec=v.get("codec_name"),
            width=v.get("width"),
            height=v.get("height"),
            pix_fmt=v.get("pix_fmt"),
            fps=v.get("r_frame_rate"),
        )
        ck.add("video decodes as known codec",
               v.get("codec_name") not in (None, "", "unknown"), v.get("codec_name"))
        ck.add("resolution sane", (v.get("width") or 0) >= 640 and (v.get("height") or 0) >= 360,
               f"{v.get('width')}x{v.get('height')} {v.get('pix_fmt')}")
    if auds:
        rep["audio"] = [{"codec": s.get("codec_name"), "channels": s.get("channels"),
                         "lang": (s.get("tags") or {}).get("language")} for s in auds[:6]]

    # 3. duration --------------------------------------------------------- #
    try:
        dur = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    rep["duration_s"] = round(dur, 2)
    rep["duration_hms"] = f"{int(dur // 3600)}:{int(dur % 3600 // 60):02d}:{int(dur % 60):02d}"
    rep["bitrate_mbps"] = round(float(fmt.get("bit_rate") or 0) / 1e6, 2)
    ck.add(f"duration >= {a.min_minutes:.0f} min", dur >= a.min_minutes * 60, rep["duration_hms"])
    if dur > 0 and size > 0:
        ck.add("bitrate plausible", rep["bitrate_mbps"] > 0.2, f"{rep['bitrate_mbps']} Mb/s")

    # 4/5. decode sample windows (start, middle, end) --------------------- #
    if dur > 120:
        marks = [("intro", 10.0), ("middle", max(10.0, dur / 2)), ("ending", max(10.0, dur - 50))]
        for label, at in marks:
            ok, nerr, derr = decode_window(path, at, 45)
            detail = f"t={at:.0f}s" + (f", {nerr} error line(s)" if nerr else "")
            ck.add(f"decodes {label}", ok, detail if ok else f"{detail} :: {derr}")

    # 6. hash ------------------------------------------------------------- #
    if not a.skip_hash:
        h = sha256(path)
        rep["sha256"] = h
        ck.add("sha256 computed", True, h)

    finish(ck, rep, a)
    sys.exit(0 if ck.ok else 1)


def finish(ck, rep, a):
    rep["checks"] = ck.items
    rep["verified"] = ck.ok
    print("\n" + ("VERIFIED: real, complete, playable movie." if ck.ok
                  else "FAILED: this file is not a valid complete movie."))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(rep, f, indent=2)
        print(f"report: {a.json}")


if __name__ == "__main__":
    main()
