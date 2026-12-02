#!/usr/bin/env bash
# Run ON THE VM (Ubuntu 24.04, Oracle Always Free Ampere A1) after push.sh. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"
umask 077

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

say "Installing Docker (official convenience script) and basic tools"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
  echo "Docker installed. Log out and back in (so your user can run docker), then run this script again."
  exit 0
fi
sudo apt-get update -qq && sudo apt-get install -y -qq ufw unattended-upgrades >/dev/null

say "Firewall: allow SSH only (the app is reached through the Cloudflare Tunnel, never a public port)"
sudo ufw default deny incoming >/dev/null
sudo ufw default allow outgoing >/dev/null
sudo ufw allow OpenSSH >/dev/null
sudo ufw --force enable >/dev/null
sudo dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null

say "Secrets (stored in $(pwd)/secrets, readable only by you)"
mkdir -p secrets data data/backups
if [[ ! -s secrets/openrouter_api_key ]]; then
  read -rsp "OpenRouter API key (input hidden; use a dedicated key with a credit limit): " k; echo
  printf '%s' "$k" > secrets/openrouter_api_key
fi
for name in admin_token master_secret; do
  [[ -s secrets/$name ]] || head -c 32 /dev/urandom | base64 | tr -d '/+=\n' > "secrets/$name"
done
chmod 600 secrets/*

say "Tunnel"
touch .env && chmod 600 .env
if ! grep -q '^TUNNEL_MODE=' .env; then
  echo "A named tunnel gives a stable https URL on your own domain (domain must be on Cloudflare)."
  echo "Without one, a free quick tunnel gives a random https://*.trycloudflare.com URL (changes if it restarts)."
  read -rp "Paste a Cloudflare tunnel token for a named tunnel, or press Enter for a quick tunnel: " token
  if [[ -n "$token" ]]; then
    read -rp "Public hostname you routed to http://localhost:8000 in the dashboard (e.g. router.example.com): " hostname
    { echo "TUNNEL_MODE=named"; echo "TUNNEL_TOKEN=$token"; echo "PUBLIC_URL=https://$hostname"; } >> .env
  else
    { echo "TUNNEL_MODE=quick"; echo "PUBLIC_URL=http://127.0.0.1:8000"; } >> .env
  fi
fi
grep -q '^ROUTER_UID=' .env || { echo "ROUTER_UID=$(id -u)"; echo "ROUTER_GID=$(id -g)"; } >> .env
mode="$(grep '^TUNNEL_MODE=' .env | cut -d= -f2)"

say "Building and starting (first build takes a few minutes on ARM)"
docker compose --profile "$mode" up -d --build

if [[ "$mode" == "quick" ]]; then
  say "Waiting for the quick tunnel URL"
  url=""
  for _ in $(seq 1 30); do
    url="$(docker compose --profile quick logs quick-tunnel 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1 || true)"
    [[ -n "$url" ]] && break
    sleep 2
  done
  if [[ -n "$url" ]]; then
    sed -i "s#^PUBLIC_URL=.*#PUBLIC_URL=$url#" .env
    docker compose up -d router   # restart only the router so the tunnel URL stays the same
  else
    echo "Could not read the tunnel URL yet; check: docker compose --profile quick logs quick-tunnel"
  fi
fi

say "Daily database backup at 03:15 (keeps 14 days)"
( crontab -l 2>/dev/null | grep -v 'model-router/deploy/oracle/backup.sh'; \
  echo "15 3 * * * $(pwd)/backup.sh >/dev/null 2>&1" ) | crontab -

public_url="$(grep '^PUBLIC_URL=' .env | cut -d= -f2)"
say "Done"
cat <<MSG
Server URL:   $public_url
Health check: curl $public_url/health

Next, from your Mac:
  1. Open the admin UI over SSH:  ssh -L 8000:127.0.0.1:8000 $USER@<vm-ip>
     then browse http://127.0.0.1:8000/admin
     Admin token:  cat ~/model-router/deploy/oracle/secrets/admin_token   (on the VM)
  2. Create an API key there, then connect Claude Code:
     claude mcp add --transport http --scope user openrouter $public_url/mcp --header "Authorization: Bearer <KEY>"

Back up secrets/master_secret somewhere safe OFF this VM: without it every API key stops working.
MSG
