#!/bin/sh
# Ежесуточный pg_dump в ./backups (на хосте), хранение BACKUP_KEEP_DAYS дней.
set -u
export PGPASSWORD="$POSTGRES_PASSWORD"
KEEP="${BACKUP_KEEP_DAYS:-14}"
while true; do
  f="/backups/ri_userbot_$(date -u +%Y%m%d_%H%M%S).sql.gz"
  if pg_dump -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner | gzip > "$f.tmp"; then
    mv "$f.tmp" "$f" && echo "backup ok: $f"
  else
    rm -f "$f.tmp"; echo "backup FAILED" >&2
  fi
  find /backups -name 'ri_userbot_*.sql.gz' -mtime +"$KEEP" -delete
  sleep 86400
done
