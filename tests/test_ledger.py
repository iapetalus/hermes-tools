"""Tests for the paper-trading ledger."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ledger import FakePriceProvider, Ledger, LedgerConfig

AS_OF = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
DEFAULT_PRICES = {"AAPL": "100", "MSFT": "200", "BTC-USD": "40000"}


def make_ledger(prices=None, **config_kwargs):
    all_prices = dict(DEFAULT_PRICES)
    all_prices.update(prices or {})
    provider = FakePriceProvider(all_prices)
    config = LedgerConfig(**config_kwargs) if config_kwargs else LedgerConfig()
    return Ledger(":memory:", provider, config), provider


FREE = dict(fee_per_trade="0", fee_bps="0", slippage_bps="0")


# ---------------------------------------------------------------------------
# buying and selling
# ---------------------------------------------------------------------------
def test_buy_with_enough_cash():
    ledger, _ = make_ledger(**FREE)
    result = ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)

    assert result["status"] == "FILLED"
    assert result["reject_reason"] is None
    assert result["fill"]["price"] == Decimal("100")
    assert result["fill"]["fee"] == Decimal("0")

    portfolio = ledger.get_portfolio(AS_OF)
    assert portfolio["cash"] == Decimal("99000")
    assert portfolio["total_equity"] == Decimal("100000")
    assert portfolio["total_return_pct"] == Decimal("0")
    assert [(p["symbol"], p["qty"]) for p in portfolio["positions"]] == [
        ("AAPL", Decimal("10"))
    ]


def test_buy_without_enough_cash_is_rejected_and_cash_unchanged():
    ledger, _ = make_ledger(**FREE)
    result = ledger.place_order("AAPL", "BUY", Decimal("2000"), "MARKET", as_of=AS_OF)

    assert result["status"] == "REJECTED"
    assert result["reject_reason"] == "INSUFFICIENT_CASH"
    assert "fill" not in result
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("100000")
    assert ledger.get_portfolio(AS_OF)["positions"] == []

    # Rejected orders are still recorded.
    orders = ledger.get_orders()
    assert len(orders) == 1
    assert orders[0]["status"] == "REJECTED"
    assert orders[0]["reject_reason"] == "INSUFFICIENT_CASH"


def test_sell_partial_position():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    result = ledger.place_order("AAPL", "SELL", Decimal("4"), "MARKET", as_of=AS_OF)

    assert result["status"] == "FILLED"

    portfolio = ledger.get_portfolio(AS_OF)
    assert portfolio["cash"] == Decimal("99400")  # 100000 - 1000 + 400
    position = portfolio["positions"][0]
    assert position["qty"] == Decimal("6")
    assert position["avg_cost"] == Decimal("100")  # unchanged by a sale


def test_sell_more_than_held_is_rejected():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)

    result = ledger.place_order("AAPL", "SELL", Decimal("11"), "MARKET", as_of=AS_OF)
    assert result["status"] == "REJECTED"
    assert result["reject_reason"] == "INSUFFICIENT_POSITION"

    portfolio = ledger.get_portfolio(AS_OF)
    assert portfolio["cash"] == Decimal("99000")
    assert portfolio["positions"][0]["qty"] == Decimal("10")


def test_sell_whole_position_deletes_row():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    result = ledger.place_order("AAPL", "SELL", Decimal("10"), "MARKET", as_of=AS_OF)

    assert result["status"] == "FILLED"
    assert ledger.get_portfolio(AS_OF)["positions"] == []
    assert ledger._conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0] == 0
    assert ledger.check_invariants() == []


def test_avg_cost_after_two_buys():
    ledger, provider = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    provider.set_price("AAPL", "200")
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)

    portfolio = ledger.get_portfolio(AS_OF)
    position = portfolio["positions"][0]
    assert position["qty"] == Decimal("20")
    assert position["avg_cost"] == Decimal("150")
    assert position["unrealized_pnl"] == Decimal("1000")  # (200 - 150) * 20
    assert portfolio["cash"] == Decimal("97000")


# ---------------------------------------------------------------------------
# fees and slippage
# ---------------------------------------------------------------------------
def test_fees_and_slippage_are_applied():
    ledger, provider = make_ledger(
        **{
            "starting_cash": "10000",
            "fee_per_trade": "1",
            "fee_bps": "10",  # 0.10%
            "slippage_bps": "5",  # 0.05%
        }
    )

    buy = ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    # price = 100 * 1.0005 = 100.05, notional = 1000.5
    # fee   = 1 + 1000.5 * 0.001 = 2.0005
    assert buy["fill"]["price"] == Decimal("100.05")
    assert buy["fill"]["fee"] == Decimal("2.0005")
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("8997.4995")

    provider.set_price("AAPL", "200")
    sell = ledger.place_order("AAPL", "SELL", Decimal("4"), "MARKET", as_of=AS_OF)
    # price = 200 * 0.9995 = 199.9, notional = 799.6
    # fee   = 1 + 799.6 * 0.001 = 1.7996
    assert sell["fill"]["price"] == Decimal("199.9")
    assert sell["fill"]["fee"] == Decimal("1.7996")
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("9795.2999")

    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# limit orders
# ---------------------------------------------------------------------------
def test_limit_buy_not_marketable_rests_then_fills():
    ledger, provider = make_ledger(**{"slippage_bps": "5", "fee_per_trade": "0", "fee_bps": "0"})

    result = ledger.place_order(
        "AAPL", "BUY", Decimal("5"), "LIMIT", limit_price=Decimal("99"), as_of=AS_OF
    )
    assert result["status"] == "OPEN"
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("100000")
    assert ledger.get_orders(status="OPEN")[0]["id"] == result["order_id"]

    # Price falls below the limit: the order should now fill.
    provider.set_price("AAPL", "98")
    processed = ledger.process_open_orders(AS_OF)

    assert [r["status"] for r in processed] == ["FILLED"]
    assert processed[0]["fill"]["price"] == Decimal("98.049")  # 98 * 1.0005
    assert ledger.get_portfolio(AS_OF)["positions"][0]["qty"] == Decimal("5")
    assert ledger.check_invariants() == []


def test_limit_order_never_fills_worse_than_limit():
    ledger, provider = make_ledger(**{"slippage_bps": "50", "fee_per_trade": "0", "fee_bps": "0"})

    buy = ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("100"), as_of=AS_OF
    )
    assert buy["status"] == "FILLED"
    assert buy["fill"]["price"] <= Decimal("100")

    provider.set_price("MSFT", "100")
    sell = ledger.place_order(
        "MSFT", "SELL", Decimal("1"), "LIMIT", limit_price=Decimal("100"), as_of=AS_OF
    )
    assert sell["status"] == "REJECTED"  # nothing held, not a pricing failure
    assert sell["reject_reason"] == "INSUFFICIENT_POSITION"

    # Hold MSFT first, then check a sell limit never fills below its limit.
    ledger.place_order("MSFT", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    provider.set_price("MSFT", "101")
    sell = ledger.place_order(
        "MSFT", "SELL", Decimal("1"), "LIMIT", limit_price=Decimal("100"), as_of=AS_OF
    )
    assert sell["status"] == "FILLED"
    assert sell["fill"]["price"] >= Decimal("100")
    assert sell["fill"]["price"] == Decimal("100.495")  # 101 * 0.995


def test_limit_sell_not_marketable_rests_and_sells_at_limit_floor():
    ledger, provider = make_ledger(**{"slippage_bps": "50", "fee_per_trade": "0", "fee_bps": "0"})
    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)  # at 100

    result = ledger.place_order(
        "AAPL", "SELL", Decimal("1"), "LIMIT", limit_price=Decimal("150"), as_of=AS_OF
    )
    assert result["status"] == "OPEN"

    # Market jumps above the limit; slippage would normally sit below it.
    provider.set_price("AAPL", "150")
    processed = ledger.process_open_orders(AS_OF)
    assert processed[0]["status"] == "FILLED"
    assert processed[0]["fill"]["price"] == Decimal("150")  # capped at the limit


def test_open_limit_order_rechecks_cash_at_fill_time():
    ledger, provider = make_ledger(**FREE)
    # Rest a buy that would cost 4_750, then spend almost all the cash elsewhere.
    rested = ledger.place_order(
        "AAPL", "BUY", Decimal("50"), "LIMIT", limit_price=Decimal("95"), as_of=AS_OF
    )
    assert rested["status"] == "OPEN"
    provider.set_price("BTC-USD", "3000")
    ledger.place_order("BTC-USD", "BUY", Decimal("33"), "MARKET", as_of=AS_OF)
    provider.set_price("AAPL", "94")
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("1000")

    processed = ledger.process_open_orders(AS_OF)
    assert processed[0]["order_id"] == rested["order_id"]
    assert processed[0]["status"] == "REJECTED"
    assert processed[0]["reject_reason"] == "INSUFFICIENT_CASH"
    assert ledger.get_orders(status="REJECTED")
    assert ledger.check_invariants() == []


def test_process_open_orders_leaves_unmarketable_orders_open():
    ledger, provider = make_ledger(**FREE)
    ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("90"), as_of=AS_OF
    )
    assert ledger.process_open_orders(AS_OF)[0]["status"] == "OPEN"
    assert ledger.get_orders(status="OPEN")


# ---------------------------------------------------------------------------
# cancelling
# ---------------------------------------------------------------------------
def test_cancel_open_order_and_refuse_filled_order():
    ledger, _ = make_ledger(**FREE)
    rested = ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("90"), as_of=AS_OF
    )

    cancelled = ledger.cancel_order(rested["order_id"], AS_OF)
    assert cancelled["cancelled"] is True
    assert cancelled["status"] == "CANCELLED"
    assert ledger.get_orders(status="CANCELLED")

    filled = ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    refused = ledger.cancel_order(filled["order_id"], AS_OF)
    assert refused["cancelled"] is False
    assert refused["reason"] == "NOT_OPEN"
    assert refused["status"] == "FILLED"

    missing = ledger.cancel_order(9999, AS_OF)
    assert missing["cancelled"] is False
    assert missing["reason"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# rejections
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs, expected",
    [
        (dict(side="BUY", qty="0", order_type="MARKET"), "INVALID_QTY"),
        (dict(side="BUY", qty="-1", order_type="MARKET"), "INVALID_QTY"),
        (dict(side="HOLD", qty="1", order_type="MARKET"), "INVALID_SIDE"),
        (dict(side="BUY", qty="1", order_type="STOP"), "INVALID_TYPE"),
        (dict(side="BUY", qty="1", order_type="LIMIT"), "MISSING_LIMIT_PRICE"),
    ],
)
def test_invalid_orders_are_rejected(kwargs, expected):
    ledger, _ = make_ledger(**FREE)
    result = ledger.place_order("AAPL", as_of=AS_OF, **kwargs)
    assert result["status"] == "REJECTED"
    assert result["reject_reason"] == expected
    assert ledger.get_orders()[0]["status"] == "REJECTED"
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("100000")


def test_price_unavailable_is_rejected():
    ledger, _ = make_ledger(**FREE)
    result = ledger.place_order("TSLA", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    assert result["status"] == "REJECTED"
    assert result["reject_reason"] == "PRICE_UNAVAILABLE"
    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# fractional quantities
# ---------------------------------------------------------------------------
def test_fractional_quantities_have_no_drift():
    ledger, provider = make_ledger(**FREE)
    qty = Decimal("0.00125")

    buy = ledger.place_order("BTC-USD", "BUY", qty, "MARKET", as_of=AS_OF)
    assert buy["status"] == "FILLED"
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("99950")
    assert ledger.get_portfolio(AS_OF)["positions"][0]["qty"] == qty

    provider.set_price("BTC-USD", "41000")
    sell = ledger.place_order("BTC-USD", "SELL", qty, "MARKET", as_of=AS_OF)
    assert sell["status"] == "FILLED"
    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("100001.25")
    assert ledger.get_portfolio(AS_OF)["positions"] == []

    # No dust is left behind in the fills either.
    history = ledger.get_trade_history("BTC-USD")
    assert [f["qty"] for f in history] == [qty, qty]
    assert ledger.check_invariants() == []


def test_fractional_quantity_cannot_exceed_holding():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("BTC-USD", "BUY", Decimal("0.00125"), "MARKET", as_of=AS_OF)
    result = ledger.place_order(
        "BTC-USD", "SELL", Decimal("0.00125001"), "MARKET", as_of=AS_OF
    )
    assert result["reject_reason"] == "INSUFFICIENT_POSITION"


# ---------------------------------------------------------------------------
# atomicity
# ---------------------------------------------------------------------------
def test_failed_operation_rolls_back(monkeypatch):
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("5"), "MARKET", as_of=AS_OF)

    before_cash = ledger.get_portfolio(AS_OF)["cash"]
    before_orders = len(ledger.get_orders())
    before_fills = len(ledger.get_trade_history())

    def boom(**kwargs):
        raise RuntimeError("simulated failure while writing the fill")

    monkeypatch.setattr(ledger, "_insert_fill", boom)

    with pytest.raises(RuntimeError, match="simulated failure"):
        ledger.place_order("AAPL", "BUY", Decimal("5"), "MARKET", as_of=AS_OF)

    monkeypatch.undo()

    assert ledger.get_portfolio(AS_OF)["cash"] == before_cash
    assert len(ledger.get_orders()) == before_orders
    assert len(ledger.get_trade_history()) == before_fills
    assert ledger.get_portfolio(AS_OF)["positions"][0]["qty"] == Decimal("5")
    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# invariants
# ---------------------------------------------------------------------------
def test_invariants_hold_after_random_sequence():
    rng = random.Random(20261121)
    provider = FakePriceProvider(dict(DEFAULT_PRICES))
    ledger = Ledger(":memory:", provider, LedgerConfig(fee_per_trade="0.5", fee_bps="2", slippage_bps="5"))

    symbols = ["AAPL", "MSFT", "BTC-USD"]
    prices = {s: Decimal(DEFAULT_PRICES[s]) for s in symbols}

    def random_qty(symbol: str) -> Decimal:
        if symbol == "BTC-USD":
            return Decimal(rng.choice(["0.00125", "0.005", "0.01", "0.0025"]))
        return Decimal(rng.randint(1, 15))

    for _ in range(500):
        symbol = rng.choice(symbols)
        action = rng.random()

        if action < 0.20:
            # Nudge a price so resting limit orders sometimes become marketable.
            factor = Decimal(rng.choice(["0.97", "0.99", "1.0", "1.01", "1.04"]))
            prices[symbol] = (prices[symbol] * factor).quantize(Decimal("0.01"))
            provider.set_price(symbol, prices[symbol])
        elif action < 0.55:
            side = rng.choice(["BUY", "SELL"])
            ledger.place_order(symbol, side, random_qty(symbol), "MARKET", as_of=AS_OF)
        elif action < 0.75:
            side = rng.choice(["BUY", "SELL"])
            market = prices[symbol]
            # Some limits are marketable, some rest.
            offset = Decimal(rng.choice(["0.95", "1.0", "1.05"]))
            limit = (market * offset).quantize(Decimal("0.01"))
            ledger.place_order(
                symbol, side, random_qty(symbol), "LIMIT", limit_price=limit, as_of=AS_OF
            )
        elif action < 0.88:
            open_orders = ledger.get_orders(status="OPEN")
            if open_orders:
                ledger.cancel_order(rng.choice(open_orders)["id"], AS_OF)
        else:
            ledger.process_open_orders(AS_OF)

    violations = ledger.check_invariants()
    assert violations == [], violations
    assert ledger.get_portfolio(AS_OF)["cash"] >= 0


def test_invariants_flag_corrupted_db():
    ledger, provider = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    provider.set_price("BTC-USD", "40000")
    ledger.place_order("BTC-USD", "BUY", Decimal("0.01"), "MARKET", as_of=AS_OF)

    assert ledger.check_invariants() == []

    # Someone edits the database behind the API's back.
    ledger._conn.execute("UPDATE account SET cash = '999999' WHERE id = 1")
    ledger._conn.execute(
        "UPDATE positions SET quantity = '-3' WHERE symbol = 'AAPL'"
    )

    violations = ledger.check_invariants()
    assert violations  # non-empty
    joined = " | ".join(violations)
    assert "CASH_MISMATCH" in joined
    assert "NEGATIVE_POSITION" in joined
    assert "POSITION_MISMATCH" in joined


def test_invariant_flags_order_without_matching_fills():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)

    # Mark a FILLED order as if only half of it had been filled.
    ledger._conn.execute("UPDATE orders SET qty = '20' WHERE status = 'FILLED'")
    violations = ledger.check_invariants()
    assert any(v.startswith("FILLED_QTY_MISMATCH") for v in violations)
    assert any(v.startswith("CASH_MISMATCH") for v in violations) is False


# ---------------------------------------------------------------------------
# price validation
# ---------------------------------------------------------------------------
def test_non_positive_or_non_finite_price_is_unavailable():
    ledger, provider = make_ledger(**FREE)

    for bad in ("0", "-50", "NaN", "Infinity"):
        provider.set_price("AAPL", bad)
        result = ledger.place_order(
            "AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF
        )
        assert result["status"] == "REJECTED", bad
        assert result["reject_reason"] == "PRICE_UNAVAILABLE", bad

    assert ledger.get_portfolio(AS_OF)["cash"] == Decimal("100000")
    assert ledger.get_portfolio(AS_OF)["positions"] == []
    assert ledger.check_invariants() == []


def test_non_positive_price_leaves_limit_order_open():
    ledger, provider = make_ledger(**FREE)
    rested = ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("90"), as_of=AS_OF
    )
    provider.set_price("AAPL", "-1")
    processed = ledger.process_open_orders(AS_OF)
    assert processed[0]["order_id"] == rested["order_id"]
    assert processed[0]["reason"] == "PRICE_UNAVAILABLE"
    assert ledger.get_orders(status="OPEN")
    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# portfolio with unavailable prices
# ---------------------------------------------------------------------------
def test_portfolio_falls_back_to_cost_basis_when_price_unavailable():
    ledger, provider = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=AS_OF)
    ledger.place_order("MSFT", "BUY", Decimal("2"), "MARKET", as_of=AS_OF)
    assert all(p["stale"] is False for p in ledger.get_portfolio(AS_OF)["positions"])

    # AAPL can no longer be marked, but the portfolio still answers.
    provider.set_price("AAPL", "0")
    portfolio = ledger.get_portfolio(AS_OF)

    aapl = next(p for p in portfolio["positions"] if p["symbol"] == "AAPL")
    assert aapl["last_price"] is None
    assert aapl["stale"] is True
    assert aapl["market_value"] == Decimal("1000")  # qty * avg_cost
    assert aapl["unrealized_pnl"] == Decimal("0")

    msft = next(p for p in portfolio["positions"] if p["symbol"] == "MSFT")
    assert msft["stale"] is False
    assert msft["last_price"] == Decimal("200")
    assert portfolio["total_equity"] == portfolio["cash"] + Decimal("1400")


# ---------------------------------------------------------------------------
# symbol normalization
# ---------------------------------------------------------------------------
def test_symbols_are_stripped_and_uppercased_everywhere():
    ledger, _ = make_ledger(**FREE)

    buy = ledger.place_order(
        "  aapl  ", "buy", Decimal("10"), "market", as_of=AS_OF
    )
    assert buy["status"] == "FILLED"
    assert buy["fill"]["symbol"] == "AAPL"

    ledger.place_order("Aapl", "SELL", Decimal("4"), "MARKET", as_of=AS_OF)

    portfolio = ledger.get_portfolio(AS_OF)
    assert [p["symbol"] for p in portfolio["positions"]] == ["AAPL"]
    assert portfolio["positions"][0]["qty"] == Decimal("6")

    assert ledger.get_orders()[0]["symbol"] == "AAPL"
    assert len(ledger.get_trade_history(" aaPl ")) == 2
    assert len(ledger.get_trade_history("aapl")) == 2


def test_limit_order_symbol_is_normalized_before_resting():
    ledger, _ = make_ledger(**FREE)
    rested = ledger.place_order(
        " aapl ", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("90"), as_of=AS_OF
    )
    assert rested["status"] == "OPEN"
    assert ledger.get_orders(status="OPEN")[0]["symbol"] == "AAPL"


# ---------------------------------------------------------------------------
# adverse fill-price rounding
# ---------------------------------------------------------------------------
def test_fill_prices_round_against_the_trader():
    ledger, _ = make_ledger(
        prices={"AAPL": "1.23456789"},
        fee_per_trade="0",
        fee_bps="0",
        slippage_bps="5",
    )

    buy = ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    # 1.23456789 * 1.0005 = 1.235185173945 -> rounded UP to 8dp.
    assert buy["fill"]["price"] == Decimal("1.23518518")

    sell = ledger.place_order("AAPL", "SELL", Decimal("1"), "MARKET", as_of=AS_OF)
    # 1.23456789 * 0.9995 = 1.233950606055 -> rounded DOWN to 8dp.
    assert sell["fill"]["price"] == Decimal("1.23395060")

    assert ledger.check_invariants() == []


def test_adverse_rounding_still_respects_the_limit():
    ledger, provider = make_ledger(
        prices={"AAPL": "1.23456789"},
        fee_per_trade="0",
        fee_bps="0",
        slippage_bps="5",
    )
    buy = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("1.23456789"),
        as_of=AS_OF,
    )
    assert buy["status"] == "FILLED"
    assert buy["fill"]["price"] == Decimal("1.23456789")  # clamped to the limit

    provider.set_price("AAPL", "2")
    sell = ledger.place_order(
        "AAPL",
        "SELL",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("2"),
        as_of=AS_OF,
    )
    assert sell["status"] == "FILLED"
    # 2 * 0.9995 = 1.999 -> rounded down, then clamped up to the limit.
    assert sell["fill"]["price"] == Decimal("2")


# ---------------------------------------------------------------------------
# numeric validation
# ---------------------------------------------------------------------------
def test_non_finite_numbers_are_rejected():
    ledger, _ = make_ledger(**FREE)

    for bad in (Decimal("NaN"), Decimal("Infinity"), "NaN"):
        with pytest.raises(ValueError):
            ledger.place_order("AAPL", "BUY", bad, "MARKET", as_of=AS_OF)

    with pytest.raises(ValueError):
        ledger.place_order(
            "AAPL",
            "BUY",
            Decimal("1"),
            "LIMIT",
            limit_price=Decimal("Infinity"),
            as_of=AS_OF,
        )

    assert ledger.get_orders() == []


def test_quantity_with_more_than_8_decimals_is_rejected():
    ledger, _ = make_ledger(**FREE)

    fine = ledger.place_order("AAPL", "BUY", Decimal("0.12345678"), "MARKET", as_of=AS_OF)
    assert fine["status"] == "FILLED"

    too_precise = ledger.place_order(
        "AAPL", "BUY", Decimal("0.123456789"), "MARKET", as_of=AS_OF
    )
    assert too_precise["status"] == "REJECTED"
    assert too_precise["reject_reason"] == "INVALID_QTY"

    tiny = ledger.place_order("AAPL", "BUY", Decimal("0.000000001"), "MARKET", as_of=AS_OF)
    assert tiny["reject_reason"] == "INVALID_QTY"

    assert ledger.check_invariants() == []


def test_limit_price_with_more_than_8_decimals_is_rejected():
    ledger, _ = make_ledger(**FREE)

    fine = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("99.12345678"),
        as_of=AS_OF,
    )
    assert fine["status"] == "OPEN"

    too_precise = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("99.123456789"),
        as_of=AS_OF,
    )
    assert too_precise["status"] == "REJECTED"
    assert too_precise["reject_reason"] == "INVALID_LIMIT_PRICE"

    # A missing or non-positive limit still reports MISSING_LIMIT_PRICE.
    missing = ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", as_of=AS_OF
    )
    assert missing["reject_reason"] == "MISSING_LIMIT_PRICE"

    # Precision is only checked for LIMIT orders.
    market = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("1"),
        "MARKET",
        limit_price=Decimal("99.123456789"),
        as_of=AS_OF,
    )
    assert market["status"] == "FILLED"

    assert ledger.check_invariants() == []


def test_quantity_with_trailing_zeros_is_accepted():
    ledger, _ = make_ledger(**FREE)

    result = ledger.place_order(
        "AAPL", "BUY", Decimal("1.000000000"), "MARKET", as_of=AS_OF
    )
    assert result["status"] == "FILLED"
    assert result["fill"]["qty"] == Decimal("1")

    # The caller's exact Decimal is stored, trailing zeros included.
    assert str(ledger.get_orders()[0]["qty"]) == "1.000000000"
    assert ledger.check_invariants() == []


def test_limit_price_with_trailing_zeros_rests_and_fills():
    ledger, provider = make_ledger(**FREE)

    rested = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("1"),
        "LIMIT",
        limit_price=Decimal("95.0000000000"),
        as_of=AS_OF,
    )
    assert rested["status"] == "OPEN"
    assert str(ledger.get_orders()[0]["limit_price"]) == "95.0000000000"

    provider.set_price("AAPL", "94")
    results = ledger.process_open_orders(AS_OF)
    assert results[0]["status"] == "FILLED"
    assert results[0]["fill"]["price"] == Decimal("94")
    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# connection setup and as_of ordering
# ---------------------------------------------------------------------------
def test_connection_sets_busy_timeout_and_wal(tmp_path):
    ledger = Ledger(str(tmp_path / "ledger.db"))
    assert ledger._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    mode = ledger._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    ledger.close()

    memory = Ledger(":memory:")
    assert memory._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert memory._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"


def test_as_of_is_required_and_cannot_precede_recorded_history():
    ledger, _ = make_ledger(**FREE)

    with pytest.raises(TypeError):
        ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET")

    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)

    with pytest.raises(ValueError, match="earlier than"):
        ledger.place_order(
            "AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF - timedelta(seconds=1)
        )

    # The same timestamp is fine, and so is anything later.
    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF + timedelta(seconds=1)
    )
    assert ledger.check_invariants() == []


def test_as_of_guard_runs_inside_the_transaction(monkeypatch):
    ledger, _ = make_ledger(**FREE)
    original = ledger._assert_as_of_not_before_latest
    in_transaction: list[bool] = []

    def wrapper(as_of):
        in_transaction.append(ledger._conn.in_transaction)
        return original(as_of)

    monkeypatch.setattr(ledger, "_assert_as_of_not_before_latest", wrapper)

    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    assert in_transaction == [True]

    # The refusal still happens, and still rolls the transaction back.
    with pytest.raises(ValueError, match="earlier than"):
        ledger.place_order(
            "AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF - timedelta(seconds=1)
        )
    assert in_transaction == [True, True]
    assert len(ledger.get_orders()) == 1
    assert ledger.check_invariants() == []


# ---------------------------------------------------------------------------
# additional invariant corruption cases
# ---------------------------------------------------------------------------
def test_invariant_flags_open_order_without_limit_price():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order(
        "AAPL", "BUY", Decimal("1"), "LIMIT", limit_price=Decimal("90"), as_of=AS_OF
    )
    assert ledger.check_invariants() == []

    ledger._conn.execute("UPDATE orders SET limit_price = NULL WHERE status = 'OPEN'")
    violations = ledger.check_invariants()
    assert any(v.startswith("OPEN_ORDER_WITHOUT_LIMIT") for v in violations)


def test_invariant_flags_rejected_order_without_reason():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("0"), "MARKET", as_of=AS_OF)
    assert ledger.check_invariants() == []

    ledger._conn.execute(
        "UPDATE orders SET reject_reason = NULL WHERE status = 'REJECTED'"
    )
    violations = ledger.check_invariants()
    assert any(v.startswith("REJECTED_ORDER_WITHOUT_REASON") for v in violations)


def test_invariant_flags_fill_on_non_filled_order():
    ledger, _ = make_ledger(**FREE)
    ledger.place_order("AAPL", "BUY", Decimal("1"), "MARKET", as_of=AS_OF)
    assert ledger.check_invariants() == []

    ledger._conn.execute("UPDATE orders SET status = 'CANCELLED' WHERE status = 'FILLED'")
    violations = ledger.check_invariants()
    assert any(v.startswith("FILL_FOR_UNFILLED_ORDER") for v in violations)
