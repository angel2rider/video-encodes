#!/usr/bin/env python3
"""
laptop_proxy.py - tiny HTTP CONNECT proxy so a GitHub runner can borrow this
machine's residential IP.

Why: cf_clearance is bound to the IP that solved it (verified: a cookie minted
here returns 403 from a runner's Azure IP). If the runner's traffic exits
through this machine, the cookie minted here is valid for it, so the runner can
download while this laptop only relays bytes.

Usage (no auth, local only):
    python3 scripts/laptop_proxy.py

Expose it to a runner through any tunnel, e.g. Cloudflare Tunnel is free:
    cloudflared tunnel --url http://127.0.0.1:8899
then in the workflow:
    MASS_PROXY=http://<tunnel-host>  (and solve the challenge locally first)

Add --auth user:pass to require proxy authentication (do this whenever the
proxy is reachable from the internet).
"""

from __future__ import annotations

import argparse
import base64
import select
import socket
import sys
import threading

BUFSIZE = 65536


def pipe(a, b):
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 120)
            if not r:
                break
            for s in r:
                data = s.recv(BUFSIZE)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        pass


def read_head(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(BUFSIZE)
        if not chunk:
            return None, b""
        data += chunk
        if len(data) > 65536:
            return None, b""
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def handle(client, addr, auth, quiet):
    client.settimeout(120)
    try:
        head, rest = read_head(client)
        if not head:
            return
        lines = head.decode("latin-1").split("\r\n")
        method, target, _ = (lines[0].split(" ") + ["", ""])[:3]

        if auth:
            ok = False
            for line in lines[1:]:
                if line.lower().startswith("proxy-authorization:"):
                    token = line.split(":", 1)[1].strip()
                    if token.startswith("Basic "):
                        ok = base64.b64decode(token[6:]).decode() == auth
            if not ok:
                client.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                               b"Proxy-Authenticate: Basic realm=\"laptop\"\r\n\r\n")
                return

        if method.upper() != "CONNECT":
            client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return

        host, _, port = target.rpartition(":")
        upstream = socket.create_connection((host or target, int(port or 443)), timeout=30)
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if rest:
            upstream.sendall(rest)
        if not quiet:
            print(f"[proxy] {addr[0]} -> {target}", flush=True)
        pipe(client, upstream)
        upstream.close()
    except Exception as e:  # noqa: BLE001
        if not quiet:
            print(f"[proxy] {addr[0]} error: {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            client.close()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--auth", help="user:pass required from clients")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.host, a.port))
    srv.listen(128)
    print(f"proxy listening on {a.host}:{a.port}"
          + (f" (auth required)" if a.auth else " (NO AUTH - keep it local or tunnel-only)"),
          file=sys.stderr, flush=True)
    while True:
        c, addr = srv.accept()
        threading.Thread(target=handle, args=(c, addr, a.auth, a.quiet), daemon=True).start()


if __name__ == "__main__":
    main()
