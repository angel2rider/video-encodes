#!/usr/bin/env python3
"""Render probe.json / deep.json / extract reports as markdown for the job summary."""
from __future__ import annotations

import json
import pathlib
import sys


def probe_table(path="probe.json"):
    if not pathlib.Path(path).exists():
        return ""
    rows = json.load(open(path))
    out = ["| site | verdict | http | hits | files | hubs | note |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        note = (r.get("error") or r.get("title") or "")[:46].replace("|", "/")
        hubs = ",".join((r.get("search_hubs") or [])[:2])
        out.append(f"| {r['domain']} | {r.get('verdict','?')} | {r.get('status')} | "
                   f"{r.get('search_hits','-')} | {r.get('search_file_links','-')} | {hubs} | {note} |")
    return "\n".join(out)


def deep_table(path="deep.json"):
    if not pathlib.Path(path).exists():
        return ""
    rows = json.load(open(path))
    out = ["| site | verdict | quality | sizes | direct | hub | host |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        pages = r.get("pages") or [{}]
        n = lambda k: sum(len(p.get(k) or []) for p in pages)  # noqa: E731
        out.append(f"| {r['domain']} | {r['verdict']} | {','.join(r.get('qualities', []))} | "
                   f"{','.join(r.get('sizes', []))} | {n('direct')} | {n('hub')} | {n('host')} |")
    return "\n".join(out)


def extract_table(path="extract.json"):
    if not pathlib.Path(path).exists():
        return ""
    rows = json.load(open(path)) if pathlib.Path(path).read_text().strip().startswith("[") else [json.load(open(path))]
    out = ["| site | verdict | files | hubs | result page |", "|---|---|---|---|---|"]
    for r in rows:
        page = (r.get("result_page") or "-")[:60].replace("|", "/")
        out.append(f"| {r.get('site') or r.get('site_url')} | {r.get('verdict')} | "
                   f"{len(r.get('files') or [])} | {len(r.get('hubs') or [])} | {page} |")
    return "\n".join(out)


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    parts = []
    for name, fn in (("probe", probe_table), ("deep", deep_table), ("extract", extract_table)):
        if which in ("all", name):
            t = fn()
            if t:
                parts.append(f"### {name}\n\n{t}")
    print("\n\n".join(parts))
