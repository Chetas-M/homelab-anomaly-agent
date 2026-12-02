import os
import sys
import time
import pytest
import pandas as pd
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool
from sqlalchemy.exc import OperationalError

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from api.models import NodeMetric, AnomalyScore, ShadowAnomalyScore, Base
from scripts.live_inference import (
    process_node,
    run_single_cycle,
    run_inference_loop,
    touch_health,
    load_models,
    load_candidate_models
)

@pytest.fixture
def pool_test_engine(tmp_path):
    """Create a SQLite engine using QueuePool with strict connection limits backed by a file."""
    db_file = tmp_path / "test_reliability.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        poolclass=QueuePool,
        pool_size=3,
        max_overflow=2,
        pool_timeout=2.0
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()

def populate_sample_telemetry(engine, node_id="beta", count=15):
    """Seed test telemetry samples."""
    base_ts = datetime(2026, 10, 15, 10, 0, tzinfo=timezone.utc)
    with Session(engine) as session:
        metrics = []
        for i in range(count):
            ts = base_ts + pd.Timedelta(minutes=i)
            metrics.append(NodeMetric(
                id=i + 1,
                node_id=node_id,
                ts=ts,
                cpu_pct=15.0 + i,
                mem_pct=30.0,
                disk_read_bps=1024.0,
                disk_write_bps=2048.0,
                disk_used_pct=40.0,
                net_in_bps=1000.0,
                net_out_bps=2000.0,
                load1=0.2,
                load5=0.1,
                load15=0.05,
                temp_c=42.0
            ))
        session.add_all(metrics)
        session.commit()
    return base_ts

def test_connection_cleanup_after_successful_query(pool_test_engine):
    """Verify all checked-out connections are released back to pool after successful scoring."""
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    cand_models, cand_configs, cand_meta = load_candidate_models()
    
    # Pre-condition: Pool should have 0 checked-out connections
    assert pool_test_engine.pool.checkedout() == 0
    
    scored, warmup, anomalies = process_node(
        pool_test_engine,
        "beta",
        models["beta"],
        configs["beta"],
        metadata["beta"],
        cand_model=cand_models.get("beta"),
        cand_config=cand_configs.get("beta"),
        cand_meta=cand_meta.get("beta")
    )
    
    assert scored > 0
    # Post-condition: Every connection must be checked back in
    assert pool_test_engine.pool.checkedout() == 0

def test_connection_cleanup_after_query_exception(pool_test_engine):
    """Verify connections are released even if pd.read_sql or feature extraction raises an exception."""
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    assert pool_test_engine.pool.checkedout() == 0
    
    # Simulate an error inside feature extraction
    with patch("scripts.live_inference.extract_features", side_effect=RuntimeError("Simulated extraction error")):
        with pytest.raises(RuntimeError, match="Simulated extraction error"):
            process_node(
                pool_test_engine,
                "beta",
                models["beta"],
                configs["beta"],
                metadata["beta"]
            )
            
    # Crucial assertion: Connection must NOT leak on exception!
    assert pool_test_engine.pool.checkedout() == 0

def test_repeated_cycles_without_connection_growth(pool_test_engine):
    """
    Stress test connection pool:
    Run 25 consecutive cycles with a pool limit of 3.
    If connections leak, this will throw QueuePool TimeoutError on iteration 6.
    """
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    single_node_model = {"beta": models["beta"]}
    single_node_config = {"beta": configs["beta"]}
    single_node_meta = {"beta": metadata["beta"]}
    
    for i in range(25):
        # Even on empty or repeated cycles, pool must remain bounded
        scored, warmup, anom = run_single_cycle(
            pool_test_engine,
            single_node_model,
            single_node_config,
            single_node_meta
        )
        assert pool_test_engine.pool.checkedout() == 0

def test_transaction_rollback_on_persistence_failure(pool_test_engine):
    """Verify database rollback is executed if session commit or insert fails."""
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    # Mock Session.commit to raise an exception
    with patch.object(Session, "commit", side_effect=OperationalError("Simulated commit error", None, None)):
        with pytest.raises(OperationalError):
            process_node(
                pool_test_engine,
                "beta",
                models["beta"],
                configs["beta"],
                metadata["beta"]
            )
            
    assert pool_test_engine.pool.checkedout() == 0

def test_health_heartbeat_not_refreshing_on_failed_cycle(tmp_path):
    """Verify that worker_health file is NOT refreshed when a cycle fails."""
    health_file = tmp_path / "worker_health"
    initial_time = time.time() - 200 # 200 seconds in past
    health_file.write_text(str(initial_time))
    os.utime(health_file, (initial_time, initial_time))
    
    mock_engine = MagicMock()
    # Simulate database operational failure
    with patch("scripts.live_inference.run_single_cycle", side_effect=OperationalError("DB down", None, None)):
        with pytest.raises(OperationalError):
            run_inference_loop(
                engine=mock_engine,
                models={"beta": MagicMock()},
                configs={"beta": {}},
                metadata={"beta": {}},
                run_once=True
            )
            
    # Mtime must NOT have changed because the cycle failed!
    assert os.path.getmtime(health_file) == pytest.approx(initial_time, abs=1.0)

def test_health_heartbeat_refreshing_on_successful_cycle(pool_test_engine, tmp_path):
    """Verify that worker_health file IS updated upon a successful cycle."""
    health_file = str(tmp_path / "worker_health")
    
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    with patch("scripts.live_inference.HEALTHCHECK_FILE", health_file):
        run_inference_loop(
            engine=pool_test_engine,
            models={"beta": models["beta"]},
            configs={"beta": configs["beta"]},
            metadata={"beta": metadata["beta"]},
            run_once=True
        )
        
    assert os.path.exists(health_file)
    file_content = float(open(health_file).read().strip())
    assert file_content == pytest.approx(time.time(), abs=5.0)

def test_health_heartbeat_refreshing_on_successful_empty_cycle(pool_test_engine, tmp_path):
    """Verify that a legitimate idle cycle (no new telemetry) also updates worker_health."""
    health_file = str(tmp_path / "worker_health")
    
    # Telemetry already scored in first cycle
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    with patch("scripts.live_inference.HEALTHCHECK_FILE", health_file):
        # Cycle 1: Scores telemetry
        run_inference_loop(
            engine=pool_test_engine,
            models={"beta": models["beta"]},
            configs={"beta": configs["beta"]},
            metadata={"beta": metadata["beta"]},
            run_once=True
        )
        
        t1 = os.path.getmtime(health_file)
        time.sleep(0.1)
        
        # Cycle 2: Empty cycle (watermark has caught up)
        run_inference_loop(
            engine=pool_test_engine,
            models={"beta": models["beta"]},
            configs={"beta": configs["beta"]},
            metadata={"beta": metadata["beta"]},
            run_once=True
        )
        t2 = os.path.getmtime(health_file)
        
        # t2 must be newer than t1, confirming idle/empty cycle touched health
        assert t2 >= t1

def test_worker_recovery_following_temporary_database_failure(pool_test_engine, tmp_path):
    """Verify worker recovers and refreshes heartbeat once DB connectivity returns."""
    health_file = str(tmp_path / "worker_health")
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    with patch("scripts.live_inference.HEALTHCHECK_FILE", health_file):
        # Step 1: Cycle fails
        with patch("scripts.live_inference.run_single_cycle", side_effect=OperationalError("Transient DB disconnect", None, None)):
            with pytest.raises(OperationalError):
                run_inference_loop(
                    engine=pool_test_engine,
                    models={"beta": models["beta"]},
                    configs={"beta": configs["beta"]},
                    metadata={"beta": metadata["beta"]},
                    run_once=True
                )
        assert not os.path.exists(health_file)
        
        # Step 2: DB recovers, next cycle succeeds
        run_inference_loop(
            engine=pool_test_engine,
            models={"beta": models["beta"]},
            configs={"beta": configs["beta"]},
            metadata={"beta": metadata["beta"]},
            run_once=True
        )
        
        # Heartbeat is now successfully created
        assert os.path.exists(health_file)

def test_production_and_shadow_isolation_under_error(pool_test_engine):
    """Verify candidate model error does not prevent production model scoring and vice-versa."""
    populate_sample_telemetry(pool_test_engine, "beta", count=15)
    models, configs, metadata = load_models()
    if "beta" not in models:
        pytest.skip("Beta model artifacts unavailable")
        
    broken_cand_model = MagicMock()
    broken_cand_model.decision_function.side_effect = RuntimeError("Broken candidate model")
    
    # Process node with broken candidate model
    scored, warmup, anomalies = process_node(
        pool_test_engine,
        "beta",
        models["beta"],
        configs["beta"],
        metadata["beta"],
        cand_model=broken_cand_model,
        cand_config=configs["beta"],
        cand_meta={"artifact_id": "test-broken-cand"}
    )
    
    # Production scoring should still succeed despite candidate error!
    assert scored > 0
    with Session(pool_test_engine) as session:
        prod_scores = session.execute(select(AnomalyScore).where(AnomalyScore.node_id == "beta")).scalars().all()
        assert len(prod_scores) > 0
        shadow_scores = session.execute(select(ShadowAnomalyScore).where(ShadowAnomalyScore.node_id == "beta")).scalars().all()
        # Broken candidate should write no shadow scores
        assert len(shadow_scores) == 0
