#!/bin/bash
# Update the shop from GitHub and restart
set -e
cd /opt/uslub
old_caddy=$(sha1sum Caddyfile | cut -d' ' -f1)
git pull --ff-only
mkdir -p sites
[ -e sites/_empty.caddy ] || echo '# placeholder' > sites/_empty.caddy
docker compose up -d --build
# Caddyfile is mounted as a single file: after git replaces it, the running Caddy keeps the old copy, so recreate it
if [ "$old_caddy" != "$(sha1sum Caddyfile | cut -d' ' -f1)" ]; then
  docker compose up -d --force-recreate caddy
fi
docker image prune -f >/dev/null
echo "Готово: магазин обновлён."
