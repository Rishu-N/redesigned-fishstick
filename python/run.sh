#!/usr/bin/env bash
# Local runner: creates secrets on first run, then starts the server on 127.0.0.1:8000.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
mkdir -p secrets data

if [[ ! -s secrets/openrouter_api_key ]]; then
  read -rsp "OpenRouter API key (input hidden): " key; echo
  printf '%s' "$key" > secrets/openrouter_api_key
fi
for name in admin_token master_secret; do
  [[ -s secrets/$name ]] || python3 -c "import secrets;print(secrets.token_urlsafe(32))" > "secrets/$name"
done

[[ -d .venv ]] || { uv venv -q .venv && uv pip install -q --python .venv -e .; }

export OPENROUTER_API_KEY_FILE=secrets/openrouter_api_key
export ADMIN_TOKEN_FILE=secrets/admin_token
export MASTER_SECRET_FILE=secrets/master_secret
echo "Admin UI: http://127.0.0.1:8000/admin  (token is in python/secrets/admin_token)"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --no-server-header
