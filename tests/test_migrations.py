import os
import subprocess
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_alembic_upgrade_downgrade_sqlite(tmp_path, monkeypatch):
    """Verify baseline migration creates expected tables/indexes and downgrades cleanly."""
    db_path = tmp_path / "alembic_test.db"
    db_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "head")

    engine = create_engine(db_url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"node_metrics", "anomaly_scores", "shadow_anomaly_scores", "alembic_version"}.issubset(tables)

        node_indexes = {idx["name"] for idx in inspector.get_indexes("node_metrics")}
        assert "idx_node_ts" in node_indexes

        score_indexes = {idx["name"]: idx for idx in inspector.get_indexes("anomaly_scores")}
        assert "idx_score_node_ts" in score_indexes
        assert bool(score_indexes["idx_score_node_ts"]["unique"]) is True

        shadow_indexes = {idx["name"]: idx for idx in inspector.get_indexes("shadow_anomaly_scores")}
        assert "idx_shadow_score_node_ts" in shadow_indexes
        assert bool(shadow_indexes["idx_shadow_score_node_ts"]["unique"]) is True
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")

    engine2 = create_engine(db_url)
    try:
        inspector2 = inspect(engine2)
        tables_after = set(inspector2.get_table_names())
        assert "node_metrics" not in tables_after
        assert "anomaly_scores" not in tables_after
        assert "shadow_anomaly_scores" not in tables_after
    finally:
        engine2.dispose()

    # Re-apply cleanly
    command.upgrade(cfg, "head")


def test_alembic_offline_postgresql_sql(tmp_path):
    """Verify Alembic generates valid PostgreSQL DDL offline for the baseline revision."""
    env = dict(os.environ)
    env["DATABASE_URL"] = "postgresql://anomaly_agent:pass@localhost:5432/homelab_anomaly"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    sql = result.stdout
    assert "CREATE TABLE node_metrics" in sql
    assert "CREATE TABLE anomaly_scores" in sql
    assert "CREATE TABLE shadow_anomaly_scores" in sql
    assert "CREATE UNIQUE INDEX idx_score_node_ts" in sql
    assert "CREATE UNIQUE INDEX idx_shadow_score_node_ts" in sql
