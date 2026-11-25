"""Tests for the risk guard: rules, stops, breaker, config and end-to-end."""

from __future__ import annotations

import os
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from journal import Journal
from ledger import FakePriceProvider, Ledger, LedgerConfig
from risk import (
    ConfigError,
    PortfolioUnavailable,
    RiskConfig,
    RiskGuard,
    load_config,
    write_default_config,
)
from risk.show_config import main as show_config_main
from risk.show_config import render as render_config

T0 = datetime(2026, 3, 2, 14, 0, tzinfo=timezone.utc)  # Monday
JOURNAL_T0 = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# config-writing helpers
# ---------------------------------------------------------------------------
DEFAULTS = {
    "max_position_pct": 0.20,
    "max_invested_pct": 0.80,
    "max_open_positions": 8,
    "max_trades_per_day": 5,
    "require_stop": True,
    "max_loss_per_trade_pct": 0.02,
    "auto_execute_stops": True,
    "daily_loss_pct": 0.05,
    "require_journal_entry": True,
    "trading_day_timezone": "America/New_York",
}

SECTIONS = {
    "limits": [
        "max_position_pct",
        "max_invested_pct",
        "max_open_positions",
        "max_trades_per_day",
    ],
    "stops": ["require_stop", "max_loss_per_trade_pct", "auto_execute_stops"],
    "circuit_breaker": ["daily_loss_pct"],
    "rules": ["require_journal_entry", "trading_day_timezone"],
}


def write_config(path, *, extra: str = "", **overrides):
    data = {**DEFAULTS, **overrides}
    chunks: list[str] = []
    for section, keys in SECTIONS.items():
        chunks.append(f"[{section}]")
        for key in keys:
            value = data[key]
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, str):
                rendered = f'"{value}"'
            else:
                rendered = str(value)
            chunks.append(f"{key} = {rendered}")
        chunks.append("")
    if extra:
        chunks.append(extra)
    path.write_text("\n".join(chunks), encoding="utf-8")
    return path


def bump_mtime(path):
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))


@pytest.fixture
def config_path(tmp_path):
    return write_config(tmp_path / "risk_config.toml")


@pytest.fixture
def book(tmp_path):
    prices = FakePriceProvider(
        {"AAPL": "100", "MSFT": "100", "NVDA": "100", "BTC-USD": "100"}
    )
    ledger = Ledger(
        str(tmp_path / "paper.db"),
        prices,
        LedgerConfig(
            starting_cash=Decimal("100000"),
            slippage_bps=Decimal("0"),
        ),
    )
    yield ledger, prices
    ledger.close()


@pytest.fixture
def journal(tmp_path):
    store = Journal(str(tmp_path / "journal.db"))
    yield store
    store.close()


@pytest.fixture
def make_guard(tmp_path):
    guards: list[RiskGuard] = []

    def make(config, ledger, prices, journal_store=None, name="risk.db"):
        guard = RiskGuard(
            config,
            ledger,
            prices,
            str(tmp_path / name),
            journal_store,
        )
        guards.append(guard)
        return guard

    yield make
    for guard in guards:
        guard.close()


def ledger_order(ledger, prices, symbol, side, qty, price, minute):
    prices.set_price(symbol, price)
    return ledger.place_order(
        symbol, side, Decimal(str(qty)), "MARKET", as_of=at(minute)
    )


def thesis(journal, symbol="AAPL", minute=0):
    result = journal.write_entry(
        "thesis",
        "Thesis",
        "Body",
        symbol=symbol,
        confidence_pct=60,
        invalidation="Guidance cut",
        horizon_days=30,
        as_of=JOURNAL_T0 + timedelta(minutes=minute),
    )
    assert result["ok"]
    return result["entry_id"]


def rules(result):
    return {violation["rule"] for violation in result["violations"]}


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
def test_defaults_load_back(tmp_path):
    path = tmp_path / "default.toml"
    write_default_config(path)
    config = load_config(path)

    assert config == RiskConfig()
    assert config.fingerprint() == RiskConfig().fingerprint()
    assert config.max_position_pct == Decimal("0.2")
    assert config.max_invested_pct == Decimal("0.8")
    assert "#" in path.read_text(encoding="utf-8")


def test_overrides_and_fingerprint_changes(tmp_path):
    base = load_config(write_config(tmp_path / "base.toml"))

    override = load_config(
        write_config(
            tmp_path / "override.toml",
            max_position_pct=0.30,
            max_open_positions=3,
            require_stop=False,
            trading_day_timezone="UTC",
        )
    )

    assert override.max_position_pct == Decimal("0.3")
    assert override.max_open_positions == 3
    assert override.require_stop is False
    assert override.trading_day_timezone == "UTC"
    assert override.fingerprint() != base.fingerprint()


def test_fingerprint_is_stable_across_formatting(tmp_path):
    first = load_config(write_config(tmp_path / "a.toml"))
    second = load_config(
        write_config(tmp_path / "b.toml", extra="# a comment\n")
    )
    assert first.fingerprint() == second.fingerprint()


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_open_positions": 2.5},
        {"require_stop": "yes"},
        {"max_position_pct": "high"},
        {"trading_day_timezone": 5},
        {"max_position_pct": 0},
        {"daily_loss_pct": 1.5},
        {"max_position_pct": 0.50, "max_invested_pct": 0.20},
        {"trading_day_timezone": "Mars/Olympus"},
    ],
)
def test_config_validation_rejects_bad_values(tmp_path, overrides):
    path = write_config(tmp_path / "bad.toml", **overrides)
    with pytest.raises(ConfigError):
        load_config(path)


def test_config_rejects_unknown_keys_and_sections(tmp_path):
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(write_config(tmp_path / "key.toml", extra="bogus = 1"))

    with pytest.raises(ConfigError, match="unknown section"):
        load_config(
            write_config(tmp_path / "section.toml", extra="[surprise]\nx = 1")
        )


def test_config_rejects_invalid_toml_and_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(write_config(tmp_path / "broken.toml", extra="this is not toml"))

    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.toml")


def test_config_error_keeps_previous_valid_config(
    tmp_path, book, make_guard
):
    ledger, prices = book
    path = write_config(tmp_path / "risk_config.toml", require_journal_entry=False)
    guard = make_guard(path, ledger, prices)

    first = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(0))
    assert first["allowed"] is True
    assert first["config_fingerprint"] == load_config(path).fingerprint()

    write_config(path, max_position_pct=0.30, require_journal_entry=False)
    bump_mtime(path)
    second = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(1))
    assert second["allowed"] is True
    assert second["config_fingerprint"] == load_config(path).fingerprint()
    assert second["config_fingerprint"] != first["config_fingerprint"]

    write_config(
        path,
        max_position_pct=0.30,
        require_journal_entry=False,
        extra="bogus = 1",
    )
    bump_mtime(path)
    third = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(2))

    assert third["allowed"] is True
    assert "config_error" in third
    # The last valid config (mtime before the broken edit) is still in force.
    assert third["config_fingerprint"] == second["config_fingerprint"]


def test_show_config_renders_effective_values(tmp_path):
    path = write_config(tmp_path / "risk_config.toml")
    output = render_config(path)
    assert "max_position_pct" in output
    assert "fingerprint" in output
    assert show_config_main([str(path)]) == 0
    assert show_config_main([str(tmp_path / "missing.toml")]) == 1


# ---------------------------------------------------------------------------
# position / invested / count rules
# ---------------------------------------------------------------------------
def test_max_position_pct_boundary(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml", require_stop=False, require_journal_entry=False
        ),
        ledger,
        prices,
    )

    exact = guard.check_order("AAPL", "BUY", Decimal("200"), as_of=at(0))
    assert exact["allowed"] is True

    over = guard.check_order("AAPL", "BUY", Decimal("200.01"), as_of=at(1))
    assert over["allowed"] is False
    assert rules(over) == {"MAX_POSITION_PCT"}


def test_max_invested_pct_boundary(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.8,
            max_invested_pct=0.8,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )
    ledger_order(ledger, prices, "AAPL", "BUY", 100, "100", 0)

    exact = guard.check_order("MSFT", "BUY", Decimal("700"), as_of=at(1))
    assert exact["allowed"] is True

    over = guard.check_order("MSFT", "BUY", Decimal("700.01"), as_of=at(2))
    assert over["allowed"] is False
    assert rules(over) == {"MAX_INVESTED_PCT"}


def test_max_open_positions_boundary(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            max_open_positions=2,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )
    ledger_order(ledger, prices, "AAPL", "BUY", 1, "100", 0)
    ledger_order(ledger, prices, "MSFT", "BUY", 1, "100", 1)

    existing = guard.check_order("AAPL", "BUY", Decimal("1"), as_of=at(2))
    assert existing["allowed"] is True

    new_symbol = guard.check_order("NVDA", "BUY", Decimal("1"), as_of=at(3))
    assert new_symbol["allowed"] is False
    assert rules(new_symbol) == {"MAX_OPEN_POSITIONS"}


def test_max_trades_per_day_boundary_and_rejections_do_not_count(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            max_trades_per_day=2,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    ledger_order(ledger, prices, "AAPL", "BUY", 1, "100", 0)
    rejected = ledger.place_order(
        "MSFT", "BUY", Decimal("0"), "MARKET", as_of=at(1)
    )
    assert rejected["status"] == "REJECTED"

    # One counted BUY plus one rejected order: still room for another BUY.
    allowed = guard.check_order("MSFT", "BUY", Decimal("1"), as_of=at(2))
    assert allowed["allowed"] is True

    ledger_order(ledger, prices, "MSFT", "BUY", 1, "100", 3)
    over = guard.check_order("NVDA", "BUY", Decimal("1"), as_of=at(4))
    assert over["allowed"] is False
    assert rules(over) == {"MAX_TRADES_PER_DAY"}


def test_trades_per_day_uses_new_york_calendar_across_dst(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_trades_per_day=1,
            max_position_pct=1.0,
            max_invested_pct=1.0,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    # 2026-11-01 is a DST change date in New York (EDT -> EST at 06:00Z).
    # 03:00Z is 23:00 on Oct 31 EDT; 04:00Z is 00:00 on Nov 1 EDT.
    prices.set_price("AAPL", "100")
    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=datetime(2026, 11, 1, 3, 0, tzinfo=timezone.utc))

    same_day = guard.check_order(
        "MSFT",
        "BUY",
        Decimal("1"),
        as_of=datetime(2026, 11, 1, 3, 59, tzinfo=timezone.utc),
    )
    assert rules(same_day) == {"MAX_TRADES_PER_DAY"}

    next_day = guard.check_order(
        "MSFT",
        "BUY",
        Decimal("1"),
        as_of=datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc),
    )
    assert next_day["allowed"] is True

    # The other DST date, around midnight in the spring-forward zone.
    assert (
        guard.record_equity_snapshot(
            as_of=datetime(2026, 3, 8, 4, 59, tzinfo=timezone.utc)
        )["day"]
        == "2026-03-07"
    )
    assert (
        guard.record_equity_snapshot(
            as_of=datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)
        )["day"]
        == "2026-03-08"
    )


def test_all_violations_are_reported_together(
    tmp_path, book, journal, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_open_positions=1,
        ),
        ledger,
        prices,
        journal,
    )
    ledger_order(ledger, prices, "AAPL", "BUY", 1, "100", 0)
    thesis(journal, symbol="AAPL")

    result = guard.check_order(
        "NVDA", "BUY", Decimal("300"), as_of=at(1)
    )

    assert result["allowed"] is False
    assert rules(result) == {
        "MAX_POSITION_PCT",
        "MAX_OPEN_POSITIONS",
        "STOP_REQUIRED",
        "JOURNAL_ENTRY_MISSING",
    }


# ---------------------------------------------------------------------------
# stops in checks
# ---------------------------------------------------------------------------
def test_stop_required_invalid_and_not_below_price(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            require_stop=True,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    missing = guard.check_order("AAPL", "BUY", Decimal("10"), as_of=at(0))
    assert rules(missing) == {"STOP_REQUIRED"}

    at_price = guard.check_order(
        "AAPL", "BUY", Decimal("10"), stop_price=Decimal("100"), as_of=at(1)
    )
    assert "STOP_NOT_BELOW_PRICE" in rules(at_price)

    zero = guard.check_order(
        "AAPL", "BUY", Decimal("10"), stop_price=Decimal("0"), as_of=at(2)
    )
    assert "STOP_INVALID" in rules(zero)

    nan = guard.check_order(
        "AAPL", "BUY", Decimal("10"), stop_price=Decimal("NaN"), as_of=at(3)
    )
    assert "STOP_INVALID" in rules(nan)


def test_stop_cannot_be_lowered_by_a_later_buy(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )

    first = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    assert first["status"] == "FILLED"

    raised = guard.check_order(
        "AAPL", "BUY", Decimal("1"), stop_price=Decimal("95"), as_of=at(1)
    )
    assert "STOP_LOWERED" not in rules(raised)

    lowered = guard.check_order(
        "AAPL", "BUY", Decimal("1"), stop_price=Decimal("85"), as_of=at(2)
    )
    assert "STOP_LOWERED" in rules(lowered)


def test_max_loss_per_trade_boundary(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=True,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    # (100 - 90) * 200 / 100000 = exactly 2%.
    exact = guard.check_order(
        "AAPL",
        "BUY",
        Decimal("200"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    assert exact["allowed"] is True

    # One cent lower stop: (100 - 89.99) * 200 / 100000 = 2.002%.
    over = guard.check_order(
        "AAPL",
        "BUY",
        Decimal("200"),
        stop_price=Decimal("89.99"),
        as_of=at(1),
    )
    assert over["allowed"] is False
    assert "MAX_LOSS_PER_TRADE" in rules(over)


# ---------------------------------------------------------------------------
# circuit breaker
# ---------------------------------------------------------------------------
def test_circuit_breaker_trips_exactly_at_the_limit_and_allows_sells(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    snapshot = guard.record_equity_snapshot(as_of=at(0))
    assert snapshot["equity"] == Decimal("100000")
    ledger_order(ledger, prices, "AAPL", "BUY", 100, "100", 1)

    # 90,000 cash + 100 * 50 = 95,000 = exactly -5%.
    prices.set_price("AAPL", "50")
    tripped = guard.check_order("AAPL", "BUY", Decimal("1"), as_of=at(2))
    assert tripped["allowed"] is False
    assert "CIRCUIT_BREAKER" in rules(tripped)

    sell = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(3))
    assert sell["allowed"] is True

    # A cent above the threshold does not trip.
    prices.set_price("AAPL", "50.0001")
    just_above = guard.check_order("AAPL", "BUY", Decimal("1"), as_of=at(4))
    assert "CIRCUIT_BREAKER" not in rules(just_above)


def test_day_start_equity_first_value_wins_and_resets_next_day(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    assert guard.record_equity_snapshot(as_of=at(0))["recorded"] is True
    ledger_order(ledger, prices, "AAPL", "BUY", 100, "100", 1)
    prices.set_price("AAPL", "50")

    again = guard.record_equity_snapshot(as_of=at(2))
    assert again["recorded"] is False
    assert again["equity"] == Decimal("95000")
    assert guard.store.get_day_start("2026-03-02")["equity"] == Decimal("100000")

    next_day = at(0) + timedelta(days=1)
    assert guard.record_equity_snapshot(as_of=next_day)["recorded"] is True
    check = guard.check_order("AAPL", "BUY", Decimal("1"), as_of=next_day)
    assert "CIRCUIT_BREAKER" not in rules(check)


# ---------------------------------------------------------------------------
# fail-safe paths
# ---------------------------------------------------------------------------
def test_unavailable_price_rejects_a_buy(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    missing = guard.check_order("ZZZ", "BUY", Decimal("1"), as_of=at(0))
    assert missing["allowed"] is False
    assert "PRICE_UNAVAILABLE" in rules(missing)

    limit = guard.check_order(
        "ZZZ",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("50"),
        as_of=at(1),
    )
    assert limit["allowed"] is True


def test_non_positive_equity_rejects_a_buy(tmp_path, make_guard):
    prices = FakePriceProvider({"AAPL": "100"})
    ledger = Ledger(
        ":memory:",
        prices,
        LedgerConfig(starting_cash=Decimal("0"), slippage_bps=Decimal("0")),
    )
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    result = guard.check_order("AAPL", "BUY", Decimal("1"), as_of=at(0))
    assert result["allowed"] is False
    assert "EQUITY_NOT_POSITIVE" in rules(result)
    ledger.close()


# ---------------------------------------------------------------------------
# pending / active stops
# ---------------------------------------------------------------------------
def test_pending_stop_activates_after_a_limit_buy_fills(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )

    placed = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        "LIMIT",
        limit_price=Decimal("95"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    assert placed["status"] == "OPEN"
    assert guard.store.get_stop("AAPL") is None
    assert [p["order_id"] for p in guard.store.pending_stops()] == [placed["order_id"]]

    assert guard.sync_stops(as_of=at(1))["activated"] == []
    assert len(guard.store.pending_stops()) == 1

    prices.set_price("AAPL", "94")
    assert ledger.process_open_orders(at(2))[0]["status"] == "FILLED"

    synced = guard.sync_stops(as_of=at(3))
    assert len(synced["activated"]) == 1
    active = guard.store.get_stop("AAPL")
    assert active["stop_price"] == Decimal("90")
    assert active["entry_order_id"] == placed["order_id"]
    assert guard.store.pending_stops() == []


def test_pending_stop_is_dropped_for_a_cancelled_order(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )

    placed = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        "LIMIT",
        limit_price=Decimal("95"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    ledger.cancel_order(placed["order_id"], at(1))

    synced = guard.sync_stops(as_of=at(2))
    assert synced["dropped"][0]["reason"] == "CANCELLED"
    assert guard.store.pending_stops() == []
    assert guard.store.get_stop("AAPL") is None


def test_active_stop_is_deleted_after_the_position_is_sold(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )

    guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    ledger_order(ledger, prices, "AAPL", "SELL", 10, "110", 1)

    synced = guard.sync_stops(as_of=at(2))
    assert [item["symbol"] for item in synced["removed"]] == ["AAPL"]
    assert guard.store.get_stop("AAPL") is None


def test_raise_stop_only_moves_up_and_stays_below_price(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )
    guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )

    raised = guard.raise_stop("AAPL", Decimal("95"), as_of=at(1))
    assert raised["ok"] is True
    assert raised["previous_stop"] == Decimal("90")
    assert guard.store.get_stop("AAPL")["stop_price"] == Decimal("95")

    assert guard.raise_stop("AAPL", Decimal("95"), as_of=at(2))["reason"] == "NOT_HIGHER"
    assert (
        guard.raise_stop("AAPL", Decimal("100"), as_of=at(3))["reason"]
        == "STOP_NOT_BELOW_PRICE"
    )
    assert guard.raise_stop("AAPL", Decimal("0"), as_of=at(4))["reason"] == "INVALID_STOP"
    assert guard.raise_stop("MSFT", Decimal("50"), as_of=at(5))["reason"] == "NO_STOP"

    guard._live_price = lambda symbol, as_of: None
    assert (
        guard.raise_stop("AAPL", Decimal("96"), as_of=at(6))["reason"]
        == "PRICE_UNAVAILABLE"
    )


def test_check_stops_reports_hits_and_unprotected_positions(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )
    guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("95"),
        as_of=at(0),
    )
    guard.guarded_place_order(
        "MSFT", "BUY", Decimal("5"), as_of=at(1)
    )

    prices.set_price("AAPL", "100")
    assert guard.check_stops(as_of=at(2)) == [
        {"symbol": "MSFT", "qty": Decimal("5"), "stop_price": None, "price": Decimal("100")}
    ]

    prices.set_price("AAPL", "95")
    hits = guard.check_stops(as_of=at(3))
    assert [hit["symbol"] for hit in hits] == ["AAPL", "MSFT"]
    assert hits[0]["stop_price"] == Decimal("95")

    prices.set_price("AAPL", "94.99")
    below = guard.check_stops(as_of=at(4))
    assert [hit["symbol"] for hit in below] == ["AAPL", "MSFT"]


def test_execute_stops_sells_and_journals(tmp_path, book, journal, make_guard):
    ledger, prices = book
    guard = make_guard(
        tmp_path / "risk_config.toml", ledger, prices, journal
    )
    entry_id = thesis(journal, symbol="AAPL")
    placed = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("95"),
        journal_entry_id=entry_id,
        as_of=at(0),
    )
    assert placed["status"] == "FILLED"

    prices.set_price("AAPL", "94")
    actions = guard.execute_stops(as_of=at(1))

    assert len(actions) == 1
    action = actions[0]
    assert action["symbol"] == "AAPL"
    assert action["status"] == "FILLED"
    assert action["journal_entry_id"] is not None
    assert action["warnings"] == []

    portfolio = ledger.get_portfolio(at(1))
    assert all(position["symbol"] != "AAPL" for position in portfolio["positions"])
    assert guard.store.get_stop("AAPL") is None
    assert ledger.check_invariants() == []

    exit_entry = journal.get_entry(action["journal_entry_id"])
    assert exit_entry["kind"] == "exit"
    assert exit_entry["title"] == "Stop triggered: AAPL"
    assert [e["id"] for e in journal.entries_for_order(action["order_id"])] == [
        action["journal_entry_id"]
    ]


def test_execute_stops_does_nothing_when_disabled(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            auto_execute_stops=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )
    guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("95"),
        as_of=at(0),
    )
    prices.set_price("AAPL", "94")

    assert guard.execute_stops(as_of=at(1)) == []
    assert ledger.get_portfolio(at(1))["positions"][0]["qty"] == Decimal("10")


# ---------------------------------------------------------------------------
# guarded placement
# ---------------------------------------------------------------------------
def test_risk_rejection_changes_nothing_in_the_ledger(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=True,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    result = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("10"), as_of=at(0)
    )

    assert result["status"] == "REJECTED_BY_RISK"
    assert "STOP_REQUIRED" in rules(result)
    assert ledger.get_orders() == []
    assert ledger.get_portfolio(at(0))["cash"] == Decimal("100000")
    decisions = guard.store.recent_decisions()
    assert len(decisions) == 1
    assert decisions[0]["allowed"] is False


def test_journal_requirement_and_wrong_kind(tmp_path, book, journal, make_guard):
    ledger, prices = book
    guard = make_guard(
        tmp_path / "risk_config.toml", ledger, prices, journal
    )
    note = journal.write_entry("note", "Note", "Body", as_of=JOURNAL_T0)["entry_id"]

    wrong = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        journal_entry_id=note,
        as_of=at(0),
    )
    assert wrong["status"] == "REJECTED_BY_RISK"
    assert "JOURNAL_WRONG_KIND" in rules(wrong)
    assert ledger.get_orders() == []

    entry_id = thesis(journal, symbol="AAPL", minute=1)
    good = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        journal_entry_id=entry_id,
        as_of=at(1),
    )

    assert good["status"] == "FILLED"
    assert good["warnings"] == []
    assert [e["id"] for e in journal.entries_for_order(good["order_id"])] == [entry_id]
    assert guard.store.get_stop("AAPL")["entry_order_id"] == good["order_id"]


def test_stop_write_failure_is_surfaced_as_a_warning(
    tmp_path, book, make_guard, monkeypatch
):
    ledger, prices = book
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml", require_journal_entry=False),
        ledger,
        prices,
    )

    def explode(*args, **kwargs):
        raise RuntimeError("disk full")

    original_set_stop = guard.store.set_stop
    monkeypatch.setattr(guard.store, "set_stop", explode)
    result = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )

    assert result["status"] == "FILLED"
    assert any("stop write failed" in warning for warning in result["warnings"])

    # The position exists without protection; set_stop can still add one.
    monkeypatch.setattr(guard.store, "set_stop", original_set_stop)
    assert guard.check_stops(as_of=at(1)) == [
        {
            "symbol": "AAPL",
            "qty": Decimal("10"),
            "stop_price": None,
            "price": Decimal("100"),
        }
    ]

    protected = guard.set_stop("AAPL", Decimal("90"), as_of=at(2))
    assert protected == {
        "ok": True,
        "symbol": "AAPL",
        "stop_price": Decimal("90"),
    }
    assert guard.store.get_stop("AAPL")["stop_price"] == Decimal("90")

    prices.set_price("AAPL", "89")
    assert guard.check_stops(as_of=at(3)) == [
        {
            "symbol": "AAPL",
            "qty": Decimal("10"),
            "stop_price": Decimal("90"),
            "price": Decimal("89"),
        }
    ]


def test_journal_link_failure_is_surfaced_as_a_warning(
    tmp_path, book, journal, make_guard, monkeypatch
):
    ledger, prices = book
    guard = make_guard(
        tmp_path / "risk_config.toml", ledger, prices, journal
    )
    entry_id = thesis(journal, symbol="AAPL")

    def explode(*args, **kwargs):
        raise RuntimeError("journal is locked")

    monkeypatch.setattr(journal, "link_order", explode)
    result = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        journal_entry_id=entry_id,
        as_of=at(0),
    )

    assert result["status"] == "FILLED"
    assert any("journal link failed" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# property test
# ---------------------------------------------------------------------------
def test_property_300_guarded_orders_keep_invariants_and_position_cap(
    tmp_path, make_guard
):
    rng = random.Random(20261123)
    symbols = ("AAPL", "MSFT", "NVDA")
    prices = FakePriceProvider({symbol: "100" for symbol in symbols})
    ledger = Ledger(
        str(tmp_path / "paper.db"),
        prices,
        LedgerConfig(starting_cash=Decimal("100000"), slippage_bps=Decimal("0")),
    )
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.20,
            max_invested_pct=0.90,
            max_open_positions=3,
            max_trades_per_day=1000,
            require_stop=True,
            max_loss_per_trade_pct=0.02,
            require_journal_entry=False,
            auto_execute_stops=False,
        ),
        ledger,
        prices,
    )

    try:
        for step in range(300):
            symbol = rng.choice(symbols)
            old = prices.get_price(symbol, at(step))
            bps = rng.randint(-300, 300)
            new = (old * (Decimal(10000 + bps) / Decimal(10000))).quantize(
                Decimal("0.01")
            )
            if new < Decimal("1"):
                new = Decimal("1")
            prices.set_price(symbol, new)

            portfolio = ledger.get_portfolio(at(step))
            held = {
                position["symbol"]: position["qty"]
                for position in portfolio["positions"]
            }

            side = "BUY" if rng.random() < 0.6 else "SELL"
            if side == "SELL":
                if symbol not in held:
                    continue
                qty = min(held[symbol], Decimal(rng.randint(1, 5)))
                stop = None
            else:
                qty = Decimal(rng.randint(1, 40))
                stop = (new * Decimal("0.95")).quantize(Decimal("0.01"))

            result = guard.guarded_place_order(
                symbol,
                side,
                qty,
                stop_price=stop,
                as_of=at(step),
            )
            guard.sync_stops(as_of=at(step))

            assert ledger.check_invariants() == [], (step, result)

            if result.get("status") == "FILLED" and side == "BUY":
                after = ledger.get_portfolio(at(step))
                position_qty = next(
                    (
                        position["qty"]
                        for position in after["positions"]
                        if position["symbol"] == symbol
                    ),
                    Decimal("0"),
                )
                value = position_qty * new
                assert value <= after["total_equity"] * Decimal("0.20"), (
                    step,
                    symbol,
                    value,
                    after["total_equity"],
                )
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# exposure, slippage and fail-safe regressions
# ---------------------------------------------------------------------------
class _BrokenPortfolioLedger:
    """A ledger whose valuation always fails, but whose orders still work."""

    def __init__(self, orders=None):
        self._orders = list(orders or [])
        self.config = LedgerConfig(slippage_bps=Decimal("0"))

    def get_orders(self, status=None):
        if status is None:
            return list(self._orders)
        return [order for order in self._orders if order["status"] == status]

    def get_portfolio(self, as_of):
        raise RuntimeError("valuation service is down")


def test_portfolio_unavailable_is_exported():
    import risk

    assert risk.PortfolioUnavailable is PortfolioUnavailable
    assert issubclass(PortfolioUnavailable, RuntimeError)


def test_portfolio_failure_preserves_stops_and_raises(
    tmp_path, make_guard
):
    path = write_config(
        tmp_path / "risk_config.toml", require_journal_entry=False
    )
    orders = [
        {
            "id": 7,
            "status": "FILLED",
            "side": "BUY",
            "symbol": "MSFT",
            "qty": Decimal("1"),
            "limit_price": Decimal("100"),
        }
    ]
    ledger = _BrokenPortfolioLedger(orders)
    guard = make_guard(
        path,
        ledger,
        FakePriceProvider({"AAPL": "100", "MSFT": "100"}),
    )
    guard.store.set_stop("AAPL", Decimal("90"), 1, at(0).isoformat())
    guard.store.add_pending(7, "MSFT", Decimal("80"), at(0).isoformat())

    synced = guard.sync_stops(as_of=at(1))

    assert synced["error"] == "PORTFOLIO_UNAVAILABLE"
    assert synced["removed"] == []
    assert [item["symbol"] for item in synced["activated"]] == ["MSFT"]
    assert guard.store.get_stop("AAPL") is not None
    assert guard.store.get_stop("MSFT")["stop_price"] == Decimal("80")

    with pytest.raises(PortfolioUnavailable):
        guard.check_stops(as_of=at(1))
    with pytest.raises(PortfolioUnavailable):
        guard.execute_stops(as_of=at(1))


def test_resting_buys_count_toward_position_limit_and_cancel_frees_it(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.20,
            max_invested_pct=1.0,
            max_trades_per_day=100,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    first = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("100"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(0),
    )
    assert first["status"] == "OPEN"

    second = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("200"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(1),
    )
    assert second["status"] == "REJECTED_BY_RISK"
    assert "MAX_POSITION_PCT" in rules(second)

    ledger.cancel_order(first["order_id"], at(2))
    retry = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("200"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(3),
    )
    assert retry["status"] == "OPEN"


def test_resting_buys_count_toward_invested_limit(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.80,
            max_invested_pct=0.80,
            max_trades_per_day=100,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    for minute, symbol in enumerate(
        ("AAPL", "MSFT", "NVDA", "BTC-USD", "GOOG")
    ):
        prices.set_price(symbol, "100")
        placed = guard.guarded_place_order(
            symbol,
            "BUY",
            Decimal("160"),
            "LIMIT",
            limit_price=Decimal("95"),
            as_of=at(minute),
        )
        assert placed["status"] == "OPEN"

    prices.set_price("TSLA", "100")
    over = guard.guarded_place_order(
        "TSLA",
        "BUY",
        Decimal("50"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(10),
    )

    assert over["status"] == "REJECTED_BY_RISK"
    assert "MAX_INVESTED_PCT" in rules(over)


def test_open_positions_count_includes_resting_buys(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            max_open_positions=2,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    assert (
        guard.guarded_place_order(
            "AAPL",
            "BUY",
            Decimal("1"),
            "LIMIT",
            limit_price=Decimal("95"),
            as_of=at(0),
        )["status"]
        == "OPEN"
    )
    assert (
        guard.guarded_place_order(
            "MSFT",
            "BUY",
            Decimal("1"),
            "LIMIT",
            limit_price=Decimal("95"),
            as_of=at(1),
        )["status"]
        == "OPEN"
    )

    third = guard.guarded_place_order(
        "NVDA",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(2),
    )

    assert third["status"] == "REJECTED_BY_RISK"
    assert "MAX_OPEN_POSITIONS" in rules(third)


def test_filled_order_is_not_double_counted(tmp_path, book, make_guard):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.20,
            max_invested_pct=1.0,
            max_trades_per_day=100,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    first = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("100"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(0),
    )
    assert first["status"] == "OPEN"

    prices.set_price("AAPL", "94")
    assert ledger.process_open_orders(at(1))[0]["status"] == "FILLED"

    second = guard.check_order(
        "AAPL",
        "BUY",
        Decimal("100"),
        "LIMIT",
        limit_price=Decimal("95"),
        as_of=at(2),
    )
    assert second["allowed"] is True


def test_max_loss_uses_whole_position_and_raise_stop_allows_more(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            max_trades_per_day=100,
            require_stop=True,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    first = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("100"), stop_price=Decimal("90"), as_of=at(0)
    )
    second = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("100"), stop_price=Decimal("90"), as_of=at(1)
    )
    third = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("100"), stop_price=Decimal("90"), as_of=at(2)
    )

    assert first["status"] == "FILLED"
    assert second["status"] == "FILLED"
    assert third["status"] == "REJECTED_BY_RISK"
    assert "MAX_LOSS_PER_TRADE" in rules(third)

    assert guard.raise_stop("AAPL", Decimal("95"), as_of=at(3))["ok"] is True
    fourth = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("100"), stop_price=Decimal("95"), as_of=at(4)
    )
    assert fourth["status"] == "FILLED"


def test_max_loss_single_order_exact_and_one_share_more(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            require_stop=True,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    exact = guard.check_order(
        "AAPL",
        "BUY",
        Decimal("200"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    assert exact["allowed"] is True

    over = guard.check_order(
        "AAPL",
        "BUY",
        Decimal("201"),
        stop_price=Decimal("90"),
        as_of=at(1),
    )
    assert over["allowed"] is False
    assert rules(over) == {"MAX_LOSS_PER_TRADE"}


def test_market_reference_includes_ledger_slippage(
    tmp_path, make_guard
):
    prices = FakePriceProvider({"AAPL": "100"})
    ledger = Ledger(
        ":memory:",
        prices,
        LedgerConfig(
            starting_cash=Decimal("100000"),
            slippage_bps=Decimal("5"),
        ),
    )
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=0.20,
            max_invested_pct=0.80,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    try:
        at_cap = guard.check_order(
            "AAPL", "BUY", Decimal("200"), as_of=at(0)
        )
        below_cap = guard.check_order(
            "AAPL", "BUY", Decimal("199"), as_of=at(1)
        )
    finally:
        ledger.close()

    assert "MAX_POSITION_PCT" in rules(at_cap)
    assert below_cap["allowed"] is True


def test_check_stops_syncs_pending_stop_before_evaluating(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml", require_journal_entry=False
        ),
        ledger,
        prices,
    )

    placed = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        "LIMIT",
        limit_price=Decimal("95"),
        stop_price=Decimal("90"),
        as_of=at(0),
    )
    assert placed["status"] == "OPEN"

    prices.set_price("AAPL", "94")
    assert ledger.process_open_orders(at(1))[0]["status"] == "FILLED"
    prices.set_price("AAPL", "89")

    hits = guard.check_stops(as_of=at(2))

    assert hits == [
        {
            "symbol": "AAPL",
            "qty": Decimal("10"),
            "stop_price": Decimal("90"),
            "price": Decimal("89"),
        }
    ]


@pytest.mark.parametrize(
    "qty",
    [
        Decimal("0"),
        Decimal("-5"),
        Decimal("NaN"),
        Decimal("Infinity"),
        "NaN",
    ],
)
def test_invalid_qty_is_reported_and_skips_buy_rules(
    tmp_path, book, make_guard, qty
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    result = guard.check_order("AAPL", "BUY", qty, as_of=at(0))

    assert result["allowed"] is False
    assert rules(result) == {"INVALID_QTY"}


def test_invalid_qty_is_rejected_before_the_ledger(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    result = guard.guarded_place_order(
        "AAPL", "BUY", Decimal("0"), as_of=at(0)
    )

    assert result["status"] == "REJECTED_BY_RISK"
    assert rules(result) == {"INVALID_QTY"}
    assert ledger.get_orders() == []


def test_garbage_toml_reload_keeps_previous_valid_config(
    tmp_path, book, make_guard
):
    ledger, prices = book
    path = write_config(
        tmp_path / "risk_config.toml", require_journal_entry=False
    )
    guard = make_guard(path, ledger, prices)

    first = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(0))
    assert first["allowed"] is True

    path.write_text("[[[ this is not valid toml", encoding="utf-8")
    bump_mtime(path)

    second = guard.check_order("AAPL", "SELL", Decimal("1"), as_of=at(1))

    assert second["allowed"] is True
    assert "config_error" in second
    assert second["config_fingerprint"] == first["config_fingerprint"]


def test_record_equity_snapshot_uses_error_key_on_valuation_failure(
    tmp_path, make_guard
):
    guard = make_guard(
        write_config(tmp_path / "risk_config.toml"),
        _BrokenPortfolioLedger(),
        FakePriceProvider({"AAPL": "100"}),
    )

    result = guard.record_equity_snapshot(as_of=at(0))

    assert result["error"] == "EQUITY_UNAVAILABLE"
    assert "config_error" not in result


# ---------------------------------------------------------------------------
# fail-closed journal, slippage, set_stop and strict config
# ---------------------------------------------------------------------------
class _LedgerWithoutConfig:
    pass


class _LedgerWithoutSlippage:
    def __init__(self):
        self.config = object()


class _LedgerWithSlippage:
    def __init__(self, value):
        self.config = type("Config", (), {"slippage_bps": value})()


def test_journal_requirement_fails_closed_without_a_journal(
    tmp_path, book, make_guard
):
    ledger, prices = book
    path = write_config(
        tmp_path / "risk_config.toml", require_journal_entry=False
    )
    guard = make_guard(path, ledger, prices)

    assert guard.check_order(
        "AAPL", "SELL", Decimal("1"), as_of=at(0)
    )["allowed"] is True

    write_config(path, require_journal_entry=True)
    bump_mtime(path)

    sell = guard.guarded_place_order(
        "AAPL", "SELL", Decimal("1"), as_of=at(1)
    )
    buy = guard.guarded_place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        stop_price=Decimal("90"),
        as_of=at(2),
    )

    assert sell["status"] == "REJECTED_BY_RISK"
    assert rules(sell) == {"JOURNAL_UNAVAILABLE"}
    assert buy["status"] == "REJECTED_BY_RISK"
    assert rules(buy) == {"JOURNAL_UNAVAILABLE"}
    assert ledger.get_orders() == []


def test_guard_requires_ledger_slippage_setting(tmp_path):
    path = write_config(tmp_path / "risk_config.toml")
    prices = FakePriceProvider({"AAPL": "100"})

    for index, ledger in enumerate(
        (_LedgerWithoutConfig(), _LedgerWithoutSlippage())
    ):
        with pytest.raises(ConfigError, match="slippage_bps"):
            RiskGuard(
                path,
                ledger,
                prices,
                str(tmp_path / f"risk-{index}.db"),
            )


@pytest.mark.parametrize(
    "value",
    [
        "slow",
        None,
        0.5,
        True,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-1"),
    ],
)
def test_guard_rejects_unusable_ledger_slippage(tmp_path, value):
    with pytest.raises(ConfigError, match="slippage_bps"):
        RiskGuard(
            write_config(tmp_path / "risk_config.toml"),
            _LedgerWithSlippage(value),
            FakePriceProvider({"AAPL": "100"}),
            str(tmp_path / "risk.db"),
        )


def test_set_stop_rejects_every_bad_case_and_accepts_first_stop(
    tmp_path, book, make_guard, monkeypatch
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    assert guard.set_stop("MSFT", Decimal("90"), as_of=at(0)) == {
        "ok": False,
        "reason": "NOT_HELD",
    }

    guard.guarded_place_order(
        "AAPL", "BUY", Decimal("10"), as_of=at(1)
    )

    assert guard.set_stop("AAPL", Decimal("0"), as_of=at(2)) == {
        "ok": False,
        "reason": "INVALID_STOP",
    }

    with monkeypatch.context() as patch:
        patch.setattr(guard, "_live_price", lambda *args, **kwargs: None)
        assert guard.set_stop("AAPL", Decimal("90"), as_of=at(3)) == {
            "ok": False,
            "reason": "PRICE_UNAVAILABLE",
        }

    assert guard.set_stop("AAPL", Decimal("100"), as_of=at(4)) == {
        "ok": False,
        "reason": "STOP_NOT_BELOW_PRICE",
    }

    assert guard.set_stop("AAPL", Decimal("90"), as_of=at(5)) == {
        "ok": True,
        "symbol": "AAPL",
        "stop_price": Decimal("90"),
    }
    stored = guard.store.get_stop("AAPL")
    assert stored["stop_price"] == Decimal("90")
    assert stored["entry_order_id"] is None

    assert guard.set_stop("AAPL", Decimal("95"), as_of=at(6)) == {
        "ok": False,
        "reason": "STOP_EXISTS",
    }


def test_set_stop_does_not_apply_the_entry_loss_budget(
    tmp_path, book, make_guard
):
    ledger, prices = book
    guard = make_guard(
        write_config(
            tmp_path / "risk_config.toml",
            max_position_pct=1.0,
            max_invested_pct=1.0,
            max_loss_per_trade_pct=0.02,
            require_stop=False,
            require_journal_entry=False,
        ),
        ledger,
        prices,
    )

    guard.guarded_place_order(
        "AAPL", "BUY", Decimal("250"), as_of=at(0)
    )

    # 250 * (100 - 80) / 100000 = 5%, well over the 2% entry budget.
    result = guard.set_stop("AAPL", Decimal("80"), as_of=at(1))

    assert result == {
        "ok": True,
        "symbol": "AAPL",
        "stop_price": Decimal("80"),
    }


def test_config_requires_every_known_key(tmp_path):
    path = write_config(tmp_path / "risk_config.toml")
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "max_trades_per_day = 5\n", ""
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="limits.max_trades_per_day"):
        load_config(path)


def test_config_missing_section_names_every_missing_key(tmp_path):
    path = write_config(tmp_path / "risk_config.toml")
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("[rules]")], encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        load_config(path)

    message = str(caught.value)
    assert "rules.require_journal_entry" in message
    assert "rules.trading_day_timezone" in message
