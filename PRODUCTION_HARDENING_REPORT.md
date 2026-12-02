# Production Hardening Report — Home Lab Anomaly / Observability Agent

**Target Milestone:** Full M1 (Reliability & Data Integrity), M2 (Backend Performance & Connection Safety), and M3 (Production Frontend & Deployment Hardening)  
**Audit Baseline Reference:** December 2, 2026 Comprehensive Repository Audit  
**Branch:** `TEST-branch` (uncommitted local working tree; no commits/pushes/Beta deployment performed per task constraints)  
**Report Date:** December 2, 2026  

---

## 1. Executive Summary

This hardening pass prepares the **Home Lab Anomaly / Observability Agent** for safe production deployment on **Beta (`100.126.2.116`)** and external ingress under **`https://observe.chetas.me`** via Cloudflare Tunnel + Cloudflare Access without disturbing the coexisting **HomeCloud (`cloud.chetas.me`)** workload.

All existing working-tree modifications (`scripts/live_inference.py`, `tests/test_alerts.py`, `tests/test_shadow_canary.py`) and untracked verification reports/tests (`tests/test_inference_reliability.py`, `docs/*`) were preserved intact. All code, migration, containerization, and frontend refinements were implemented and verified locally (`105 passed` pytest suite, `0 warnings / 0 errors` oxlint, clean Vite production build, and validated `docker compose config`).

---

## 2. Original vs. Final Architecture

| Dimension | Original Baseline (Pre-Hardening) | Final Hardened Architecture |
| :--- | :--- | :--- |
| **Ingestion Security (`POST /ingest`)** | Unauthenticated; duplicate `(node_id, ts)` retries inserted duplicate rows. | Fail-closed token validation via `X-Node-Token` (`INGEST_NODE_TOKENS` per-node map or `INGEST_API_TOKEN`); idempotent deduplication on `(node_id, ts)`. |
| **Simulation Control** | Unauthenticated `POST /api/simulation/start` and `/stop`. | Protected by `require_admin_auth` (`X-Admin-Token` / Bearer via `SIMULATION_ADMIN_TOKEN`), with inline `sessionStorage`-scoped operator token input in UI. |
| **Edge Collector Durability** | Single in-memory `requests.Session.post`; transient outages dropped samples permanently. | Durable SQLite disk spool (`collector/buffer.py`, 50 MB bounded cap with incremental vacuum & FIFO eviction), chronological replay on recovery, bounded exponential backoff, corruption quarantine, and `X-Node-Token` support. |
| **Schema Management** | Unconditional `Base.metadata.create_all()` at API import time. | Version-controlled Alembic migrations (`alembic/` + baseline `20261202_0001`), non-destructive `alembic stamp` adoption path for Beta, and `AUTO_CREATE_TABLES=false` default on PostgreSQL. |
| **Backup & Recovery** | No automated PostgreSQL backup scripts or timers. | Automated `deploy/scripts/backup_postgres.sh` (daily gzip `pg_dump`, SHA-256 verification, 7-daily / 4-weekly retention) + `--test-restore` isolated DB verification + `deploy/scripts/restore_postgres.sh` + systemd timers. |
| **SQL & API Performance** | `/shadow/summary` loaded 98k+ ORM pairs into Python; `/quality` loaded up to 20k ORM rows; `/api/nodes` ran redundant queries. | SQL aggregation (`COUNT`, `SUM(CASE ...)`, PostgreSQL `percentile_cont` and `LAG()` window functions; scalar column queries on SQLite fallback); single-pass alert + score lookup in `/api/nodes`. |
| **DB Connection Lifecycle** | `api/db.py` lacked `pool_pre_ping`/`pool_recycle`; `live_inference.py` held a `Session` connection open during `engine.connect()` `pd.read_sql`. | `pool_pre_ping=True`, `pool_recycle=1800`, explicit pool bounds; `live_inference.py` releases watermark `Session` before `pd.read_sql` and runs ML CPU scoring with 0 DB connections held. |
| **Frontend Delivery** | Vite dev server only; `frontend/.env` private Tailscale URL risk; missing `Dockerfile`/`nginx.conf`/`.dockerignore`. | Multi-stage `frontend/Dockerfile` (`node:22-alpine` -> `nginx:1.27-alpine`), `frontend/nginx.conf` (`/api/` + `/health` proxy, `/ingest` unexposed externally, SPA fallback, gzip, security headers), `VITE_API_BASE_URL=""` same-origin fix, `.dockerignore` files. |
| **Compose & Host Protection** | API bound `0.0.0.0:8002`, no API healthcheck, no resource limits, no cockpit container. | `anomaly-cockpit` added; `anomaly-api` bound to `127.0.0.1:8002` (+ explicit Tailscale IP via `docker-compose.beta.yml`); port `5432` strictly internal; non-root containers; `mem_limit` & `cpus` caps protecting HomeCloud. |

---

## 3. Completed Tasks Checklist

### M1 — Reliability and Data Integrity
- [x] **Task 1.1 (Preserved & Refined):** Preserved connection-pool leak fix and healthcheck hardening in `scripts/live_inference.py`; eliminated remaining double connection checkout during `process_node` and added `INFERENCE_BATCH_SIZE >= 20` guard.
- [x] **Task 1.3 — Collector SQLite Disk Spooling:** Implemented `TelemetrySpoolBuffer` in `collector/buffer.py` and integrated it with bounded exponential backoff, signal handling, and `X-Node-Token` support in `collector/agent.py`.
- [x] **Task 1.4 — Authentication & Idempotency:** Implemented `api/auth.py` (`verify_ingest_token`, `require_admin_auth`), wired to `POST /ingest`, `POST /api/simulation/start`, and `POST /api/simulation/stop` in `api/main.py` alongside `(node_id, ts)` deduplication.
- [x] **Task 1.5 — Alembic Migrations:** Initialized `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`, and baseline revision `alembic/versions/20261202_0001_baseline_schema.py` matching existing production tables and indexes.
- [x] **Task 1.6 — Automated PostgreSQL Backups:** Created `deploy/scripts/backup_postgres.sh` (with `--test-restore`), `deploy/scripts/restore_postgres.sh`, and systemd service/timer units in `deploy/monitoring/`.

### M2 — Backend Performance and Reliability
- [x] **SQL Optimization:** Rewrote `/api/nodes/{node_id}/shadow/summary`, `/api/nodes/{node_id}/quality`, `/api/nodes`, `/api/nodes/{node_id}`, and `/api/nodes/{node_id}/metrics` (`join(subq)`) to eliminate full-table ORM loading.
- [x] **Connection Management:** Added `pool_pre_ping=True`, `pool_recycle=1800`, and configurable pool caps in `api/db.py` and `scripts/live_inference.py`.
- [x] **API Reliability:** Added `SELECT 1` DB check in `GET /health` (`503` on failure), configurable `CORS_ORIGINS`, and `ge=1` query bounds.

### M3 — Production Frontend and Deployment
- [x] **Frontend Containerization:** Created `frontend/Dockerfile`, `frontend/nginx.conf`, `.dockerignore`, and `frontend/.dockerignore`; fixed `VITE_API_BASE_URL ?? ''` in `frontend/src/services/api.ts`.
- [x] **Docker Compose Hardening:** Added `anomaly-cockpit`, API/worker/cockpit healthchecks, non-root users in `deploy/Dockerfile` and `deploy/Dockerfile.worker`, `mem_limit`/`cpus` resource limits, loopback-only default binds, and `docker-compose.beta.yml` for Tailscale binding.
- [x] **Frontend Refinements:** Consistent `score_margin` thresholds on `NodeDetail.tsx` chart and score card, null-safe simulation telemetry & inline error banner + admin token field on `FleetOverview.tsx`, dynamic KPI subtitles, `NodeAlertState` type alignment, `formatBytesPerSec` clamp, mobile-responsive `NodeDetail` chart grid, `DataQuality` window selector, dead CSS removal (`App.css`), `0` `oxlint` warnings, and route/ECharts code splitting (`vite.config.ts`, `App.tsx`).

---

## 4. Exact Files Added or Modified

### Added Files
- `api/auth.py`
- `collector/buffer.py`
- `alembic.ini`
- `alembic/env.py`
- `alembic/script.py.mako`
- `alembic/versions/20261202_0001_baseline_schema.py`
- `deploy/scripts/backup_postgres.sh`
- `deploy/scripts/restore_postgres.sh`
- `deploy/monitoring/homelab-backup.service`
- `deploy/monitoring/homelab-backup.timer`
- `deploy/monitoring/homelab-restore-verify.service`
- `deploy/monitoring/homelab-restore-verify.timer`
- `frontend/Dockerfile`
- `frontend/nginx.conf`
- `frontend/.dockerignore`
- `.dockerignore`
- `.gitattributes`
- `docker-compose.beta.yml`
- `tests/test_migrations.py`
- `PRODUCTION_HARDENING_REPORT.md`

### Modified Files
- `api/db.py`
- `api/alerts.py`
- `api/main.py`
- `collector/agent.py`
- `scripts/live_inference.py` *(preserves prior Task 1.1 changes and adds non-overlapping DB checkout + batch size guard)*
- `requirements.txt`
- `docker-compose.yml`
- `deploy/Dockerfile`
- `deploy/Dockerfile.worker`
- `deploy/homelab-server.service`
- `deploy/homelab-collector.service`
- `deploy/homelab-server.env.example`
- `deploy/homelab-collector.env.example`
- `.env.example`
- `readme.md`
- `frontend/index.html`
- `frontend/vite.config.ts`
- `frontend/src/App.tsx`
- `frontend/src/App.css`
- `frontend/src/types/index.ts`
- `frontend/src/utils/formatters.ts`
- `frontend/src/services/api.ts`
- `frontend/src/hooks/useApi.ts`
- `frontend/src/hooks/usePolling.ts`
- `frontend/src/pages/FleetOverview.tsx`
- `frontend/src/pages/NodeDetail.tsx`
- `frontend/src/pages/DataQuality.tsx`
- `tests/test_api.py`
- `tests/test_attribution.py`
- `tests/test_collector.py`
- `tests/test_simulation.py`

*(Preserved untouched from pre-existing working tree: `tests/test_alerts.py`, `tests/test_shadow_canary.py`, `tests/test_inference_reliability.py`, `docs/*`.)*

---

## 5. Verification Results (Actual Executed Commands)

| Check | Command | Result | Notes |
| :--- | :--- | :--- | :--- |
| **Backend & ML Suite** | `uv run pytest -v` | **105 passed, 0 failed** (19.59s) | Covers auth (`401`/`403`/`503`), per-node token verification, duplicate ingest deduplication, SQLite spool recovery/replay/corruption/eviction, Alembic upgrade/downgrade + PostgreSQL `--sql`, SQL aggregation for `/quality` and `/shadow/summary`, connection pool reliability, and all existing ML/EDA/API tests. |
| **Frontend Lint** | `cd frontend && npm run lint` | **0 warnings, 0 errors** | 16 files checked with 116 `oxlint` rules in 37ms. |
| **Frontend Typecheck & Build** | `cd frontend && npm run build` (`tsc -b && vite build`) | **Passed** (611ms) | Split chunks: `index` 3.43 kB, `DataQuality` 6.43 kB, `FleetOverview` 21.43 kB, `NodeDetail` 24.64 kB, `vendor-ui` 79.70 kB, `vendor-react` 249.72 kB, `vendor-echarts` 1,142.62 kB (379.60 kB gzip). |
| **Compose Config** | `docker compose config --quiet` and `docker compose -f docker-compose.yml -f docker-compose.beta.yml config --quiet` | **Passed** (exit 0) | Validated both base loopback and Beta Tailscale overlay definitions. |
| **Backup/Restore Script Syntax** | `"C:\Program Files\Git\bin\bash.exe" -n deploy/scripts/backup_postgres.sh` & `restore_postgres.sh` | **Passed** (exit 0) | Syntax validated cleanly; `.gitattributes` enforces LF endings. |
| **Docker Image Builds & Live PG Restore** | `docker info --format "{{.ServerVersion}}"` | **Not run locally (Blocked)** | Local Windows Docker Desktop service (`com.docker.service`) is `Stopped` and no local PostgreSQL daemon is running. Live image builds, container healthcheck probes, and live PostgreSQL `pg_dump --test-restore` must be executed on Beta (or once Docker Desktop is started) per the procedure below. |

---

## 6. Security Improvements

1. **Fail-Closed Ingestion & Admin Auth:** Unconfigured or missing tokens return `503`/`401`, invalid or node-mismatched tokens return `403`, and token comparison uses constant-time `hmac.compare_digest`.
2. **Minimal Public Attack Surface:** Nginx in `anomaly-cockpit` proxies **only** `/api/` and `/health` — `/ingest` is never exposed through `observe.chetas.me`.
3. **Zero Baked Secrets:** `frontend/.dockerignore` excludes `frontend/.env`, and `frontend/Dockerfile` forces `VITE_API_BASE_URL=""` at build time.
4. **Network Isolation:** PostgreSQL port `5432` remains internal to `anomaly-net`. Host bindings default to `127.0.0.1` and only add `100.126.2.116` (Tailscale) via `docker-compose.beta.yml`.
5. **Non-Root Containers & Security Headers:** `anomaly-api` and `anomaly-worker` run as non-root UIDs (`appuser`, `workeruser`), and Nginx sets `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, and `Permissions-Policy`.

---

## 7. Resource Consumption Considerations (Beta Host: 7.6 GB RAM)

| Service | Memory Limit | CPU Limit | Coexistence Impact |
| :--- | :--- | :--- | :--- |
| `anomaly-postgres` | `512m` | `1.0` | Internal network only; SQL aggregations avoid large client transfers. |
| `anomaly-api` | `512m` | `1.0` | Lean image (no `pandas`/`scikit-learn`/`numpy`); `DB_POOL_SIZE=5`, `max_overflow=10`. |
| `anomaly-worker` | `768m` | `1.0` | `DB_POOL_SIZE=3`, `max_overflow=5`; single non-overlapping connection checkout per query. |
| `anomaly-cockpit` | `128m` | `0.5` | Lightweight `nginx:1.27-alpine` static SPA + reverse proxy. |
| **Anomaly Stack Total Cap** | **1,920 MB (~1.88 GB)** | **3.5** | Leaves **>5.1 GB RAM** free alongside HomeCloud (`homecloud-api` 512M + `homecloud-ui` 64M). |

---

## 8. Outstanding Risks & Notes

1. **Collector Token Rollout Order:** Enabling `REQUIRE_INGEST_AUTH=true` on `anomaly-api` before updating `INGEST_TOKEN` on Beta and Gamma collectors will cause `401`/`403` rejections. During that window, the new SQLite disk spool (`collector/buffer.py`) buffers samples locally — update Beta & Gamma collector `.env` files **first** (or temporarily set `REQUIRE_INGEST_AUTH=false` during rollout, then flip to `true`).
2. **PostgreSQL Native Queries Untested Live Locally:** PostgreSQL-specific `percentile_cont` and `EXTRACT(EPOCH FROM ...)` SQL branches in `api/main.py` were syntactically audited and offline-DDL checked, while automated integration tests ran against SQLite. Run the post-deploy smoke checks on Beta immediately after rollout.
3. **Uncommitted Local State:** All changes remain uncommitted on `TEST-branch` per task instructions until authorized for commit/push.
4. **Deprecated `pynvml` Warning:** `collector/agent.py` still imports `pynvml` (matching `requirements.txt`); replacing it with `nvidia-ml-py` can be scheduled cleanly in a minor collector update.

---

## 9. Exact Deployment Procedure for Beta (`100.126.2.116`)

Execute these steps only when authorized to deploy:

### Step 1: Pre-Deploy Backup & Repo Sync on Beta
```bash
ssh chetas@100.126.2.116
cd /home/chetas/homelab-anomaly-agent

# 1. Take an immediate pre-deploy backup using existing container
docker exec -i anomaly-postgres pg_dump -U anomaly_agent -d homelab_anomaly --no-owner --no-acl | gzip -c > /mnt/homecloud/backups/anomaly/pre_hardening_$(date -u +%Y%m%d_%H%M%S).sql.gz

# 2. Review any local Beta edits before pulling hardened TEST-branch
git status && git diff
git pull origin TEST-branch
```

### Step 2: Configure Environment Secrets on Beta (and Gamma / Alpha)
1. Populate `/home/chetas/homelab-anomaly-agent/.env` on Beta based on `.env.example` / `deploy/homelab-server.env.example`:
   - `POSTGRES_PASSWORD=<existing-db-password>` *(preserve existing password!)*
   - `TAILSCALE_IP=100.126.2.116`
   - `REQUIRE_INGEST_AUTH=true`
   - `INGEST_NODE_TOKENS=alpha-win:<alpha_tok>,beta:<beta_tok>,gamma:<gamma_tok>`
   - `REQUIRE_ADMIN_AUTH=true`
   - `SIMULATION_ADMIN_TOKEN=<strong_admin_token>`
   - `CORS_ORIGINS=https://observe.chetas.me,http://127.0.0.1:8085`
2. Update collector `.env` files on Beta (`deploy/homelab-collector.env`), Gamma (`deploy/homelab-collector.env`), and Alpha (`.env`) with matching `INGEST_TOKEN=<node_tok>` and `SPOOL_DB_PATH`, then restart collectors:
   ```bash
   sudo cp deploy/homelab-collector.service /etc/systemd/system/homelab-collector.service
   sudo systemctl daemon-reload && sudo systemctl restart homelab-collector.service
   ```

### Step 3: Build & Start Hardened Stack + Stamp Alembic Baseline
```bash
cd /home/chetas/homelab-anomaly-agent

# Build new images without restarting Postgres unnecessarily
docker compose -f docker-compose.yml -f docker-compose.beta.yml build anomaly-api anomaly-worker anomaly-cockpit

# Recreate API, Worker, and Cockpit
docker compose -f docker-compose.yml -f docker-compose.beta.yml up -d --no-deps anomaly-api anomaly-worker anomaly-cockpit

# Non-destructively adopt existing Beta PostgreSQL schema into Alembic
docker compose exec anomaly-api alembic stamp 20261202_0001
docker compose exec anomaly-api alembic current
```

### Step 4: Enable Automated Daily Backups & Weekly Restore Verification
```bash
sudo mkdir -p /mnt/homecloud/backups/anomaly/daily /mnt/homecloud/backups/anomaly/weekly
sudo cp deploy/monitoring/homelab-backup.* /etc/systemd/system/
sudo cp deploy/monitoring/homelab-restore-verify.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homelab-backup.timer homelab-restore-verify.timer

# Run an immediate backup + isolated restore verification
sudo bash /home/chetas/homelab-anomaly-agent/deploy/scripts/backup_postgres.sh
sudo bash /home/chetas/homelab-anomaly-agent/deploy/scripts/backup_postgres.sh --test-restore
```

### Step 5: Post-Deploy Verification on Beta
```bash
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
curl -fsS http://127.0.0.1:8085/nginx-health
curl -fsS http://127.0.0.1:8085/health
curl -fsS http://127.0.0.1:8085/api/nodes | head -c 500
curl -fsS "http://127.0.0.1:8085/api/nodes/beta/quality?window_hours=24" | head -c 400
curl -fsS "http://127.0.0.1:8085/api/nodes/beta/shadow/summary" | head -c 400
# Confirm HomeCloud remains completely unaffected:
docker ps --filter "name=homecloud"
```

---

## 10. Cloudflare Tunnel & Zero Trust Integration (`observe.chetas.me`)

Because `homecloud-tunnel` runs in its own isolated Compose stack (`homecloud_internal` / `homecloud_external`), route `observe.chetas.me` safely without modifying HomeCloud application containers:

1. **Tunnel Origin Target (Zero HomeCloud Network Coupling):**
   - In the Cloudflare Zero Trust Dashboard (**Networks -> Tunnels -> Published application routes**), add a public hostname:
     - **Subdomain:** `observe` | **Domain:** `chetas.me`
     - **Service Type:** `HTTP`
     - **URL:** `http://100.126.2.116:8085` *(or host-gateway / `http://host.docker.internal:8085` if `extra_hosts` is configured on `cloudflared`; never expose port 80/443 on `0.0.0.0`)*
2. **Cloudflare Access Policy (Zero Trust Gate):**
   - Create an Access Application for `https://observe.chetas.me`.
   - Attach an **Allow** policy restricted to your authorized identity (Email One-Time Pin or Google Workspace OAuth).
   - Enable **HTTP Only** and **Secure** session cookies.
3. **Verification After Tunnel Activation:**
   - Unauthenticated `curl -I https://observe.chetas.me` must redirect (`302`) to `<team>.cloudflareaccess.com` login.
   - Authenticated browser session loads the cockpit cleanly with zero mixed-content console errors and zero `0.0.0.0` host port exposure.
