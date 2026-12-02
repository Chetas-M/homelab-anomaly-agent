#!/usr/bin/env bash
set -euo pipefail

# Explicit PostgreSQL restore script for disaster recovery or isolated verification.
# Example (isolated test):
#   restore_postgres.sh /mnt/homecloud/backups/anomaly/daily/homelab_anomaly_20261202_031500.sql.gz restore_test_db
# Example (production recovery - stops API & worker first):
#   restore_postgres.sh /mnt/homecloud/backups/anomaly/daily/homelab_anomaly_20261202_031500.sql.gz homelab_anomaly --replace-existing

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <backup_file.sql.gz> [target_db] [--replace-existing]" >&2
  exit 2
fi

BACKUP_FILE="$1"
TARGET_DB="${2:-restore_verification_test}"
REPLACE_EXISTING="${3:-}"

POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-anomaly-postgres}"
PGUSER="${PGUSER:-anomaly_agent}"

if [[ ! -f "${BACKUP_FILE}" ]]; then
  echo "ERROR: Backup file not found: ${BACKUP_FILE}" >&2
  exit 1
fi

if [[ -f "${BACKUP_FILE}.sha256" ]]; then
  echo "Verifying SHA-256 checksum..."
  (cd "$(dirname "${BACKUP_FILE}")" && sha256sum -c "$(basename "${BACKUP_FILE}.sha256")")
fi

echo "Verifying gzip archive integrity..."
gzip -t "${BACKUP_FILE}"

if [[ "${TARGET_DB}" == "homelab_anomaly" && "${REPLACE_EXISTING}" != "--replace-existing" ]]; then
  echo "ERROR: Refusing to overwrite production DB 'homelab_anomaly' without explicit --replace-existing flag." >&2
  exit 1
fi

if [[ "${REPLACE_EXISTING}" == "--replace-existing" ]]; then
  echo "Terminating active connections and recreating '${TARGET_DB}'..."
  docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 -c "
    SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${TARGET_DB}' AND pid <> pg_backend_pid();
  "
  docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${TARGET_DB};"
fi

docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE ${TARGET_DB} OWNER ${PGUSER};"

echo "Restoring '${BACKUP_FILE}' into '${TARGET_DB}'..."
gzip -dc "${BACKUP_FILE}" | docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d "${TARGET_DB}" -v ON_ERROR_STOP=1

echo "Restore completed. Row counts in '${TARGET_DB}':"
docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d "${TARGET_DB}" -v ON_ERROR_STOP=1 -c "
  SELECT 'node_metrics' AS table_name, COUNT(*) AS rows FROM node_metrics
  UNION ALL
  SELECT 'anomaly_scores', COUNT(*) FROM anomaly_scores
  UNION ALL
  SELECT 'shadow_anomaly_scores', COUNT(*) FROM shadow_anomaly_scores;
"
