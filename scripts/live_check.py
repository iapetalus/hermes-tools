#!/usr/bin/env python3
"""Live market-data smoke check.

Not part of the package or the test suite.  Run it from the project root:

    python scripts/live_check.py

Every step is isolated: a failing provider call prints its error (and its
cause chain) and the remaining steps still run.  The cache lives in a
temporary directory and is removed when the script exits.
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from marketdata import Cache, MarketData, YFinanceSource  # noqa: E402

UTC = timezone.utc


class CountingSource:
    """Wraps a source and counts calls, so cache hits are visible."""

    def __init__(self, source) -> None:
        self.source = source
        self.bar_calls = 0
        self.quote_calls = 0

    def fetch_bars(self, symbol, interval, start, end):
        self.bar_calls += 1
        return self.source.fetch_bars(symbol, interval, start, end)

    def fetch_latest(self, symbol):
        self.quote_calls += 1
        return self.source.fetch_latest(symbol)


def _age_text(age: timedelta) -> str:
    seconds = age.total_seconds()
    if abs(seconds) < 120:
        return f"{seconds:.0f}s"
    if abs(seconds) < 7200:
        return f"{seconds / 60:.1f}min"
    if abs(seconds) < 172800:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _bar_line(bar) -> str:
    return (
        f"{bar.start.isoformat()} -> {bar.end.isoformat()} close={bar.close}"
    )


def _describe_error(exc: BaseException) -> str:
    lines = [f"{type(exc).__name__}: {exc}"]
    cause = exc.__cause__
    while cause is not None:
        lines.append(f"  caused by {type(cause).__name__}: {cause}")
        cause = cause.__cause__
    return "\n".join(lines)


def _step(title: str, action: Callable[[], None]) -> None:
    print(f"\n[{title}]")
    try:
        action()
    except Exception as exc:  # report and keep going; this is a smoke check
        print(f"  ERROR: {_describe_error(exc)}")


def _print_quote(quote, now: datetime) -> None:
    age = now - quote.timestamp
    print(
        f"  price={quote.price} timestamp={quote.timestamp.isoformat()} "
        f"age={_age_text(age)} ({age.total_seconds():.0f}s)"
    )


def run(market: MarketData, source: CountingSource, now: datetime) -> None:
    start_5d = now - timedelta(days=5)
    start_30d = now - timedelta(days=30)
    historical_as_of = (now - timedelta(days=3)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )

    def aapl_quote() -> None:
        _print_quote(market.get_quote("AAPL", now), now)

    def btc_quote() -> None:
        _print_quote(market.get_quote("BTC-USD", now), now)

    def hourly_bars() -> None:
        bars = market.get_bars("AAPL", "1h", start_5d, now, now)
        print(f"  count={len(bars)}")
        if bars:
            print(f"  first {_bar_line(bars[0])}")
            print(f"  last  {_bar_line(bars[-1])}")

    def daily_bars() -> None:
        bars = market.get_bars("AAPL", "1d", start_30d, now, now)
        print(f"  count={len(bars)}")
        for bar in bars[-3:]:
            print(f"  {_bar_line(bar)}")

    def historical() -> None:
        price = market.get_price_historical("AAPL", historical_as_of)
        print(f"  as_of={historical_as_of.isoformat()} close={price}")

    def repeat_cached() -> None:
        bars_before = source.bar_calls
        quotes_before = source.quote_calls
        aapl_quote()
        hourly_bars()
        print(
            f"  source calls: bars={source.bar_calls - bars_before} "
            f"quotes={source.quote_calls - quotes_before}"
        )
        print(
            "  (0 for quotes within the TTL; bars may refetch only the "
            "trailing unsettled hours)"
        )

    _step("1. AAPL latest quote", aapl_quote)
    _step("2. BTC-USD latest quote", btc_quote)
    _step("3. AAPL 1h bars, last 5 days", hourly_bars)
    _step("4. AAPL 1d bars, last 30 days", daily_bars)
    _step("5. AAPL historical price, 3 days ago midday UTC", historical)
    _step("6. repeat steps 1 and 3 (cache behaviour)", repeat_cached)


def main() -> None:
    now = datetime.now(UTC)
    print(f"now={now.isoformat()}")
    with tempfile.TemporaryDirectory(prefix="marketdata-live-") as tmp:
        db_path = Path(tmp) / "marketdata.db"
        print(f"cache={db_path}")
        source = CountingSource(YFinanceSource())
        cache = Cache(str(db_path))
        try:
            run(MarketData(source, cache), source, now)
        finally:
            cache.close()


if __name__ == "__main__":
    main()
