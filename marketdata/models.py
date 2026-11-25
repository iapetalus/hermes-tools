"""Immutable market-data models and configuration.

Prices are always `Decimal`.  Sources may hand us floats, but they are converted
with ``Decimal(str(value))`` right here, at the boundary, so a float never
travels any further into the system.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any


def normalize_symbol(symbol: str) -> str:
    """Return the canonical symbol: stripped and upper-cased."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    return symbol.strip().upper()


def asset_class(symbol: str) -> str:
    """Classify a symbol: anything quoted in USD (``-USD``) is crypto."""
    return "crypto" if normalize_symbol(symbol).endswith("-USD") else "equity"


def _decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float, str)):
        # str() keeps the decimal the source sent; the float itself is discarded.
        return Decimal(str(value))
    raise TypeError(f"{name} must be Decimal, int, float or str, not {type(value).__name__}")


def _utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, not {type(value).__name__}")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Bar:
    """One OHLCV bar covering ``[start, end)`` in UTC.

    ``close`` is the unadjusted close.  ``adj_close`` is optional: sources that
    do not supply adjusted prices leave it ``None``.
    """

    symbol: str
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    adj_close: Decimal | None
    volume: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        object.__setattr__(self, "start", _utc(self.start, "start"))
        object.__setattr__(self, "end", _utc(self.end, "end"))
        for name in ("open", "high", "low", "close", "volume"):
            object.__setattr__(self, name, _decimal(getattr(self, name), name))
        if self.adj_close is not None:
            object.__setattr__(self, "adj_close", _decimal(self.adj_close, "adj_close"))


@dataclass(frozen=True)
class Quote:
    """A latest price and the moment it was observed."""

    symbol: str
    price: Decimal
    timestamp: datetime
    source: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        object.__setattr__(self, "price", _decimal(self.price, "price"))
        object.__setattr__(self, "timestamp", _utc(self.timestamp, "timestamp"))


@dataclass(frozen=True)
class MarketDataConfig:
    max_quote_age_equity: timedelta = timedelta(days=4)
    max_quote_age_crypto: timedelta = timedelta(minutes=15)
    quote_cache_ttl: timedelta = timedelta(seconds=60)
    max_bars_returned: int = 500
    retries: int = 3
    backoff_seconds: float = 1.0
    # A live quote may be stamped slightly ahead of the caller's as_of.
    live_future_tolerance: timedelta = timedelta(seconds=30)
    # A fetched range is only recorded as covered once it is this far behind
    # the clock, so recently completed bars that a provider may still fill in
    # are refetched until they settle.
    coverage_settle_delay: timedelta = timedelta(hours=6)

    def __post_init__(self) -> None:
        if self.retries < 1:
            raise ValueError("retries must be >= 1")
        if self.max_bars_returned < 1:
            raise ValueError("max_bars_returned must be >= 1")
        if self.backoff_seconds < 0:
            raise ValueError("backoff_seconds must be >= 0")
        if self.live_future_tolerance < timedelta(0):
            raise ValueError("live_future_tolerance must be >= 0")
        if self.coverage_settle_delay < timedelta(0):
            raise ValueError("coverage_settle_delay must be >= 0")
