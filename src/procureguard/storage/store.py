"""SQLite persistence layer for procurement run history and scheduled watchlists."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Union


class PersistenceStore:
    """Zero-dependency SQLite store for run telemetry and recurring watchlists."""

    def __init__(self, db_path: Union[str, Path] = "logs/procureguard.db"):
        self.db_path = Path(db_path)
        if self.db_path.parent:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS procurement_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    max_price REAL NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    winning_sku TEXT,
                    winning_vendor TEXT,
                    landed_cost REAL,
                    savings_amount REAL DEFAULT 0.0,
                    candidates_count INTEGER DEFAULT 0,
                    traps_blocked INTEGER DEFAULT 0,
                    status TEXT NOT NULL,
                    evaluation_json TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS watchlist_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    max_price REAL NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    interval_seconds INTEGER NOT NULL DEFAULT 60,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_at TEXT,
                    last_status TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    def create_run(self, query: str, max_price: float, quantity: int = 1) -> int:
        """Record the start of a procurement run and return its run ID."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO procurement_runs (query, max_price, quantity, status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (query, max_price, quantity, "RUNNING", now),
            )
            return int(cur.lastrowid)

    def update_run(
        self,
        run_id: int,
        status: str,
        winning_sku: Optional[str] = None,
        winning_vendor: Optional[str] = None,
        landed_cost: Optional[float] = None,
        savings_amount: float = 0.0,
        candidates_count: int = 0,
        traps_blocked: int = 0,
        evaluation_matrix: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Update a procurement run with final outcomes and metrics."""
        now = datetime.now(timezone.utc).isoformat()
        eval_json = json.dumps(evaluation_matrix) if evaluation_matrix is not None else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE procurement_runs
                SET status = ?,
                    winning_sku = COALESCE(?, winning_sku),
                    winning_vendor = COALESCE(?, winning_vendor),
                    landed_cost = COALESCE(?, landed_cost),
                    savings_amount = ?,
                    candidates_count = CASE WHEN ? > 0 THEN ? ELSE candidates_count END,
                    traps_blocked = CASE WHEN ? > 0 THEN ? ELSE traps_blocked END,
                    evaluation_json = COALESCE(?, evaluation_json),
                    completed_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    winning_sku,
                    winning_vendor,
                    landed_cost,
                    savings_amount,
                    candidates_count,
                    candidates_count,
                    traps_blocked,
                    traps_blocked,
                    eval_json,
                    now,
                    run_id,
                ),
            )

    def list_runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Fetch recent procurement runs ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM procurement_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            result = []
            for row in rows:
                d = dict(row)
                if d.get("evaluation_json"):
                    try:
                        d["evaluation_matrix"] = json.loads(d["evaluation_json"])
                    except Exception:
                        d["evaluation_matrix"] = []
                else:
                    d["evaluation_matrix"] = []
                d.pop("evaluation_json", None)
                result.append(d)
            return result

    def add_watchlist_item(
        self,
        query: str,
        max_price: float,
        quantity: int = 1,
        interval_seconds: int = 60,
        enabled: bool = True,
    ) -> int:
        """Create a scheduled watchlist rule."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO watchlist_items (query, max_price, quantity, interval_seconds, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (query, max_price, quantity, max(10, interval_seconds), 1 if enabled else 0, now),
            )
            return int(cur.lastrowid)

    def list_watchlist(self) -> List[Dict[str, Any]]:
        """List all configured scheduled procurement watchlist items."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM watchlist_items ORDER BY id DESC").fetchall()
            items = []
            for row in rows:
                d = dict(row)
                d["enabled"] = bool(d["enabled"])
                items.append(d)
            return items

    def get_due_watchlist_items(self) -> List[Dict[str, Any]]:
        """Return enabled watchlist items whose interval has elapsed."""
        now = datetime.now(timezone.utc)
        due = []
        for item in self.list_watchlist():
            if not item["enabled"]:
                continue
            last_run = item.get("last_run_at")
            if not last_run:
                due.append(item)
                continue
            try:
                last_dt = datetime.fromisoformat(last_run)
                if (now - last_dt).total_seconds() >= item["interval_seconds"]:
                    due.append(item)
            except Exception:
                due.append(item)
        return due

    def mark_watchlist_executed(self, item_id: int, status: str) -> None:
        """Update execution timestamp and status for a watchlist entry."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE watchlist_items SET last_run_at = ?, last_status = ? WHERE id = ?",
                (now, status, item_id),
            )

    def set_watchlist_enabled(self, item_id: int, enabled: bool) -> bool:
        """Enable or disable a watchlist entry."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE watchlist_items SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, item_id),
            )
            return cur.rowcount > 0

    def delete_watchlist_item(self, item_id: int) -> bool:
        """Delete a watchlist entry."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM watchlist_items WHERE id = ?", (item_id,))
            return cur.rowcount > 0
