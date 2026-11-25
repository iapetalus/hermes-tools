"""Join the ledger's closed trades to the journal entries behind them.

Read-only analytics: fills are replayed with average-cost accounting, and each
completed round trip is paired with the thesis/exit entries linked to its
orders.  Nothing is written back, and no float is used anywhere.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any

# Match the ledger's precision so replaying its fills is exact.
_PRECISION = 50


def _holding_days(opened_at: datetime, closed_at: datetime) -> Decimal:
    delta = closed_at - opened_at
    return (
        Decimal(delta.days)
        + Decimal(delta.seconds) / Decimal(86400)
        + Decimal(delta.microseconds) / Decimal(86400000000)
    )


def _linked(journal: Any, order_ids: list[int], kind: str) -> dict[str, Any] | None:
    for order_id in order_ids:
        for entry in journal.entries_for_order(order_id):
            if entry["kind"] == kind:
                return entry
    return None


def _trade_result(
    *,
    symbol: str,
    opened_at: datetime,
    closed_at: datetime,
    total_buy_cost: Decimal,
    total_proceeds: Decimal,
    realized_pnl: Decimal,
    order_ids: list[int],
    journal: Any,
) -> dict[str, Any]:
    thesis = _linked(journal, order_ids, "thesis")
    exit_entry = _linked(journal, order_ids, "exit")
    if realized_pnl > 0:
        outcome = "win"
    elif realized_pnl < 0:
        outcome = "loss"
    else:
        outcome = "flat"
    return {
        "symbol": symbol,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "holding_days": _holding_days(opened_at, closed_at),
        "total_buy_cost": total_buy_cost,
        "total_proceeds": total_proceeds,
        "realized_pnl": realized_pnl,
        "return_pct": realized_pnl / total_buy_cost * 100,
        "order_ids": order_ids,
        "thesis": thesis,
        "exit": exit_entry,
        "thesis_confidence_pct": None if thesis is None else thesis["confidence_pct"],
        "thesis_invalidation": None if thesis is None else thesis["invalidation"],
        "outcome": outcome,
    }


def review_closed_trades(
    ledger: Any, journal: Any, *, symbol: str | None = None
) -> list[dict[str, Any]]:
    """Return every completed position, newest close first."""
    fills = ledger.get_trade_history(symbol=symbol)
    filled_orders = {order["id"] for order in ledger.get_orders(status="FILLED")}

    by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fill in fills:
        if fill["order_id"] in filled_orders:
            by_symbol[fill["symbol"]].append(fill)

    trades: list[dict[str, Any]] = []
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        for sym, sym_fills in by_symbol.items():
            # The ledger mutated this position in insertion (id) order, so the
            # replay has to follow it, even when fills carry out-of-order
            # timestamps.
            sym_fills.sort(key=lambda fill: fill["id"])
            qty = Decimal(0)
            cost = Decimal(0)
            realized = Decimal(0)
            total_buy_cost = Decimal(0)
            total_proceeds = Decimal(0)
            opened_at: datetime | None = None
            order_ids: list[int] = []

            for fill in sym_fills:
                when = datetime.fromisoformat(fill["created_at"])
                fill_qty = fill["qty"]
                price = fill["price"]
                fee = fill["fee"]

                if fill["side"] == "BUY":
                    if qty == 0:
                        # A new trade starts only from a flat position.
                        opened_at = when
                        realized = Decimal(0)
                        total_buy_cost = Decimal(0)
                        total_proceeds = Decimal(0)
                        order_ids = []
                    cost += fill_qty * price + fee
                    qty += fill_qty
                    total_buy_cost += fill_qty * price + fee
                else:
                    if qty == 0:
                        continue  # the ledger cannot oversell; ignore noise
                    if fill_qty == qty:
                        sold_cost = cost
                    else:
                        sold_cost = cost * fill_qty / qty
                    proceeds = fill_qty * price - fee
                    realized += proceeds - sold_cost
                    cost -= sold_cost
                    qty -= fill_qty
                    total_proceeds += proceeds

                if fill["order_id"] not in order_ids:
                    order_ids.append(fill["order_id"])

                if fill["side"] == "SELL" and qty == 0 and opened_at is not None:
                    cost = Decimal(0)
                    trades.append(
                        _trade_result(
                            symbol=sym,
                            opened_at=opened_at,
                            closed_at=when,
                            total_buy_cost=total_buy_cost,
                            total_proceeds=total_proceeds,
                            realized_pnl=realized,
                            order_ids=list(order_ids),
                            journal=journal,
                        )
                    )
                    opened_at = None
                    order_ids = []

    trades.sort(key=lambda trade: (trade["closed_at"], trade["order_ids"][-1]), reverse=True)
    return trades
