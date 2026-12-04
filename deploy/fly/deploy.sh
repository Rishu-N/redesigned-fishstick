#!/usr/bin/env bash
# Deploy (or update) the model router on Fly.io. Run from your Mac; safe to re-run for every update.
# Usage: deploy/fly/deploy.sh [--new-key]     (--new-key replaces the stored OpenRouter key)
set -euo pipefail
trap 'echo "✖ Deploy failed at line $LINENO. The server still runs the previous version. Run this again."' ERR
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../.." && pwd)"
umask 077
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

FLY="$(command -v fly || command -v flyctl || true)"
if [[ -z "$FLY" ]]; then
  echo "Install the Fly CLI first:  brew install flyctl   (or: curl -L https://fly.io/install.sh | sh)"
  exit 1
fi
"$FLY" auth whoami >/dev/null 2>&1 || { say "Logging in to Fly"; "$FLY" auth login; }

# ---- app name + region (remembered in deploy/fly/app.env)
if [[ -f "$here/app.env" ]]; then
  # shellcheck disable=SC1091
  source "$here/app.env"
else
  say "First-time setup"
  default_app="model-router-$(openssl rand -hex 3)"
  read -rp "App name (becomes https://<name>.fly.dev) [$default_app]: " APP
  APP="${APP:-$default_app}"
  echo "Region: iad (Virginia) is the cheapest and fits the \$5 credit best. Others cost more, e.g. lhr London,"
  echo "fra Frankfurt, sin Singapore, nrt Tokyo, syd Sydney. Full list: fly platform regions"
  regions="$("$FLY" platform regions)"
  while true; do
    read -rp "Region [iad]: " REGION
    REGION="${REGION:-iad}"
    grep -qw -- "$REGION" <<<"$regions" && [[ "$REGION" =~ ^[a-z]{3}$ ]] && break
    echo "Fly has no region '$REGION'. Try again."
  done
  printf 'APP=%s\nREGION=%s\n' "$APP" "$REGION" > "$here/app.env"
fi

if ! "$FLY" status -a "$APP" >/dev/null 2>&1; then
  say "Creating app $APP"
  "$FLY" apps create "$APP"
fi

sed -e "s/__APP__/$APP/g" -e "s/__REGION__/$REGION/g" "$here/fly.toml.template" > "$root/python/fly.toml"

# ---- volume (1 GB, one machine)
if ! "$FLY" volumes list -a "$APP" 2>/dev/null | grep -q router_data; then
  say "Creating 1 GB volume in $REGION"
  "$FLY" volumes create router_data --size 1 --region "$REGION" -a "$APP" --yes
fi

# ---- secrets (generated once; the admin token and master secret are also kept in deploy/fly/secrets/ for you)
if ! "$FLY" secrets list -a "$APP" 2>/dev/null | grep -q MASTER_SECRET; then
  say "Setting secrets"
  mkdir -p "$here/secrets"
  for name in admin_token master_secret; do
    [[ -s "$here/secrets/$name" ]] || openssl rand -base64 48 | tr -d '/+=\n' | cut -c1-48 > "$here/secrets/$name"
  done
  read -rsp "OpenRouter API key (input hidden; use a dedicated key with a credit limit): " or_key; echo
  # Piped via stdin so no secret appears in process arguments or shell history.
  printf 'OPENROUTER_API_KEY=%s\nADMIN_TOKEN=%s\nMASTER_SECRET=%s\n' \
    "$or_key" "$(cat "$here/secrets/admin_token")" "$(cat "$here/secrets/master_secret")" \
    | "$FLY" secrets import --stage -a "$APP"
  unset or_key
elif [[ "${1:-}" == "--new-key" ]]; then
  read -rsp "New OpenRouter API key (input hidden): " or_key; echo
  [[ "$or_key" == sk-or-* ]] || { echo "That doesn't look like an OpenRouter key (sk-or-...). Nothing changed."; exit 1; }
  printf 'OPENROUTER_API_KEY=%s\n' "$or_key" | "$FLY" secrets import --stage -a "$APP"
  unset or_key
fi

# ---- build on Fly's (free) remote builder and deploy exactly one machine
say "Deploying (remote build, first time takes a few minutes)"
cd "$root/python"
"$FLY" deploy --ha=false --remote-only
"$FLY" scale count 1 --yes -a "$APP" >/dev/null

url="https://$APP.fly.dev"
say "Checking $url/health"
for _ in $(seq 1 20); do
  curl -fsS -m 5 "$url/health" >/dev/null 2>&1 && { healthy=1; echo "Healthy."; break; }
  sleep 3
done
[[ -n "${healthy:-}" ]] || { echo "✖ The server isn't answering. See: fly logs -a $APP"; exit 1; }

say "Done"
cat <<MSG
Server: $url

1. Open the admin UI over Fly's private network (keep this running):
     deploy/fly/admin.sh
   which opens http://localhost:8000/admin
   Admin token: cat "$here/secrets/admin_token"

2. Create an API key there, then connect Claude Code:
     claude mcp add --transport http --scope user openrouter $url/mcp --header "Authorization: Bearer <KEY>"

3. Put deploy/fly/secrets/master_secret in your password manager. Without it every API key stops working.

Updates later: just run deploy/fly/deploy.sh again.
MSG
