#!/usr/bin/env bash
# Копирует локальные бэкапы бота на другой диск/сервер.
# Использование:
#   ./offsite-backup.sh /opt/fitbot/data/backups user@backup-host:/backups/fitbot
# Можно поставить в cron: 0 5 * * * /opt/fitbot/deploy/offsite-backup.sh ...
set -euo pipefail

SRC="${1:-/opt/fitbot/data/backups}"
DEST="${2:-}"

if [ -z "$DEST" ]; then
    echo "Использование: $0 <откуда> <куда>" >&2
    exit 2
fi
if [ ! -d "$SRC" ]; then
    echo "Нет каталога с бэкапами: $SRC" >&2
    exit 1
fi

mkdir -p "$DEST" 2>/dev/null || true
rsync -av --delete "$SRC/" "$DEST/"
# Если цель локальная — чистим файлы старше 30 дней.
# Для remote-цели (user@host:/path) ротацию делает принимающая сторона.
case "$DEST" in
    *:*) ;;
    *) find "$DEST" -maxdepth 1 -type f -name '*.db' -mtime +30 -delete 2>/dev/null || true ;;
esac
echo "Бэкапы скопированы: $SRC -> $DEST"
