#!/usr/bin/env bash
# Run on your Mac: copy the server code to the VM (never secrets, data or virtualenvs).
# Usage: deploy/oracle/push.sh ubuntu@<vm-ip> [ssh-key]
set -euo pipefail
host="${1:?usage: push.sh user@vm-ip [path/to/ssh-key]}"
key="${2:-}"
ssh_opts=(-o StrictHostKeyChecking=accept-new)
[[ -n "$key" ]] && ssh_opts+=(-i "$key")
root="$(cd "$(dirname "$0")/../.." && pwd)"

rsync -az --delete -e "ssh ${ssh_opts[*]}" \
  --exclude '.venv/' --exclude 'secrets/' --exclude 'data/' --exclude '*.db*' --exclude '__pycache__/' \
  --exclude '.pytest_cache/' --exclude '.ruff_cache/' --exclude '.env' \
  "$root/python" "$root/deploy" "$host:~/model-router/"
echo "Code copied to $host:~/model-router. First time: ssh in and run ~/model-router/deploy/oracle/setup.sh"
echo "Later updates: run this again, then on the VM: cd ~/model-router/deploy/oracle && docker compose up -d --build"
