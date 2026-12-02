from contextlib import contextmanager
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

logger = logging.getLogger(__name__)

DEFAULT_MAX_SPOOL_BYTES = 50 * 1024 * 1024  # 50 MB


class TelemetrySpoolBuffer:
    """
    Durable SQLite-backed FIFO disk spool for edge telemetry samples.
    - Survives process restarts without sample loss.
    - Deduplicates on (node_id, ts) to guarantee idempotency.
    - Enforces a strict maximum disk footprint by evicting oldest records.
    - Recovers safely from corrupted spool rows or corrupted database files.
    """

    def __init__(self, db_path: str | Path, max_bytes: int = DEFAULT_MAX_SPOOL_BYTES):
        self.db_path = Path(db_path)
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _quarantine_corrupt_db(self) -> None:
        if self.db_path.exists():
            corrupt_path = self.db_path.with_name(f"{self.db_path.name}.corrupt.{int(time.time())}")
            try:
                os.replace(self.db_path, corrupt_path)
                logger.error("Quarantined corrupted spool DB to %s", corrupt_path)
            except OSError as exc:
                logger.error("Failed to quarantine corrupted spool DB (%s); removing.", exc)
                try:
                    self.db_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _init_db(self) -> None:
        try:
            self._create_schema()
        except sqlite3.DatabaseError as exc:
            logger.error("Spool DB initialization failed (%s); recreating.", exc)
            self._quarantine_corrupt_db()
            self._create_schema()

    def _create_schema(self) -> None:
        with self._session() as conn:
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_spool (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(node_id, ts)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_spool_ts_id ON telemetry_spool (ts ASC, id ASC);"
            )

    def _current_db_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            if p.exists():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def _enforce_size_limit(self, conn: sqlite3.Connection) -> int:
        evicted = 0
        while self._current_db_bytes() > self.max_bytes:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM telemetry_spool").fetchone()
            total_rows = int(count_row["cnt"]) if count_row else 0
            if total_rows <= 1:
                break
            delete_batch = max(1, min(100, total_rows // 10 or 1))
            conn.execute(
                """
                DELETE FROM telemetry_spool
                WHERE id IN (
                    SELECT id FROM telemetry_spool ORDER BY ts ASC, id ASC LIMIT ?
                )
                """,
                (delete_batch,),
            )
            evicted += delete_batch
            conn.commit()
            conn.execute("PRAGMA incremental_vacuum(200);")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        if evicted > 0:
            logger.warning("Spool exceeded max_bytes (%d); evicted %d oldest samples.", self.max_bytes, evicted)
        return evicted

    def enqueue(self, payload: Dict[str, Any]) -> bool:
        """
        Persist a telemetry payload to the local spool.
        Returns True if inserted or already present (idempotent).
        """
        node_id = str(payload.get("node_id") or "")
        ts = str(payload.get("ts") or "")
        if not node_id or not ts:
            raise ValueError("Payload must include non-empty 'node_id' and 'ts'.")

        serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        now = time.time()

        try:
            with self._session() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_spool (node_id, ts, payload_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (node_id, ts, serialized, now),
                )
                conn.commit()
                self._enforce_size_limit(conn)
            return True
        except sqlite3.DatabaseError as exc:
            logger.error("Database error while spooling sample (%s); resetting spool DB.", exc)
            self._quarantine_corrupt_db()
            self._create_schema()
            with self._session() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO telemetry_spool (node_id, ts, payload_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (node_id, ts, serialized, now),
                )
            return True

    def peek_batch(self, limit: int = 50) -> List[Tuple[int, Dict[str, Any]]]:
        """
        Retrieve up to `limit` buffered samples in chronological order.
        Corrupted JSON records are logged and purged automatically.
        """
        valid_records: List[Tuple[int, Dict[str, Any]]] = []
        corrupt_ids: List[int] = []

        try:
            with self._session() as conn:
                rows = conn.execute(
                    """
                    SELECT id, payload_json
                    FROM telemetry_spool
                    ORDER BY ts ASC, id ASC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()

                for row in rows:
                    row_id = int(row["id"])
                    try:
                        parsed = json.loads(row["payload_json"])
                        if not isinstance(parsed, dict) or "node_id" not in parsed or "ts" not in parsed:
                            raise ValueError("Missing required telemetry fields")
                        valid_records.append((row_id, parsed))
                    except Exception as exc:
                        logger.warning("Purging corrupted spool record id=%d: %s", row_id, exc)
                        corrupt_ids.append(row_id)

                if corrupt_ids:
                    placeholders = ",".join("?" for _ in corrupt_ids)
                    conn.execute(f"DELETE FROM telemetry_spool WHERE id IN ({placeholders})", corrupt_ids)
        except sqlite3.DatabaseError as exc:
            logger.error("Failed reading spool DB (%s); resetting.", exc)
            self._quarantine_corrupt_db()
            self._create_schema()
            return []

        return valid_records

    def mark_sent(self, row_ids: List[int]) -> None:
        if not row_ids:
            return
        with self._session() as conn:
            placeholders = ",".join("?" for _ in row_ids)
            conn.execute(f"DELETE FROM telemetry_spool WHERE id IN ({placeholders})", row_ids)
            conn.commit()
            conn.execute("PRAGMA incremental_vacuum(50);")

    def mark_failed(self, row_id: int) -> None:
        with self._session() as conn:
            conn.execute(
                "UPDATE telemetry_spool SET retry_count = retry_count + 1 WHERE id = ?",
                (int(row_id),),
            )

    def count(self) -> int:
        try:
            with self._session() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM telemetry_spool").fetchone()
                return int(row["cnt"]) if row else 0
        except sqlite3.DatabaseError:
            return 0
