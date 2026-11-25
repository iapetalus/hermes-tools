"""Append-only trade journal.

The journal answers *why* a trade was taken.  It owns its own SQLite file, is
completely separate from the ledger, and only ever grows: there is no update or
delete API, so a correction is a new entry.

Callers supply ``as_of`` for every write; the journal never reads the clock.
Content problems from the agent are returned as ``{"ok": False, "reason": ...}``
while programmer errors (wrong Python types, naive datetimes) raise.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

_KINDS = ("thesis", "exit", "review", "note")

_REQUIRED = {
    "thesis": (
        "symbol",
        "title",
        "body",
        "confidence_pct",
        "invalidation",
        "horizon_days",
    ),
    "exit": ("symbol", "title", "body"),
    "review": ("title", "body"),
    "note": ("title", "body"),
}

_TAG = re.compile(r"^[a-z0-9_-]{1,32}$")
_MAX_TITLE = 120
_MAX_BODY = 4000
_MAX_TAGS = 8
_PREVIEW_CHARS = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    kind           TEXT NOT NULL,
    symbol         TEXT,
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    tags_json      TEXT NOT NULL,
    confidence_pct INTEGER,
    invalidation   TEXT,
    horizon_days   INTEGER,
    target_price   TEXT,
    stop_price     TEXT,
    parent_id      INTEGER REFERENCES entries(id)
);

CREATE TABLE IF NOT EXISTS entry_orders (
    entry_id INTEGER NOT NULL REFERENCES entries(id),
    order_id INTEGER NOT NULL,
    linked_at TEXT NOT NULL,
    PRIMARY KEY (entry_id, order_id)
);

CREATE INDEX IF NOT EXISTS idx_entries_symbol ON entries(symbol);
CREATE INDEX IF NOT EXISTS idx_entries_kind ON entries(kind);
CREATE INDEX IF NOT EXISTS idx_entries_created ON entries(created_at);
CREATE INDEX IF NOT EXISTS idx_entry_orders_order ON entry_orders(order_id);
"""


class _BadContent(Exception):
    """Internal: agent content was rejected with a reason code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _fail(reason: str) -> dict[str, Any]:
    return {"ok": False, "reason": reason}


def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, not {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware (UTC)")
    return value.astimezone(timezone.utc)


def _symbol(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"symbol must be a string, not {type(value).__name__}")
    normalized = value.strip().upper()
    if not normalized:
        raise _BadContent("INVALID_FIELD:symbol")
    return normalized


def _money(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    if isinstance(value, float):
        raise TypeError(f"{name} must be Decimal, int or str, not float")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value) if isinstance(value, int) else Decimal(str(value))
        except InvalidOperation as exc:
            raise _BadContent(f"INVALID_FIELD:{name}") from exc
    else:
        raise TypeError(
            f"{name} must be Decimal, int or str, not {type(value).__name__}"
        )
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    if result <= 0:
        raise _BadContent(f"INVALID_FIELD:{name}")
    return result


def _tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise TypeError("tags must be a list of strings")
    if len(value) > _MAX_TAGS:
        raise _BadContent("TOO_LONG:tags")
    tags: list[str] = []
    for tag in value:
        if not isinstance(tag, str):
            raise TypeError("tags must be strings")
        if not _TAG.match(tag):
            raise _BadContent("INVALID_FIELD:tags")
        if tag not in tags:
            tags.append(tag)
    return tags


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _dec_or_none(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


class Journal:
    """The agent-facing, append-only trade journal."""

    def __init__(self, db_path: str = "journal.db") -> None:
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA foreign_keys = ON")
        if str(db_path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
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

    def close(self) -> None:
        self._conn.close()

    def _check_as_of(self, as_of: datetime) -> None:
        """Refuse writes that would rewrite journal history."""
        row = self._conn.execute(
            """
            SELECT MAX(stamp) FROM (
                SELECT created_at AS stamp FROM entries
                UNION ALL SELECT linked_at FROM entry_orders
            )
            """
        ).fetchone()
        latest = row[0] if row is not None else None
        if latest is None:
            return
        latest_dt = datetime.fromisoformat(latest)
        if as_of < latest_dt:
            raise ValueError(
                f"as_of {as_of.isoformat()} is earlier than the latest journal "
                f"timestamp {latest_dt.isoformat()}"
            )

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def write_entry(
        self,
        kind: str,
        title: str,
        body: str,
        *,
        symbol: str | None = None,
        tags: list[str] | None = None,
        confidence_pct: int | None = None,
        invalidation: str | None = None,
        horizon_days: int | None = None,
        target_price: Decimal | int | str | None = None,
        stop_price: Decimal | int | str | None = None,
        parent_id: int | None = None,
        as_of: datetime,
    ) -> dict[str, Any]:
        as_of = _aware(as_of, "as_of")
        if not isinstance(kind, str):
            raise TypeError(f"kind must be a string, not {type(kind).__name__}")
        if kind not in _KINDS:
            return _fail("INVALID_KIND")

        fields: dict[str, Any] = {
            "symbol": symbol,
            "title": title,
            "body": body,
            "confidence_pct": confidence_pct,
            "invalidation": invalidation,
            "horizon_days": horizon_days,
        }
        for name in _REQUIRED[kind]:
            if fields[name] is None:
                return _fail(f"MISSING_FIELD:{name}")

        for name in ("title", "body"):
            if not isinstance(fields[name], str):
                raise TypeError(
                    f"{name} must be a string, not {type(fields[name]).__name__}"
                )
        if not title.strip():
            return _fail("INVALID_FIELD:title")
        if len(title) > _MAX_TITLE:
            return _fail("TOO_LONG:title")
        if not body.strip():
            return _fail("INVALID_FIELD:body")
        if len(body) > _MAX_BODY:
            return _fail("TOO_LONG:body")

        normalized_symbol: str | None = None
        if symbol is not None:
            try:
                normalized_symbol = _symbol(symbol)
            except _BadContent as exc:
                return _fail(exc.reason)

        if confidence_pct is not None:
            if isinstance(confidence_pct, bool) or not isinstance(confidence_pct, int):
                raise TypeError("confidence_pct must be an int")
            if not 1 <= confidence_pct <= 99:
                return _fail("INVALID_FIELD:confidence_pct")

        if invalidation is not None:
            if not isinstance(invalidation, str):
                raise TypeError("invalidation must be a string")
            if not invalidation.strip():
                return _fail("INVALID_FIELD:invalidation")

        if horizon_days is not None:
            if isinstance(horizon_days, bool) or not isinstance(horizon_days, int):
                raise TypeError("horizon_days must be an int")
            if horizon_days < 1:
                return _fail("INVALID_FIELD:horizon_days")

        try:
            stored_target = (
                None if target_price is None else _money(target_price, "target_price")
            )
            stored_stop = (
                None if stop_price is None else _money(stop_price, "stop_price")
            )
            stored_tags = _tags(tags)
        except _BadContent as exc:
            return _fail(exc.reason)

        if parent_id is not None:
            if isinstance(parent_id, bool) or not isinstance(parent_id, int):
                raise TypeError("parent_id must be an int")

        with self._txn():
            self._check_as_of(as_of)

            if parent_id is not None:
                parent = self._conn.execute(
                    "SELECT kind, symbol FROM entries WHERE id = ?", (parent_id,)
                ).fetchone()
                if parent is None:
                    return _fail("PARENT_NOT_FOUND")
                parent_symbol = parent["symbol"]
                if kind == "exit":
                    if parent_symbol != normalized_symbol:
                        return _fail("PARENT_SYMBOL_MISMATCH")
                elif (
                    normalized_symbol is not None
                    and parent_symbol is not None
                    and parent_symbol != normalized_symbol
                ):
                    return _fail("PARENT_SYMBOL_MISMATCH")

            cursor = self._conn.execute(
                """
                INSERT INTO entries
                    (created_at, kind, symbol, title, body, tags_json,
                     confidence_pct, invalidation, horizon_days,
                     target_price, stop_price, parent_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    as_of.isoformat(),
                    kind,
                    normalized_symbol,
                    title,
                    body,
                    json.dumps(stored_tags),
                    confidence_pct,
                    invalidation,
                    horizon_days,
                    None if stored_target is None else str(stored_target),
                    None if stored_stop is None else str(stored_stop),
                    parent_id,
                ),
            )
            return {"ok": True, "entry_id": int(cursor.lastrowid)}

    def link_order(
        self, entry_id: int, order_id: int, *, as_of: datetime
    ) -> dict[str, Any]:
        as_of = _aware(as_of, "as_of")
        for value, name in ((entry_id, "entry_id"), (order_id, "order_id")):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int")

        with self._txn():
            self._check_as_of(as_of)
            row = self._conn.execute(
                "SELECT id FROM entries WHERE id = ?", (entry_id,)
            ).fetchone()
            if row is None:
                return _fail("ENTRY_NOT_FOUND")
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO entry_orders (entry_id, order_id, linked_at) "
                "VALUES (?, ?, ?)",
                (entry_id, order_id, as_of.isoformat()),
            )
            return {
                "ok": True,
                "entry_id": entry_id,
                "order_id": order_id,
                "linked": cursor.rowcount == 1,
            }

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        if isinstance(entry_id, bool) or not isinstance(entry_id, int):
            raise TypeError("entry_id must be an int")
        row = self._conn.execute(
            "SELECT * FROM entries WHERE id = ?", (entry_id,)
        ).fetchone()
        return None if row is None else self._entry_dict(row)

    def search(
        self,
        query: str | None = None,
        *,
        symbol: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if query is not None:
            if not isinstance(query, str):
                raise TypeError("query must be a string")
            text = _escape_like(query.strip())
            if text:
                pattern = f"%{text}%"
                clauses.append(
                    "(title LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' "
                    "OR tags_json LIKE ? ESCAPE '\\')"
                )
                params.extend([pattern, pattern, pattern])

        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(_symbol(symbol))
        if kind is not None:
            if not isinstance(kind, str):
                raise TypeError("kind must be a string")
            clauses.append("kind = ?")
            params.append(kind)
        if tag is not None:
            if not isinstance(tag, str):
                raise TypeError("tag must be a string")
            clauses.append("tags_json LIKE ? ESCAPE '\\'")
            params.append(f'%"{_escape_like(tag)}"%')
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(_aware(since, "since").isoformat())
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(_aware(until, "until").isoformat())

        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit must be an int")
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 50)

        sql = "SELECT * FROM entries"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        rows = self._conn.execute(sql, [*params, limit])
        return [self._summary(row) for row in rows]

    def entries_for_order(self, order_id: int) -> list[dict[str, Any]]:
        if isinstance(order_id, bool) or not isinstance(order_id, int):
            raise TypeError("order_id must be an int")
        rows = self._conn.execute(
            """
            SELECT entries.* FROM entries
            JOIN entry_orders ON entry_orders.entry_id = entries.id
            WHERE entry_orders.order_id = ?
            ORDER BY entry_orders.linked_at, entries.id
            """,
            (order_id,),
        )
        return [self._summary(row) for row in rows]

    def check_entry_for_order(
        self, entry_id: int, symbol: str, side: str
    ) -> str | None:
        """Pure check: is this entry acceptable support for that order?"""
        if isinstance(entry_id, bool) or not isinstance(entry_id, int):
            raise TypeError("entry_id must be an int")
        normalized_symbol = _symbol(symbol)
        if not isinstance(side, str):
            raise TypeError("side must be a string")
        normalized_side = side.strip().upper()
        if normalized_side not in ("BUY", "SELL"):
            raise ValueError(f"unsupported side {side!r}; use 'BUY' or 'SELL'")

        entry = self.get_entry(entry_id)
        if entry is None:
            return "JOURNAL_ENTRY_MISSING"
        wanted_kind = "thesis" if normalized_side == "BUY" else "exit"
        if entry["kind"] != wanted_kind:
            return "JOURNAL_WRONG_KIND"
        if entry["symbol"] != normalized_symbol:
            return "JOURNAL_WRONG_SYMBOL"
        return None

    # ------------------------------------------------------------------
    # row -> dict
    # ------------------------------------------------------------------
    @staticmethod
    def _entry_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "kind": row["kind"],
            "symbol": row["symbol"],
            "title": row["title"],
            "body": row["body"],
            "tags": json.loads(row["tags_json"]),
            "confidence_pct": row["confidence_pct"],
            "invalidation": row["invalidation"],
            "horizon_days": row["horizon_days"],
            "target_price": _dec_or_none(row["target_price"]),
            "stop_price": _dec_or_none(row["stop_price"]),
            "parent_id": row["parent_id"],
        }

    @classmethod
    def _summary(cls, row: sqlite3.Row) -> dict[str, Any]:
        entry = cls._entry_dict(row)
        entry.pop("body")
        entry["body_preview"] = row["body"][:_PREVIEW_CHARS]
        return entry
