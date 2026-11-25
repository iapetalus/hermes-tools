"""SQLite cache for bars, coverage ranges and the latest quote per symbol.

Complete bars are stored forever; incomplete bars (``end`` after now) are
rejected on write.  The ``coverage`` table records which ``[start, end)`` ranges
have been fetched successfully, so missing ranges are computed from knowledge
rather than from which bars happen to exist (weekends and empty ranges count as
covered).  Quotes carry the ``fetched_at`` time so callers can apply a TTL.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Iterable

from .models import Bar, Quote, normalize_symbol

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol    TEXT NOT NULL,
    interval  TEXT NOT NULL,
    start     TEXT NOT NULL,
    end       TEXT NOT NULL,
    open      TEXT NOT NULL,
    high      TEXT NOT NULL,
    low       TEXT NOT NULL,
    close     TEXT NOT NULL,
    adj_close TEXT,
    volume    TEXT NOT NULL,
    PRIMARY KEY (symbol, interval, start)
);

CREATE TABLE IF NOT EXISTS quotes (
    symbol     TEXT PRIMARY KEY,
    price      TEXT NOT NULL,
    timestamp  TEXT NOT NULL,
    source     TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coverage (
    symbol      TEXT NOT NULL,
    interval    TEXT NOT NULL,
    range_start TEXT NOT NULL,
    range_end   TEXT NOT NULL,
    PRIMARY KEY (symbol, interval, range_start)
);
"""


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _dec(value: object) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


class Cache:
    """A file-backed SQLite cache, separate from the ledger's database."""

    def __init__(
        self,
        db_path: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def put_bars(self, interval: str, bars: Iterable[Bar]) -> None:
        """Store bars under ``interval``; `Bar` itself does not carry one."""
        now = _utc(self._clock())
        with self._conn:
            for bar in bars:
                if bar.end > now:
                    continue
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO bars
                        (symbol, interval, start, end, open, high, low, close,
                         adj_close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bar.symbol,
                        interval,
                        bar.start.isoformat(),
                        bar.end.isoformat(),
                        str(bar.open),
                        str(bar.high),
                        str(bar.low),
                        str(bar.close),
                        None if bar.adj_close is None else str(bar.adj_close),
                        str(bar.volume),
                    ),
                )

    def get_bars(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Bar]:
        rows = self._conn.execute(
            """
            SELECT * FROM bars
            WHERE symbol = ? AND interval = ? AND start >= ? AND end <= ?
            ORDER BY start
            """,
            (
                normalize_symbol(symbol),
                interval,
                _utc(start).isoformat(),
                _utc(end).isoformat(),
            ),
        )
        return [
            Bar(
                symbol=row["symbol"],
                start=datetime.fromisoformat(row["start"]),
                end=datetime.fromisoformat(row["end"]),
                open=_dec(row["open"]),
                high=_dec(row["high"]),
                low=_dec(row["low"]),
                close=_dec(row["close"]),
                adj_close=(
                    None if row["adj_close"] is None else _dec(row["adj_close"])
                ),
                volume=_dec(row["volume"]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # coverage: [range_start, range_end) ranges already fetched
    # ------------------------------------------------------------------
    def get_coverage(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        """Covered sub-ranges of ``[start, end)``, clipped and ascending."""
        start = _utc(start)
        end = _utc(end)
        rows = self._conn.execute(
            """
            SELECT range_start, range_end FROM coverage
            WHERE symbol = ? AND interval = ? AND range_end > ? AND range_start < ?
            ORDER BY range_start
            """,
            (
                normalize_symbol(symbol),
                interval,
                start.isoformat(),
                end.isoformat(),
            ),
        )
        covered: list[tuple[datetime, datetime]] = []
        for row in rows:
            range_start = max(datetime.fromisoformat(row["range_start"]), start)
            range_end = min(datetime.fromisoformat(row["range_end"]), end)
            if range_start < range_end:
                covered.append((range_start, range_end))
        return covered

    def add_coverage(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> None:
        """Mark ``[start, end)`` as fetched, merging overlapping/adjacent ranges."""
        start = _utc(start)
        end = _utc(end)
        if start >= end:
            return
        symbol = normalize_symbol(symbol)
        rows = self._conn.execute(
            "SELECT range_start, range_end FROM coverage WHERE symbol = ? AND interval = ?",
            (symbol, interval),
        ).fetchall()
        ranges = [
            (
                datetime.fromisoformat(row["range_start"]),
                datetime.fromisoformat(row["range_end"]),
            )
            for row in rows
        ]
        ranges.append((start, end))
        ranges.sort()

        merged: list[list[datetime]] = []
        for range_start, range_end in ranges:
            if merged and range_start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], range_end)
            else:
                merged.append([range_start, range_end])

        with self._conn:
            self._conn.execute(
                "DELETE FROM coverage WHERE symbol = ? AND interval = ?",
                (symbol, interval),
            )
            self._conn.executemany(
                """
                INSERT INTO coverage (symbol, interval, range_start, range_end)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (symbol, interval, range_start.isoformat(), range_end.isoformat())
                    for range_start, range_end in merged
                ],
            )

    def put_quote(self, symbol: str, quote: Quote, fetched_at: datetime) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO quotes (symbol, price, timestamp, source, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    price = excluded.price,
                    timestamp = excluded.timestamp,
                    source = excluded.source,
                    fetched_at = excluded.fetched_at
                """,
                (
                    normalize_symbol(symbol),
                    str(quote.price),
                    quote.timestamp.isoformat(),
                    quote.source,
                    _utc(fetched_at).isoformat(),
                ),
            )

    def get_quote(self, symbol: str) -> tuple[Quote, datetime] | None:
        row = self._conn.execute(
            "SELECT * FROM quotes WHERE symbol = ?", (normalize_symbol(symbol),)
        ).fetchone()
        if row is None:
            return None
        quote = Quote(
            symbol=row["symbol"],
            price=_dec(row["price"]),
            timestamp=datetime.fromisoformat(row["timestamp"]),
            source=row["source"],
        )
        return quote, datetime.fromisoformat(row["fetched_at"])
