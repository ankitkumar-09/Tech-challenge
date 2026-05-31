"""DuckDB database manager for the Store Intelligence API.

Handles connection lifecycle, schema creation, POS data loading,
and provides a thread-safe connection factory.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Optional

import duckdb
import structlog

logger = structlog.stdlib.get_logger(__name__)

# ── SQL Statements ───────────────────────────────────────────────────────────

_CREATE_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS events (
    event_id VARCHAR PRIMARY KEY,
    store_id VARCHAR NOT NULL,
    camera_id VARCHAR NOT NULL,
    visitor_id VARCHAR NOT NULL,
    event_type VARCHAR NOT NULL,
    timestamp TIMESTAMP NOT NULL,
    zone_id VARCHAR,
    dwell_ms INTEGER DEFAULT 0,
    is_staff BOOLEAN DEFAULT FALSE,
    confidence DOUBLE DEFAULT 0.0,
    metadata JSON,
    ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

_CREATE_POS_TABLE = """
CREATE TABLE IF NOT EXISTS pos_transactions (
    store_id VARCHAR,
    transaction_id VARCHAR PRIMARY KEY,
    timestamp TIMESTAMP,
    basket_value_inr DOUBLE
);
"""

_CREATE_EVENTS_IDX = """
CREATE INDEX IF NOT EXISTS idx_events_store
ON events (store_id, event_type, timestamp);
"""


class DatabaseManager:
    """Manages a DuckDB database with thread-safe access.

    DuckDB allows concurrent reads from different connections but only one
    writer at a time. We use a write lock to serialise writes and allow
    free concurrent reads.
    """

    def __init__(self, db_path: Optional[str] = None) -> None:
        self._db_path = db_path or os.environ.get("DB_PATH", "data/store.duckdb")
        self._conn: Optional[duckdb.DuckDBPyConnection] = None
        self._write_lock = threading.Lock()
        self._project_root = Path(__file__).resolve().parent.parent

    # ── Lifecycle ────────────────────────────────────────────────────────

    def init_db(self) -> None:
        """Create the database, tables, and load seed data."""
        db_full_path = self._resolve_path(self._db_path)
        db_full_path.parent.mkdir(parents=True, exist_ok=True)

        logger.info("database.init", path=str(db_full_path))
        self._conn = duckdb.connect(str(db_full_path))

        # Create schema
        self._conn.execute(_CREATE_EVENTS_TABLE)
        self._conn.execute(_CREATE_POS_TABLE)
        self._conn.execute(_CREATE_EVENTS_IDX)
        logger.info("database.schema_created")

        # Seed POS data
        self._load_pos_data()

    def get_connection(self) -> duckdb.DuckDBPyConnection:
        """Return a cursor for read operations (thread-safe)."""
        if self._conn is None:
            raise RuntimeError("Database not initialised – call init_db() first")
        return self._conn.cursor()

    def get_write_connection(self) -> duckdb.DuckDBPyConnection:
        """Return the main connection under a write lock.

        Usage::

            with db.write_lock:
                conn = db.get_write_connection()
                conn.execute(...)
        """
        if self._conn is None:
            raise RuntimeError("Database not initialised – call init_db() first")
        return self._conn

    @property
    def write_lock(self) -> threading.Lock:
        return self._write_lock

    def close(self) -> None:
        """Close the underlying DuckDB connection."""
        if self._conn:
            logger.info("database.close")
            self._conn.close()
            self._conn = None

    # ── Seed Data ────────────────────────────────────────────────────────

    def _load_pos_data(self) -> None:
        """Load POS transactions from CSV if not already present."""
        assert self._conn is not None

        existing = self._conn.execute(
            "SELECT COUNT(*) FROM pos_transactions"
        ).fetchone()
        if existing and existing[0] > 0:
            logger.info("database.pos_already_loaded", rows=existing[0])
            return

        csv_path = self._project_root / "data" / "raw" / "pos_transactions.csv"
        if not csv_path.exists():
            logger.warning("database.pos_csv_missing", path=str(csv_path))
            return

        self._conn.execute(
            f"""
            INSERT INTO pos_transactions
            SELECT * FROM read_csv_auto('{csv_path}', header=true)
            """
        )
        count = self._conn.execute("SELECT COUNT(*) FROM pos_transactions").fetchone()
        logger.info("database.pos_loaded", rows=count[0] if count else 0)

    # ── Store Layout ─────────────────────────────────────────────────────

    def get_store_layout(self, store_id: str) -> Optional[dict]:
        """Read store layout from the JSON file."""
        layout_path = self._project_root / "data" / "raw" / "store_layout.json"
        if not layout_path.exists():
            return None
        with open(layout_path) as f:
            data = json.load(f)
        for store in data.get("stores", []):
            if store.get("store_id") == store_id:
                return store
        return None

    # ── Helpers ──────────────────────────────────────────────────────────

    def _resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        if p.is_absolute():
            return p
        return self._project_root / p


# ── Module-level singleton ───────────────────────────────────────────────────

db = DatabaseManager()
