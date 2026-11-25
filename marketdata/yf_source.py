"""Yahoo Finance data source.

`yfinance` is imported inside the methods, so this module (and the package) can
be imported without the dependency installed.  Bar requests return ``[]`` when
there is no data; real failures are retried with exponential backoff and then
reported as `SourceError`, so callers never see a raw provider exception.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from .models import Bar, MarketDataConfig, Quote, normalize_symbol
from .source import SourceError

logger = logging.getLogger(__name__)

_INTERVAL_DELTA = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}

# Errors that mean the request or the payload is wrong, so retrying the same
# call cannot help.
_NON_RETRYABLE = (ValueError, TypeError, KeyError, AttributeError)


def _utc(value: Any) -> datetime:
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, datetime):
        raise SourceError(f"unexpected timestamp from yfinance: {value!r}")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _price(value: Any) -> Decimal:
    """Convert a Yahoo price, dropping single-precision float noise.

    Yahoo serves prices as 32-bit floats, so 342.68 arrives as
    342.67999267578125.  Seven significant digits recovers the quoted price
    without inventing precision the feed never had.
    """
    return Decimal(f"{float(value):.7g}")


class YFinanceSource:
    """A `DataSource` backed by yfinance, with retries and Decimal conversion."""

    def __init__(
        self,
        config: MarketDataConfig | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # yfinance logs its own request failures; real failures reach callers
        # as SourceError, so the library's logger only adds noise.
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)
        self.config = config or MarketDataConfig()
        self._sleep = sleep

    # ------------------------------------------------------------------
    # DataSource
    # ------------------------------------------------------------------
    def fetch_bars(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Bar]:
        symbol = normalize_symbol(symbol)
        if interval not in _INTERVAL_DELTA:
            raise ValueError(f"unsupported interval {interval!r}; use '1h' or '1d'")
        start = _utc(start)
        end = _utc(end)
        return self._with_retries(
            f"fetch_bars({symbol}, {interval})",
            lambda: self._fetch_bars_once(symbol, interval, start, end),
        )

    def fetch_latest(self, symbol: str) -> Quote:
        symbol = normalize_symbol(symbol)
        return self._with_retries(
            f"fetch_latest({symbol})", lambda: self._fetch_latest_once(symbol)
        )

    # ------------------------------------------------------------------
    # retries
    # ------------------------------------------------------------------
    def _with_retries(self, description: str, operation: Callable[[], Any]) -> Any:
        last_error: Exception | None = None
        for attempt in range(1, self.config.retries + 1):
            try:
                return operation()
            except SourceError:
                raise
            except _NON_RETRYABLE as exc:
                raise SourceError(f"{description} failed: {exc}") from exc
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "%s failed on attempt %d/%d: %s",
                    description,
                    attempt,
                    self.config.retries,
                    exc,
                )
                if attempt < self.config.retries:
                    self._sleep(self.config.backoff_seconds * (2 ** (attempt - 1)))
        raise SourceError(
            f"{description} failed after {self.config.retries} attempts"
        ) from last_error

    # ------------------------------------------------------------------
    # raw fetches (separate for testability)
    # ------------------------------------------------------------------
    @staticmethod
    def _yfinance() -> Any:
        try:
            import yfinance
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise SourceError("yfinance is not installed") from exc
        return yfinance

    def _fetch_bars_once(
        self, symbol: str, interval: str, start: datetime, end: datetime
    ) -> list[Bar]:
        yf = self._yfinance()
        # yfinance parses strings with a strict '%Y-%m-%d' format, which
        # rejects a full ISO timestamp; tz-aware datetimes are accepted.
        frame = yf.Ticker(symbol).history(
            start=start,
            end=end,
            interval=interval,
            auto_adjust=False,
        )
        if frame is None or frame.empty:
            return []  # no data is not a failure

        step = _INTERVAL_DELTA[interval]
        bars: list[Bar] = []
        for stamp, row in frame.iterrows():
            bar_start = _utc(stamp)
            try:
                prices = {
                    "open": _price(row["Open"]),
                    "high": _price(row["High"]),
                    "low": _price(row["Low"]),
                    "close": _price(row["Close"]),
                }
            except (KeyError, TypeError, ValueError) as exc:
                raise SourceError(f"unexpected columns from yfinance: {exc}") from exc
            if any(not price.is_finite() or price <= 0 for price in prices.values()):
                continue  # NaN/zero rows are dropped, not surfaced
            try:
                volume = _decimal(row["Volume"])
            except (KeyError, TypeError, ValueError):
                volume = Decimal(0)
            if not volume.is_finite():
                volume = Decimal(0)
            bars.append(
                Bar(
                    symbol=symbol,
                    start=bar_start,
                    end=bar_start + step,
                    open=prices["open"],
                    high=prices["high"],
                    low=prices["low"],
                    close=prices["close"],
                    adj_close=None,  # adjusted closes are not read or cached
                    volume=volume,
                )
            )

        return sorted(bars, key=lambda bar: bar.start)

    def _fetch_latest_once(self, symbol: str) -> Quote:
        yf = self._yfinance()
        # Recent history supplies both the price and the time it belongs to.
        # The quote is stamped with the newest usable bar's own timestamp, not
        # the moment of the fetch, so a stale feed stays visibly stale.
        frame = yf.Ticker(symbol).history(
            period="1d", interval="1m", auto_adjust=False
        )
        if frame is None or frame.empty:
            raise SourceError(f"yfinance returned no quote for {symbol}")

        for stamp, row in reversed(list(frame.iterrows())):
            try:
                price = _price(row["Close"])
            except (KeyError, TypeError, ValueError):
                continue
            if not price.is_finite() or price <= 0:
                continue
            return Quote(
                symbol=symbol,
                price=price,
                # Raises SourceError rather than guessing if the stamp is not
                # a usable datetime.
                timestamp=_utc(stamp),
                source="yfinance",
            )
        raise SourceError(f"yfinance returned no usable quote for {symbol}")
