#!/usr/bin/env bash
# Validate the Linux/CI path (Chrome under Xvfb -> cf_clearance -> ranged fetch)
# in a throwaway container, before spending GitHub runner minutes on it.
set -euo pipefail
cd "$(dirname "$0")/.."

docker run --rm -v "$PWD":/w -w /w -e CI=1 python:3.12-slim bash -c '
set -e
apt-get update -qq
apt-get install -y -qq chromium xvfb ffmpeg ca-certificates >/dev/null
pip install -q curl_cffi websockets
echo "--- chromium: $(which chromium) ---"
export CHROME_BIN=$(which chromium)
xvfb-run -a -s "-screen 0 1280x1024x24" python3 cfclear.py --force --timeout 180 2>&1 | tail -12 || true
xvfb-run -a python3 a111477.py probe "https://p.111477.xyz/bulk?u=https://a.111477.xyz/movies/Thunderbolts-+%282025%29/Thunderbolts.2025.1080p.BluRay.AV1.DDP.5.1-dAV1nci.mkv" --bytes 64
'
