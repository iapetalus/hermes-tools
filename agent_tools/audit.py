"""Append-only SQLite audit log for agent tool calls and monitor runs."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    tool        TEXT NOT NULL,
    arguments   TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    error_code  TEXT,
    duration_ms REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS wakeup_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    steps_json    TEXT NOT NULL,
    executed_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL
);
"""

_MAX_ARGUMENT_CHARS = 2_000


def _dump(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return json.dumps(str(value))


def _load(value: str, fallback: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


class AuditLog:
    """One row per attempted tool call, plus monitor wake-up rows."""

    def __init__(self, db_path: str | Path) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def log(
        self,
        *,
        timestamp: datetime,
        session_id: str,
        tool: str,
        arguments: Any,
        ok: bool,
        error_code: str | None,
        duration_ms: float,
    ) -> None:
        text = _dump(arguments)
        if len(text) > _MAX_ARGUMENT_CHARS:
            text = text[:_MAX_ARGUMENT_CHARS]
        self._conn.execute(
            """
            INSERT INTO tool_calls
                (timestamp, session_id, tool, arguments, ok, error_code, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp.isoformat(),
                session_id,
                tool,
                text,
                1 if ok else 0,
                error_code,
                duration_ms,
            ),
        )

    def record_wakeup(
        self,
        *,
        ran_at: datetime,
        kind: str,
        steps: Any,
        executed: Any,
        warnings: Any,
    ) -> int:
        """Append one monitor run or closed-market skip."""
        cursor = self._conn.execute(
            """
            INSERT INTO wakeup_log
                (ran_at, kind, steps_json, executed_json, warnings_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                ran_at.isoformat(),
                kind,
                _dump(steps),
                _dump(executed),
                _dump(warnings),
            ),
        )
        return int(cursor.lastrowid)

    def latest_wakeup(self) -> dict[str, Any] | None:
        """Return the newest wake-up row with its JSON fields decoded."""
        row = self._conn.execute(
            "SELECT * FROM wakeup_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "ran_at": row["ran_at"],
            "kind": row["kind"],
            "steps": _load(row["steps_json"], {}),
            "executed": _load(row["executed_json"], []),
            "warnings": _load(row["warnings_json"], []),
        }

    def last_tool_call_before_session(self, session_id: str) -> str | None:
        """Latest audit timestamp from a different agent session."""
        row = self._conn.execute(
            "SELECT MAX(timestamp) AS timestamp FROM tool_calls "
            "WHERE session_id != ?",
            (session_id,),
        ).fetchone()
        return None if row is None else row["timestamp"]

    def executed_since(self, timestamp: str | None) -> list[Any]:
        """Stops reported by wake-up rows newer than an audit timestamp."""
        if timestamp is None:
            rows = self._conn.execute(
                "SELECT executed_json FROM wakeup_log ORDER BY id"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT executed_json FROM wakeup_log WHERE ran_at > ? ORDER BY id",
                (timestamp,),
            ).fetchall()
        executed: list[Any] = []
        for row in rows:
            value = _load(row["executed_json"], [])
            if isinstance(value, list):
                executed.extend(value)
        return executed
