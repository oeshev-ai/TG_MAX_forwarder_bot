#!/bin/sh
set -e
mkdir -p /app/data
# A missing host ./data is created by Docker as root:root 0755. The app user
# cannot fix that, and a non-root deploy user cannot chown it on the host.
if ! chown -R app:app /app/data; then
  echo "warning: could not chown /app/data to app; the bot will keep data in memory" >&2
fi
exec setpriv --reuid=app --regid=app --init-groups --inh-caps=-all "$@"
