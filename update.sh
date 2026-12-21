#!/bin/bash
# Update the shop from GitHub and restart
set -e
cd /opt/uslub
git pull --ff-only
docker compose up -d --build
docker image prune -f >/dev/null
echo "Готово: магазин обновлён."
