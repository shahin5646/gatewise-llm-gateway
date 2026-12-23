#!/usr/bin/env bash
set -euo pipefail

# Test encrypted PostgreSQL backup, retention pruning, and restore (PII-08).
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -d "/c/Program Files/Git/usr/bin" ]; then
    export PATH="/c/Program Files/Git/usr/bin:$PATH"
fi

tmp_root="$(mktemp -d)"
seed_team_id="00000000-0000-4000-8000-000000000099"
seed_req_id="backup-test-req-0001"
cleanup() {
    rm -rf "$tmp_root"
    docker compose exec -T postgres psql -U gateway -d gateway -c \
        "DELETE FROM request_logs WHERE request_id = '${seed_req_id}'; DELETE FROM teams WHERE id = '${seed_team_id}';" >/dev/null 2>&1 || true
    docker compose exec -T postgres psql -U gateway -d postgres \
        -c "DROP DATABASE IF EXISTS gateway_restore_test;" >/dev/null 2>&1 || true
}
trap cleanup EXIT

export GNUPGHOME="$tmp_root/gnupg"
mkdir -p "$GNUPGHOME"
chmod 700 "$GNUPGHOME"
gpg --batch --passphrase "" \
    --quick-generate-key "Gatewise Test Backup <backup-test@example.com>" \
    default default never

# Seed made-up rows so restored tables are non-empty and counts are verifiable.
docker compose exec -T postgres psql -U gateway -d gateway -c \
    "INSERT INTO teams (id, name, budget_limit_bdt, allowed_providers, allowed_models)
     VALUES ('${seed_team_id}', 'backup-test-team', 100.000000, '[\"mock\"]', '[\"mock-model\"]')
     ON CONFLICT (id) DO NOTHING;
     INSERT INTO request_logs (id, request_id, team_id, model, prompt_tokens, completion_tokens, latency_ms, cost_bdt, cache_status, status_code)
     VALUES ('00000000-0000-4000-8000-000000000100', '${seed_req_id}', '${seed_team_id}', 'mock-model', 2, 1, 5, 0.001000, 'miss', 200)
     ON CONFLICT (id) DO NOTHING;" >/dev/null

count_query="SELECT 'teams:' || COUNT(*) || ',budget_periods:' || COUNT(*) FROM (SELECT 1 FROM teams) t, (SELECT 1 FROM budget_periods) b;"
expected_counts="$(docker compose exec -T postgres psql -U gateway -d gateway -At -c \
    "SELECT (SELECT COUNT(*) FROM teams) || ',' || (SELECT COUNT(*) FROM apps) || ',' || (SELECT COUNT(*) FROM api_keys) || ',' || (SELECT COUNT(*) FROM budget_periods) || ',' || (SELECT COUNT(*) FROM budget_reservations) || ',' || (SELECT COUNT(*) FROM request_logs) || ',' || (SELECT COUNT(*) FROM provider_attempts);")"

mkdir -p "$tmp_root/backups"
expired_backup="$tmp_root/backups/gatewise_pg_20200101T000000Z.sql.gz.gpg"
recent_backup="$tmp_root/backups/gatewise_pg_recent.sql.gz.gpg"
echo "expired-backup" > "$expired_backup"
echo "recent-backup" > "$recent_backup"
touch -d "2020-01-01" "$expired_backup"

BACKUP_DIR="$tmp_root/backups" GPG_RECIPIENT="backup-test@example.com" \
    ./scripts/backup_postgres.sh

if [ -e "$expired_backup" ]; then
    echo "ERROR: expired backup was not deleted after successful backup" >&2
    exit 1
fi
if [ ! -e "$recent_backup" ]; then
    echo "ERROR: recent backup was deleted unexpectedly" >&2
    exit 1
fi

new_backup="$(ls -1 "$tmp_root/backups"/gatewise_pg_*.sql.gz.gpg | grep -v recent | head -n 1)"
test -s "$new_backup"

docker compose exec -T postgres psql -U gateway -d postgres \
    -c "DROP DATABASE IF EXISTS gateway_restore_test;"
docker compose exec -T postgres psql -U gateway -d postgres \
    -c "CREATE DATABASE gateway_restore_test;"
gpg --batch --decrypt "$new_backup" \
    | gzip -dc \
    | docker compose exec -T postgres psql -U gateway -d gateway_restore_test >/dev/null

restored_counts="$(docker compose exec -T postgres psql -U gateway -d gateway_restore_test -At -c \
    "SELECT (SELECT COUNT(*) FROM teams) || ',' || (SELECT COUNT(*) FROM apps) || ',' || (SELECT COUNT(*) FROM api_keys) || ',' || (SELECT COUNT(*) FROM budget_periods) || ',' || (SELECT COUNT(*) FROM budget_reservations) || ',' || (SELECT COUNT(*) FROM request_logs) || ',' || (SELECT COUNT(*) FROM provider_attempts);")"

echo "expected_counts(teams,apps,api_keys,budget_periods,budget_reservations,request_logs,provider_attempts)=$expected_counts"
echo "restored_counts(teams,apps,api_keys,budget_periods,budget_reservations,request_logs,provider_attempts)=$restored_counts"

if [ "$expected_counts" != "$restored_counts" ]; then
    echo "ERROR: restored row counts do not match" >&2
    exit 1
fi

echo "RETENTION_OK"
echo "RESTORE_OK"
ls -la "$tmp_root/backups"
