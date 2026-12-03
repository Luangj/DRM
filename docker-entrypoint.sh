#!/bin/sh
# Container entrypoint. Volumes (Fly.io, Docker) are often mounted owned by root, so as root we make the
# data folder writable for the app user, then drop privileges before running anything else.
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p "${DATA_DIR:-/data}"
  chown -R dd:dd "${DATA_DIR:-/data}"
  exec setpriv --reuid=dd --regid=dd --init-groups "$@"
fi
exec "$@"
