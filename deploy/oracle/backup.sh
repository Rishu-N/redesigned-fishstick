#!/usr/bin/env bash
# Consistent SQLite backup (online backup API, safe while the server runs). Keeps the newest 14.
set -euo pipefail
cd "$(dirname "$0")"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
docker compose exec -T router python -c "
import sqlite3, sys
src = sqlite3.connect('/data/router.db')
dst = sqlite3.connect(sys.argv[1])
src.backup(dst)
dst.close()
" "/data/backups/router-$stamp.db"
chmod 600 "data/backups/router-$stamp.db"
ls -1t data/backups/router-*.db | tail -n +15 | xargs -r rm --
echo "Backup written: data/backups/router-$stamp.db"
