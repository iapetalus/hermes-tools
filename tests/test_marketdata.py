"""Tests for the market-data layer.  No test here touches the network."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ledger import Ledger, LedgerConfig, PriceUnavailable
from marketdata import (
    Bar,
    Cache,
    FakeDataSource,
    LedgerPriceAdapter,
    MarketData,
    MarketDataConfig,
    Quote,
    SourceError,
    YFinanceSource,
    asset_class,
)

NOW = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
LATER = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
DAY_ONE = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def cache(tmp_path):
    store = Cache(str(tmp_path / "marketdata.db"))
    yield store
    store.close()


def day_bar(symbol, offset, close="100"):
    start = DAY_ONE + timedelta(days=offset)
    price = Decimal(str(close))
    return Bar(
        symbol,
        start,
        start + timedelta(days=1),
        price,
        price,
        price,
        price,
        None,
        Decimal("1000"),
    )


def hour_bar(symbol, hour, close, day=2):
    start = datetime(2026, 1, day, hour, 0, tzinfo=timezone.utc)
    price = Decimal(str(close))
    return Bar(
        symbol,
        start,
        start + timedelta(hours=1),
        price,
        price,
        price,
        price,
        None,
        Decimal("1000"),
    )


def make_market(
    cache,
    *,
    bars=None,
    quotes=None,
    failures=0,
    config=None,
    clock=None,
    trading_hours=False,
):
    source = FakeDataSource(
        bars=bars,
        quotes=quotes,
        failures=failures,
        trading_hours=trading_hours,
    )
    market = MarketData(source, cache, config=config, clock=clock or (lambda: NOW))
    return source, market


# ---------------------------------------------------------------------------
# decimals, symbols and price validation
# ---------------------------------------------------------------------------
def test_float_prices_become_exact_decimals():
    quote = Quote(" aapl ", 100.1, NOW, "fake")
    assert quote.symbol == "AAPL"
    assert isinstance(quote.price, Decimal)
    assert quote.price == Decimal("100.1")

    bar = Bar(
        "btc-usd",
        NOW - timedelta(hours=1),
        NOW,
        40000.5,
        41000.25,
        39999.75,
        40500.125,
        None,
        12.0,
    )
    assert bar.symbol == "BTC-USD"
    assert bar.adj_close is None  # adjusted closes are not sourced or cached
    assert isinstance(bar.close, Decimal)
    assert bar.close == Decimal("40500.125")
    assert isinstance(bar.volume, Decimal)
    assert bar.volume == Decimal("12.0")


@pytest.mark.parametrize(
    "bad",
    ["NaN", "Infinity", "-Infinity", "0", "-1"],
)
def test_bad_quote_prices_are_unavailable(cache, bad):
    source, market = make_market(
        cache, quotes={"AAPL": Quote("AAPL", Decimal(bad), NOW, "fake")}
    )
    with pytest.raises(PriceUnavailable):
        market.get_quote("AAPL", NOW)
    assert source.quote_calls == ["AAPL"]


def test_bad_bar_prices_are_dropped(cache):
    good = day_bar("AAPL", 0)
    bad = day_bar("AAPL", 1, close="nan")
    _, market = make_market(
        cache,
        bars={("AAPL", "1d"): [good, bad]},
        clock=lambda: LATER,
    )

    bars = market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=3), LATER)
    assert bars == [good]
    assert cache.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=3)) == [good]


def test_symbols_are_normalized_and_asset_class(cache):
    source, market = make_market(
        cache,
        bars={("AAPL", "1d"): [day_bar("AAPL", 0)]},
        quotes={"AAPL": Quote("AAPL", "100", NOW, "fake")},
        clock=lambda: LATER,
    )
    market.get_bars(" aapl ", "1d", DAY_ONE, DAY_ONE + timedelta(days=1), LATER)
    market.get_quote(" aapl ", NOW)

    assert source.bar_calls[0][0] == "AAPL"
    assert source.quote_calls == ["AAPL"]
    assert asset_class(" btc-usd ") == "crypto"
    assert asset_class("AAPL") == "equity"


# ---------------------------------------------------------------------------
# bars: point-in-time safety and caching
# ---------------------------------------------------------------------------
def test_bars_after_as_of_and_incomplete_bars_are_excluded_and_not_cached(cache):
    complete = day_bar("AAPL", 0)  # Jan 1 -> Jan 2
    forming = day_bar("AAPL", 1)  # Jan 2 -> Jan 3: ends after NOW
    _, market = make_market(cache, bars={("AAPL", "1d"): [complete, forming]})

    bars = market.get_bars(
        "AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=3), NOW
    )
    assert bars == [complete]
    assert all(bar.end <= NOW for bar in bars)
    assert cache.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=4)) == [
        complete
    ]


def test_second_identical_request_makes_no_source_calls(cache):
    bars = [day_bar("AAPL", 0), day_bar("AAPL", 1)]
    source, market = make_market(
        cache, bars={("AAPL", "1d"): bars}, clock=lambda: LATER
    )

    first = market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=2), LATER)
    second = market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=2), LATER)

    assert first == second == bars
    assert len(source.bar_calls) == 1


def test_partially_cached_range_fetches_only_missing_part(cache):
    bars = [day_bar("AAPL", offset) for offset in range(4)]
    source, market = make_market(
        cache, bars={("AAPL", "1d"): bars}, clock=lambda: LATER
    )

    market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=2), LATER)
    market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=4), LATER)

    assert len(source.bar_calls) == 2
    _, _, gap_start, gap_end = source.bar_calls[1]
    assert gap_start == DAY_ONE + timedelta(days=2)
    assert gap_end == DAY_ONE + timedelta(days=4)


def test_max_bars_returned_keeps_most_recent(cache):
    bars = [day_bar("AAPL", offset, close=str(100 + offset)) for offset in range(5)]
    as_of = DAY_ONE + timedelta(days=5)  # after every bar has ended
    _, market = make_market(
        cache,
        bars={("AAPL", "1d"): bars},
        config=MarketDataConfig(max_bars_returned=3),
        clock=lambda: as_of,
    )

    result = market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=5), as_of)
    assert [bar.close for bar in result] == [Decimal("102"), Decimal("103"), Decimal("104")]
    assert [bar.start for bar in result] == sorted(bar.start for bar in result)


# ---------------------------------------------------------------------------
# quotes: TTL, staleness, failures
# ---------------------------------------------------------------------------
def test_quote_ttl_controls_cache_use(cache):
    source, market = make_market(
        cache, quotes={"AAPL": Quote("AAPL", "100", NOW, "fake")}
    )

    market.get_quote("AAPL", NOW)
    market.get_quote("AAPL", NOW + timedelta(seconds=30))
    assert source.quote_calls == ["AAPL"]

    market.get_quote("AAPL", NOW + timedelta(seconds=61))
    assert source.quote_calls == ["AAPL", "AAPL"]


@pytest.mark.parametrize(
    ("symbol", "age", "ok"),
    [
        ("AAPL", timedelta(days=5), False),
        ("AAPL", timedelta(days=3), True),
        ("BTC-USD", timedelta(minutes=20), False),
    ],
)
def test_stale_quotes_are_unavailable(cache, symbol, age, ok):
    quote = Quote(symbol, "100", NOW - age, "fake")
    _, market = make_market(cache, quotes={symbol: quote})

    if ok:
        assert market.get_quote(symbol, NOW).price == Decimal("100")
    else:
        with pytest.raises(PriceUnavailable):
            market.get_quote(symbol, NOW)


def test_source_failure_becomes_price_unavailable(cache):
    _, market = make_market(cache, failures=10)

    with pytest.raises(PriceUnavailable):
        market.get_quote("AAPL", NOW)

    adapter = LedgerPriceAdapter(market, "live")
    with pytest.raises(PriceUnavailable):
        adapter.get_price("AAPL", NOW)


# ---------------------------------------------------------------------------
# retries in the network source
# ---------------------------------------------------------------------------
class FlakyYFinanceSource(YFinanceSource):
    def __init__(self, fail_times, sleeps):
        super().__init__(
            config=MarketDataConfig(retries=3, backoff_seconds=1.0),
            sleep=sleeps.append,
        )
        self.fail_times = fail_times
        self.attempts = 0

    def _fetch_latest_once(self, symbol):
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise RuntimeError("network down")
        return Quote(symbol, Decimal("100"), NOW, "yfinance")


def test_yfinance_source_retries_then_succeeds():
    sleeps = []
    source = FlakyYFinanceSource(fail_times=2, sleeps=sleeps)

    quote = source.fetch_latest(" aapl ")

    assert quote.symbol == "AAPL"
    assert quote.price == Decimal("100")
    assert source.attempts == 3
    assert sleeps == [1.0, 2.0]


def test_yfinance_source_gives_up_after_retries(cache):
    sleeps = []
    source = FlakyYFinanceSource(fail_times=5, sleeps=sleeps)

    with pytest.raises(SourceError):
        source.fetch_latest("AAPL")
    assert source.attempts == 3
    assert sleeps == [1.0, 2.0]

    # A fresh instance so its attempt counter starts over, then exhausts.
    market = MarketData(
        FlakyYFinanceSource(fail_times=5, sleeps=[]), cache, clock=lambda: NOW
    )
    with pytest.raises(PriceUnavailable):
        market.get_quote("AAPL", NOW)


class BrokenYFinanceSource(YFinanceSource):
    """Every attempt raises the same error, counting attempts."""

    def __init__(self, error, sleeps):
        super().__init__(
            config=MarketDataConfig(retries=3, backoff_seconds=1.0),
            sleep=sleeps.append,
        )
        self.error = error
        self.attempts = 0

    def _fetch_latest_once(self, symbol):
        self.attempts += 1
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        ValueError("bad start"),
        TypeError("bad type"),
        KeyError("Close"),
        AttributeError("no rows"),
    ],
)
def test_yfinance_source_does_not_retry_deterministic_errors(error):
    sleeps = []
    source = BrokenYFinanceSource(error, sleeps)

    with pytest.raises(SourceError) as info:
        source.fetch_latest("AAPL")

    assert str(error) in str(info.value)
    assert info.value.__cause__ is error
    assert source.attempts == 1
    assert sleeps == []


def test_yfinance_source_retries_transient_errors():
    sleeps = []
    source = BrokenYFinanceSource(RuntimeError("network down"), sleeps)

    with pytest.raises(SourceError):
        source.fetch_latest("AAPL")
    assert source.attempts == 3
    assert sleeps == [1.0, 2.0]


# ---------------------------------------------------------------------------
# yfinance quote timestamps
# ---------------------------------------------------------------------------
class _StubFrame:
    def __init__(self, rows):
        self._rows = rows
        self.empty = not rows

    def iterrows(self):
        return iter(self._rows)


class _StubYFinance:
    """Minimal stand-in for the yfinance module."""

    def __init__(self, rows):
        self.rows = rows

    def Ticker(self, symbol):  # noqa: N802 - mirrors yfinance's API
        rows = self.rows

        class _Ticker:
            def history(self, **kwargs):
                return _StubFrame(rows)

        return _Ticker()


def test_yfinance_quote_timestamp_is_the_last_bar_not_the_fetch_time(monkeypatch):
    last_bar = datetime(2025, 12, 31, 20, 59, tzinfo=timezone.utc)
    rows = [
        (last_bar - timedelta(minutes=1), {"Close": 99.0}),
        (last_bar, {"Close": 100.0}),
    ]
    monkeypatch.setattr(
        YFinanceSource, "_yfinance", staticmethod(lambda: _StubYFinance(rows))
    )

    quote = YFinanceSource().fetch_latest("AAPL")

    assert quote.price == Decimal("100.0")
    assert quote.timestamp == last_bar
    assert quote.timestamp < datetime.now(timezone.utc) - timedelta(days=300)


def test_yfinance_source_silences_the_yfinance_logger():
    yfinance_logger = logging.getLogger("yfinance")
    previous = yfinance_logger.level
    try:
        YFinanceSource()
        assert yfinance_logger.level == logging.CRITICAL
    finally:
        yfinance_logger.setLevel(previous)


def test_yfinance_quote_without_a_usable_timestamp_raises(monkeypatch):
    rows = [("not-a-timestamp", {"Close": 100.0})]
    monkeypatch.setattr(
        YFinanceSource, "_yfinance", staticmethod(lambda: _StubYFinance(rows))
    )

    with pytest.raises(SourceError):
        YFinanceSource().fetch_latest("AAPL")


class _RecordingYFinance:
    """Stand-in module whose tickers record the `history()` arguments."""

    def __init__(self, rows, calls):
        self.rows = rows
        self.calls = calls

    def Ticker(self, symbol):  # noqa: N802 - mirrors yfinance's API
        rows, calls = self.rows, self.calls

        class _Ticker:
            def history(self, **kwargs):
                calls.append(kwargs)
                for key in ("start", "end"):
                    if isinstance(kwargs.get(key), str):
                        # yfinance would reject this with a strict date parser.
                        raise TypeError(f"{key} must not be a string")
                return _StubFrame(rows)

        return _Ticker()


def test_yfinance_bars_pass_timezone_aware_datetimes(monkeypatch):
    calls = []
    rows = [
        (
            NOW,
            {
                "Open": 100.0,
                "High": 101.0,
                "Low": 99.0,
                "Close": 100.5,
                "Volume": 7.0,
            },
        )
    ]
    monkeypatch.setattr(
        YFinanceSource,
        "_yfinance",
        staticmethod(lambda: _RecordingYFinance(rows, calls)),
    )
    start = datetime(2025, 12, 29, 4, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 16, 0, tzinfo=timezone.utc)

    bars = YFinanceSource().fetch_bars(" aapl ", "1h", start, end)

    assert [bar.symbol for bar in bars] == ["AAPL"]
    sent = calls[0]
    for key in ("start", "end"):
        value = sent[key]
        assert not isinstance(value, str)
        assert isinstance(value, datetime)
        assert value.tzinfo is not None
        assert value.utcoffset() == timedelta(0)
    assert sent["start"] == start
    assert sent["end"] == end


def test_yfinance_bar_prices_keep_seven_significant_digits(monkeypatch):
    rows = [
        (
            NOW,
            {
                "Open": 342.67999267578125,
                "High": 342.67999267578125,
                "Low": 0.000012345678,
                "Close": 59365.921875,
                "Volume": 1234.5,
            },
        )
    ]
    monkeypatch.setattr(
        YFinanceSource,
        "_yfinance",
        staticmethod(lambda: _RecordingYFinance(rows, [])),
    )

    bar = YFinanceSource().fetch_bars("AAPL", "1h", NOW, NOW + timedelta(hours=1))[
        0
    ]

    assert bar.open == Decimal("342.68")
    assert bar.high == Decimal("342.68")
    assert bar.close == Decimal("59365.92")
    assert bar.low == Decimal("0.00001234568")
    # Volume is a share count, not a price: it keeps the source's digits.
    assert bar.volume == Decimal("1234.5")


def test_yfinance_quote_price_keeps_seven_significant_digits(monkeypatch):
    rows = [(NOW, {"Close": 342.67999267578125})]
    monkeypatch.setattr(
        YFinanceSource, "_yfinance", staticmethod(lambda: _StubYFinance(rows))
    )

    assert YFinanceSource().fetch_latest("AAPL").price == Decimal("342.68")


# ---------------------------------------------------------------------------
# historical prices and the adapter
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("as_of", [NOW, NOW - timedelta(minutes=30)])
def test_historical_price_uses_last_complete_bar(cache, as_of):
    hourly = [hour_bar("AAPL", hour, str(150 + hour)) for hour in (12, 13, 14, 15)]
    daily = [day_bar("AAPL", 0, close="999")]
    _, market = make_market(
        cache,
        bars={("AAPL", "1h"): hourly, ("AAPL", "1d"): daily},
    )

    # The 15:00-16:00 bar is never used before 16:00, so 14:00's close (164)
    # wins both at 15:00 (just closed) and 15:30 (still forming).
    assert market.get_price_historical("AAPL", as_of) == Decimal("164")


def test_historical_price_falls_back_to_daily(cache):
    daily = [day_bar("AAPL", 0, close="99"), day_bar("AAPL", 1, close="111")]
    _, market = make_market(cache, bars={("AAPL", "1d"): daily})

    # Jan 2's bar ends Jan 3, after as_of, so the Jan 1 close is the answer.
    assert market.get_price_historical("AAPL", NOW) == Decimal("99")


def test_adapter_live_and_historical(cache, caplog):
    _, market = make_market(
        cache,
        bars={("AAPL", "1d"): [day_bar("AAPL", 0, close="100")]},
        quotes={"AAPL": Quote("AAPL", "101", NOW, "fake")},
    )

    assert LedgerPriceAdapter(market, "live").get_price("AAPL", NOW) == Decimal("101")
    assert LedgerPriceAdapter(market, "historical").get_price("AAPL", NOW) == Decimal(
        "100"
    )

    with caplog.at_level(logging.WARNING, logger="marketdata.adapter"):
        with pytest.raises(PriceUnavailable):
            LedgerPriceAdapter(market, "live").get_price("MSFT", NOW)
    assert any(record.exc_info for record in caplog.records)

    with pytest.raises(ValueError):
        LedgerPriceAdapter(market, "sideways")


# ---------------------------------------------------------------------------
# coverage tracking and trading hours
# ---------------------------------------------------------------------------
JAN_2 = datetime(2026, 1, 2, tzinfo=timezone.utc)  # Friday
JAN_6 = datetime(2026, 1, 6, 12, 0, tzinfo=timezone.utc)  # Tuesday


def test_warm_cache_over_weekend_makes_no_source_calls(cache):
    bars = [day_bar("AAPL", 1), day_bar("AAPL", 4)]  # Friday, Monday
    source, market = make_market(
        cache,
        bars={("AAPL", "1d"): bars},
        clock=lambda: JAN_6,
        trading_hours=True,
    )

    start = DAY_ONE + timedelta(days=1)
    end = DAY_ONE + timedelta(days=5)
    first = market.get_bars("AAPL", "1d", start, end, JAN_6)
    second = market.get_bars("AAPL", "1d", start, end, JAN_6)

    assert first == second == bars
    assert len(source.bar_calls) == 1  # the weekend gap was not refetched


def test_range_ending_on_sunday_works(cache):
    friday = day_bar("AAPL", 1)
    sunday_night = datetime(2026, 1, 4, 23, 0, tzinfo=timezone.utc)
    source, market = make_market(
        cache,
        bars={("AAPL", "1d"): [friday]},
        clock=lambda: JAN_6,
        trading_hours=True,
    )

    start = DAY_ONE + timedelta(days=1)
    cold = market.get_bars("AAPL", "1d", start, sunday_night, JAN_6)
    warm = market.get_bars("AAPL", "1d", start, sunday_night, JAN_6)

    assert cold == warm == [friday]
    assert len(source.bar_calls) == 1


def test_daily_bars_with_shifted_start_do_not_refetch(cache):
    def shifted(day, hour, close):
        start = datetime(2026, 3, day, hour, tzinfo=timezone.utc)
        price = Decimal(close)
        return Bar(
            "AAPL",
            start,
            start + timedelta(days=1),
            price,
            price,
            price,
            price,
            None,
            Decimal("1000"),
        )

    # Mar 9 2026 is the first weekday after the US DST change (04:00 -> 05:00).
    bars = [
        shifted(5, 4, "100"),
        shifted(6, 4, "101"),
        shifted(9, 5, "102"),
        shifted(10, 5, "103"),
    ]
    as_of = datetime(2026, 3, 13, 12, 0, tzinfo=timezone.utc)
    source, market = make_market(
        cache, bars={("AAPL", "1d"): bars}, clock=lambda: as_of, trading_hours=True
    )

    start = datetime(2026, 3, 5, tzinfo=timezone.utc)
    end = datetime(2026, 3, 12, tzinfo=timezone.utc)
    first = market.get_bars("AAPL", "1d", start, end, as_of)
    second = market.get_bars("AAPL", "1d", start, end, as_of)

    assert len(source.bar_calls) == 1  # no refetch loop from the shifted starts
    assert first == second
    assert first[0].start.hour == 4
    assert first[-1].start.hour == 5


def test_historical_price_on_sunday_uses_fridays_last_hour(cache):
    friday = [hour_bar("AAPL", hour, str(100 + hour)) for hour in range(14, 21)]
    monday = [hour_bar("AAPL", 14, "999", day=5)]
    sunday = datetime(2026, 1, 4, 18, 0, tzinfo=timezone.utc)
    _, market = make_market(
        cache,
        bars={("AAPL", "1h"): friday + monday},
        clock=lambda: sunday,
        trading_hours=True,
    )

    assert market.get_price_historical("AAPL", sunday) == Decimal("120")


def test_empty_gap_is_not_an_error_but_empty_window_is(cache):
    as_of = datetime(2026, 1, 20, tzinfo=timezone.utc)
    jan_one = day_bar("AAPL", 0)
    source, market = make_market(
        cache, bars={("AAPL", "1d"): [jan_one]}, clock=lambda: as_of
    )

    assert market.get_bars(
        "AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=1), as_of
    ) == [jan_one]

    widened = market.get_bars(
        "AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=2), as_of
    )
    assert widened == [jan_one]  # the empty gap fetch returned []
    assert len(source.bar_calls) == 2
    assert source.bar_calls[1][2:] == (
        DAY_ONE + timedelta(days=1),
        DAY_ONE + timedelta(days=2),
    )

    # Repeating a covered window (adjacent coverage was merged) fetches nothing.
    assert market.get_bars(
        "AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=2), as_of
    ) == [jan_one]
    assert len(source.bar_calls) == 2

    with pytest.raises(PriceUnavailable):
        market.get_bars(
            "AAPL",
            "1d",
            DAY_ONE + timedelta(days=9),
            DAY_ONE + timedelta(days=10),
            as_of,
        )


def test_source_failure_on_a_gap_raises(cache):
    _, market = make_market(cache, failures=1)

    with pytest.raises(PriceUnavailable):
        market.get_bars("AAPL", "1d", DAY_ONE, DAY_ONE + timedelta(days=1), LATER)


@pytest.mark.parametrize(
    ("offset", "accepted"),
    [(timedelta(seconds=10), True), (timedelta(minutes=2), False)],
)
def test_live_quote_future_tolerance(cache, offset, accepted):
    quote = Quote("AAPL", "100", NOW + offset, "fake")
    _, market = make_market(cache, quotes={"AAPL": quote})

    if accepted:
        assert market.get_quote("AAPL", NOW).price == Decimal("100")
    else:
        with pytest.raises(PriceUnavailable):
            market.get_quote("AAPL", NOW)


# ---------------------------------------------------------------------------
# coverage settle delay
# ---------------------------------------------------------------------------
class FirstEmptySource:
    """A source that answers with no bars once, then serves the real ones."""

    def __init__(self, bars):
        self.bars = list(bars)
        self.bar_calls = []

    def fetch_bars(self, symbol, interval, start, end):
        self.bar_calls.append((symbol, interval, start, end))
        if len(self.bar_calls) == 1:
            return []
        return [bar for bar in self.bars if start <= bar.start < end]

    def fetch_latest(self, symbol):
        raise SourceError("not used")


def test_recent_empty_gap_is_refetched_until_it_settles(cache):
    now = [NOW]
    bar = hour_bar("AAPL", 14, "100", day=2)  # Jan 2, 14:00-15:00
    source = FirstEmptySource([bar])
    market = MarketData(source, cache, clock=lambda: now[0])
    start = datetime(2026, 1, 2, 14, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)

    with pytest.raises(PriceUnavailable):
        market.get_bars("AAPL", "1h", start, end, NOW)
    assert len(source.bar_calls) == 1

    # The empty gap ends inside the settle window, so it was not marked covered
    # and the next call asks the source again, this time receiving the bar.
    assert market.get_bars("AAPL", "1h", start, end, NOW) == [bar]
    assert len(source.bar_calls) == 2


def test_settled_empty_gap_is_marked_covered(cache):
    now = [NOW]
    source = FakeDataSource()  # every fetch answers with no bars
    market = MarketData(source, cache, clock=lambda: now[0])
    start = datetime(2026, 1, 2, 14, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)

    with pytest.raises(PriceUnavailable):
        market.get_bars("AAPL", "1h", start, end, NOW)
    assert len(source.bar_calls) == 1  # inside the settle window: not covered

    now[0] = NOW + timedelta(days=1)  # comfortably past the 6-hour settle delay
    with pytest.raises(PriceUnavailable):
        market.get_bars("AAPL", "1h", start, end, NOW)
    assert len(source.bar_calls) == 2  # refetched once, now marked covered

    with pytest.raises(PriceUnavailable):
        market.get_bars("AAPL", "1h", start, end, NOW)
    assert len(source.bar_calls) == 2  # settled ranges are never refetched


def test_coverage_settle_delay_is_validated():
    assert MarketDataConfig().coverage_settle_delay == timedelta(hours=6)
    with pytest.raises(ValueError):
        MarketDataConfig(coverage_settle_delay=timedelta(seconds=-1))


# ---------------------------------------------------------------------------
# ledger integration
# ---------------------------------------------------------------------------
def test_ledger_price_adapter_buys_and_reports_portfolio(tmp_path):
    cache = Cache(str(tmp_path / "marketdata.db"))
    quote = Quote("AAPL", Decimal("100"), NOW, "fake")
    source = FakeDataSource(quotes={"AAPL": quote})
    market = MarketData(source, cache, clock=lambda: NOW)
    adapter = LedgerPriceAdapter(market, "live")
    ledger = Ledger(str(tmp_path / "paper.db"), adapter, LedgerConfig())

    result = ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=NOW)

    assert result["status"] == "FILLED"
    assert result["fill"]["price"] == Decimal("100.05")  # 5 bps slippage

    portfolio = ledger.get_portfolio(NOW)
    assert portfolio["cash"] == Decimal("98999.5")
    position = portfolio["positions"][0]
    assert position["symbol"] == "AAPL"
    assert position["qty"] == Decimal("10")
    assert position["last_price"] == Decimal("100")
    assert position["stale"] is False
    assert ledger.check_invariants() == []

    ledger.close()
    cache.close()


@pytest.mark.network
def test_yfinance_live_smoke(tmp_path):
    pytest.importorskip("yfinance")
    source = YFinanceSource()
    cache = Cache(str(tmp_path / "marketdata.db"))
    market = MarketData(source, cache)
    quote = market.get_quote("AAPL", datetime.now(timezone.utc))
    assert quote.price > 0

    for interval, days in (("1h", 5), ("1d", 30)):
        end = datetime.now(timezone.utc)
        bars = source.fetch_bars("AAPL", interval, end - timedelta(days=days), end)
        assert bars, f"no live {interval} bars for AAPL"
        for bar in bars:
            assert bar.start.tzinfo is not None
            assert bar.start.utcoffset() == timedelta(0)
            assert bar.end.tzinfo is not None
            assert bar.end.utcoffset() == timedelta(0)
            assert isinstance(bar.close, Decimal)
            assert bar.open > 0 and bar.high > 0 and bar.low > 0 and bar.close > 0
        assert bars == sorted(bars, key=lambda bar: bar.start)
        assert all(
            earlier.start < later.start for earlier, later in zip(bars, bars[1:])
        )
    cache.close()
