#!/bin/sh
set -eu

DB_PATH="${DB_PATH:-/data/viral_radar.db}"
BACKUP_DIR="${BACKUP_DIR:-/data/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

mkdir -p "$BACKUP_DIR"
STAMP=$(TZ=Asia/Shanghai date +%Y%m%d_%H%M%S)
SNAP_DATE=$(TZ=Asia/Shanghai date +%Y-%m-%d)
SNAP_TS=$(TZ=Asia/Shanghai date +%Y-%m-%dT%H:%M:%S.000000+08:00)

TMP_BACKUP="$BACKUP_DIR/.viral_radar_${STAMP}.db.tmp"
FINAL_BACKUP="$BACKUP_DIR/viral_radar_${STAMP}.db"
rm -f "$TMP_BACKUP"

# 1. Online consistent hot backup (isolated from any host ~/.sqliterc)
sqlite3 -init /dev/null -batch -bail "$DB_PATH" ".backup '$TMP_BACKUP'"

# 2. PRAGMA integrity_check verification
INTEGRITY=$(sqlite3 -init /dev/null -batch -noheader -list "$TMP_BACKUP" "PRAGMA integrity_check;")
if [ "$INTEGRITY" != "ok" ]; then
    rm -f "$TMP_BACKUP"
    exit 1
fi

# 3. Consolidate backup into a single self-contained file (journal_mode=DELETE) and inject restore sentinel via native json_object()
sqlite3 -init /dev/null -batch -bail "$TMP_BACKUP" \
  "PRAGMA journal_mode=DELETE;
   INSERT OR REPLACE INTO app_settings(key, value_json, updated_at)
   VALUES (
     'backup_restore_guard',
     json_object('snapshot_shanghai_date', '$SNAP_DATE', 'restored_unreconciled', json('true')),
     '$SNAP_TS'
   );" >/dev/null
rm -f "${TMP_BACKUP}-wal" "${TMP_BACKUP}-shm"

GUARD_OK=$(sqlite3 -init /dev/null -batch -noheader -list "$TMP_BACKUP" \
  "SELECT json_extract(value_json, '$.restored_unreconciled') FROM app_settings WHERE key='backup_restore_guard';")
if [ "$GUARD_OK" != "1" ]; then
    rm -f "$TMP_BACKUP" "${TMP_BACKUP}-wal" "${TMP_BACKUP}-shm"
    exit 1
fi

# 4. Atomically publish final backup
mv "$TMP_BACKUP" "$FINAL_BACKUP"

# 5. Second-accurate 14-day retention cleanup (deletes strictly older than RETENTION_DAYS * 86400s)
NOW_EPOCH=$(date +%s)
CUTOFF_EPOCH=$(( NOW_EPOCH - RETENTION_DAYS * 86400 ))
for f in "$BACKUP_DIR"/viral_radar_*.db; do
    [ -f "$f" ] || continue
    [ "$f" = "$FINAL_BACKUP" ] && continue
    MTIME_EPOCH=$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f")
    if [ "$MTIME_EPOCH" -lt "$CUTOFF_EPOCH" ]; then
        rm -f "$f"
    fi
done

echo "$FINAL_BACKUP"
