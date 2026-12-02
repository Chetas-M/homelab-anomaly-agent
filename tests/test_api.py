import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from datetime import datetime, timezone, timedelta

from api.main import app, get_db
from api.models import Base

# Setup in-memory SQLite DB for testing
SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()

app.dependency_overrides[get_db] = override_get_db

client = TestClient(app)

INGEST_TOKEN = "test-shared-ingest-token"
INGEST_HEADERS = {"X-Node-Token": INGEST_TOKEN}

@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    monkeypatch.setenv("INGEST_API_TOKEN", INGEST_TOKEN)
    monkeypatch.setenv("REQUIRE_INGEST_AUTH", "true")
    monkeypatch.delenv("INGEST_NODE_TOKENS", raising=False)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)

def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

def test_ingest_valid_payload():
    payload = {
        "node_id": "test-node",
        "ts": datetime.now(timezone.utc).isoformat(),
        "cpu_pct": 45.2,
        "mem_pct": 60.1,
        "swap_pct": 1.0,
        "disk_read_bps": 1024.0,
        "disk_write_bps": 2048.0,
        "disk_used_pct": 50.0,
        "net_in_bps": 100.0,
        "net_out_bps": 200.0,
        "load1": 1.5,
        "load5": 1.2,
        "load15": 1.0,
        "temp_c": 45.5,
        "gpu_util_pct": 30.0,
        "gpu_vram_pct": 10.0
    }
    
    response = client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    assert response.status_code == 201
    assert response.json() == {"status": "success", "deduplicated": False}

def test_ingest_invalid_payload():
    payload = {
        "node_id": "test-node",
        # Missing required field "ts"
    }
    
    response = client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    assert response.status_code == 422 # FastAPI validation error

def test_auth_ingest_missing_and_invalid_tokens(monkeypatch):
    ts = datetime.now(timezone.utc).isoformat()
    payload = {"node_id": "beta", "ts": ts, "cpu_pct": 10.0}

    # Missing header -> 401
    r_missing = client.post("/ingest", json=payload)
    assert r_missing.status_code == 401

    # Wrong token -> 403
    r_bad = client.post("/ingest", json=payload, headers={"X-Node-Token": "wrong-token"})
    assert r_bad.status_code == 403

    # Per-node tokens: beta token succeeds for beta, fails for gamma, fails for unknown node
    monkeypatch.delenv("INGEST_API_TOKEN", raising=False)
    monkeypatch.setenv("INGEST_NODE_TOKENS", "beta:beta-secret,gamma:gamma-secret")

    r_beta_ok = client.post("/ingest", json=payload, headers={"X-Node-Token": "beta-secret"})
    assert r_beta_ok.status_code == 201

    r_mismatch = client.post(
        "/ingest",
        json={"node_id": "gamma", "ts": ts, "cpu_pct": 25.0},
        headers={"X-Node-Token": "beta-secret"},
    )
    assert r_mismatch.status_code == 403

    r_unregistered = client.post(
        "/ingest",
        json={"node_id": "rogue-node", "ts": ts, "cpu_pct": 1.0},
        headers={"X-Node-Token": "beta-secret"},
    )
    assert r_unregistered.status_code == 403

    # Fail closed when auth enabled and no tokens configured
    monkeypatch.delenv("INGEST_NODE_TOKENS", raising=False)
    r_unconf = client.post("/ingest", json=payload, headers={"X-Node-Token": "beta-secret"})
    assert r_unconf.status_code == 503

def test_ingest_duplicate_idempotency():
    from api.models import NodeMetric
    ts = datetime.now(timezone.utc).isoformat()
    payload = {"node_id": "idem-node", "ts": ts, "cpu_pct": 22.5}

    r1 = client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    assert r1.status_code == 201
    assert r1.json() == {"status": "success", "deduplicated": False}

    # Replay of exact same (node_id, ts) must deduplicate instead of inserting twice
    r2 = client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    assert r2.status_code == 201
    assert r2.json() == {"status": "duplicate", "deduplicated": True}

    with TestingSessionLocal() as session:
        count = session.query(NodeMetric).filter(NodeMetric.node_id == "idem-node").count()
        assert count == 1

def test_last_seen_offline():
    response = client.get("/last_seen/unknown-node")
    assert response.status_code == 200
    data = response.json()
    assert data["node_id"] == "unknown-node"
    assert data["online"] is False
    assert data["last_seen"] is None

def test_last_seen_online():
    ts = datetime.now(timezone.utc).isoformat()
    payload = {
        "node_id": "test-node-online",
        "ts": ts
    }
    client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    
    response = client.get("/last_seen/test-node-online")
    assert response.status_code == 200
    data = response.json()
    assert data["node_id"] == "test-node-online"
    assert data["online"] is True
    assert data["last_seen"] is not None

def test_last_seen_stale():
    # Node reported 180 seconds ago (> 120s STALE_THRESHOLD)
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=180)).isoformat()
    payload = {
        "node_id": "test-node-stale",
        "ts": stale_ts
    }
    client.post("/ingest", json=payload, headers=INGEST_HEADERS)
    
    response = client.get("/last_seen/test-node-stale")
    assert response.status_code == 200
    data = response.json()
    assert data["node_id"] == "test-node-stale"
    assert data["online"] is False
    assert data["last_seen"] is not None

def test_get_nodes_empty():
    response = client.get("/api/nodes")
    assert response.status_code == 200
    assert response.json() == []

def test_get_nodes_and_node():
    ts = datetime.now(timezone.utc).isoformat()
    client.post("/ingest", json={"node_id": "n1", "ts": ts, "gpu_util_pct": 50.0, "load1": 1.0, "temp_c": 40.0}, headers=INGEST_HEADERS)
    
    response = client.get("/api/nodes")
    assert response.status_code == 200
    data = response.json()
    # Filter to only the one we care about in case of test ordering issues
    n1_data = next((n for n in data if n["node_id"] == "n1"), None)
    assert n1_data is not None
    assert n1_data["node_id"] == "n1"
    assert n1_data["online"] is True
    assert n1_data["capabilities"]["has_gpu"] is True
    assert n1_data["capabilities"]["has_load"] is True
    assert n1_data["capabilities"]["has_temp"] is True
    
    response = client.get("/api/nodes/n1")
    assert response.status_code == 200
    data = response.json()
    assert data["node_id"] == "n1"
    assert data["capabilities"]["has_gpu"] is True

def test_get_node_not_found():
    response = client.get("/api/nodes/nonexistent")
    assert response.status_code == 404

def test_get_node_latest():
    client.post("/ingest", json={"node_id": "latest-node", "ts": datetime.now(timezone.utc).isoformat(), "cpu_pct": 10.0}, headers=INGEST_HEADERS)
    client.post("/ingest", json={"node_id": "latest-node", "ts": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), "cpu_pct": 20.0}, headers=INGEST_HEADERS)
    
    response = client.get("/api/nodes/latest-node/latest")
    assert response.status_code == 200
    data = response.json()
    assert data["cpu_pct"] == 20.0

def test_get_node_metrics():
    now = datetime.now(timezone.utc)
    for i in range(5):
        client.post("/ingest", json={"node_id": "metrics-node", "ts": (now + timedelta(seconds=i)).isoformat(), "cpu_pct": i * 10.0}, headers=INGEST_HEADERS)
        
    response = client.get("/api/nodes/metrics-node/metrics")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 5
    assert data[0]["cpu_pct"] == 0.0
    assert data[-1]["cpu_pct"] == 40.0
    
    # Test limit (neither start nor end)
    response = client.get("/api/nodes/metrics-node/metrics?limit=2")
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 2
    assert data[0]["cpu_pct"] == 30.0
    assert data[1]["cpu_pct"] == 40.0
    
    # Test start and end
    start = (now + timedelta(seconds=1)).isoformat()
    end = (now + timedelta(seconds=3)).isoformat()
    response = client.get(f"/api/nodes/metrics-node/metrics", params={"start": start, "end": end})
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 3
    assert data[0]["cpu_pct"] == 10.0
    assert data[-1]["cpu_pct"] == 30.0

def test_get_node_quality():
    now = datetime.now(timezone.utc)
    client.post("/ingest", json={"node_id": "quality-node", "ts": (now - timedelta(seconds=30)).isoformat(), "cpu_pct": 10.0, "gpu_util_pct": None}, headers=INGEST_HEADERS)
    client.post("/ingest", json={"node_id": "quality-node", "ts": now.isoformat(), "cpu_pct": 20.0, "gpu_util_pct": None}, headers=INGEST_HEADERS)
    
    response = client.get("/api/nodes/quality-node/quality?window_hours=1")
    assert response.status_code == 200
    data = response.json()
    assert data["actual_samples"] == 2
    assert data["largest_gap_seconds"] == 30.0
    assert data["gaps_over_60s"] == 0
    assert data["metrics_quality"]["gpu_util_pct"]["null_pct"] == 100.0
    assert data["metrics_quality"]["cpu_pct"]["null_pct"] == 0.0
    
def test_cors():
    response = client.options(
        "/api/nodes",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"}
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"

def test_anomaly_scores_in_api():
    from api.models import AnomalyScore
    now = datetime.now(timezone.utc)
    ts1 = now
    ts2 = now + timedelta(seconds=30)
    
    # Ingest 2 telemetry points
    client.post("/ingest", json={"node_id": "anom-node", "ts": ts1.isoformat(), "cpu_pct": 10.0}, headers=INGEST_HEADERS)
    client.post("/ingest", json={"node_id": "anom-node", "ts": ts2.isoformat(), "cpu_pct": 95.0}, headers=INGEST_HEADERS)
    
    # Add an anomaly score for ts2 via DB session
    with TestingSessionLocal() as session:
        session.add(AnomalyScore(
            node_id="anom-node",
            ts=ts2,
            score=0.42,
            is_anomalous=True,
            model_version="1.0"
        ))
        session.commit()
        
    # Check /api/nodes
    res_nodes = client.get("/api/nodes")
    assert res_nodes.status_code == 200
    n = next(x for x in res_nodes.json() if x["node_id"] == "anom-node")
    assert n["latest_score"] == 0.42
    assert n["latest_is_anomalous"] is True
    
    # Check /api/nodes/anom-node
    res_node = client.get("/api/nodes/anom-node")
    assert res_node.status_code == 200
    assert res_node.json()["latest_score"] == 0.42
    assert res_node.json()["latest_is_anomalous"] is True
    
    # Check /api/nodes/anom-node/latest
    res_latest = client.get("/api/nodes/anom-node/latest")
    assert res_latest.status_code == 200
    assert res_latest.json()["score"] == 0.42
    assert res_latest.json()["is_anomalous"] is True
    
    # Check /api/nodes/anom-node/metrics
    res_metrics = client.get("/api/nodes/anom-node/metrics")
    assert res_metrics.status_code == 200
    metrics = res_metrics.json()
    assert len(metrics) == 2
    # ts1 has no score (None)
    assert metrics[0]["score"] is None
    assert metrics[0]["is_anomalous"] is None
    # ts2 has score and is_anomalous
    assert metrics[1]["score"] == 0.42
    assert metrics[1]["is_anomalous"] is True

def test_get_node_scores():
    from api.models import AnomalyScore
    now = datetime.now(timezone.utc)
    with TestingSessionLocal() as session:
        session.add(AnomalyScore(
            node_id="score-node",
            ts=now,
            score=-0.15,
            is_anomalous=False,
            model_version="1.0"
        ))
        session.commit()
        
    res = client.get("/api/nodes/score-node/scores")
    assert res.status_code == 200
    scores = res.json()
    assert len(scores) == 1
    assert scores[0]["node_id"] == "score-node"
    assert scores[0]["score"] == -0.15
    assert scores[0]["is_anomalous"] is False
    assert scores[0]["model_version"] == "1.0"


def test_health_returns_503_on_db_error():
    from sqlalchemy.exc import SQLAlchemyError
    from unittest.mock import MagicMock

    broken_db = MagicMock()
    broken_db.execute.side_effect = SQLAlchemyError("DB unreachable")

    def broken_override():
        yield broken_db

    app.dependency_overrides[get_db] = broken_override
    try:
        res = client.get("/health")
        assert res.status_code == 503
    finally:
        app.dependency_overrides[get_db] = override_get_db


def test_cors_origins_env_config(monkeypatch):
    from api.main import _get_cors_origins
    monkeypatch.setenv("CORS_ORIGINS", "https://observe.chetas.me, http://localhost:3000 ")
    assert _get_cors_origins() == ["https://observe.chetas.me", "http://localhost:3000"]


def test_quality_sql_aggregation_gaps_and_partial_nulls():
    now = datetime.now(timezone.utc)
    # 3 samples: t-180s, t-30s (150s gap > 60s), t (30s gap); 1 of 3 temp_c is null (33.33%)
    client.post("/ingest", json={"node_id": "qual-agg", "ts": (now - timedelta(seconds=180)).isoformat(), "cpu_pct": 10.0, "temp_c": 40.0}, headers=INGEST_HEADERS)
    client.post("/ingest", json={"node_id": "qual-agg", "ts": (now - timedelta(seconds=30)).isoformat(), "cpu_pct": 20.0, "temp_c": None}, headers=INGEST_HEADERS)
    client.post("/ingest", json={"node_id": "qual-agg", "ts": now.isoformat(), "cpu_pct": 30.0, "temp_c": 42.0}, headers=INGEST_HEADERS)

    res = client.get("/api/nodes/qual-agg/quality?window_hours=1")
    assert res.status_code == 200
    data = res.json()
    assert data["actual_samples"] == 3
    assert data["largest_gap_seconds"] == pytest.approx(150.0, abs=0.5)
    assert data["gaps_over_60s"] == 1
    assert data["metrics_quality"]["cpu_pct"]["null_pct"] == 0.0
    assert data["metrics_quality"]["temp_c"]["null_pct"] == pytest.approx(33.333, abs=0.1)
    assert data["metrics_quality"]["gpu_util_pct"]["null_pct"] == 100.0


def test_shadow_summary_sql_aggregation_accuracy():
    from api.models import AnomalyScore, ShadowAnomalyScore
    now = datetime.now(timezone.utc)
    # 5 timestamps: 1 warmup + 4 scored covering all 4 confusion matrix cells
    timestamps = [now - timedelta(minutes=i) for i in range(4, -1, -1)]
    for ts in timestamps:
        client.post("/ingest", json={"node_id": "shadow-agg", "ts": ts.isoformat(), "cpu_pct": 12.0}, headers=INGEST_HEADERS)

    with TestingSessionLocal() as session:
        # Warmup row
        session.add(AnomalyScore(node_id="shadow-agg", ts=timestamps[0], score=None, is_anomalous=None, model_version="1.0"))
        session.add(ShadowAnomalyScore(node_id="shadow-agg", ts=timestamps[0], score=None, is_anomalous=None, model_version="1.0-cand", artifact_id="cand-v1", scoring_status="WARMUP"))
        # Both normal
        session.add(AnomalyScore(node_id="shadow-agg", ts=timestamps[1], score=-0.20, is_anomalous=False, model_version="1.0"))
        session.add(ShadowAnomalyScore(node_id="shadow-agg", ts=timestamps[1], score=-0.18, is_anomalous=False, model_version="1.0-cand", artifact_id="cand-v1", scoring_status="SCORED"))
        # Both anomalous
        session.add(AnomalyScore(node_id="shadow-agg", ts=timestamps[2], score=0.15, is_anomalous=True, model_version="1.0"))
        session.add(ShadowAnomalyScore(node_id="shadow-agg", ts=timestamps[2], score=0.22, is_anomalous=True, model_version="1.0-cand", artifact_id="cand-v1", scoring_status="SCORED"))
        # Candidate only
        session.add(AnomalyScore(node_id="shadow-agg", ts=timestamps[3], score=-0.05, is_anomalous=False, model_version="1.0"))
        session.add(ShadowAnomalyScore(node_id="shadow-agg", ts=timestamps[3], score=0.10, is_anomalous=True, model_version="1.0-cand", artifact_id="cand-v1", scoring_status="SCORED"))
        # Frozen only
        session.add(AnomalyScore(node_id="shadow-agg", ts=timestamps[4], score=0.08, is_anomalous=True, model_version="1.0"))
        session.add(ShadowAnomalyScore(node_id="shadow-agg", ts=timestamps[4], score=-0.02, is_anomalous=False, model_version="1.0-cand", artifact_id="cand-v1", scoring_status="SCORED"))
        session.commit()

    res = client.get("/api/nodes/shadow-agg/shadow/summary")
    assert res.status_code == 200
    data = res.json()
    assert data["candidate_active"] is True
    assert data["total_shadow_samples"] == 5
    assert data["total_warmup_samples"] == 1
    assert data["total_scored_samples"] == 4
    assert data["both_anomalies"] == 1
    assert data["neither_anomalies"] == 1
    assert data["candidate_only_anomalies"] == 1
    assert data["frozen_only_anomalies"] == 1
    assert data["concordance_count"] == 2
    assert data["disagreement_count"] == 2
    assert data["concordance_rate_pct"] == 50.0
    assert data["frozen_score_distribution"]["min"] == pytest.approx(-0.20)
    assert data["frozen_score_distribution"]["max"] == pytest.approx(0.15)
    assert data["candidate_score_distribution"]["min"] == pytest.approx(-0.18)
    assert data["candidate_score_distribution"]["max"] == pytest.approx(0.22)


def test_ingest_rejects_nan_invalid_node_id_and_oversized_body():
    ts = datetime.now(timezone.utc).isoformat()

    # Reject NaN in JSON
    r_nan = client.post(
        "/ingest",
        content=f'{{"node_id":"beta","ts":"{ts}","cpu_pct":NaN}}'.encode(),
        headers={**INGEST_HEADERS, "Content-Type": "application/json"},
    )
    assert r_nan.status_code == 422

    # Reject empty / invalid node_id
    r_empty = client.post(
        "/ingest",
        json={"node_id": "", "ts": ts, "cpu_pct": 10.0},
        headers=INGEST_HEADERS,
    )
    assert r_empty.status_code == 422

    # Reject oversized body (> 64 KB)
    r_big = client.post(
        "/ingest",
        content=b'{"node_id":"beta","ts":"' + ts.encode() + b'","pad":"' + (b"a" * 70000) + b'"}',
        headers={**INGEST_HEADERS, "Content-Type": "application/json"},
    )
    assert r_big.status_code == 413



