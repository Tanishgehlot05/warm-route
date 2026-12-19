#!/usr/bin/env bash
# Back up the WarmRoute SQLite database to S3.
#
# Takes a consistent copy with SQLite's online backup API (safe while the app runs,
# WAL included), gzips it and uploads it with server-side encryption. The live -wal
# and -shm files are never uploaded on their own.
#
# Usage: BACKUP_BUCKET=my-bucket scripts/backup.sh [DATA_DIR] [NAME]
#   DATA_DIR defaults to /data/real, NAME (the S3 folder) to the last part of DATA_DIR.
# Needs: python3 and the AWS CLI on the host, and an instance role that may
# s3:PutObject to the bucket. Installed by the CloudFormation user data as a systemd
# timer that runs every 6 hours (infra/systemd/warmroute-backup.*).
set -euo pipefail

DATA_DIR="${1:-/data/real}"
NAME="${2:-$(basename "$DATA_DIR")}"
BUCKET="${BACKUP_BUCKET:?Set BACKUP_BUCKET to the backup bucket name}"
DB="$DATA_DIR/warmroute.db"

if [ ! -f "$DB" ]; then
  echo "No database at $DB; nothing to back up." >&2
  exit 0
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
STAMP="$(date -u +%Y-%m-%dT%H-%M-%SZ)"
COPY="$WORK/warmroute-$STAMP.db"

python3 - "$DB" "$COPY" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if ok != "ok":
    sys.exit(f"integrity check failed: {ok}")
PY

gzip -9 "$COPY"
aws s3 cp "$COPY.gz" "s3://$BUCKET/backups/$NAME/warmroute-$STAMP.db.gz" \
  --sse AES256 --only-show-errors
echo "Backed up $DB to s3://$BUCKET/backups/$NAME/warmroute-$STAMP.db.gz"
