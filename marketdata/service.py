"""Point-in-time-safe market data on top of a source and a cache."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

from ledger import PriceUnavailable

from .cache import Cache
from .models import Bar, MarketDataConfig, Quote, asset_class, normalize_symbol
from .source import DataSource, SourceError

_INTERVALS = ("1h", "1d")
_INTERVAL_STEP = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}
# How far back get_price_historical looks for the last complete bar.
_HISTORICAL_WINDOWS = {"1h": timedelta(days=7), "1d": timedelta(days=10)}


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"expected a datetime, not {type(value).__name__}")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _floor(value: datetime, interval: str) -> datetime:
    if interval == "1h":
        return value.replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _ceil(value: datetime, interval: str) -> datetime:
    floored = _floor(value, interval)
    return value if floored == value else floored + _INTERVAL_STEP[interval]


def _bar_is_sane(bar: Bar) -> bool:
    for price in (bar.open, bar.high, bar.low, bar.close):
        if not price.is_finite() or price <= 0:
            return False
    if bar.adj_close is not None:
        if not bar.adj_close.is_finite() or bar.adj_close <= 0:
            return False
    return bar.volume.is_finite()


def _missing_from_coverage(
    covered: list[tuple[datetime, datetime]], start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """Sub-ranges of ``[start, end)`` that have never been fetched."""
    gaps: list[tuple[datetime, datetime]] = []
    cursor = start
    for cover_start, cover_end in covered:
        if cover_start > cursor:
            gaps.append((cursor, min(cover_start, end)))
        if cover_end > cursor:
            cursor = cover_end
        if cursor >= end:
            break
    if cursor < end:
        gaps.append((cursor, end))
    return [
        (gap_start, gap_end)
        for gap_start, gap_end in gaps
        if gap_start < gap_end
    ]


class MarketData:
    """Cached, point-in-time-safe access to bars and quotes."""

    def __init__(
        self,
        source: DataSource,
        cache: Cache,
        config: MarketDataConfig | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.source = source
        self.cache = cache
        self.config = config or MarketDataConfig()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return _utc(self._clock())

    def get_bars(
        self,
        symbol: str,
        interval: str,
        start: datetime,
        end: datetime,
        as_of: datetime,
    ) -> list[Bar]:
        symbol = normalize_symbol(symbol)
        if interval not in _INTERVALS:
            raise ValueError(f"unsupported interval {interval!r}; use '1h' or '1d'")
        start = _utc(start)
        end = _utc(end)
        as_of = _utc(as_of)
        if start >= end:
            return []

        # Never ask the source for data after as_of.
        request_start = _floor(start, interval)
        request_end = _ceil(min(end, as_of), interval)
        if request_start >= request_end:
            return []

        now = self._now()
        cached = self.cache.get_bars(symbol, interval, request_start, request_end)
        covered = self.cache.get_coverage(symbol, interval, request_start, request_end)

        fetched: list[Bar] = []
        for gap_start, gap_end in _missing_from_coverage(
            covered, request_start, request_end
        ):
            try:
                rows = self.source.fetch_bars(symbol, interval, gap_start, gap_end)
            except SourceError as exc:
                raise PriceUnavailable(symbol, as_of) from exc
            fetched.extend(rows)
            # Even an empty answer means the range is known, but only settled
            # data may be marked covered: a range this close to the clock can
            # still gain bars, so it is refetched until the delay has passed.
            covered_until = min(gap_end, now - self.config.coverage_settle_delay)
            if gap_start < covered_until:
                self.cache.add_coverage(symbol, interval, gap_start, covered_until)

        usable = [bar for bar in fetched if _bar_is_sane(bar)]
        complete = [bar for bar in usable if bar.end <= now]
        if complete:
            self.cache.put_bars(interval, complete)

        merged = {bar.start: bar for bar in cached}
        merged.update({bar.start: bar for bar in usable})
        visible = [
            bar
            for bar in merged.values()
            if bar.end <= as_of
            and bar.end <= now
            and request_start <= bar.start < request_end
        ]
        visible.sort(key=lambda bar: bar.start)
        if not visible:
            raise PriceUnavailable(symbol, as_of)
        return visible[-self.config.max_bars_returned :]

    def get_quote(self, symbol: str, as_of: datetime) -> Quote:
        symbol = normalize_symbol(symbol)
        as_of = _utc(as_of)

        cached = self.cache.get_quote(symbol)
        if cached is not None:
            quote, fetched_at = cached
            if fetched_at <= as_of <= fetched_at + self.config.quote_cache_ttl:
                self._check_quote(quote, symbol, as_of)
                return quote

        try:
            quote = self.source.fetch_latest(symbol)
        except SourceError as exc:
            raise PriceUnavailable(symbol, as_of) from exc

        self._check_quote(quote, symbol, as_of)
        self.cache.put_quote(symbol, quote, fetched_at=self._now())
        self._check_age(quote, symbol, as_of)
        return quote

    def get_price_historical(self, symbol: str, as_of: datetime) -> Decimal:
        symbol = normalize_symbol(symbol)
        as_of = _utc(as_of)
        for interval in ("1h", "1d"):
            window = _HISTORICAL_WINDOWS[interval]
            try:
                bars = self.get_bars(symbol, interval, as_of - window, as_of, as_of)
            except PriceUnavailable:
                continue
            self._check_price(bars[-1].close, symbol, as_of)
            return bars[-1].close
        raise PriceUnavailable(symbol, as_of)

    # ------------------------------------------------------------------
    # price validation
    # ------------------------------------------------------------------
    @staticmethod
    def _check_price(price: Decimal, symbol: str, as_of: datetime) -> None:
        if not price.is_finite() or price <= 0:
            raise PriceUnavailable(symbol, as_of)

    def _check_price_and_time(
        self,
        quote: Quote,
        symbol: str,
        as_of: datetime,
        tolerance: timedelta = timedelta(0),
    ) -> None:
        self._check_price(quote.price, symbol, as_of)
        # Live feeds can stamp a quote slightly ahead of the caller's clock.
        if quote.timestamp > as_of + tolerance:
            raise PriceUnavailable(symbol, as_of)

    def _check_age(self, quote: Quote, symbol: str, as_of: datetime) -> None:
        max_age = (
            self.config.max_quote_age_crypto
            if asset_class(symbol) == "crypto"
            else self.config.max_quote_age_equity
        )
        if as_of - quote.timestamp > max_age:
            raise PriceUnavailable(symbol, as_of)

    def _check_quote(self, quote: Quote, symbol: str, as_of: datetime) -> None:
        self._check_price_and_time(
            quote, symbol, as_of, self.config.live_future_tolerance
        )
        self._check_age(quote, symbol, as_of)
