import logging
import math
import os
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

from fastapi import FastAPI, Depends, HTTPException, Header, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import select, desc, func, asc, case, and_, text

from . import models, schemas
from .auth import verify_ingest_token, require_admin_auth
from .db import engine, get_db
from .attribution import compute_metric_attributions
from .simulation import simulation_manager
from .alerts import evaluate_node_alert_state

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# In production PostgreSQL, schema is managed by Alembic migrations.
# For SQLite dev/tests, auto-create tables unless explicitly disabled.
AUTO_CREATE_TABLES = os.getenv(
    "AUTO_CREATE_TABLES",
    "true" if engine.url.drivername == "sqlite" else "false",
).strip().lower() in {"1", "true", "yes", "on"}
if AUTO_CREATE_TABLES:
    models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="Home Lab Anomaly API")


def _sanitize_validation_errors(obj: Any) -> Any:
    if isinstance(obj, float) and not math.isfinite(obj):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_validation_errors(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_validation_errors(v) for v in obj]
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    return obj


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": _sanitize_validation_errors(exc.errors())},
    )

def _get_cors_origins() -> List[str]:
    raw = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://localhost:5174,http://localhost:5175")
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    return origins or ["http://localhost:5173"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

STALE_THRESHOLD_SECONDS = 120

@app.get("/health")
def health_check(db: Session = Depends(get_db)) -> Dict[str, str]:
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok"}
    except SQLAlchemyError as e:
        logger.error(f"Database healthcheck failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable"
        )

MAX_INGEST_BODY_BYTES = int(os.getenv("MAX_INGEST_BODY_BYTES", "65536"))


async def enforce_ingest_body_limit(request: Request) -> None:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_INGEST_BODY_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Ingestion payload too large.",
                )
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header.",
            )
    body = await request.body()
    if len(body) > MAX_INGEST_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Ingestion payload too large.",
        )


@app.post("/ingest", status_code=status.HTTP_201_CREATED, dependencies=[Depends(enforce_ingest_body_limit)])
def ingest_metrics(
    payload: schemas.MetricPayload,
    db: Session = Depends(get_db),
    x_node_token: Optional[str] = Header(default=None, alias="X-Node-Token"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
):
    verify_ingest_token(
        node_id=payload.node_id,
        x_node_token=x_node_token,
        authorization=authorization,
    )
    try:
        existing_id = db.execute(
            select(models.NodeMetric.id)
            .where(
                models.NodeMetric.node_id == payload.node_id,
                models.NodeMetric.ts == payload.ts,
            )
            .limit(1)
        ).scalar_one_or_none()
        if existing_id is not None:
            return {"status": "duplicate", "deduplicated": True}

        db_metric = models.NodeMetric(**payload.model_dump())
        db.add(db_metric)
        db.commit()
        return {"status": "success", "deduplicated": False}
    except SQLAlchemyError as e:
        db.rollback()
        logger.error(f"Database error during ingestion: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error"
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Unexpected error during ingestion: {e}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payload"
        )

@app.get("/last_seen/{node_id}", response_model=schemas.LastSeenResponse)
def get_last_seen(node_id: str, db: Session = Depends(get_db)):
    try:
        stmt = select(models.NodeMetric.ts).where(models.NodeMetric.node_id == node_id).order_by(desc(models.NodeMetric.ts)).limit(1)
        result = db.execute(stmt).scalar_one_or_none()
        
        if result is None:
            return schemas.LastSeenResponse(
                node_id=node_id,
                last_seen=None,
                online=False
            )
        
        # Determine if online
        now = datetime.now(timezone.utc)
        
        # Ensure result timestamp is aware for proper comparison
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
            
        time_diff = (now - result).total_seconds()
        is_online = time_diff <= STALE_THRESHOLD_SECONDS
        
        return schemas.LastSeenResponse(
            node_id=node_id,
            last_seen=result,
            online=is_online
        )
    except SQLAlchemyError as e:
        logger.error(f"Database error checking last_seen: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error"
        )

@app.get("/api/nodes", response_model=list[schemas.NodeOverview])
def get_nodes(db: Session = Depends(get_db)):
    try:
        stmt = (
            select(
                models.NodeMetric.node_id,
                func.min(models.NodeMetric.ts).label("first_seen"),
                func.max(models.NodeMetric.ts).label("last_seen"),
                func.count(models.NodeMetric.gpu_util_pct).label("gpu_count"),
                func.count(models.NodeMetric.load1).label("load_count"),
                func.count(models.NodeMetric.temp_c).label("temp_count")
            )
            .group_by(models.NodeMetric.node_id)
        )
        results = db.execute(stmt).all()
        
        now = datetime.now(timezone.utc)
        nodes = []
        for row in results:
            last_seen = row.last_seen
            if last_seen and last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            first_seen = row.first_seen
            if first_seen and first_seen.tzinfo is None:
                first_seen = first_seen.replace(tzinfo=timezone.utc)
                
            is_online = False
            if last_seen:
                is_online = (now - last_seen).total_seconds() <= STALE_THRESHOLD_SECONDS
                
            capabilities = schemas.NodeCapabilities(
                has_gpu=row.gpu_count > 0,
                has_load=row.load_count > 0,
                has_temp=row.temp_count > 0
            )

            alert_state = evaluate_node_alert_state(db, row.node_id, latest_metric_ts=last_seen)
            latest_score = alert_state.get("raw_latest_score")
            latest_is_anomalous = alert_state.get("raw_latest_is_anomalous")
            
            nodes.append(schemas.NodeOverview(
                node_id=row.node_id,
                first_seen=first_seen,
                last_seen=last_seen,
                online=is_online,
                capabilities=capabilities,
                latest_score=latest_score,
                latest_is_anomalous=latest_is_anomalous,
                alert_status=alert_state["alert_status"],
                sustained_anomaly=alert_state["sustained_anomaly"],
                streak_count=alert_state["streak_count"],
                score_margin=alert_state.get("score_margin", 0.05),
            ))
        return nodes
    except SQLAlchemyError as e:
        logger.error(f"Database error in /api/nodes: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}", response_model=schemas.NodeOverview)
def get_node(node_id: str, db: Session = Depends(get_db)):
    try:
        stmt = (
            select(
                func.min(models.NodeMetric.ts).label("first_seen"),
                func.max(models.NodeMetric.ts).label("last_seen"),
                func.count(models.NodeMetric.gpu_util_pct).label("gpu_count"),
                func.count(models.NodeMetric.load1).label("load_count"),
                func.count(models.NodeMetric.temp_c).label("temp_count")
            )
            .where(models.NodeMetric.node_id == node_id)
        )
        row = db.execute(stmt).first()
        if not row or row.first_seen is None:
            raise HTTPException(status_code=404, detail="Node not found")
            
        last_seen = row.last_seen
        if last_seen and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        first_seen = row.first_seen
        if first_seen and first_seen.tzinfo is None:
            first_seen = first_seen.replace(tzinfo=timezone.utc)
            
        now = datetime.now(timezone.utc)
        is_online = (now - last_seen).total_seconds() <= STALE_THRESHOLD_SECONDS if last_seen else False
        
        capabilities = schemas.NodeCapabilities(
            has_gpu=row.gpu_count > 0,
            has_load=row.load_count > 0,
            has_temp=row.temp_count > 0
        )

        alert_state = evaluate_node_alert_state(db, node_id, latest_metric_ts=last_seen)
        latest_score = alert_state.get("raw_latest_score")
        latest_is_anomalous = alert_state.get("raw_latest_is_anomalous")

        return schemas.NodeOverview(
            node_id=node_id,
            first_seen=first_seen,
            last_seen=last_seen,
            online=is_online,
            capabilities=capabilities,
            latest_score=latest_score,
            latest_is_anomalous=latest_is_anomalous,
            alert_status=alert_state["alert_status"],
            sustained_anomaly=alert_state["sustained_anomaly"],
            streak_count=alert_state["streak_count"],
            score_margin=alert_state.get("score_margin", 0.05),
        )
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error in /api/nodes/{node_id}: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}/latest", response_model=schemas.MetricRecord)
def get_node_latest(node_id: str, db: Session = Depends(get_db)):
    try:
        stmt = (
            select(models.NodeMetric, models.AnomalyScore.score, models.AnomalyScore.is_anomalous)
            .outerjoin(
                models.AnomalyScore,
                (models.NodeMetric.node_id == models.AnomalyScore.node_id) & (models.NodeMetric.ts == models.AnomalyScore.ts)
            )
            .where(models.NodeMetric.node_id == node_id)
            .order_by(desc(models.NodeMetric.ts))
            .limit(1)
        )
        result = db.execute(stmt).first()
        if result is None:
            raise HTTPException(status_code=404, detail="Node not found")
        metric, score, is_anomalous = result
        record = schemas.MetricRecord.model_validate(metric)
        record.score = score
        record.is_anomalous = is_anomalous
        return record
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}/metrics", response_model=list[schemas.MetricRecord])
def get_node_metrics(
    node_id: str,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    limit: int = Query(default=1000, ge=1, le=10000),
    db: Session = Depends(get_db)
):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")
            
        if not start and not end:
            subq = (
                select(models.NodeMetric.id)
                .where(models.NodeMetric.node_id == node_id)
                .order_by(desc(models.NodeMetric.ts))
                .limit(limit)
                .subquery()
            )
            stmt = (
                select(models.NodeMetric, models.AnomalyScore.score, models.AnomalyScore.is_anomalous)
                .join(subq, models.NodeMetric.id == subq.c.id)
                .outerjoin(
                    models.AnomalyScore,
                    (models.NodeMetric.node_id == models.AnomalyScore.node_id) & (models.NodeMetric.ts == models.AnomalyScore.ts)
                )
                .order_by(asc(models.NodeMetric.ts))
            )
        else:
            stmt = (
                select(models.NodeMetric, models.AnomalyScore.score, models.AnomalyScore.is_anomalous)
                .outerjoin(
                    models.AnomalyScore,
                    (models.NodeMetric.node_id == models.AnomalyScore.node_id) & (models.NodeMetric.ts == models.AnomalyScore.ts)
                )
                .where(models.NodeMetric.node_id == node_id)
            )
            if start:
                stmt = stmt.where(models.NodeMetric.ts >= start)
            if end:
                stmt = stmt.where(models.NodeMetric.ts <= end)
            stmt = stmt.order_by(asc(models.NodeMetric.ts)).limit(limit)
            
        rows = db.execute(stmt).all()
        records = []
        for metric, score, is_anomalous in rows:
            rec = schemas.MetricRecord.model_validate(metric)
            rec.score = score
            rec.is_anomalous = is_anomalous
            records.append(rec)
        return records
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}/scores", response_model=list[schemas.AnomalyScoreRecord])
def get_node_scores(
    node_id: str,
    limit: int = Query(default=100, ge=1, le=1000),
    db: Session = Depends(get_db)
):
    try:
        stmt = (
            select(models.AnomalyScore)
            .where(models.AnomalyScore.node_id == node_id)
            .order_by(desc(models.AnomalyScore.ts))
            .limit(limit)
        )
        scores = db.execute(stmt).scalars().all()
        return list(scores)
    except SQLAlchemyError as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(status_code=500, detail="Database error")

QUALITY_METRIC_FIELDS = (
    "cpu_pct", "mem_pct", "swap_pct",
    "disk_read_bps", "disk_write_bps", "disk_used_pct",
    "net_in_bps", "net_out_bps",
    "load1", "load5", "load15",
    "temp_c", "gpu_util_pct", "gpu_vram_pct",
)

@app.get("/api/nodes/{node_id}/quality", response_model=schemas.DataQuality)
def get_node_quality(
    node_id: str,
    window_hours: int = Query(default=24, ge=1, le=168),
    db: Session = Depends(get_db)
):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")
            
        end_time = datetime.now(timezone.utc)
        start_time = end_time - timedelta(hours=window_hours)

        count_cols = [func.count(models.NodeMetric.id).label("actual_samples")] + [
            func.count(getattr(models.NodeMetric, col)).label(f"{col}_non_null")
            for col in QUALITY_METRIC_FIELDS
        ]
        agg_stmt = select(*count_cols).where(
            models.NodeMetric.node_id == node_id,
            models.NodeMetric.ts >= start_time,
            models.NodeMetric.ts <= end_time,
        )
        agg_row = db.execute(agg_stmt).one()

        actual_samples = int(agg_row.actual_samples or 0)
        expected_samples = int((window_hours * 3600) / 30)
        coverage_pct = min(100.0, (actual_samples / expected_samples * 100.0)) if expected_samples > 0 else 0.0
        missing_samples_pct = max(0.0, 100.0 - coverage_pct)

        largest_gap = 0.0
        gaps_over_60s = 0
        dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"

        if actual_samples > 1:
            if dialect_name == "postgresql":
                gap_row = db.execute(
                    text(
                        """
                        SELECT
                            COALESCE(MAX(gap_seconds), 0.0) AS largest_gap,
                            COALESCE(SUM(CASE WHEN gap_seconds > 60 THEN 1 ELSE 0 END), 0) AS gaps_over_60s
                        FROM (
                            SELECT EXTRACT(EPOCH FROM (ts - LAG(ts) OVER (ORDER BY ts))) AS gap_seconds
                            FROM node_metrics
                            WHERE node_id = :node_id AND ts >= :start_time AND ts <= :end_time
                        ) sub
                        WHERE gap_seconds IS NOT NULL
                        """
                    ),
                    {"node_id": node_id, "start_time": start_time, "end_time": end_time},
                ).one()
                largest_gap = float(gap_row.largest_gap or 0.0)
                gaps_over_60s = int(gap_row.gaps_over_60s or 0)
            else:
                ts_stmt = (
                    select(models.NodeMetric.ts)
                    .where(
                        models.NodeMetric.node_id == node_id,
                        models.NodeMetric.ts >= start_time,
                        models.NodeMetric.ts <= end_time,
                    )
                    .order_by(asc(models.NodeMetric.ts))
                )
                prev_ts = None
                for (ts_val,) in db.execute(ts_stmt):
                    ts = ts_val.replace(tzinfo=timezone.utc) if ts_val.tzinfo is None else ts_val
                    if prev_ts is not None:
                        gap = (ts - prev_ts).total_seconds()
                        if gap > largest_gap:
                            largest_gap = gap
                        if gap > 60:
                            gaps_over_60s += 1
                    prev_ts = ts

        metrics_quality = {}
        for col in QUALITY_METRIC_FIELDS:
            non_null = int(getattr(agg_row, f"{col}_non_null") or 0)
            null_count = max(0, actual_samples - non_null)
            null_pct = (null_count / actual_samples * 100.0) if actual_samples > 0 else 0.0
            metrics_quality[col] = schemas.MetricQuality(null_pct=null_pct)
            
        return schemas.DataQuality(
            node_id=node_id,
            window_hours=window_hours,
            actual_samples=actual_samples,
            expected_samples=expected_samples,
            coverage_pct=coverage_pct,
            missing_samples_pct=missing_samples_pct,
            largest_gap_seconds=largest_gap,
            gaps_over_60s=gaps_over_60s,
            metrics_quality=metrics_quality
        )
        
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}/attributions", response_model=schemas.NodeAttributionResponse)
def get_node_attributions(node_id: str, db: Session = Depends(get_db)):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")

        latest_stmt = (
            select(models.NodeMetric)
            .where(models.NodeMetric.node_id == node_id)
            .order_by(desc(models.NodeMetric.ts))
            .limit(1)
        )
        latest_metric = db.execute(latest_stmt).scalar_one_or_none()
        if latest_metric is None:
            return schemas.NodeAttributionResponse(node_id=node_id, ts=None, attributions=[])

        latest_dict = {
            c.name: getattr(latest_metric, c.name)
            for c in models.NodeMetric.__table__.columns
        }
        
        attributions = compute_metric_attributions(node_id, latest_dict)
        return schemas.NodeAttributionResponse(
            node_id=node_id,
            ts=latest_metric.ts,
            attributions=attributions
        )
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error in get_node_attributions: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/simulation/status", response_model=schemas.SimulationStatusResponse)
def get_simulation_status():
    return simulation_manager.get_status()

@app.post("/api/simulation/start", response_model=schemas.SimulationStatusResponse)
def start_simulation(
    req: schemas.SimulationStartRequest,
    _: None = Depends(require_admin_auth),
):
    try:
        return simulation_manager.start(req.scenario, req.duration_seconds)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/simulation/stop", response_model=schemas.SimulationStatusResponse)
def stop_simulation(_: None = Depends(require_admin_auth)):
    return simulation_manager.stop()

@app.get("/api/simulation/metrics")
def get_simulation_metrics():
    return simulation_manager.get_metrics()

@app.get("/api/nodes/{node_id}/alert", response_model=schemas.NodeAlertState)
def get_node_alert(
    node_id: str,
    threshold: int = Query(default=3, ge=1, le=20),
    score_margin: float = Query(default=0.05, ge=0.0, le=1.0),
    db: Session = Depends(get_db)
):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")
        return evaluate_node_alert_state(db, node_id, threshold=threshold, score_margin=score_margin)
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error in get_node_alert: {e}")
        raise HTTPException(status_code=500, detail="Database error")

def compute_distribution(scores_list: list[float]) -> schemas.ScoreDistribution:
    if not scores_list:
        return schemas.ScoreDistribution()
    s = sorted(scores_list)
    n = len(s)
    def quantile(q: float) -> float:
        idx = int(round(q * (n - 1)))
        return float(s[idx])
    return schemas.ScoreDistribution(
        min=float(s[0]),
        p25=quantile(0.25),
        median=quantile(0.50),
        p75=quantile(0.75),
        p95=quantile(0.95),
        max=float(s[-1]),
    )

@app.get("/api/nodes/{node_id}/shadow/summary", response_model=schemas.ShadowComparisonSummary)
def get_node_shadow_summary(node_id: str, db: Session = Depends(get_db)):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")

        latest_shadow = db.execute(
            select(models.ShadowAnomalyScore)
            .where(models.ShadowAnomalyScore.node_id == node_id)
            .order_by(desc(models.ShadowAnomalyScore.ts))
            .limit(1)
        ).scalar_one_or_none()

        if latest_shadow is None:
            return schemas.ShadowComparisonSummary(
                node_id=node_id,
                candidate_active=False,
                frozen_score_distribution=schemas.ScoreDistribution(),
                candidate_score_distribution=schemas.ScoreDistribution(),
            )

        shadow_meta_agg = db.execute(
            select(
                func.count(models.ShadowAnomalyScore.id).label("total_shadow"),
                func.sum(
                    case((models.ShadowAnomalyScore.scoring_status == "WARMUP", 1), else_=0)
                ).label("total_warmup"),
                func.min(models.ShadowAnomalyScore.ts).label("earliest_ts"),
            ).where(models.ShadowAnomalyScore.node_id == node_id)
        ).one()

        total_shadow = int(shadow_meta_agg.total_shadow or 0)
        total_warmup = int(shadow_meta_agg.total_warmup or 0)
        earliest_shadow_ts = shadow_meta_agg.earliest_ts
        latest_shadow_ts = latest_shadow.ts

        frozen_version = db.execute(
            select(models.AnomalyScore.model_version)
            .where(
                models.AnomalyScore.node_id == node_id,
                models.AnomalyScore.model_version.isnot(None),
            )
            .order_by(desc(models.AnomalyScore.ts))
            .limit(1)
        ).scalar_one_or_none()

        p_anom_expr = models.AnomalyScore.is_anomalous.is_(True)
        c_anom_expr = models.ShadowAnomalyScore.is_anomalous.is_(True)

        joined_where = and_(
            models.AnomalyScore.node_id == node_id,
            models.AnomalyScore.score.isnot(None),
            models.ShadowAnomalyScore.score.isnot(None),
        )

        counts_stmt = (
            select(
                func.count().label("valid_scored_count"),
                func.sum(case((p_anom_expr, 1), else_=0)).label("prod_anom_count"),
                func.sum(case((c_anom_expr, 1), else_=0)).label("cand_anom_count"),
                func.sum(case((and_(c_anom_expr, ~p_anom_expr), 1), else_=0)).label("cand_only"),
                func.sum(case((and_(p_anom_expr, ~c_anom_expr), 1), else_=0)).label("frozen_only"),
                func.sum(case((and_(p_anom_expr, c_anom_expr), 1), else_=0)).label("both_anom"),
                func.sum(case((and_(~p_anom_expr, ~c_anom_expr), 1), else_=0)).label("neither_anom"),
                func.min(models.AnomalyScore.score).label("p_min"),
                func.max(models.AnomalyScore.score).label("p_max"),
                func.min(models.ShadowAnomalyScore.score).label("c_min"),
                func.max(models.ShadowAnomalyScore.score).label("c_max"),
            )
            .select_from(models.AnomalyScore)
            .join(
                models.ShadowAnomalyScore,
                (models.AnomalyScore.node_id == models.ShadowAnomalyScore.node_id)
                & (models.AnomalyScore.ts == models.ShadowAnomalyScore.ts),
            )
            .where(joined_where)
        )
        agg = db.execute(counts_stmt).one()

        valid_scored_count = int(agg.valid_scored_count or 0)
        prod_anom_count = int(agg.prod_anom_count or 0)
        cand_anom_count = int(agg.cand_anom_count or 0)
        cand_only = int(agg.cand_only or 0)
        frozen_only = int(agg.frozen_only or 0)
        both_anom = int(agg.both_anom or 0)
        neither_anom = int(agg.neither_anom or 0)
        concordance_count = both_anom + neither_anom
        disagreement_count = cand_only + frozen_only

        dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
        if valid_scored_count == 0:
            frozen_dist = schemas.ScoreDistribution()
            cand_dist = schemas.ScoreDistribution()
        elif dialect_name == "postgresql":
            pct_row = db.execute(
                text(
                    """
                    SELECT
                        percentile_cont(0.25) WITHIN GROUP (ORDER BY a.score) AS p_p25,
                        percentile_cont(0.50) WITHIN GROUP (ORDER BY a.score) AS p_med,
                        percentile_cont(0.75) WITHIN GROUP (ORDER BY a.score) AS p_p75,
                        percentile_cont(0.95) WITHIN GROUP (ORDER BY a.score) AS p_p95,
                        percentile_cont(0.25) WITHIN GROUP (ORDER BY s.score) AS c_p25,
                        percentile_cont(0.50) WITHIN GROUP (ORDER BY s.score) AS c_med,
                        percentile_cont(0.75) WITHIN GROUP (ORDER BY s.score) AS c_p75,
                        percentile_cont(0.95) WITHIN GROUP (ORDER BY s.score) AS c_p95
                    FROM anomaly_scores a
                    JOIN shadow_anomaly_scores s
                      ON a.node_id = s.node_id AND a.ts = s.ts
                    WHERE a.node_id = :node_id
                      AND a.score IS NOT NULL
                      AND s.score IS NOT NULL
                    """
                ),
                {"node_id": node_id},
            ).one()
            frozen_dist = schemas.ScoreDistribution(
                min=float(agg.p_min),
                p25=float(pct_row.p_p25),
                median=float(pct_row.p_med),
                p75=float(pct_row.p_p75),
                p95=float(pct_row.p_p95),
                max=float(agg.p_max),
            )
            cand_dist = schemas.ScoreDistribution(
                min=float(agg.c_min),
                p25=float(pct_row.c_p25),
                median=float(pct_row.c_med),
                p75=float(pct_row.c_p75),
                p95=float(pct_row.c_p95),
                max=float(agg.c_max),
            )
        else:
            score_pairs = db.execute(
                select(models.AnomalyScore.score, models.ShadowAnomalyScore.score)
                .join(
                    models.ShadowAnomalyScore,
                    (models.AnomalyScore.node_id == models.ShadowAnomalyScore.node_id)
                    & (models.AnomalyScore.ts == models.ShadowAnomalyScore.ts),
                )
                .where(joined_where)
            ).all()
            frozen_dist = compute_distribution([float(p) for p, _ in score_pairs])
            cand_dist = compute_distribution([float(c) for _, c in score_pairs])

        prod_rate = round((prod_anom_count / valid_scored_count * 100.0), 2) if valid_scored_count > 0 else 0.0
        cand_rate = round((cand_anom_count / valid_scored_count * 100.0), 2) if valid_scored_count > 0 else 0.0
        conc_rate = round((concordance_count / valid_scored_count * 100.0), 2) if valid_scored_count > 0 else 0.0
        disag_rate = round((disagreement_count / valid_scored_count * 100.0), 2) if valid_scored_count > 0 else 0.0

        return schemas.ShadowComparisonSummary(
            node_id=node_id,
            candidate_active=True,
            candidate_artifact_id=latest_shadow.artifact_id,
            candidate_version=latest_shadow.model_version,
            frozen_version=frozen_version or "1.0",
            earliest_shadow_ts=earliest_shadow_ts,
            latest_shadow_ts=latest_shadow_ts,
            total_shadow_samples=total_shadow,
            total_scored_samples=valid_scored_count,
            total_warmup_samples=total_warmup,
            production_anomaly_count=prod_anom_count,
            candidate_anomaly_count=cand_anom_count,
            production_anomaly_rate_pct=prod_rate,
            candidate_anomaly_rate_pct=cand_rate,
            concordance_count=concordance_count,
            concordance_rate_pct=conc_rate,
            disagreement_count=disagreement_count,
            disagreement_rate_pct=disag_rate,
            candidate_only_anomalies=cand_only,
            frozen_only_anomalies=frozen_only,
            both_anomalies=both_anom,
            neither_anomalies=neither_anom,
            frozen_score_distribution=frozen_dist,
            candidate_score_distribution=cand_dist,
        )
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error in get_node_shadow_summary: {e}")
        raise HTTPException(status_code=500, detail="Database error")

@app.get("/api/nodes/{node_id}/shadow/scores", response_model=list[schemas.ShadowScoreRecord])
def get_node_shadow_scores(
    node_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db)
):
    try:
        node_exists = db.execute(select(models.NodeMetric.id).where(models.NodeMetric.node_id == node_id).limit(1)).scalar_one_or_none()
        if node_exists is None:
            raise HTTPException(status_code=404, detail="Node not found")

        stmt = (
            select(models.ShadowAnomalyScore)
            .where(models.ShadowAnomalyScore.node_id == node_id)
            .order_by(desc(models.ShadowAnomalyScore.ts))
            .limit(limit)
        )
        return db.execute(stmt).scalars().all()
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error(f"Database error in get_node_shadow_scores: {e}")
        raise HTTPException(status_code=500, detail="Database error")

