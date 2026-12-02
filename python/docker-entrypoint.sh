#!/bin/sh
# If started as root (e.g. on Fly.io, whose volumes are mounted root-owned), make the data directory writable for
# the unprivileged `router` user, then drop root for good. If started as a normal user (Oracle compose), just run.
set -eu
data_dir="$(dirname "${DATABASE_PATH:-/data/router.db}")"
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$data_dir"
  chown -R router:router "$data_dir"
  chmod 700 "$data_dir"
  exec setpriv --reuid=router --regid=router --init-groups --inh-caps=-all "$@"
fi
exec "$@"
