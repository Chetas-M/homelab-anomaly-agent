# Pre-Beta Production Readiness Verification Report

**Repository:** `homelab-anomaly-agent` (`TEST-branch`, HEAD `b05c522`, uncommitted hardening working tree)  
**Verification Date:** December 2, 2026  
**Scope:** Full Pre-Beta Production Readiness Gate (Git/Implementation Audit, Live Docker Runtime, PostgreSQL 16 Migrations & Schema Adoption, Live `pg_dump`/Restore Verification, PostgreSQL Native SQL Aggregations, Security & Payload Fuzzing)  
**Production Touch Policy:** Zero Beta SSH/deployments, zero HomeCloud changes, zero commits/pushes, zero secret rotations, zero pre-existing volumes touched or deleted (`homelab-verify` isolated Compose project used and cleaned up independently).

---

## 1. Executive Verdict — **READY FOR BETA DEPLOYMENT (PASS)**

Every locally executable application, security, container runtime, PostgreSQL 16 migration, backup/restore, and SQL aggregation check **PASSED** with zero unresolved defects:

- **Application & Security:** `106/106` pytest tests passed, `0` lint warnings/errors (`oxlint`), clean Vite build (`534ms`), and `17/17` live Uvicorn HTTP security & fuzzing checks passed.
- **Docker Runtime & Compose Stack:** Built all 3 production images (`homelab-verify-anomaly-api` 301 MB, `homelab-verify-anomaly-worker` 992 MB, `homelab-verify-anomaly-cockpit` 75.7 MB), booted the complete 4-service stack against PostgreSQL 16 (`postgres:16-alpine`), verified all 4 container healthchecks reached `healthy`, confirmed port `5432` is NOT exposed on the host, confirmed non-root execution (`appuser`, `workeruser`), verified exact CPU/memory caps (`1,920 MB` total), and verified Nginx SPA serving, security headers, and `/api/` proxying (with `/ingest` blocked on cockpit).
- **PostgreSQL 16 Migrations & Schema Adoption:** Verified `alembic upgrade head` on fresh PostgreSQL 16 and `alembic stamp 20261202_0001` on a pre-populated pre-migration PostgreSQL 16 database (`adopt_verify_test`) with 100% row preservation.
- **PostgreSQL 16 Backup & Restore:** Executed real `deploy/scripts/backup_postgres.sh` and `--test-restore` against live PostgreSQL 16 (`20` telemetry rows, `20` production scores, `20` shadow scores), verified SHA-256 checksum (`OK`), gzip integrity, isolated restore row-count parity, and clean temporary DB drop.
- **PostgreSQL Native Queries & Worker Pool Hygiene:** Ingested 20 telemetry samples via `POST /ingest`, ran `live_inference.run_single_cycle` (`(20, 1, 0)`), confirmed `0` `idle in transaction` connections in `pg_stat_activity`, and verified PostgreSQL-native `LAG()`/`EXTRACT(EPOCH)` (`/quality`) and `percentile_cont` (`/shadow/summary`) endpoints returned `200` with exact computed statistics.

### Defects Found & Remediated During Gate
1. **Nginx Security Header Inheritance (`frontend/nginx.conf`):** Repeated `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, and `Permissions-Policy` inside `location /assets/` and `location /` so `Cache-Control` overrides do not drop server-level security headers.
2. **`NaN` JSON Crash & Payload Bounds (`api/schemas.py`, `api/main.py`, `tests/test_api.py`):** Added `allow_inf_nan=False`, `Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")` on `MetricPayload.node_id`, `_sanitize_validation_errors` handler for `RequestValidationError` (`422`), and `enforce_ingest_body_limit` (`413` > 64 KB, literal `413` for FastAPI `0.110.0` compatibility).
3. **Non-Piped `docker exec -i` Stdin Handling (`deploy/scripts/backup_postgres.sh`):** Removed `-i` from non-piped `docker exec` SQL commands while retaining `-i` on the piped restore stream.

---

## 2. Git & Implementation Audit Results

- `git status -u`: branch `TEST-branch` up to date with `origin/TEST-branch`; pre-existing user modifications (`scripts/live_inference.py`, `tests/test_alerts.py`, `tests/test_shadow_canary.py`) and untracked files (`tests/test_inference_reliability.py`, `docs/*`) preserved intact.
- `docker compose config --quiet`: **exit code 0** (`COMPOSE_BASE_EC=0`).
- `docker compose -f docker-compose.yml -f docker-compose.beta.yml config --quiet`: **exit code 0** (`COMPOSE_BETA_EC=0`).

---

## 3. Docker Runtime Verification (Isolated Project `homelab-verify`)

Executed against Docker Desktop `29.8.0` using `-p homelab-verify` with dedicated override volume `verify_anomaly_postgres_data` and network `verify-anomaly-net` (pre-existing `anomaly_postgres_data`, `homelab-anomaly-agent_anomaly_postgres_data`, and `homecloud-stage-*` containers remained completely untouched).

| Check | Command / Action | Result | Observed Evidence |
| :--- | :--- | :--- | :--- |
| **Image Builds** | `docker compose -p homelab-verify ... build` | **PASS** (exit 0) | `homelab-verify-anomaly-api` (`301MB`), `homelab-verify-anomaly-worker` (`992MB`), `homelab-verify-anomaly-cockpit` (`75.7MB`). |
| **Stack Startup & Healthchecks** | `docker compose -p homelab-verify ... up -d --wait` | **PASS** (exit 0) | `verify-anomaly-postgres` (`healthy`), `verify-anomaly-api` (`healthy`), `verify-anomaly-worker` (`healthy`), `verify-anomaly-cockpit` (`healthy`). |
| **Port Exposure & Isolation** | `docker ps --filter "name=verify-anomaly"` | **PASS** | `verify-anomaly-cockpit`: `127.0.0.1:8085->80/tcp`; `verify-anomaly-api`: `127.0.0.1:8002->8001/tcp`; `verify-anomaly-worker`: none; `verify-anomaly-postgres`: `5432/tcp` internal only (NOT published to host). |
| **Resource Limits & Non-Root Users** | `docker inspect ...` | **PASS** | `postgres`: `MemLimit=536870912` (512M), `NanoCpus=1000000000` (1.0); `api`: `MemLimit=536870912` (512M), `NanoCpus=1000000000` (1.0), `User=appuser`; `worker`: `MemLimit=805306368` (768M), `NanoCpus=1000000000` (1.0), `User=workeruser`; `cockpit`: `MemLimit=134217728` (128M), `NanoCpus=500000000` (0.5). |
| **Nginx SPA, Cache & Security Headers** | `httpx.get("http://127.0.0.1:8085/")` & `/assets/index-DiegOr9p.js` & `/node/beta` | **PASS** | `/` -> `200`, `cache-control: no-cache`; `/assets/index-DiegOr9p.js` -> `200`, `cache-control: max-age=31536000, public, immutable`; both include `x-content-type-options: nosniff`, `x-frame-options: SAMEORIGIN`, `referrer-policy: strict-origin-when-cross-origin`, `permissions-policy: geolocation=(), microphone=(), camera=()`; `/node/beta` -> `200` SPA fallback. |
| **Nginx API Proxy & `/ingest` Exclusion** | `/nginx-health`, `/health`, `/api/nodes`, `POST /ingest` on `8085` | **PASS** | `/nginx-health` -> `200 ok`; `/health` -> `200 {"status": "ok"}`; `/api/nodes` -> `200`; `POST http://127.0.0.1:8085/ingest` -> `405` (not proxied externally). |
| **Isolated Cleanup** | `docker compose -p homelab-verify ... down` + `docker volume rm verify_anomaly_postgres_data` | **PASS** (exit 0) | All `verify-anomaly-*` containers/network/volume removed; `homecloud-stage-*` and pre-existing volumes untouched. |

---

## 4. PostgreSQL 16 Migration & Schema Adoption Verification

| Check | Command | Exit Code | Status | Evidence / Output |
| :--- | :--- | :--- | :--- | :--- |
| **Fresh PostgreSQL 16 Migration** | `docker compose -p homelab-verify ... run --rm --no-deps anomaly-api alembic upgrade head` | `0` | **PASS** | `Context impl PostgresqlImpl.` -> `Running upgrade  -> 20261202_0001, Baseline schema matching existing production PostgreSQL tables.` |
| **Existing-Schema Adoption (PostgreSQL 16)** | Created `adopt_verify_test` with pre-Alembic tables + 1 row each, ran `alembic stamp 20261202_0001` & `alembic current` | `0` | **PASS** | `20261202_0001 (head)`, query output `1,1,1,20261202_0001`, then `DROP DATABASE adopt_verify_test` cleanly. |
| **Offline PostgreSQL DDL & Stamp SQL** | `alembic upgrade head --sql` & `alembic stamp 20261202_0001 --sql` | `0` | **PASS** | Valid PostgreSQL DDL (`BIGSERIAL`, `TIMESTAMP WITH TIME ZONE`, all 3 tables & 3 indexes). |
| **Subsequent Migration Execution (Temp Copy)** | `20261202_0001 -> 20261202_0002 -> 20261202_0001` | `0` | **PASS** | `SUBSEQUENT_MIGRATION_OK` (column added on upgrade and dropped on downgrade). |
| **Automated Migration Tests** | `uv run pytest tests/test_migrations.py -v` | `0` | **PASS** | `2 passed` (included in `106 passed`). |

---

## 5. Live PostgreSQL 16 Backup & Restore Verification

| Check | Command | Exit Code | Status | Evidence / Output |
| :--- | :--- | :--- | :--- | :--- |
| **Live `pg_dump` Backup** | `POSTGRES_CONTAINER=verify-anomaly-postgres bash deploy/scripts/backup_postgres.sh` | `0` | **PASS** | Created `homelab_anomaly_20261202_071617.sql.gz` (`2150` bytes, `duration=1s`, `sha256=3410313fb1397a6a034662561f727d4bba3f4e6541fbf986d2918b27ef37ae0c`) + `.sha256` sidecar. |
| **Live `--test-restore` Verification** | `POSTGRES_CONTAINER=verify-anomaly-postgres bash deploy/scripts/backup_postgres.sh --test-restore` | `0` | **PASS** | `homelab_anomaly_20261202_071617.sql.gz: OK` (SHA-256 + `gzip -t`), restored in `1s` into `restore_verification_test`: `node_metrics=20,anomaly_scores=20,shadow_anomaly_scores=20` matching source DB `20,20,20` identically; `TEMP_DB_EXISTS=''` (dropped cleanly). |
| **Script Guards, Retention & Failure Cleanup** | `verify_backup.sh` (`--invalid-flag`, missing archive, prod overwrite guard, `DAILY_KEEP=7` pruning, failed `pg_dump`) | `0` | **PASS** | `BACKUP_INVALID_FLAG_EC=2`, `BACKUP_MISSING_ARCHIVE_EC=1`, `RESTORE_GUARD_EC=1`, `DAILY_COUNT_AFTER_PRUNE=7`, `MOCK_BACKUP_FAIL_EC=1`, `TMP_LEFTOVERS=0`. |

---

## 6. PostgreSQL 16 Inference, Pool Hygiene & SQL Aggregation Smoke Tests

Executed against the live `verify-anomaly-postgres` + `verify-anomaly-api` + `verify-anomaly-worker` + `verify-anomaly-cockpit` containers:

- **Ingest & Worker Scoring:** Ingested 20 `beta` telemetry rows (with one 90s gap and one null `temp_c`) via `POST http://127.0.0.1:8002/ingest`; ran `run_single_cycle` inside `verify-anomaly-worker` -> `WORKER_CYCLE: (20, 1, 0)` (20 production scores + 20 shadow candidate scores written, 1 warmup).
- **Connection Pool Health (`pg_stat_activity`):** Observed `active|1`, `idle|2`, **`0` `idle in transaction`** connections.
- **Endpoints Proxied Through Nginx (`http://127.0.0.1:8085`):**
  - `GET /api/nodes` -> `200`
  - `GET /api/nodes/beta` -> `200`
  - `GET /api/nodes/beta/latest` -> `200`
  - `GET /api/nodes/beta/metrics?limit=5` -> `200`
  - `GET /api/nodes/beta/quality?window_hours=1` (PostgreSQL `LAG()` + `EXTRACT(EPOCH)`) -> `200`: `actual_samples=20`, `largest_gap_seconds=90.0`, `gaps_over_60s=1`, `temp_null_pct=5.0`, `gpu_null_pct=100.0`.
  - `GET /api/nodes/beta/shadow/summary` (PostgreSQL `percentile_cont` + `SUM(CASE ...)`) -> `200`: `candidate_active=true`, `total_shadow_samples=20`, `total_scored_samples=19`, `total_warmup_samples=1`, `concordance_rate_pct=100.0`, full `frozen_score_distribution` and `candidate_score_distribution` returned.

---

## 7. Security, Payload Fuzzing & Automated Suites

### Live HTTP Security & Payload Suite (`verify_security.py`, exit `0`)
- Missing `X-Node-Token`: `401` | Invalid / cross-node token: `403` | Valid per-node token: `201`
- Duplicate `(node_id, ts)` submission: `201` (`{"status": "duplicate", "deduplicated": true}`), row count = `1`
- Unauthorized `POST /api/simulation/start` / `/stop`: `401` (missing), `403` (bad token) | Valid `X-Admin-Token`: `200`
- Malformed JSON: `422` | `NaN` float JSON: `422` | Wrong field type: `422` | Empty `node_id`: `422` | 100-char `node_id`: `422` | ~100 KB oversized payload: `413`

### Full Test & Build Suites
- `uv run pytest -q`: **106 passed, 0 failed** (`12.51s`, 3 warnings).
- `cd frontend && npm run lint`: **0 warnings, 0 errors** (`oxlint`, 16 files, 116 rules).
- `cd frontend && npm run build`: **Passed** (`tsc -b && vite build`, `534ms`).

---

## 8. Final Beta Deployment Readiness Verdict

**VERDICT: GO — READY FOR BETA DEPLOYMENT**

All previously blocked Docker runtime, container healthcheck, resource-limit, port-isolation, Nginx proxy/header, PostgreSQL 16 Alembic migration/adoption, live `pg_dump`/restore, and PostgreSQL native SQL aggregation checks have been executed and verified passing locally in complete isolation.

Proceed only upon explicit deployment authorization following Section 9 & Section 10 of [PRODUCTION_HARDENING_REPORT.md](file:///d:/Home%20lab%20anomaly%20observablity%20agent/homelab-anomaly-agent/PRODUCTION_HARDENING_REPORT.md) (commit/push `TEST-branch`, update Beta/Gamma/Alpha collector `INGEST_TOKEN` values, build & start `docker-compose.yml` + `docker-compose.beta.yml`, run `alembic stamp 20261202_0001`, enable the backup systemd timers, and configure `observe.chetas.me` in Cloudflare Tunnel + Access).
