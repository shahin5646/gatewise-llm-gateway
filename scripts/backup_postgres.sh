#!/usr/bin/env bash
set -euo pipefail

# Encrypted PostgreSQL backup (PII-08). Qdrant is cache-only and excluded.
# Usage:
#   GPG_RECIPIENT="backup@kolponapay.example" ./scripts/backup_postgres.sh

: "${GPG_RECIPIENT:?GPG_RECIPIENT (public key ID or email) is required}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
POSTGRES_SERVICE="${POSTGRES_SERVICE:-postgres}"
POSTGRES_USER="${POSTGRES_USER:-gateway}"
POSTGRES_DB="${POSTGRES_DB:-gateway}"

if ! [[ "$BACKUP_RETENTION_DAYS" =~ ^[0-9]+$ ]] || [ "$BACKUP_RETENTION_DAYS" -lt 1 ]; then
    echo "BACKUP_RETENTION_DAYS must be a positive integer" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
target_file="${BACKUP_DIR}/gatewise_pg_${timestamp}.sql.gz.gpg"
tmp_file="${target_file}.tmp"
trap 'rm -f "$tmp_file"' EXIT

# Stream pg_dump -> gzip -> gpg so no unencrypted dump ever touches disk.
docker compose exec -T "$POSTGRES_SERVICE" \
    pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges \
    | gzip -c \
    | gpg --batch --yes --trust-model always --encrypt \
        --recipient "$GPG_RECIPIENT" --output "$tmp_file"

if [ ! -s "$tmp_file" ]; then
    echo "Backup failed: output file is empty" >&2
    exit 1
fi

mv "$tmp_file" "$target_file"

# Delete old backups only after the new encrypted backup succeeds.
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'gatewise_pg_*.sql.gz.gpg' \
    -mtime "+${BACKUP_RETENTION_DAYS}" -delete

echo "Encrypted backup created: $target_file"
