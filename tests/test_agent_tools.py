"""Tests for the agent tool layer: settings, registry, harness and end-to-end."""

from __future__ import annotations

import ast
import fcntl
import inspect
import json
import logging
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent_tools import (
    ConfigError,
    Harness,
    Settings,
    load_settings,
    write_default_settings,
)
from agent_tools import mcp_server, monitor
from agent_tools.registry import Toolbox
from agent_tools.serialization import cap_output
from ledger import PriceUnavailable
from marketdata import Bar, Quote, SourceError, normalize_symbol
from risk import PortfolioUnavailable

T0 = datetime(2026, 3, 2, 14, 0, tzinfo=timezone.utc)
NY = ZoneInfo("America/New_York")

EXPECTED_TOOLS = {
    "get_briefing",
    "get_portfolio",
    "get_quote",
    "get_price_history",
    "get_open_orders",
    "get_trade_history",
    "get_risk_status",
    "search_journal",
    "get_journal_entry",
    "review_closed_trades",
    "write_journal_entry",
    "place_order",
    "cancel_order",
    "set_stop",
    "raise_stop",
}

RISK_DEFAULTS = {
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


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self, value: datetime = T0) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs) -> datetime:
        self.value += timedelta(**kwargs)
        return self.value


class MutableSource:
    """Offline DataSource with mutable quotes and optional bars."""

    def __init__(self, clock: Clock, prices=None, bars=None) -> None:
        self.clock = clock
        self.quotes = {
            normalize_symbol(symbol): Decimal(str(price))
            for symbol, price in (prices or {}).items()
        }
        self.bars = {
            (normalize_symbol(symbol), interval): list(rows)
            for (symbol, interval), rows in (bars or {}).items()
        }
        self.quote_calls: list[str] = []

    def set_quote(self, symbol: str, price, when: datetime | None = None) -> None:
        self.quotes[normalize_symbol(symbol)] = Decimal(str(price))

    def fetch_latest(self, symbol: str) -> Quote:
        symbol = normalize_symbol(symbol)
        self.quote_calls.append(symbol)
        try:
            price = self.quotes[symbol]
        except KeyError:
            raise SourceError(f"no quote for {symbol}") from None
        return Quote(symbol, price, self.clock(), "test")

    def fetch_bars(self, symbol, interval, start, end):
        rows = self.bars.get((normalize_symbol(symbol), interval), [])
        return sorted(
            [
                bar
                for bar in rows
                if bar.start >= start and bar.end <= end
            ],
            key=lambda bar: bar.start,
        )


def flat_daily_bars(symbol, close, volume, count=20):
    """Build ``count`` complete daily bars ending at T0's midnight."""
    price = Decimal(str(close))
    size = Decimal(str(volume))
    midnight = T0.replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        Bar(
            symbol,
            midnight - timedelta(days=offset),
            midnight - timedelta(days=offset - 1),
            price,
            price,
            price,
            price,
            None,
            size,
        )
        for offset in range(count, 0, -1)
    ]


def write_settings(
    path,
    *,
    max_calls: int = 60,
    idle_minutes: int = 30,
    allowed=(),
    min_price: str = "5",
    min_avg_dollar_volume: str = "5000000",
    crypto: bool = False,
    starting_cash: str = "100000",
    monitor_timezone: str = "America/New_York",
    market_open: str = "09:30",
    market_close: str = "16:00",
    run_on_weekends: bool = False,
    holidays=(),
    early_closes=None,
):
    rendered = ", ".join(f'"{symbol}"' for symbol in allowed)
    rendered_holidays = ", ".join(f'"{day}"' for day in holidays)
    early_entries = ", ".join(
        f'"{day}" = "{close}"'
        for day, close in (early_closes or {}).items()
    )
    rendered_early_closes = f"{{ {early_entries} }}" if early_entries else "{}"
    path.write_text(
        f"""\
[paths]
ledger_db = "data/ledger.db"
marketdata_db = "data/marketdata.db"
journal_db = "data/journal.db"
risk_db = "data/risk.db"
risk_config = "risk_config.toml"
audit_db = "data/audit.db"

[account]
starting_cash = "{starting_cash}"

[universe]
allowed_symbols = [{rendered}]
min_price = "{min_price}"
min_avg_dollar_volume = "{min_avg_dollar_volume}"
crypto_enabled = {"true" if crypto else "false"}

[session]
max_tool_calls_per_session = {max_calls}
idle_minutes_for_new_session = {idle_minutes}

[monitor]
timezone = "{monitor_timezone}"
market_open = "{market_open}"
market_close = "{market_close}"
run_on_weekends = {"true" if run_on_weekends else "false"}
holidays = [{rendered_holidays}]
early_closes = {rendered_early_closes}
""",
        encoding="utf-8",
    )
    return path


def write_risk_config(path, **overrides):
    values = {**RISK_DEFAULTS, **overrides}
    sections = {
        "limits": [
            "max_position_pct",
            "max_invested_pct",
            "max_open_positions",
            "max_trades_per_day",
        ],
        "stops": [
            "require_stop",
            "max_loss_per_trade_pct",
            "auto_execute_stops",
        ],
        "circuit_breaker": ["daily_loss_pct"],
        "rules": ["require_journal_entry", "trading_day_timezone"],
    }
    chunks: list[str] = []
    for section, keys in sections.items():
        chunks.append(f"[{section}]")
        for key in keys:
            value = values[key]
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, str):
                rendered = f'"{value}"'
            else:
                rendered = str(value)
            chunks.append(f"{key} = {rendered}")
        chunks.append("")
    path.write_text("\n".join(chunks), encoding="utf-8")
    return path


@pytest.fixture
def make_harness(tmp_path):
    made: list[Harness] = []

    def make(
        *,
        prices=None,
        bars=None,
        max_calls: int = 60,
        idle_minutes: int = 30,
        allowed=(),
        min_price: str = "5",
        min_avg_dollar_volume: str = "5000000",
        crypto: bool = False,
        monitor_timezone: str = "America/New_York",
        market_open: str = "09:30",
        market_close: str = "16:00",
        run_on_weekends: bool = False,
        holidays=(),
        early_closes=None,
        risk=None,
        settings_edit=None,
    ):
        settings_path = write_settings(
            tmp_path / "settings.toml",
            max_calls=max_calls,
            idle_minutes=idle_minutes,
            allowed=allowed,
            min_price=min_price,
            min_avg_dollar_volume=min_avg_dollar_volume,
            crypto=crypto,
            monitor_timezone=monitor_timezone,
            market_open=market_open,
            market_close=market_close,
            run_on_weekends=run_on_weekends,
            holidays=holidays,
            early_closes=early_closes,
        )
        if settings_edit is not None:
            settings_edit(settings_path)
        if risk is not None:
            write_risk_config(tmp_path / "risk_config.toml", **risk)
        clock = Clock()
        effective_prices = prices if prices is not None else {"AAPL": "100"}
        if bars is None:
            bars = {
                (normalize_symbol(symbol), "1d"): flat_daily_bars(
                    symbol, price, "1000000"
                )
                for symbol, price in effective_prices.items()
            }
        source = MutableSource(clock, effective_prices, bars)
        harness = Harness(settings_path, source=source, clock=clock)
        made.append(harness)
        return harness, source, clock

    yield make
    for harness in made:
        harness.close()


def thesis(harness, symbol="AAPL", title="Thesis"):
    result = harness.registry.call(
        "write_journal_entry",
        {
            "kind": "thesis",
            "title": title,
            "body": "Buying on demand.",
            "symbol": symbol,
            "confidence_pct": 65,
            "invalidation": "Guidance is cut.",
            "horizon_days": 30,
        },
    )
    assert result["ok"] is True, result
    return result["entry_id"]


def assert_no_floats(value):
    assert not isinstance(value, float), value
    if isinstance(value, dict):
        for item in value.values():
            assert_no_floats(item)
    elif isinstance(value, list):
        for item in value:
            assert_no_floats(item)


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def test_settings_defaults_load_back(tmp_path):
    path = tmp_path / "settings.toml"
    write_default_settings(path)
    settings = load_settings(path)

    assert settings.starting_cash == Decimal("100000")
    assert settings.allowed_symbols == []
    assert settings.min_price == Decimal("5")
    assert settings.min_avg_dollar_volume == Decimal("5000000")
    assert settings.crypto_enabled is False
    assert settings.max_tool_calls_per_session == 60
    assert settings.idle_minutes_for_new_session == 30
    assert settings.monitor_timezone == "America/New_York"
    assert settings.timezone == "America/New_York"
    assert settings.market_open == "09:30"
    assert settings.market_close == "16:00"
    assert settings.run_on_weekends is False
    assert settings.holidays == []
    assert settings.early_closes == {}
    assert settings.ledger_db == "data/ledger.db"
    assert settings.risk_config == "risk_config.toml"
    assert settings.resolve("data/ledger.db") == path.parent / "data/ledger.db"
    assert settings == Settings()


def test_missing_settings_is_not_created_and_names_the_example(tmp_path, capsys):
    path = tmp_path / "settings.toml"

    with pytest.raises(ConfigError, match="settings.example.toml"):
        Harness(path)

    assert not path.exists()
    stderr = capsys.readouterr().err
    assert "settings.example.toml" in stderr
    assert "settings.toml" in stderr


def test_settings_reject_unknown_and_missing_keys(tmp_path):
    path = tmp_path / "settings.toml"
    write_default_settings(path)
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            "max_tool_calls_per_session = 60",
            "max_tool_calls_per_session = 60\nbogus = 1",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="unknown key"):
        load_settings(path)

    path.write_text(text + "\n[surprise]\nx = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown section"):
        load_settings(path)

    path.write_text(
        text.replace("crypto_enabled = false\n", ""), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="universe.crypto_enabled"):
        load_settings(path)


def test_settings_early_closes_are_required_and_strict(tmp_path):
    path = tmp_path / "settings.toml"
    write_default_settings(path)
    text = path.read_text(encoding="utf-8")
    text = "\n".join(
        line for line in text.splitlines()
        if not line.startswith("early_closes =")
    )
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="monitor.early_closes"):
        load_settings(path)

    valid = write_settings(
        tmp_path / "valid.toml",
        early_closes={"2026-11-27": "13:00"},
    )
    assert load_settings(valid).early_closes == {"2026-11-27": "13:00"}


@pytest.mark.parametrize(
    "early_closes",
    [
        {"2026-02-30": "13:00"},
        {"2026-1-01": "13:00"},
        {"2026-11-27": "1:00"},
        {"2026-11-27": "24:00"},
        {"2026-11-27": "09:30"},
        {"2026-11-27": "09:29"},
    ],
)
def test_settings_reject_invalid_early_closes(tmp_path, early_closes):
    path = write_settings(tmp_path / "settings.toml", early_closes=early_closes)
    with pytest.raises(ConfigError, match="early_closes"):
        load_settings(path)


def test_settings_missing_section_names_every_key(tmp_path):
    path = tmp_path / "settings.toml"
    write_default_settings(path)
    text = path.read_text(encoding="utf-8")
    start = text.index("[universe]")
    end = text.index("[session]")
    path.write_text(text[:start] + text[end:], encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        load_settings(path)
    message = str(caught.value)
    assert "universe.allowed_symbols" in message
    assert "universe.min_price" in message
    assert "universe.min_avg_dollar_volume" in message
    assert "universe.crypto_enabled" in message


# ---------------------------------------------------------------------------
# allowlist, schemas and introspection
# ---------------------------------------------------------------------------
def test_registry_is_the_exact_explicit_allowlist(make_harness):
    harness, _, _ = make_harness()
    definitions = harness.registry.tool_definitions()

    assert {definition["name"] for definition in definitions} == EXPECTED_TOOLS
    for definition in definitions:
        schema = definition["input_schema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert "as_of" not in schema["properties"]
        assert "path" not in schema["properties"]
        assert "paths" not in schema["properties"]

    functions = harness.registry.to_function_schemas()
    mcp = harness.registry.to_mcp_tools()
    assert {item["function"]["name"] for item in functions} == EXPECTED_TOOLS
    assert all(item["type"] == "function" for item in functions)
    assert {item["name"] for item in mcp} == EXPECTED_TOOLS
    assert all("inputSchema" in item for item in mcp)


def test_no_tool_handler_reaches_the_ledger_directly():
    source = inspect.getsource(Toolbox)
    assert "ledger.place_order" not in source
    assert "guarded_place_order" in source


# ---------------------------------------------------------------------------
# argument validation and money conversion
# ---------------------------------------------------------------------------
def test_json_numbers_become_exact_decimals(make_harness, monkeypatch):
    harness, _, _ = make_harness()
    captured = {}

    def fake(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"status": "FILLED", "order_id": 7, "warnings": []}

    monkeypatch.setattr(harness.guard, "guarded_place_order", fake)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 0.1,
            "order_type": "LIMIT",
            "limit_price": 12.34,
            "stop_price": "9.50",
            "journal_entry_id": 3,
        },
    )

    assert result["ok"] is True
    assert captured["args"][2] == Decimal("0.1")
    assert captured["kwargs"]["limit_price"] == Decimal("12.34")
    assert captured["kwargs"]["stop_price"] == Decimal("9.50")
    assert captured["kwargs"]["as_of"] == T0


@pytest.mark.parametrize(
    "quantity",
    [True, float("nan"), float("inf"), 1e13, "10000000000001", 0, -1],
)
def test_invalid_money_is_rejected(make_harness, quantity):
    harness, _, _ = make_harness()
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": quantity,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["ok"] is False
    assert result["error"] == "INVALID_ARGUMENT"


def test_unknown_missing_and_bad_arguments_are_named(make_harness):
    harness, _, _ = make_harness()

    unknown = harness.registry.call(
        "get_quote", {"symbol": "AAPL", "bogus": 1}
    )
    assert unknown["error"] == "INVALID_ARGUMENT"
    assert "bogus" in unknown["message"]

    missing = harness.registry.call("get_quote", {})
    assert missing["error"] == "INVALID_ARGUMENT"
    assert "symbol" in missing["message"]

    enum = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "HOLD",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert enum["error"] == "INVALID_ARGUMENT"
    assert "side" in enum["message"]

    assert harness.registry.call("missing_tool", {})["error"] == "UNKNOWN_TOOL"


def test_tools_never_raise_and_log_the_traceback(make_harness, monkeypatch, caplog):
    harness, _, _ = make_harness()

    def explode(as_of):
        raise ZeroDivisionError("secret detail")

    monkeypatch.setattr(harness.ledger, "get_portfolio", explode)
    caplog.set_level(logging.ERROR)
    result = harness.registry.call("get_portfolio", {})

    assert result == {
        "ok": False,
        "error": "INTERNAL_ERROR",
        "message": "get_portfolio failed unexpectedly",
    }
    assert "ZeroDivisionError" in caplog.text
    assert "secret detail" in caplog.text


# ---------------------------------------------------------------------------
# guard path and universe
# ---------------------------------------------------------------------------
def test_place_order_goes_through_risk_and_rejection_changes_nothing(make_harness):
    harness, _, _ = make_harness()
    entry_id = thesis(harness)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 300,
            "order_type": "MARKET",
            "stop_price": 90,
            "journal_entry_id": entry_id,
        },
    )

    assert result["ok"] is True
    assert result["status"] == "REJECTED_BY_RISK"
    rules = {violation["rule"] for violation in result["violations"]}
    assert "MAX_POSITION_PCT" in rules
    assert harness.ledger.get_orders() == []


def test_universe_refuses_before_any_ledger_call(make_harness, monkeypatch):
    harness, _, _ = make_harness(allowed=("AAPL",))

    def explode(*args, **kwargs):
        raise AssertionError("ledger must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    refused = harness.registry.call(
        "place_order",
        {
            "symbol": "MSFT",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert refused["error"] == "SYMBOL_NOT_ALLOWED"
    assert harness.ledger.get_orders() == []


def test_crypto_refused_when_disabled(make_harness, monkeypatch):
    harness, _, _ = make_harness(prices={"BTC-USD": "40000"}, crypto=False)

    def explode(*args, **kwargs):
        raise AssertionError("ledger must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "BTC-USD",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["error"] == "CRYPTO_DISABLED"
    assert harness.ledger.get_orders() == []


def test_buy_below_min_price_is_refused(make_harness, monkeypatch):
    harness, _, _ = make_harness(
        prices={"AAPL": "4.99"},
        bars={("AAPL", "1d"): flat_daily_bars("AAPL", "4.99", "1000000")},
        min_price="5",
    )

    def explode(*args, **kwargs):
        raise AssertionError("ledger must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["error"] == "BELOW_MIN_PRICE"


def test_buy_below_min_average_dollar_volume_is_refused(
    make_harness, monkeypatch
):
    harness, _, _ = make_harness(
        prices={"AAPL": "10"},
        bars={("AAPL", "1d"): flat_daily_bars("AAPL", "10", "499999")},
        min_avg_dollar_volume="5000000",
    )

    def explode(*args, **kwargs):
        raise AssertionError("ledger must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["error"] == "ILLIQUID"


@pytest.mark.parametrize(
    ("prices", "bars"),
    [
        ({}, None),
        ({"AAPL": "100"}, {}),
        ({"AAPL": "100"}, {("AAPL", "1d"): flat_daily_bars("AAPL", "100", "1000000", count=19)}),
    ],
)
def test_buy_universe_fails_closed_when_data_is_unavailable(
    make_harness, monkeypatch, prices, bars
):
    harness, _, _ = make_harness(prices=prices, bars=bars)

    def explode(*args, **kwargs):
        raise AssertionError("ledger must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["error"] == "UNIVERSE_DATA_UNAVAILABLE"


def test_buy_at_each_universe_minimum_boundary_passes(make_harness, monkeypatch):
    harness, _, _ = make_harness(
        prices={"AAPL": "5"},
        bars={("AAPL", "1d"): flat_daily_bars("AAPL", "5", "1000000")},
        min_price="5",
        min_avg_dollar_volume="5000000",
    )
    called = False

    def fake(*args, **kwargs):
        nonlocal called
        called = True
        return {"status": "FILLED"}

    monkeypatch.setattr(harness.guard, "guarded_place_order", fake)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["ok"] is True
    assert result["status"] == "FILLED"
    assert called is True


@pytest.mark.parametrize(
    ("symbol", "prices", "allowed"),
    [
        ("AAPL", {"AAPL": "100"}, ("MSFT",)),
        ("BTC-USD", {"BTC-USD": "40000"}, ()),
    ],
)
def test_sells_are_never_blocked_by_universe_rules(
    make_harness, monkeypatch, symbol, prices, allowed
):
    harness, source, _ = make_harness(prices=prices, allowed=allowed, crypto=False)
    captured = {}

    def fake(*args, **kwargs):
        captured["symbol"] = args[0]
        captured["side"] = args[1]
        return {"status": "FILLED"}

    def explode(*args, **kwargs):
        raise AssertionError("universe data must not be read for a SELL")

    monkeypatch.setattr(harness.guard, "guarded_place_order", fake)
    monkeypatch.setattr(harness.market, "get_quote", explode)
    monkeypatch.setattr(harness.market, "get_bars", explode)
    result = harness.registry.call(
        "place_order",
        {
            "symbol": symbol,
            "side": "SELL",
            "quantity": 1,
            "order_type": "MARKET",
            "journal_entry_id": 1,
        },
    )
    assert result["ok"] is True
    assert result["status"] == "FILLED"
    assert captured == {"symbol": symbol, "side": "SELL"}
    assert source.quote_calls == []


# ---------------------------------------------------------------------------
# reads, output caps and Decimal serialization
# ---------------------------------------------------------------------------
def test_quote_history_and_risk_reads_are_json_friendly(make_harness):
    bars = []
    for day in range(3):
        start = datetime(2026, 2, 27, tzinfo=timezone.utc) + timedelta(days=day)
        bars.append(
            Bar(
                "AAPL",
                start,
                start + timedelta(days=1),
                Decimal("100") + day,
                Decimal("101") + day,
                Decimal("99") + day,
                Decimal("100") + day,
                None,
                Decimal("1000") + day,
            )
        )
    harness, _, _ = make_harness(
        prices={"AAPL": "100"}, bars={("AAPL", "1d"): bars}
    )

    quote = harness.registry.call("get_quote", {"symbol": "AAPL"})
    assert quote["ok"] is True
    assert quote["price"] == "100"
    assert quote["stale"] is False
    assert Decimal(quote["age_seconds"]) == Decimal("0")

    history = harness.registry.call(
        "get_price_history", {"symbol": "AAPL", "interval": "1d", "bars": 3}
    )
    assert history["ok"] is True
    assert len(history["rows"]) == 3
    assert all(len(row) == 6 for row in history["rows"])
    assert all(isinstance(cell, str) for row in history["rows"] for cell in row)

    portfolio = harness.registry.call("get_portfolio", {})
    status = harness.registry.call("get_risk_status", {})
    for result in (quote, history, portfolio, status):
        assert_no_floats(result)


def test_stale_quote_is_reported_with_a_flag(make_harness, monkeypatch):
    harness, source, _ = make_harness(prices={"AAPL": "100"})
    old = T0 - timedelta(days=5)
    monkeypatch.setattr(
        source,
        "fetch_latest",
        lambda symbol: Quote(symbol, Decimal("100"), old, "test"),
    )

    result = harness.registry.call("get_quote", {"symbol": "AAPL"})

    assert result["ok"] is True
    assert result["price"] == "100"
    assert result["stale"] is True
    assert Decimal(result["age_seconds"]) == Decimal("432000")


def test_search_journal_has_a_hard_limit_and_truncated_flag(make_harness):
    harness, _, _ = make_harness()
    for index in range(25):
        written = harness.registry.call(
            "write_journal_entry",
            {
                "kind": "note",
                "title": f"Note {index}",
                "body": "A short note.",
            },
        )
        assert written["ok"] is True

    result = harness.registry.call("search_journal", {"limit": 20})
    assert result["ok"] is True
    assert len(result["entries"]) == 20
    assert result["truncated"] is True
    assert len(json.dumps(result)) <= 20_000
    assert_no_floats(result)


def test_output_cap_shrinks_large_results():
    huge = {
        "ok": True,
        "items": [{"text": "x" * 1_000} for _ in range(100)],
    }
    capped = cap_output(huge)
    assert len(json.dumps(capped)) <= 20_000
    assert capped["truncated"] is True


# ---------------------------------------------------------------------------
# budget and audit
# ---------------------------------------------------------------------------
def test_budget_is_exhausted_after_the_limit_and_resets(make_harness):
    harness, _, _ = make_harness(max_calls=3)
    first = harness.start_session()

    assert harness.registry.call("get_portfolio", {})["ok"] is True
    assert harness.registry.call("get_portfolio", {})["ok"] is True
    assert harness.registry.call("get_portfolio", {})["ok"] is True
    refused = harness.registry.call("get_portfolio", {})
    assert refused["error"] == "TOOL_BUDGET_EXHAUSTED"

    second = harness.start_session()
    assert second != first
    assert harness.registry.call("get_portfolio", {})["ok"] is True

    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        rows = conn.execute(
            "SELECT session_id, tool, ok, error_code FROM tool_calls ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 5
    assert [row[0] for row in rows[:4]] == [first] * 4
    assert rows[3][3] == "TOOL_BUDGET_EXHAUSTED"
    assert rows[4][0] == second


def test_audit_records_refused_calls_and_truncates_arguments(make_harness):
    harness, _, _ = make_harness()
    session = harness.start_session()

    harness.registry.call("not_a_tool", {"blob": "x" * 5_000})
    harness.registry.call("get_quote", {"bogus": 1})

    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        rows = conn.execute(
            "SELECT session_id, tool, arguments, ok, error_code FROM tool_calls ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 2
    assert rows[0][0] == session
    assert rows[0][4] == "UNKNOWN_TOOL"
    assert len(rows[0][2]) <= 2_000
    assert rows[0][3] == 0 and rows[1][3] == 0


# ---------------------------------------------------------------------------
# wake-up
# ---------------------------------------------------------------------------
def test_wakeup_runs_steps_in_order(make_harness, monkeypatch):
    harness, _, _ = make_harness()
    order: list[str] = []

    def record(**kwargs):
        order.append("record_equity_snapshot")
        return {"recorded": True}

    def process(as_of):
        order.append("process_open_orders")
        return []

    def sync(**kwargs):
        order.append("sync_stops")
        return {"activated": [], "dropped": [], "removed": []}

    def execute(**kwargs):
        order.append("execute_stops")
        return []

    monkeypatch.setattr(harness.guard, "record_equity_snapshot", record)
    monkeypatch.setattr(harness.ledger, "process_open_orders", process)
    monkeypatch.setattr(harness.guard, "sync_stops", sync)
    monkeypatch.setattr(harness.guard, "execute_stops", execute)

    result = harness.run_wakeup(harness.start_session())

    assert order == [
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    ]
    assert all(step["ok"] for step in result["steps"].values())


def test_one_failing_wakeup_step_does_not_stop_the_rest(
    make_harness, monkeypatch, caplog
):
    harness, _, _ = make_harness()
    order: list[str] = []

    def record(**kwargs):
        order.append("record_equity_snapshot")
        raise RuntimeError("database is down")

    def process(as_of):
        order.append("process_open_orders")
        return []

    def sync(**kwargs):
        order.append("sync_stops")
        return {}

    def execute(**kwargs):
        order.append("execute_stops")
        return []

    monkeypatch.setattr(harness.guard, "record_equity_snapshot", record)
    monkeypatch.setattr(harness.ledger, "process_open_orders", process)
    monkeypatch.setattr(harness.guard, "sync_stops", sync)
    monkeypatch.setattr(harness.guard, "execute_stops", execute)
    caplog.set_level(logging.ERROR)

    result = harness.run_wakeup(harness.start_session())

    assert order == [
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    ]
    assert result["steps"]["record_equity_snapshot"]["ok"] is False
    assert result["steps"]["record_equity_snapshot"]["error"] == "INTERNAL_ERROR"
    assert result["steps"]["process_open_orders"]["ok"] is True
    assert "database is down" in caplog.text
    assert result["briefing"]["warnings"]


def test_execute_stops_is_skipped_when_disabled(make_harness, monkeypatch):
    harness, _, _ = make_harness(risk={"auto_execute_stops": False})
    called = False

    def execute(**kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(harness.guard, "execute_stops", execute)
    result = harness.run_wakeup(harness.start_session())

    assert called is False
    assert result["steps"]["execute_stops"]["skipped"] == (
        "AUTO_EXECUTE_STOPS_DISABLED"
    )


def test_execute_stops_portfolio_unavailable_is_recorded(make_harness, monkeypatch):
    harness, _, _ = make_harness()

    def unavailable(**kwargs):
        raise PortfolioUnavailable("no portfolio")

    monkeypatch.setattr(harness.guard, "execute_stops", unavailable)
    result = harness.run_wakeup(harness.start_session())

    step = result["steps"]["execute_stops"]
    assert step["ok"] is False
    assert step["error"] == "PORTFOLIO_UNAVAILABLE"
    assert result["briefing"] is not None


def test_briefing_lists_unprotected_positions_open_orders_and_trade_count(
    make_harness,
):
    harness, _, clock = make_harness(
        prices={"AAPL": "100", "MSFT": "100"},
        risk={"require_stop": False, "require_journal_entry": False},
    )
    harness.run_wakeup(harness.start_session())
    aapl_entry = thesis(harness, "AAPL")
    msft_entry = thesis(harness, "MSFT", "Second thesis")

    bought = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 10,
            "order_type": "MARKET",
            "journal_entry_id": aapl_entry,
        },
    )
    assert bought["status"] == "FILLED"

    rested = harness.registry.call(
        "place_order",
        {
            "symbol": "MSFT",
            "side": "BUY",
            "quantity": 1,
            "order_type": "LIMIT",
            "limit_price": 50,
            "journal_entry_id": msft_entry,
        },
    )
    assert rested["status"] == "OPEN"

    clock.advance(minutes=5)
    result = harness.run_wakeup(harness.start_session())
    briefing = result["briefing"]

    assert [item["symbol"] for item in briefing["unprotected_positions"]] == [
        "AAPL"
    ]
    assert [order["symbol"] for order in briefing["open_orders"]] == ["MSFT"]
    assert briefing["trades_used_today"] == 2
    assert briefing["max_trades_per_day"] == 5
    assert briefing["circuit_breaker"]["tripped"] is False
    assert briefing["circuit_breaker"]["current_equity"] is not None
    assert briefing["limits"]["max_position_pct"] == "0.2"
    assert briefing["journal_entries_last_7_days"] == 2


# ---------------------------------------------------------------------------
# end-to-end through registry.call only
# ---------------------------------------------------------------------------
def test_wakeup_thesis_buy_stop_out_and_review_end_to_end(make_harness):
    harness, source, clock = make_harness(prices={"AAPL": "100"})
    session = harness.start_session()
    first = harness.run_wakeup(session)

    assert list(first["steps"]) == [
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    ]
    assert first["briefing"]["trades_used_today"] == 0

    entry_id = thesis(harness)
    placed = harness.registry.call(
        "place_order",
        {
            "symbol": "AAPL",
            "side": "BUY",
            "quantity": 10,
            "order_type": "MARKET",
            "stop_price": 95,
            "journal_entry_id": entry_id,
        },
    )
    assert placed["ok"] is True, placed
    assert placed["status"] == "FILLED"
    assert placed["fill"]["qty"] == "10"
    assert placed["violations"] == []

    clock.advance(minutes=5)
    source.set_quote("AAPL", "90")
    second = harness.run_wakeup(session)

    assert second["steps"]["execute_stops"]["ok"] is True
    executed = second["briefing"]["stops_executed"]
    assert len(executed) == 1
    assert executed[0]["symbol"] == "AAPL"
    assert executed[0]["status"] == "FILLED"
    assert executed[0]["journal_entry_id"] is not None

    reviewed = harness.registry.call("review_closed_trades", {"limit": 5})
    assert reviewed["ok"] is True
    assert reviewed["truncated"] is False
    assert len(reviewed["trades"]) == 1
    trade = reviewed["trades"][0]
    assert trade["symbol"] == "AAPL"
    assert Decimal(trade["realized_pnl"]) == Decimal("-100.95")
    assert trade["thesis"] is not None
    assert trade["exit"] is not None
    assert trade["exit"]["kind"] == "exit"
    assert_no_floats(placed)
    assert_no_floats(second)
    assert_no_floats(reviewed)

    entry = harness.registry.call(
        "get_journal_entry", {"entry_id": executed[0]["journal_entry_id"]}
    )
    assert entry["ok"] is True
    assert entry["entry"]["kind"] == "exit"

    assert harness.ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# validation edge cases
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("symbol", ["AAPL; x", " AAPL", "A A"])
def test_symbol_patterns_are_full_strings(make_harness, symbol):
    harness, _, _ = make_harness()
    result = harness.registry.call("get_quote", {"symbol": symbol})
    assert result["ok"] is False
    assert result["error"] == "INVALID_ARGUMENT"
    assert "symbol" in result["message"]


@pytest.mark.parametrize("symbol", ["AAPL", "BRK-B", "BTC-USD"])
def test_valid_symbol_forms_are_accepted(make_harness, symbol):
    harness, _, _ = make_harness(prices={symbol: "100"})
    result = harness.registry.call("get_quote", {"symbol": symbol})
    assert result["ok"] is True
    assert result["symbol"] == symbol


@pytest.mark.parametrize("bad", ["-5", "0", "-0.0", 0])
@pytest.mark.parametrize("field", ["quantity", "limit_price", "stop_price"])
def test_order_money_fields_must_be_positive(
    make_harness, monkeypatch, field, bad
):
    harness, _, _ = make_harness()

    def explode(*args, **kwargs):
        raise AssertionError("the guard must not be reached")

    monkeypatch.setattr(harness.guard, "guarded_place_order", explode)
    arguments = {
        "symbol": "AAPL",
        "side": "SELL",
        "quantity": 1,
        "order_type": "LIMIT",
        "journal_entry_id": 1,
    }
    arguments[field] = bad
    if field == "quantity":
        arguments.pop("limit_price", None)
        arguments["order_type"] = "MARKET"
    result = harness.registry.call("place_order", arguments)
    assert result["ok"] is False
    assert result["error"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize("bad", ["-5", "0", "-0.0", 0])
def test_new_stop_must_be_positive(make_harness, bad):
    harness, _, _ = make_harness()
    result = harness.registry.call(
        "raise_stop", {"symbol": "AAPL", "new_stop": bad}
    )
    assert result["ok"] is False
    assert result["error"] == "INVALID_ARGUMENT"


def test_required_null_is_missing_and_optional_null_is_absent(make_harness):
    harness, _, _ = make_harness()

    required = harness.registry.call("get_quote", {"symbol": None})
    assert required["ok"] is False
    assert required["error"] == "INVALID_ARGUMENT"
    assert required["message"] == "missing required argument: symbol"

    optional = harness.registry.call(
        "get_trade_history", {"limit": 1, "symbol": None}
    )
    assert optional["ok"] is True
    assert optional["fills"] == []


# ---------------------------------------------------------------------------
# market status
# ---------------------------------------------------------------------------
def test_market_status_weekday_hours_and_boundaries(make_harness):
    harness, _, _ = make_harness()

    inside = harness.market_status(datetime(2026, 3, 2, 10, 0, tzinfo=NY))
    assert inside["open"] is True
    assert inside["reason"] == "OPEN"

    before = harness.market_status(datetime(2026, 3, 2, 9, 0, tzinfo=NY))
    assert before["open"] is False
    assert before["reason"] == "CLOSED_HOURS"
    assert before["next_open"] == "2026-03-02T09:30:00-05:00"

    at_open = harness.market_status(datetime(2026, 3, 2, 9, 30, tzinfo=NY))
    assert at_open["open"] is True
    assert at_open["reason"] == "OPEN"

    at_close = harness.market_status(datetime(2026, 3, 2, 16, 0, tzinfo=NY))
    assert at_close["open"] is False
    assert at_close["reason"] == "CLOSED_HOURS"
    assert at_close["next_open"] == "2026-03-03T09:30:00-05:00"


def test_market_status_uses_an_early_close(make_harness):
    harness, _, _ = make_harness(
        early_closes={"2026-11-27": "13:00"}
    )

    before = harness.market_status(
        datetime(2026, 11, 27, 12, 59, tzinfo=NY)
    )
    assert before["open"] is True
    assert before["reason"] == "OPEN"
    assert before["close_time"] == "13:00"

    at_close = harness.market_status(
        datetime(2026, 11, 27, 13, 0, tzinfo=NY)
    )
    assert at_close["open"] is False
    assert at_close["reason"] == "CLOSED_HOURS"
    assert at_close["close_time"] == "13:00"

    after = harness.market_status(
        datetime(2026, 11, 27, 13, 1, tzinfo=NY)
    )
    assert after["open"] is False
    assert after["reason"] == "CLOSED_HOURS"
    assert after["close_time"] == "13:00"

    normal = harness.market_status(
        datetime(2026, 11, 25, 15, 59, tzinfo=NY)
    )
    assert normal["open"] is True
    assert normal["close_time"] == "16:00"


def test_market_status_holiday_wins_over_early_close(make_harness):
    harness, _, _ = make_harness(
        holidays=("2026-11-27",),
        early_closes={"2026-11-27": "13:00"},
    )
    status = harness.market_status(
        datetime(2026, 11, 27, 12, 59, tzinfo=NY)
    )
    assert status["open"] is False
    assert status["reason"] == "HOLIDAY"
    assert status["close_time"] == "13:00"


def test_market_status_weekend_holiday_and_dst(make_harness):
    harness, _, _ = make_harness(holidays=("2026-03-04",))

    weekend = harness.market_status(datetime(2026, 3, 7, 10, 0, tzinfo=NY))
    assert weekend["reason"] == "WEEKEND"
    assert weekend["next_open"] == "2026-03-09T09:30:00-04:00"

    holiday = harness.market_status(datetime(2026, 3, 4, 10, 0, tzinfo=NY))
    assert holiday["reason"] == "HOLIDAY"
    assert holiday["next_open"] == "2026-03-05T09:30:00-05:00"

    dst_change = harness.market_status(
        datetime(2026, 3, 8, 10, 0, tzinfo=NY)
    )
    assert dst_change["reason"] == "WEEKEND"
    assert dst_change["local_time"].endswith("-04:00")
    assert dst_change["next_open"] == "2026-03-09T09:30:00-04:00"


# ---------------------------------------------------------------------------
# briefing and monitor
# ---------------------------------------------------------------------------
def _db_snapshot(path):
    conn = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: conn.execute(f'SELECT * FROM "{table}"').fetchall()
            for table in tables
        }
    finally:
        conn.close()


def test_get_briefing_is_read_only_and_includes_latest_wakeup(make_harness):
    harness, _, _ = make_harness()
    paths = [
        harness._resolve(harness.settings.ledger_db),
        harness._resolve(harness.settings.risk_db),
        harness._resolve(harness.settings.journal_db),
    ]
    before = [_db_snapshot(path) for path in paths]
    harness.audit.record_wakeup(
        ran_at=T0,
        kind="monitor",
        steps={
            "record_equity_snapshot": {"ok": True},
            "process_open_orders": {"ok": False, "error": "FAILED"},
        },
        executed=[{"symbol": "AAPL", "status": "FILLED"}],
        warnings=["process_open_orders: FAILED"],
    )

    result = harness.registry.call("get_briefing", {})

    assert result["ok"] is True
    assert result["latest_wakeup"]["time"] == T0.isoformat()
    assert result["latest_wakeup"]["kind"] == "monitor"
    assert result["latest_wakeup"]["failed_steps"] == ["process_open_orders"]
    assert result["latest_wakeup"]["stops_executed"] == [
        {"symbol": "AAPL", "status": "FILLED"}
    ]
    assert result["latest_wakeup"]["warnings"] == [
        "process_open_orders: FAILED"
    ]
    assert "process_open_orders: FAILED" in result["warnings"]
    assert result["market_status"]["reason"] == "CLOSED_HOURS"
    assert result["limits"]["max_position_pct"] == "0.2"
    assert "portfolio" in result
    after = [_db_snapshot(path) for path in paths]
    assert before == after


def test_monitor_skips_when_market_is_closed(make_harness):
    harness, source, clock = make_harness()
    code = monitor.run_monitor(
        harness.settings_path, source=source, clock=clock
    )
    assert code == 0

    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        row = conn.execute(
            "SELECT ran_at, kind, steps_json, executed_json, warnings_json "
            "FROM wakeup_log"
        ).fetchone()
    finally:
        conn.close()
    assert row[1] == "skipped"
    assert row[2] == "{}"
    assert row[3] == "[]"
    assert "CLOSED_HOURS" in row[4]


def test_monitor_runs_wakeup_steps_in_order(make_harness, monkeypatch):
    harness, source, clock = make_harness()
    clock.value = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
    order = []

    def record(**kwargs):
        order.append("record_equity_snapshot")
        return {"recorded": True}

    def process(as_of):
        order.append("process_open_orders")
        return []

    def sync(**kwargs):
        order.append("sync_stops")
        return {}

    def execute(**kwargs):
        order.append("execute_stops")
        return []

    monkeypatch.setattr(harness.guard, "record_equity_snapshot", record)
    monkeypatch.setattr(harness.ledger, "process_open_orders", process)
    monkeypatch.setattr(harness.guard, "sync_stops", sync)
    monkeypatch.setattr(harness.guard, "execute_stops", execute)
    monkeypatch.setattr(monitor, "Harness", lambda *args, **kwargs: harness)

    code = monitor.run_monitor(harness.settings_path)

    assert code == 0
    assert order == [
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    ]
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        kind, steps = conn.execute(
            "SELECT kind, steps_json FROM wakeup_log"
        ).fetchone()
    finally:
        conn.close()
    assert kind == "monitor"
    assert set(json.loads(steps)) == {
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    }


def test_monitor_failing_step_returns_one_and_continues(
    make_harness, monkeypatch
):
    harness, source, clock = make_harness()
    clock.value = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
    order = []

    def record(**kwargs):
        order.append("record_equity_snapshot")
        raise RuntimeError("database is down")

    def process(as_of):
        order.append("process_open_orders")
        return []

    def sync(**kwargs):
        order.append("sync_stops")
        return {}

    def execute(**kwargs):
        order.append("execute_stops")
        return []

    monkeypatch.setattr(harness.guard, "record_equity_snapshot", record)
    monkeypatch.setattr(harness.ledger, "process_open_orders", process)
    monkeypatch.setattr(harness.guard, "sync_stops", sync)
    monkeypatch.setattr(harness.guard, "execute_stops", execute)
    monkeypatch.setattr(monitor, "Harness", lambda *args, **kwargs: harness)

    code = monitor.run_monitor(harness.settings_path)

    assert code == 1
    assert order == [
        "record_equity_snapshot",
        "process_open_orders",
        "sync_stops",
        "execute_stops",
    ]
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        kind, steps = conn.execute(
            "SELECT kind, steps_json FROM wakeup_log"
        ).fetchone()
    finally:
        conn.close()
    assert kind == "monitor"
    assert json.loads(steps)["record_equity_snapshot"]["ok"] is False


def test_monitor_harness_construction_crash_is_logged(make_harness, monkeypatch):
    harness, _, clock = make_harness()

    def explode(*args, **kwargs):
        raise RuntimeError("cannot construct")

    monkeypatch.setattr(monitor, "Harness", explode)
    code = monitor.run_monitor(harness.settings_path, clock=clock)

    assert code == 1
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        kind, steps_json, warnings_json = conn.execute(
            "SELECT kind, steps_json, warnings_json FROM wakeup_log "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert kind == "monitor"
    assert json.loads(steps_json)["error"]["ok"] is False
    assert "cannot construct" in warnings_json


def test_monitor_run_wakeup_crash_is_logged(make_harness, monkeypatch):
    harness, _, clock = make_harness()
    clock.value = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)

    def explode(*args, **kwargs):
        raise RuntimeError("wake-up crashed")

    monkeypatch.setattr(monitor, "Harness", lambda *args, **kwargs: harness)
    monkeypatch.setattr(harness, "run_wakeup", explode)
    code = monitor.run_monitor(harness.settings_path)

    assert code == 1
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        kind, steps_json, warnings_json = conn.execute(
            "SELECT kind, steps_json, warnings_json FROM wakeup_log "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert kind == "monitor"
    assert json.loads(steps_json)["error"]["ok"] is False
    assert "wake-up crashed" in warnings_json


def test_monitor_flags_held_positions_without_a_live_price(
    make_harness, monkeypatch
):
    harness, source, clock = make_harness(
        prices={"AAPL": "100", "MSFT": "100"},
        risk={"require_stop": False, "require_journal_entry": False},
    )
    harness.run_wakeup(harness.start_session())
    for symbol in ("AAPL", "MSFT"):
        entry_id = thesis(harness, symbol, f"{symbol} thesis")
        result = harness.registry.call(
            "place_order",
            {
                "symbol": symbol,
                "side": "BUY",
                "quantity": 10,
                "order_type": "MARKET",
                "journal_entry_id": entry_id,
            },
        )
        assert result["status"] == "FILLED", result

    source.quotes.pop("MSFT")
    clock.value = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(monitor, "Harness", lambda *args, **kwargs: harness)

    code = monitor.run_monitor(harness.settings_path)

    assert code == 2
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        kind, steps_json, warnings_json = conn.execute(
            "SELECT kind, steps_json, warnings_json FROM wakeup_log "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert kind == "monitor"
    assert all(step["ok"] for step in json.loads(steps_json).values())
    warnings = json.loads(warnings_json)
    assert "STOP_UNMONITORED:MSFT" in warnings
    assert "STOP_UNMONITORED:AAPL" not in warnings


def test_monitor_lock_prevents_an_overlapping_run(make_harness, monkeypatch):
    harness, source, clock = make_harness()
    clock.value = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
    lock_path = (
        harness._resolve(harness.settings.audit_db).parent / "monitor.lock"
    )
    fd = monitor._acquire_lock(lock_path)
    assert fd is not None

    def explode(*args, **kwargs):
        raise AssertionError("a locked monitor must not start")

    monkeypatch.setattr(monitor, "Harness", explode)
    try:
        code = monitor.run_monitor(harness.settings_path)
    finally:
        monitor._release_lock(fd)

    assert code == 0
    conn = sqlite3.connect(harness._resolve(harness.settings.audit_db))
    try:
        count = conn.execute("SELECT COUNT(*) FROM wakeup_log").fetchone()[0]
    finally:
        conn.close()
    assert count == 0


# ---------------------------------------------------------------------------
# MCP payloads and optional SDK
# ---------------------------------------------------------------------------
def test_mcp_tool_list_is_the_allowlist(make_harness):
    harness, _, _ = make_harness()
    tools = mcp_server.list_tools_payload(harness)
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    assert all("inputSchema" in tool for tool in tools)


def test_mcp_payload_is_compact_json_and_maps_errors(make_harness):
    harness, _, _ = make_harness()

    result = mcp_server.call_tool_payload(harness, "get_portfolio", {})
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert json.loads(text)["ok"] is True
    assert " " not in text

    unknown = mcp_server.call_tool_payload(harness, "not_a_tool", {})
    assert unknown["isError"] is True
    assert json.loads(unknown["content"][0]["text"])["error"] == "UNKNOWN_TOOL"


def test_mcp_starts_a_new_session_after_idle(make_harness, monkeypatch):
    harness, _, clock = make_harness(idle_minutes=30)
    started = []
    original = harness.start_session

    def wrapped():
        session = original()
        started.append(session)
        return session

    monkeypatch.setattr(harness, "start_session", wrapped)
    mcp_server.call_tool_payload(harness, "get_portfolio", {})
    clock.advance(minutes=30)
    mcp_server.call_tool_payload(harness, "get_portfolio", {})
    assert len(started) == 1

    clock.advance(minutes=31)
    mcp_server.call_tool_payload(harness, "get_portfolio", {})
    assert len(started) == 2


def test_importing_mcp_server_does_not_import_mcp():
    root = Path(__file__).resolve().parents[1]
    script = (
        "import sys; "
        "assert 'mcp' not in sys.modules; "
        "import agent_tools.mcp_server; "
        "assert 'mcp' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_no_print_calls_under_agent_tools():
    root = Path(__file__).resolve().parents[1] / "agent_tools"
    offenders = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


def _mcp_is_error(result):
    if hasattr(result, "is_error"):
        return result.is_error
    return result.isError


def test_mcp_tool_stdout_is_redirected_to_stderr(
    make_harness, monkeypatch, capfd
):
    harness, _, _ = make_harness()

    def noisy(arguments):
        print("junk")
        return {"ok": True, "value": "kept"}

    monkeypatch.setitem(harness.registry._handlers, "get_portfolio", noisy)
    capfd.readouterr()

    result = mcp_server.call_tool_payload(harness, "get_portfolio", {})
    stdout, stderr = capfd.readouterr()

    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"])["value"] == "kept"
    assert "junk" not in stdout
    assert "junk" in stderr


def test_mcp_sdk_in_memory_round_trip(make_harness):
    pytest.importorskip("mcp")
    anyio = pytest.importorskip("anyio")
    from mcp import ClientSession

    try:
        from mcp.client._memory import InMemoryTransport
    except ImportError:
        pytest.skip("MCP SDK has no in-memory transport")

    harness, _, _ = make_harness()
    expected_schemas = {
        tool["name"]: tool["inputSchema"]
        for tool in harness.registry.to_mcp_tools()
    }
    server = mcp_server._make_server(harness)

    async def round_trip():
        async with InMemoryTransport(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listing = await session.list_tools()
                assert {tool.name for tool in listing.tools} == EXPECTED_TOOLS
                assert {
                    tool.name: tool.input_schema for tool in listing.tools
                } == expected_schemas

                portfolio = await session.call_tool("get_portfolio", {})
                assert _mcp_is_error(portfolio) is False
                text = portfolio.content[0].text
                assert '"ok":true' in text
                assert json.loads(text)["ok"] is True

                invalid = await session.call_tool("get_quote", {})
                assert _mcp_is_error(invalid) is True
                invalid_payload = json.loads(invalid.content[0].text)
                assert invalid_payload["error"] == "INVALID_ARGUMENT"

                unknown = await session.call_tool("not_a_tool", {})
                assert _mcp_is_error(unknown) is True
                unknown_payload = json.loads(unknown.content[0].text)
                assert unknown_payload["error"] == "UNKNOWN_TOOL"

    anyio.run(round_trip)
