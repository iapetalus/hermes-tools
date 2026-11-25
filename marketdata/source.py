"""The data-source interface and an in-memory fake."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Mapping, Protocol, runtime_checkable

from .models import Bar, Quote, normalize_symbol


class SourceError(Exception):
    """Raised by a source when it cannot fulfil a request."""


@runtime_checkable
class DataSource(Protocol):
    """Where bars and quotes come from.  Supported intervals: "1d" and "1h"."""

    def fetch_bars(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Bar]:
        """Return bars inside ``[start, end)``.

        An empty result is normal: return ``[]``.  Raise `SourceError` only for
        a real failure (after any retries are exhausted).
        """
        ...

    def fetch_latest(self, symbol: str) -> Quote:
        """Return the latest quote, or raise SourceError."""
        ...


class FakeDataSource:
    """In-memory source for tests.

    ``bars`` maps ``(symbol, interval)`` to bars, ``quotes`` maps a symbol to a
    quote.  ``failures`` is the number of upcoming calls that fail with
    SourceError before requests start succeeding.  With ``trading_hours`` the
    source only returns weekday daily bars, and hourly bars on weekdays between
    14:00 and 21:00 UTC.
    """

    def __init__(
        self,
        *,
        bars: Mapping[tuple[str, str], Iterable[Bar]] | None = None,
        quotes: Mapping[str, Quote] | None = None,
        failures: int = 0,
        trading_hours: bool = False,
    ) -> None:
        self._bars: dict[tuple[str, str], list[Bar]] = {
            (normalize_symbol(symbol), interval): list(rows)
            for (symbol, interval), rows in (bars or {}).items()
        }
        self._quotes: dict[str, Quote] = {
            normalize_symbol(symbol): quote for symbol, quote in (quotes or {}).items()
        }
        self.failures = failures
        self.trading_hours = trading_hours

        self.bar_calls: list[tuple[str, str, datetime, datetime]] = []
        self.quote_calls: list[str] = []

    def _maybe_fail(self) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise SourceError("simulated source failure")

    def _within_trading_hours(self, bar: Bar, interval: str) -> bool:
        if not self.trading_hours:
            return True
        if bar.start.weekday() >= 5:  # Saturday or Sunday
            return False
        if interval == "1h":
            return 14 <= bar.start.hour < 21
        return True

    def fetch_bars(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Bar]:
        symbol = normalize_symbol(symbol)
        self.bar_calls.append((symbol, interval, start, end))
        self._maybe_fail()
        rows = [
            bar
            for bar in self._bars.get((symbol, interval), ())
            if bar.start >= start
            and bar.end <= end
            and self._within_trading_hours(bar, interval)
        ]
        return sorted(rows, key=lambda bar: bar.start)

    def fetch_latest(self, symbol: str) -> Quote:
        symbol = normalize_symbol(symbol)
        self.quote_calls.append(symbol)
        self._maybe_fail()
        try:
            return self._quotes[symbol]
        except KeyError:
            raise SourceError(f"no quote for {symbol}") from None
