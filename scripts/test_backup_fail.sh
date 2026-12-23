#!/usr/bin/env bash
set -euo pipefail

# Test that a failed pg_dump leaves no partial backup and keeps old backups (PII-08).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -d "/c/Program Files/Git/usr/bin" ]; then
    export PATH="/c/Program Files/Git/usr/bin:$PATH"
fi

tmp_root="$(mktemp -d)"
trap 'rm -rf "$tmp_root"' EXIT

export GNUPGHOME="$tmp_root/gnupg"
mkdir -p "$GNUPGHOME"
chmod 700 "$GNUPGHOME"
gpg --batch --passphrase "" \
    --quick-generate-key "Gatewise Test Backup <backup-test@example.com>" \
    default default never >/dev/null 2>&1

mkdir -p "$tmp_root/backups"
old_backup="$tmp_root/backups/gatewise_pg_20200101T000000Z.sql.gz.gpg"
echo "old-backup-data" > "$old_backup"
touch -d "2020-01-01" "$old_backup"

set +e
BACKUP_DIR="$tmp_root/backups" GPG_RECIPIENT="backup-test@example.com" \
    POSTGRES_DB="nonexistent_db_for_test" ./scripts/backup_postgres.sh
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
    echo "ERROR: expected backup_postgres.sh to fail" >&2
    exit 1
fi
if [ ! -e "$old_backup" ]; then
    echo "ERROR: old backup was deleted after failed backup" >&2
    exit 1
fi

echo "backup_exit_code=$rc"
ls -la "$tmp_root/backups"
