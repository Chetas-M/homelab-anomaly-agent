#!/usr/bin/env bash
set -euo pipefail

# Automated PostgreSQL backup and isolated restore verification for Home Lab Intelligence.
# Usage:
#   backup_postgres.sh                  # Create compressed backup + checksum + prune retention
#   backup_postgres.sh --test-restore   # Verify latest backup restores cleanly into temp DB
#   backup_postgres.sh --test-restore /path/to/file.sql.gz

POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-anomaly-postgres}"
PGUSER="${PGUSER:-anomaly_agent}"
PGDATABASE="${PGDATABASE:-homelab_anomaly}"
BACKUP_DIR="${BACKUP_DIR:-/mnt/homecloud/backups/anomaly}"
DAILY_DIR="${BACKUP_DIR}/daily"
WEEKLY_DIR="${BACKUP_DIR}/weekly"
LOG_FILE="${LOG_FILE:-/var/log/homelab-backup.log}"
DAILY_KEEP="${DAILY_KEEP:-7}"
WEEKLY_KEEP="${WEEKLY_KEEP:-4}"
TEMP_RESTORE_DB="${TEMP_RESTORE_DB:-restore_verification_test}"

log() {
  local level="$1"
  shift
  local ts
  ts="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"
  local msg="[${ts}] [${level}] $*"
  echo "${msg}"
  if [[ -w "$(dirname "${LOG_FILE}")" ]] || [[ -w "${LOG_FILE}" ]]; then
    echo "${msg}" >> "${LOG_FILE}"
  fi
}

cleanup_restore_db() {
  docker exec "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 \
    -c "DROP DATABASE IF EXISTS ${TEMP_RESTORE_DB};" >/dev/null 2>&1 || true
}

verify_restore() {
  local target_file="$1"
  if [[ ! -f "${target_file}" ]]; then
    log "ERROR" "Backup archive not found: ${target_file}"
    return 1
  fi

  if [[ -f "${target_file}.sha256" ]]; then
    log "INFO" "Verifying SHA-256 checksum for ${target_file}"
    (cd "$(dirname "${target_file}")" && sha256sum -c "$(basename "${target_file}.sha256")")
  fi

  log "INFO" "Testing gzip integrity for ${target_file}"
  gzip -t "${target_file}"

  trap cleanup_restore_db EXIT
  cleanup_restore_db

  log "INFO" "Creating isolated temporary database '${TEMP_RESTORE_DB}'"
  docker exec "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d postgres -v ON_ERROR_STOP=1 \
    -c "CREATE DATABASE ${TEMP_RESTORE_DB} OWNER ${PGUSER};" >/dev/null

  local start_ts end_ts duration
  start_ts="$(date +%s)"
  log "INFO" "Restoring '${target_file}' into '${TEMP_RESTORE_DB}' (ON_ERROR_STOP=1)"
  gzip -dc "${target_file}" | docker exec -i "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d "${TEMP_RESTORE_DB}" -v ON_ERROR_STOP=1 >/dev/null
  end_ts="$(date +%s)"
  duration=$((end_ts - start_ts))

  local counts
  counts="$(docker exec "${POSTGRES_CONTAINER}" psql -U "${PGUSER}" -d "${TEMP_RESTORE_DB}" -At -v ON_ERROR_STOP=1 -c "
    SELECT 'node_metrics=' || (SELECT COUNT(*) FROM node_metrics)
        || ',anomaly_scores=' || (SELECT COUNT(*) FROM anomaly_scores)
        || ',shadow_anomaly_scores=' || (SELECT COUNT(*) FROM shadow_anomaly_scores);
  ")"

  log "INFO" "Restore verification PASSED in ${duration}s (${counts})"
  cleanup_restore_db
  trap - EXIT
}

run_backup() {
  mkdir -p "${DAILY_DIR}" "${WEEKLY_DIR}"

  local stamp tmp_file final_file checksum_file start_ts end_ts duration size_bytes sha
  stamp="$(date -u +'%Y%m%d_%H%M%S')"
  tmp_file="${DAILY_DIR}/.homelab_anomaly_${stamp}.sql.gz.tmp"
  final_file="${DAILY_DIR}/homelab_anomaly_${stamp}.sql.gz"
  checksum_file="${final_file}.sha256"

  start_ts="$(date +%s)"
  log "INFO" "Starting pg_dump backup of database '${PGDATABASE}' from container '${POSTGRES_CONTAINER}'"

  if ! docker exec "${POSTGRES_CONTAINER}" pg_dump -U "${PGUSER}" -d "${PGDATABASE}" --no-owner --no-acl | gzip -c > "${tmp_file}"; then
    rm -f "${tmp_file}"
    log "ERROR" "pg_dump failed for database '${PGDATABASE}'"
    return 1
  fi

  if ! gzip -t "${tmp_file}"; then
    rm -f "${tmp_file}"
    log "ERROR" "gzip integrity verification failed on '${tmp_file}'"
    return 1
  fi

  mv "${tmp_file}" "${final_file}"
  (cd "${DAILY_DIR}" && sha256sum "$(basename "${final_file}")" > "$(basename "${checksum_file}")")

  # Weekly retention snapshot on Sunday (day of week 7)
  if [[ "$(date -u +%u)" == "7" ]]; then
    local weekly_file="${WEEKLY_DIR}/homelab_anomaly_weekly_${stamp}.sql.gz"
    cp "${final_file}" "${weekly_file}"
    (cd "${WEEKLY_DIR}" && sha256sum "$(basename "${weekly_file}")" > "$(basename "${weekly_file}.sha256")")
    log "INFO" "Captured weekly snapshot '${weekly_file}'"
  fi

  # Prune old daily backups (keep newest DAILY_KEEP)
  mapfile -t old_daily < <(ls -1t "${DAILY_DIR}"/homelab_anomaly_*.sql.gz 2>/dev/null | tail -n +"$((DAILY_KEEP + 1))" || true)
  for old in "${old_daily[@]:-}"; do
    [[ -n "${old}" ]] && rm -f "${old}" "${old}.sha256"
  done

  # Prune old weekly backups (keep newest WEEKLY_KEEP)
  mapfile -t old_weekly < <(ls -1t "${WEEKLY_DIR}"/homelab_anomaly_weekly_*.sql.gz 2>/dev/null | tail -n +"$((WEEKLY_KEEP + 1))" || true)
  for old in "${old_weekly[@]:-}"; do
    [[ -n "${old}" ]] && rm -f "${old}" "${old}.sha256"
  done

  end_ts="$(date +%s)"
  duration=$((end_ts - start_ts))
  size_bytes="$(stat -c%s "${final_file}" 2>/dev/null || wc -c < "${final_file}")"
  sha="$(awk '{print $1}' "${checksum_file}")"

  log "INFO" "Backup completed successfully: file=${final_file} size_bytes=${size_bytes} duration=${duration}s sha256=${sha}"
}

case "${1:-}" in
  --test-restore)
    target="${2:-}"
    if [[ -z "${target}" ]]; then
      target="$(ls -1t "${DAILY_DIR}"/homelab_anomaly_*.sql.gz 2>/dev/null | head -n 1 || true)"
    fi
    if [[ -z "${target}" ]]; then
      log "ERROR" "No backup archives found in ${DAILY_DIR} to verify."
      exit 1
    fi
    verify_restore "${target}"
    ;;
  "")
    run_backup
    ;;
  *)
    echo "Usage: $0 [--test-restore [backup_file.sql.gz]]" >&2
    exit 2
    ;;
esac
