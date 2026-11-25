"""Risk-owned SQLite storage.

The guard keeps its own database so it never mutates the ledger or journal.
Connections use WAL (for file-backed stores) and a 5s busy timeout, matching
the other packages, and schema creation is idempotent.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS day_start_equity (
    day         TEXT PRIMARY KEY,
    equity      TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stops (
    symbol         TEXT PRIMARY KEY,
    stop_price     TEXT NOT NULL,
    entry_order_id INTEGER,
    set_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_stops (
    order_id   INTEGER PRIMARY KEY,
    symbol     TEXT NOT NULL,
    stop_price TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of              TEXT NOT NULL,
    symbol             TEXT NOT NULL,
    side               TEXT NOT NULL,
    qty                TEXT NOT NULL,
    allowed            INTEGER NOT NULL,
    violations_json    TEXT NOT NULL,
    config_fingerprint TEXT NOT NULL
);
"""


def _dec(value: str | Decimal | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


class RiskStore:
    """Persistence for risk state and the audit log."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if str(db_path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _txn(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # ------------------------------------------------------------------
    # day-start equity
    # ------------------------------------------------------------------
    def record_day_start(self, day: str, equity: Decimal, as_of: str) -> bool:
        """Record the first equity seen for a day; return whether it was new."""
        with self._txn():
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO day_start_equity (day, equity, recorded_at) "
                "VALUES (?, ?, ?)",
                (day, str(equity), as_of),
            )
            return cursor.rowcount == 1

    def get_day_start(self, day: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM day_start_equity WHERE day = ?", (day,)
        ).fetchone()
        if row is None:
            return None
        return {
            "day": row["day"],
            "equity": _dec(row["equity"]),
            "recorded_at": row["recorded_at"],
        }

    # ------------------------------------------------------------------
    # stops
    # ------------------------------------------------------------------
    def set_stop(
        self,
        symbol: str,
        stop_price: Decimal,
        entry_order_id: int | None,
        as_of: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO stops (symbol, stop_price, entry_order_id, set_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                stop_price = excluded.stop_price,
                entry_order_id = excluded.entry_order_id,
                set_at = excluded.set_at
            """,
            (symbol, str(stop_price), entry_order_id, as_of),
        )

    def get_stop(self, symbol: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM stops WHERE symbol = ?", (symbol,)
        ).fetchone()
        if row is None:
            return None
        return {
            "symbol": row["symbol"],
            "stop_price": _dec(row["stop_price"]),
            "entry_order_id": row["entry_order_id"],
            "set_at": row["set_at"],
        }

    def all_stops(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM stops ORDER BY symbol")
        return [
            {
                "symbol": row["symbol"],
                "stop_price": _dec(row["stop_price"]),
                "entry_order_id": row["entry_order_id"],
                "set_at": row["set_at"],
            }
            for row in rows
        ]

    def delete_stop(self, symbol: str) -> bool:
        cursor = self._conn.execute("DELETE FROM stops WHERE symbol = ?", (symbol,))
        return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # pending stops
    # ------------------------------------------------------------------
    def add_pending(
        self,
        order_id: int,
        symbol: str,
        stop_price: Decimal,
        as_of: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO pending_stops (order_id, symbol, stop_price, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                symbol = excluded.symbol,
                stop_price = excluded.stop_price,
                created_at = excluded.created_at
            """,
            (order_id, symbol, str(stop_price), as_of),
        )

    def pending_stops(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM pending_stops ORDER BY created_at, order_id"
        )
        return [
            {
                "order_id": row["order_id"],
                "symbol": row["symbol"],
                "stop_price": _dec(row["stop_price"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def delete_pending(self, order_id: int) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM pending_stops WHERE order_id = ?", (order_id,)
        )
        return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # audit log
    # ------------------------------------------------------------------
    def log_decision(
        self,
        *,
        as_of: str,
        symbol: str,
        side: str,
        qty: Decimal,
        allowed: bool,
        violations: list[dict[str, Any]],
        config_fingerprint: str,
    ) -> int:
        cursor = self._conn.execute(
            """
            INSERT INTO decisions
                (as_of, symbol, side, qty, allowed, violations_json,
                 config_fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                as_of,
                symbol,
                side,
                str(qty),
                1 if allowed else 0,
                json.dumps(violations, default=_json_default),
                config_fingerprint,
            ),
        )
        return int(cursor.lastrowid)

    def recent_decisions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [
            {
                "id": row["id"],
                "as_of": row["as_of"],
                "symbol": row["symbol"],
                "side": row["side"],
                "qty": _dec(row["qty"]),
                "allowed": bool(row["allowed"]),
                "violations": json.loads(row["violations_json"]),
                "config_fingerprint": row["config_fingerprint"],
            }
            for row in rows
        ]
