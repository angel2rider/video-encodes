#!/usr/bin/env python3
"""Render verify-report.json as a GitHub job summary table."""
import json
import os

print("## Download test\n")
if not os.path.exists("verify-report.json"):
    print("_no verify report produced_")
    raise SystemExit(0)
r = json.load(open("verify-report.json"))
print("| field | value |\n|---|---|")
for k in ("file", "size_human", "duration_hms", "video_codec", "width", "height",
          "bitrate_mbps", "sha256", "verified"):
    if k in r:
        print(f"| {k} | `{r[k]}` |")
print("\n### checks\n")
for c in r.get("checks", []):
    print(f"- {'✅' if c['pass'] else '❌'} **{c['check']}** — {c['detail']}")
