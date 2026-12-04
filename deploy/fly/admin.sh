#!/usr/bin/env bash
# Open the admin page through Fly's private network, and reconnect by itself when the tunnel drops (e.g. after sleep).
# Usage: deploy/fly/admin.sh     (Ctrl-C to stop)
set -uo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck disable=SC1091
source "$here/app.env"
pid=""
trap '[[ -n "$pid" ]] && kill "$pid" 2>/dev/null; exit 0' INT TERM EXIT
url="http://localhost:8000"
opened=""
echo "Admin page: $url/admin   (leave this running; Ctrl-C to stop)"
while true; do
  fly proxy 8000:8000 -a "$APP" >/dev/null 2>&1 &
  pid=$!
  fails=0
  while kill -0 "$pid" 2>/dev/null && (( fails < 3 )); do
    sleep 4
    if curl -fs -m 6 -o /dev/null "$url/health"; then
      fails=0
      [[ -z "$opened" ]] && { opened=1; open "$url/admin" 2>/dev/null || true; }
    else
      fails=$((fails + 1))
    fi
  done
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null
  echo "$(date +%H:%M:%S) Tunnel dropped, reconnecting..."
  sleep 1
done
