#!/bin/sh
# Render mounts the persistent disk owned by root. Fix ownership, then drop privileges: the app never runs as root.
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$(dirname "${DB_PATH:-/data/ndr.db}")"
  chown -R app:app "$(dirname "${DB_PATH:-/data/ndr.db}")"
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
