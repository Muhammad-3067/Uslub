#!/bin/bash
# Daily SQLite backup, keeps the last 7
set -e
cd /opt/uslub
mkdir -p backups
if [ -f data/uslub.db ]; then
  sqlite3 data/uslub.db ".backup backups/uslub-$(date +%F).db" 2>/dev/null || cp data/uslub.db "backups/uslub-$(date +%F).db"
fi
ls -1t backups/uslub-*.db 2>/dev/null | tail -n +8 | xargs -r rm -f
