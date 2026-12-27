#!/bin/bash
# Update the shop from GitHub and restart
set -e
cd /opt/uslub
git pull --ff-only
mkdir -p sites
[ -e sites/_empty.caddy ] || echo '# placeholder' > sites/_empty.caddy
docker compose up -d --build
docker image prune -f >/dev/null
echo "Готово: магазин обновлён."
