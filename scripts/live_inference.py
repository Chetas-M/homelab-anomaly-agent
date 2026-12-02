import os
import sys
import time
import json
import logging
import joblib
import pandas as pd
import numpy as np
import signal
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine, select, func, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

# Add parent to path to import local modules
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from api.models import Base, NodeMetric, AnomalyScore, ShadowAnomalyScore
from analysis.features import extract_features

# Configure logging
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("live_inference")

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///prod_telemetry.db")
MODEL_DIR = os.environ.get("MODEL_DIR", "models")
CANDIDATE_MODEL_DIR = os.environ.get("CANDIDATE_MODEL_DIR", os.path.join(MODEL_DIR, "candidates"))
INFERENCE_POLL_INTERVAL = int(os.environ.get("INFERENCE_POLL_INTERVAL", "30"))
INFERENCE_BATCH_SIZE = max(20, int(os.environ.get("INFERENCE_BATCH_SIZE", "1000")))
SCORE_MARGIN_OF_ERROR = float(os.environ.get("SCORE_MARGIN_OF_ERROR", "0.05"))
HEALTHCHECK_FILE = os.environ.get("HEALTHCHECK_FILE", "/tmp/worker_health")

def touch_health(path=None):
    """Touch the healthcheck file to indicate successful inference processing."""
    target_path = path or HEALTHCHECK_FILE
    try:
        dir_name = os.path.dirname(os.path.abspath(target_path))
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(target_path, "w") as f:
            f.write(str(time.time()))
    except Exception as e:
        logger.warning(f"Failed to touch health file {target_path}: {e}")

def setup_database():
    engine_kwargs = {
        "pool_pre_ping": True,
    }
    if not DATABASE_URL.startswith("sqlite"):
        engine_kwargs["pool_recycle"] = int(os.environ.get("DB_POOL_RECYCLE", "1800"))
        engine_kwargs["pool_size"] = int(os.environ.get("DB_POOL_SIZE", "3"))
        engine_kwargs["max_overflow"] = int(os.environ.get("DB_MAX_OVERFLOW", "5"))
        engine_kwargs["pool_timeout"] = int(os.environ.get("DB_POOL_TIMEOUT", "30"))

    engine = create_engine(DATABASE_URL, **engine_kwargs)
    auto_create = os.environ.get(
        "AUTO_CREATE_TABLES",
        "true" if DATABASE_URL.startswith("sqlite") else "false",
    ).strip().lower() in {"1", "true", "yes", "on"}

    max_retries = 5
    for attempt in range(max_retries):
        try:
            if auto_create:
                Base.metadata.create_all(engine)
            else:
                with engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
            return engine
        except OperationalError as e:
            if attempt == max_retries - 1:
                logger.error("Failed to connect to database after multiple retries.")
                raise e
            sleep_time = 2 ** attempt
            logger.warning(f"Database connection failed, retrying in {sleep_time}s...")
            time.sleep(sleep_time)

def load_models():
    """Load production model artifacts."""
    models = {}
    configs = {}
    metadata = {}
    
    manifest_path = os.path.join(MODEL_DIR, "model_manifest.json")
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, "r") as f:
                manifest = json.load(f)
                expected_nodes = list(manifest.get("nodes", {}).keys())
        except Exception as e:
            logger.error(f"Failed to load manifest: {e}")
            expected_nodes = ["alpha", "beta", "gamma"]
    else:
        expected_nodes = ["alpha", "beta", "gamma"]
        
    import sklearn
    current_sklearn = sklearn.__version__

    for node in expected_nodes:
        node_dir = os.path.join(MODEL_DIR, node)
        if not os.path.exists(node_dir):
            logger.warning(f"Model directory for {node} not found at {node_dir}. Skipping.")
            continue
            
        try:
            iso_forest = joblib.load(os.path.join(node_dir, "isolation_forest.joblib"))
            with open(os.path.join(node_dir, "feature_config.json"), "r") as f:
                config = json.load(f)
            with open(os.path.join(node_dir, "metadata.json"), "r") as f:
                meta = json.load(f)
                
            if meta.get("sklearn_version") and meta["sklearn_version"] != current_sklearn:
                logger.warning(f"sklearn version mismatch for {node}: model uses {meta['sklearn_version']}, environment uses {current_sklearn}")
                
            models[node] = iso_forest
            configs[node] = config
            metadata[node] = meta
            logger.info(f"Successfully loaded production model for node {node}.")
        except Exception as e:
            logger.error(f"Failed to load model for {node}: {e}")

    return models, configs, metadata

def load_candidate_models():
    """Load isolated shadow candidate models if available."""
    cand_models = {}
    cand_configs = {}
    cand_metadata = {}
    
    for node in ["alpha", "beta", "gamma"]:
        cand_node_dir = os.path.join(CANDIDATE_MODEL_DIR, node)
        cand_model_path = os.path.join(cand_node_dir, "isolation_forest.joblib")
        if os.path.exists(cand_model_path):
            try:
                c_model = joblib.load(cand_model_path)
                with open(os.path.join(cand_node_dir, "feature_config.json"), "r") as f:
                    c_config = json.load(f)
                with open(os.path.join(cand_node_dir, "metadata.json"), "r") as f:
                    c_meta = json.load(f)
                cand_models[node] = c_model
                cand_configs[node] = c_config
                cand_metadata[node] = c_meta
                logger.info(f"Successfully loaded shadow candidate model for node {node} (Artifact: {c_meta.get('artifact_id', 'candidate')}).")
            except Exception as e:
                logger.error(f"Failed to load shadow candidate model for {node}: {e}")
                
    return cand_models, cand_configs, cand_metadata

def get_watermark(session, node_id):
    """Get the last processed timestamp for a given node."""
    result = session.execute(
        select(func.max(AnomalyScore.ts)).where(AnomalyScore.node_id == node_id)
    ).scalar()
    
    if result is None:
        # If no previous score exists, start from INITIAL_BACKFILL_MINUTES ago based on latest telemetry
        backfill = int(os.environ.get("INITIAL_BACKFILL_MINUTES", "30"))
        latest_ts = session.execute(
            select(func.max(NodeMetric.ts)).where(NodeMetric.node_id == node_id)
        ).scalar()
        if latest_ts is None:
            return None
            
        if latest_ts.tzinfo is None:
            latest_ts = latest_ts.replace(tzinfo=timezone.utc)
            
        return latest_ts - pd.Timedelta(minutes=backfill)
    
    # Ensure timezone awareness
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result

def process_node(engine, node_id, model, config, meta, cand_model=None, cand_config=None, cand_meta=None):
    """Process new telemetry for a single node using short-lived, non-overlapping DB checkouts."""
    with Session(engine) as session:
        watermark = get_watermark(session, node_id)
    if watermark is None:
        return 0, 0, 0

    # We need a small history buffer to compute 5-minute rolling features and rate-of-change
    # A 6-minute history buffer ensures the first new point > watermark has sufficient context.
    history_start = watermark - pd.Timedelta(minutes=6)

    # Query new telemetry + bounded history
    # For sqlite compatibility, convert to naive UTC datetime
    query_start = history_start.replace(tzinfo=None) if engine.url.drivername == "sqlite" else history_start

    query = select(NodeMetric).where(
        NodeMetric.node_id == node_id,
        NodeMetric.ts >= query_start
    ).order_by(NodeMetric.ts.asc()).limit(INFERENCE_BATCH_SIZE)

    with engine.connect() as conn:
        df = pd.read_sql(query, conn)

    if df.empty:
        return 0, 0, 0

    df['ts'] = pd.to_datetime(df['ts'], utc=True)

    # Determine which rows are actually new and need scoring
    new_df = df[df['ts'] > watermark]
    if new_df.empty:
        return 0, 0, 0

    # 1. Authoritative feature extraction (applies to both history + new points)
    feats_df = extract_features(df, node_id)

    if feats_df.empty:
        return 0, 0, 0

    # 2. Filter extracted features to only the new timestamps we want to score
    feats_df = feats_df[feats_df['ts'] > watermark]
    if feats_df.empty:
        return 0, 0, 0

    expected_features = config["features_ordered"]

    # explicitly exclude 'id' as a safety measure just in case it leaked, though config shouldn't have it
    if "id" in expected_features:
        logger.error(f"FATAL: Database identity 'id' found in {node_id} feature config.")
        return 0, 0, 0

    # Ensure all expected features are present (even if NaN)
    for f in expected_features:
        if f not in feats_df.columns:
            feats_df[f] = np.nan

    # 3. Identify warmup samples (samples lacking sufficient rolling history)
    # Only evaluate to True if features needing rolling history are missing due to lacking historical context.
    temporal_features = [f for f in expected_features if any(sub in f for sub in ['_roll_', '_roc', '_diff', '_mean', '_std'])]
    if temporal_features:
        is_warmup = feats_df[temporal_features].isna().any(axis=1)
    else:
        is_warmup = pd.Series(False, index=feats_df.index)

    X = feats_df[expected_features].copy()

    # 4. Apply missing value policy identically to training
    if config["missing_value_policy"] == "median_imputation":
        medians = config["medians"]
        for f in expected_features:
            X[f] = X[f].fillna(medians.get(f, 0))

    # Ensure exact column order
    X = X[expected_features]

    # 5. Score with loaded model
    # Model is frozen, DO NOT call .fit()
    scores = -model.decision_function(X)
    preds = model.predict(X)

    # 6. Candidate Shadow Scoring (isolated from production scoring/alerts)
    shadow_values_to_insert = []
    if cand_model is not None and cand_config is not None:
        try:
            cand_features = cand_config.get("features_ordered", [])
            for cf in cand_features:
                if cf not in feats_df.columns:
                    feats_df[cf] = np.nan

            # Identify warmup samples for candidate model
            cand_temporal = [f for f in cand_features if any(sub in f for sub in ['_roll_', '_roc', '_diff', '_mean', '_std'])]
            if cand_temporal:
                cand_is_warmup = feats_df[cand_temporal].isna().any(axis=1)
            else:
                cand_is_warmup = pd.Series(False, index=feats_df.index)

            X_cand = feats_df[cand_features].copy()
            if cand_config.get("missing_value_policy") == "median_imputation":
                c_medians = cand_config.get("medians", {})
                for cf in cand_features:
                    X_cand[cf] = X_cand[cf].fillna(c_medians.get(cf, 0))
            X_cand = X_cand[cand_features]

            c_scores = -cand_model.decision_function(X_cand)
            c_preds = cand_model.predict(X_cand)

            c_meta = cand_meta or {}
            cand_ver = cand_config.get("methodology_version") or c_meta.get("methodology_version", "1.0-candidate")
            cand_art_id = c_meta.get("artifact_id") or f"{node_id}-cand-{c_meta.get('creation_time_utc', 'latest')}"

            for i, (_, row) in enumerate(feats_df.iterrows()):
                is_w = bool(cand_is_warmup.iloc[i])
                if is_w:
                    sc = None
                    an = None
                    st = "WARMUP"
                else:
                    sc = float(c_scores[i])
                    an = bool(c_preds[i] == -1 and sc > SCORE_MARGIN_OF_ERROR)
                    st = "SCORED"

                shadow_values_to_insert.append({
                    "node_id": node_id,
                    "ts": row['ts'],
                    "score": sc,
                    "is_anomalous": an,
                    "model_version": cand_ver,
                    "artifact_id": cand_art_id,
                    "scoring_status": st
                })
        except Exception as e:
            logger.error(f"Error computing shadow candidate scores for {node_id}: {e}", exc_info=True)

    # 7. Persist results
    scores_to_insert = []
    anomalies_detected = 0
    warmup_count = 0

    for i, (_, row) in enumerate(feats_df.iterrows()):
        is_w = bool(is_warmup.iloc[i])
        if is_w:
            score_val = None
            is_anom_val = None
            warmup_count += 1
        else:
            score_val = float(scores[i])
            is_anom_val = bool(preds[i] == -1 and score_val > SCORE_MARGIN_OF_ERROR)
            if is_anom_val:
                anomalies_detected += 1

        scores_to_insert.append(AnomalyScore(
            node_id=node_id,
            ts=row['ts'],
            score=score_val,
            is_anomalous=is_anom_val,
            model_version=meta.get("methodology_version", "1.0")
        ))

    if not scores_to_insert:
        return 0, 0, 0

    if engine.url.drivername == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert

    # Convert models to dicts for bulk insert with on conflict do nothing
    values_to_insert = [
        {
            "node_id": s.node_id, "ts": s.ts, "score": s.score,
            "is_anomalous": s.is_anomalous, "model_version": s.model_version
        } for s in scores_to_insert
    ]

    with Session(engine) as session:
        try:
            stmt = insert(AnomalyScore).values(values_to_insert)
            stmt = stmt.on_conflict_do_nothing(index_elements=['node_id', 'ts'])
            session.execute(stmt)

            if shadow_values_to_insert:
                stmt_shadow = insert(ShadowAnomalyScore).values(shadow_values_to_insert)
                stmt_shadow = stmt_shadow.on_conflict_do_nothing(index_elements=['node_id', 'ts'])
                session.execute(stmt_shadow)

            session.commit()
            return len(scores_to_insert), warmup_count, anomalies_detected
        except Exception as e:
            session.rollback()
            logger.error(f"Error persisting scores for {node_id}: {e}", exc_info=True)
            raise

def run_single_cycle(engine, models, configs, metadata, cand_models=None, cand_configs=None, cand_metadata=None):
    """
    Execute a single inference pass across all configured nodes.
    Returns (total_scored, total_warmup, total_anomalies).
    Raises an exception if any database or processing error occurs.
    """
    cand_models = cand_models or {}
    cand_configs = cand_configs or {}
    cand_metadata = cand_metadata or {}
    
    total_scored = 0
    total_warmup = 0
    total_anomalies = 0
    
    for node, model in models.items():
        scored, warmup, anomalies = process_node(
            engine, 
            node, 
            model, 
            configs[node], 
            metadata[node],
            cand_model=cand_models.get(node),
            cand_config=cand_configs.get(node),
            cand_meta=cand_metadata.get(node)
        )
        total_scored += scored
        total_warmup += warmup
        total_anomalies += anomalies
        
        if anomalies > 0:
            logger.warning(f"Node {node}: Detected {anomalies} anomalies.")
            
    return total_scored, total_warmup, total_anomalies

def run_inference_loop(engine=None, models=None, configs=None, metadata=None, cand_models=None, cand_configs=None, cand_metadata=None, run_once=False):
    logger.info("Starting Live Inference Worker...")
    if engine is None:
        engine = setup_database()
    
    if models is None or configs is None or metadata is None:
        models, configs, metadata = load_models()
        cand_models, cand_configs, cand_metadata = load_candidate_models()
        
    if not models:
        logger.error("No models loaded. Exiting.")
        sys.exit(1)
        
    shutdown_flag = False
    def sig_handler(signum, frame):
        nonlocal shutdown_flag
        shutdown_flag = True
        logger.info(f"Received signal {signum}, gracefully shutting down...")
        
    signal.signal(signal.SIGTERM, sig_handler)
    signal.signal(signal.SIGINT, sig_handler)
        
    while not shutdown_flag:
        try:
            total_scored, total_warmup, total_anomalies = run_single_cycle(
                engine, 
                models, 
                configs, 
                metadata,
                cand_models=cand_models,
                cand_configs=cand_configs,
                cand_metadata=cand_metadata
            )
            
            # Healthcheck touch: ONLY called after all nodes succeed without exception
            touch_health()
                
            if total_scored > 0 or total_warmup > 0:
                logger.info(f"Processed batch: {total_scored} scored, {total_warmup} warmup.")
                
        except (OperationalError, SQLAlchemyError) as e:
            logger.error(f"Database operational error in inference loop: {e}. Retrying in 10s...")
            if run_once:
                raise
            time.sleep(10)
            continue
        except Exception as e:
            logger.error(f"Unexpected error in inference loop: {e}", exc_info=True)
            if run_once:
                raise
            time.sleep(10)
            continue
            
        if run_once:
            break
            
        time.sleep(INFERENCE_POLL_INTERVAL)

if __name__ == "__main__":
    run_inference_loop()
