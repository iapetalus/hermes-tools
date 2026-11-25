"""SQLite-backed paper-trading ledger.

The ledger is the single source of truth for a simulated cash account.  Every
mutation goes through one of the public methods below and happens inside a
single SQLite transaction.  All money and quantities are `Decimal` values and
are persisted as TEXT, never floats.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import (
    Decimal,
    InvalidOperation,
    ROUND_DOWN,
    ROUND_HALF_UP,
    ROUND_UP,
    localcontext,
)
from typing import Any, Iterable, Iterator

from .config import LedgerConfig
from .prices import PriceProvider, PriceUnavailable

# Wide enough that the only rounding in the system is the explicit quantize()
# calls below (8dp prices, 8dp fees).  Everything else is exact.
_PRECISION = 50
# Smallest price/fee increment: 8 decimal places, satoshi-style.
_TICK = Decimal("0.00000001")
_BPS = Decimal("10000")

_VALID_STATUSES = ("FILLED", "OPEN", "CANCELLED", "REJECTED")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    starting_cash TEXT NOT NULL,
    cash          TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    symbol    TEXT PRIMARY KEY,
    quantity  TEXT NOT NULL,
    avg_cost  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol           TEXT NOT NULL,
    side             TEXT NOT NULL,
    qty              TEXT NOT NULL,
    order_type       TEXT NOT NULL,
    limit_price      TEXT,
    status           TEXT NOT NULL,
    reject_reason    TEXT,
    journal_entry_id INTEGER,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL REFERENCES orders(id),
    symbol     TEXT NOT NULL,
    side       TEXT NOT NULL,
    qty        TEXT NOT NULL,
    price      TEXT NOT NULL,
    fee        TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fills_order  ON fills(order_id);
CREATE INDEX IF NOT EXISTS idx_fills_symbol ON fills(symbol);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
"""


def _dec(value: str | Decimal | int) -> Decimal:
    """Read a value that was stored as TEXT."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _num(value: Any, name: str) -> Decimal:
    """Coerce a caller-supplied number to Decimal.

    Floats are rejected: using them for money is a programmer error.  Non-finite
    values (NaN, Infinity) are rejected because no arithmetic on them is valid.
    """
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise TypeError(
            f"{name} must be Decimal, int or str, not {type(value).__name__} "
            "(floats are not allowed for money/quantity)"
        )
    if not result.is_finite():
        raise ValueError(f"{name} must be finite, got {result}")
    return result


def _utc(as_of: datetime) -> datetime:
    if not isinstance(as_of, datetime):
        raise TypeError(f"as_of must be a datetime, not {type(as_of).__name__}")
    if as_of.tzinfo is None:
        return as_of.replace(tzinfo=timezone.utc)
    return as_of.astimezone(timezone.utc)


def _symbol(symbol: str) -> str:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    return symbol.strip().upper()


class Ledger:
    """The agent-facing paper-trading ledger."""

    def __init__(
        self,
        db_path: str = ":memory:",
        price_provider: PriceProvider | None = None,
        config: LedgerConfig | None = None,
    ) -> None:
        self.config = config or LedgerConfig()
        self.price_provider = price_provider
        self._conn = sqlite3.connect(db_path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        # Wait rather than failing instantly when another writer holds the lock.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA foreign_keys = ON")
        if str(db_path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        self._ensure_account()

    # ------------------------------------------------------------------
    # setup / plumbing
    # ------------------------------------------------------------------
    def _ensure_account(self) -> None:
        row = self._conn.execute("SELECT id FROM account WHERE id = 1").fetchone()
        if row is None:
            with self._txn():
                self._conn.execute(
                    "INSERT INTO account (id, starting_cash, cash, created_at) VALUES (1, ?, ?, ?)",
                    (
                        str(self.config.starting_cash),
                        str(self.config.starting_cash),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

    @contextmanager
    def _txn(self) -> Iterator[None]:
        """All state changes happen inside exactly one of these."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()

    def _account(self) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM account WHERE id = 1").fetchone()

    def _cash(self) -> Decimal:
        account = self._account()
        if account is None:
            raise RuntimeError("account row is missing")
        return _dec(account["cash"])

    def _position(self, symbol: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM positions WHERE symbol = ?", (symbol,)
        ).fetchone()

    def _position_qty(self, symbol: str) -> Decimal:
        row = self._position(symbol)
        return Decimal(0) if row is None else _dec(row["quantity"])

    def _price(self, symbol: str, as_of: datetime) -> Decimal:
        """Return a usable price, or raise PriceUnavailable.

        A provider that returns a non-finite or non-positive price is treated
        exactly like one that has no price at all: callers record
        PRICE_UNAVAILABLE instead of writing garbage into the ledger.
        """
        if self.price_provider is None:
            raise RuntimeError("Ledger was created without a price_provider")
        try:
            price = _num(self.price_provider.get_price(symbol, as_of), "price")
        except ValueError as exc:
            raise PriceUnavailable(symbol, as_of) from exc
        if not price.is_finite() or price <= 0:
            raise PriceUnavailable(symbol, as_of)
        return price

    def _assert_as_of_not_before_latest(self, as_of: datetime) -> None:
        """Refuse to write history earlier than what is already recorded."""
        row = self._conn.execute(
            """
            SELECT MAX(stamp) FROM (
                SELECT created_at AS stamp FROM orders
                UNION ALL SELECT updated_at FROM orders
                UNION ALL SELECT created_at FROM fills
            )
            """
        ).fetchone()
        latest = row[0] if row is not None else None
        if latest is None:
            return
        latest_dt = _utc(datetime.fromisoformat(latest))
        if as_of < latest_dt:
            raise ValueError(
                f"as_of {as_of.isoformat()} is earlier than the latest ledger "
                f"timestamp {latest_dt.isoformat()}"
            )

    # ------------------------------------------------------------------
    # pricing rules
    # ------------------------------------------------------------------
    def _fill_terms(
        self,
        side: str,
        qty: Decimal,
        market_price: Decimal,
        limit_price: Decimal | None,
    ) -> tuple[Decimal, Decimal]:
        """Return (fill_price, fee) for a fill that is allowed to happen."""
        slippage = self.config.slippage_bps / _BPS

        # The clamp bound must itself be 8dp, so a stored limit with more
        # precision cannot leak into a fill price.  Round it in the safe
        # direction: a BUY limit only gets lower, a SELL limit only gets higher.
        limit_bound: Decimal | None = None
        if limit_price is not None:
            limit_bound = limit_price.quantize(
                _TICK, rounding=ROUND_DOWN if side == "BUY" else ROUND_UP
            )

        if side == "BUY":
            base = market_price if limit_bound is None else min(market_price, limit_bound)
            raw = base * (1 + slippage)
            if limit_bound is not None:
                raw = min(raw, limit_bound)
            # Round up against the buyer, then clamp so a limit buy can never
            # fill above its limit.
            price = raw.quantize(_TICK, rounding=ROUND_UP)
            if limit_bound is not None:
                price = min(price, limit_bound)
        else:
            base = market_price if limit_bound is None else max(market_price, limit_bound)
            raw = base * (1 - slippage)
            if limit_bound is not None:
                raw = max(raw, limit_bound)
            # Round down against the seller, then clamp so a limit sell can never
            # fill below its limit.
            price = raw.quantize(_TICK, rounding=ROUND_DOWN)
            if limit_bound is not None:
                price = max(price, limit_bound)

        fee = self.config.fee_per_trade + qty * price * self.config.fee_bps / _BPS
        fee = fee.quantize(_TICK, rounding=ROUND_HALF_UP)
        return price, fee

    def _unaffordable(self, symbol: str, side: str, qty: Decimal, price: Decimal, fee: Decimal) -> str | None:
        if side == "BUY":
            if qty * price + fee > self._cash():
                return "INSUFFICIENT_CASH"
        else:
            if qty > self._position_qty(symbol):
                return "INSUFFICIENT_POSITION"
        return None

    @staticmethod
    def _is_marketable(side: str, market_price: Decimal, limit_price: Decimal) -> bool:
        if side == "BUY":
            return market_price <= limit_price
        return market_price >= limit_price

    # ------------------------------------------------------------------
    # persistence helpers
    # ------------------------------------------------------------------
    def _insert_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        order_type: str,
        limit_price: Decimal | None,
        status: str,
        reject_reason: str | None,
        journal_entry_id: int | None,
        as_of: datetime,
    ) -> int:
        stamp = as_of.isoformat()
        cursor = self._conn.execute(
            """
            INSERT INTO orders
                (symbol, side, qty, order_type, limit_price, status,
                 reject_reason, journal_entry_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                symbol,
                side,
                str(qty),
                order_type,
                None if limit_price is None else str(limit_price),
                status,
                reject_reason,
                journal_entry_id,
                stamp,
                stamp,
            ),
        )
        return int(cursor.lastrowid)

    def _set_order_status(self, order_id: int, status: str, reason: str | None, as_of: datetime) -> None:
        self._conn.execute(
            "UPDATE orders SET status = ?, reject_reason = ?, updated_at = ? WHERE id = ?",
            (status, reason, as_of.isoformat(), order_id),
        )

    def _insert_fill(
        self,
        *,
        order_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
        as_of: datetime,
    ) -> int:
        cursor = self._conn.execute(
            """
            INSERT INTO fills (order_id, symbol, side, qty, price, fee, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                symbol,
                side,
                str(qty),
                str(price),
                str(fee),
                as_of.isoformat(),
            ),
        )
        return int(cursor.lastrowid)

    def _apply_fill(
        self,
        *,
        order_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
        as_of: datetime,
    ) -> dict[str, Any]:
        """Book a fill: record it, move cash and update the position."""
        fill_id = self._insert_fill(
            order_id=order_id,
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            fee=fee,
            as_of=as_of,
        )

        cash = self._cash()
        position = self._position(symbol)

        if side == "BUY":
            cash = cash - qty * price - fee
            if position is None:
                new_qty = qty
                new_avg = price
            else:
                old_qty = _dec(position["quantity"])
                old_avg = _dec(position["avg_cost"])
                new_qty = old_qty + qty
                new_avg = (old_qty * old_avg + qty * price) / new_qty
            self._conn.execute(
                """
                INSERT INTO positions (symbol, quantity, avg_cost) VALUES (?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    quantity = excluded.quantity,
                    avg_cost = excluded.avg_cost
                """,
                (symbol, str(new_qty), str(new_avg)),
            )
        else:
            cash = cash + qty * price - fee
            if position is None:
                # Guarded by the affordability check before we get here.
                raise RuntimeError(f"cannot sell {symbol}: no position")
            remaining = _dec(position["quantity"]) - qty
            if remaining == 0:
                self._conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
            else:
                self._conn.execute(
                    "UPDATE positions SET quantity = ? WHERE symbol = ?",
                    (str(remaining), symbol),
                )

        self._conn.execute("UPDATE account SET cash = ? WHERE id = 1", (str(cash),))

        return {
            "id": fill_id,
            "order_id": order_id,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "price": price,
            "fee": fee,
            "created_at": as_of.isoformat(),
        }

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def get_portfolio(self, as_of: datetime) -> dict[str, Any]:
        as_of = _utc(as_of)
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            account = self._account()
            if account is None:
                raise RuntimeError("account row is missing")
            cash = _dec(account["cash"])
            starting_cash = _dec(account["starting_cash"])

            positions = []
            market_total = Decimal(0)
            for row in self._conn.execute(
                "SELECT symbol, quantity, avg_cost FROM positions ORDER BY symbol"
            ):
                symbol = row["symbol"]
                qty = _dec(row["quantity"])
                avg_cost = _dec(row["avg_cost"])
                try:
                    last_price = self._price(symbol, as_of)
                    stale = False
                    market_value = qty * last_price
                    unrealized_pnl = (last_price - avg_cost) * qty
                except PriceUnavailable:
                    # Keep the portfolio usable: fall back to cost basis.
                    last_price = None
                    stale = True
                    market_value = qty * avg_cost
                    unrealized_pnl = Decimal(0)
                market_total += market_value
                positions.append(
                    {
                        "symbol": symbol,
                        "qty": qty,
                        "avg_cost": avg_cost,
                        "last_price": last_price,
                        "stale": stale,
                        "market_value": market_value,
                        "unrealized_pnl": unrealized_pnl,
                    }
                )

            total_equity = cash + market_total
            total_return_pct = (
                (total_equity - starting_cash) / starting_cash * 100
                if starting_cash != 0
                else Decimal(0)
            )

            return {
                "cash": cash,
                "positions": positions,
                "total_equity": total_equity,
                "starting_cash": starting_cash,
                "total_return_pct": total_return_pct,
            }

    def place_order(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        order_type: str,
        limit_price: Decimal | None = None,
        journal_entry_id: int | None = None,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        """Place an order.  Rejections return a result; they never raise."""
        symbol = _symbol(symbol)
        as_of = _utc(as_of)

        with localcontext() as ctx:
            ctx.prec = _PRECISION
            qty_d = _num(qty, "qty")
            limit_d = None if limit_price is None else _num(limit_price, "limit_price")
            side_raw = side if isinstance(side, str) else str(side)
            type_raw = order_type if isinstance(order_type, str) else str(order_type)
            side_norm = side_raw.strip().upper()
            type_norm = type_raw.strip().upper()

            # normalize() strips trailing zeros, so Decimal("1.000000000")
            # has exponent 0 and is accepted while Decimal("1.0000000001") is not.
            qty_exponent = qty_d.normalize().as_tuple().exponent
            too_precise = isinstance(qty_exponent, int) and qty_exponent < -8
            limit_too_precise = False
            if limit_d is not None:
                limit_exponent = limit_d.normalize().as_tuple().exponent
                limit_too_precise = (
                    isinstance(limit_exponent, int) and limit_exponent < -8
                )
            reason: str | None = None
            if qty_d <= 0 or too_precise:
                reason = "INVALID_QTY"
            elif side_norm not in ("BUY", "SELL"):
                reason = "INVALID_SIDE"
            elif type_norm not in ("MARKET", "LIMIT"):
                reason = "INVALID_TYPE"
            elif type_norm == "LIMIT" and (limit_d is None or limit_d <= 0):
                reason = "MISSING_LIMIT_PRICE"
            elif type_norm == "LIMIT" and limit_too_precise:
                reason = "INVALID_LIMIT_PRICE"

            market_price: Decimal | None = None
            if reason is None:
                try:
                    market_price = self._price(symbol, as_of)
                except PriceUnavailable:
                    reason = "PRICE_UNAVAILABLE"

            stored_side = side_norm if side_norm in ("BUY", "SELL") else side_raw
            stored_type = type_norm if type_norm in ("MARKET", "LIMIT") else type_raw

            with self._txn():
                # Checked under the write lock, so no other writer can commit
                # a newer timestamp between the check and the insert.
                self._assert_as_of_not_before_latest(as_of)

                price: Decimal | None = None
                fee: Decimal | None = None

                if reason is None and type_norm == "LIMIT":
                    assert market_price is not None and limit_d is not None
                    if not self._is_marketable(side_norm, market_price, limit_d):
                        order_id = self._insert_order(
                            symbol=symbol,
                            side=stored_side,
                            qty=qty_d,
                            order_type=stored_type,
                            limit_price=limit_d,
                            status="OPEN",
                            reject_reason=None,
                            journal_entry_id=journal_entry_id,
                            as_of=as_of,
                        )
                        return {
                            "order_id": order_id,
                            "status": "OPEN",
                            "reject_reason": None,
                        }

                if reason is None:
                    assert market_price is not None
                    price, fee = self._fill_terms(
                        side_norm,
                        qty_d,
                        market_price,
                        limit_d if type_norm == "LIMIT" else None,
                    )
                    reason = self._unaffordable(symbol, side_norm, qty_d, price, fee)

                if reason is not None:
                    order_id = self._insert_order(
                        symbol=symbol,
                        side=stored_side,
                        qty=qty_d,
                        order_type=stored_type,
                        limit_price=limit_d,
                        status="REJECTED",
                        reject_reason=reason,
                        journal_entry_id=journal_entry_id,
                        as_of=as_of,
                    )
                    return {
                        "order_id": order_id,
                        "status": "REJECTED",
                        "reject_reason": reason,
                    }

                assert price is not None and fee is not None
                order_id = self._insert_order(
                    symbol=symbol,
                    side=stored_side,
                    qty=qty_d,
                    order_type=stored_type,
                    limit_price=limit_d,
                    status="FILLED",
                    reject_reason=None,
                    journal_entry_id=journal_entry_id,
                    as_of=as_of,
                )
                fill = self._apply_fill(
                    order_id=order_id,
                    symbol=symbol,
                    side=side_norm,
                    qty=qty_d,
                    price=price,
                    fee=fee,
                    as_of=as_of,
                )
                return {
                    "order_id": order_id,
                    "status": "FILLED",
                    "reject_reason": None,
                    "fill": fill,
                }

    def get_orders(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is None:
            rows = self._conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        return [self._order_dict(row) for row in rows]

    def cancel_order(self, order_id: int, as_of: datetime) -> dict[str, Any]:
        as_of = _utc(as_of)
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            with self._txn():
                row = self._conn.execute(
                    "SELECT id, status FROM orders WHERE id = ?", (order_id,)
                ).fetchone()
                if row is None:
                    return {
                        "order_id": order_id,
                        "cancelled": False,
                        "status": None,
                        "reason": "NOT_FOUND",
                    }
                if row["status"] != "OPEN":
                    return {
                        "order_id": order_id,
                        "cancelled": False,
                        "status": row["status"],
                        "reason": "NOT_OPEN",
                    }
                self._set_order_status(order_id, "CANCELLED", None, as_of)
                return {
                    "order_id": order_id,
                    "cancelled": True,
                    "status": "CANCELLED",
                    "reason": None,
                }

    def get_trade_history(
        self, symbol: str | None = None, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM fills"
        clauses: list[str] = []
        params: list[Any] = []
        if symbol is not None:
            symbol = _symbol(symbol)
            clauses.append("symbol = ?")
            params.append(symbol)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(_utc(since).isoformat())
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id"
        return [self._fill_dict(row) for row in self._conn.execute(query, params)]

    def process_open_orders(self, as_of: datetime) -> list[dict[str, Any]]:
        """Re-check OPEN limit orders; fill the ones that now qualify."""
        as_of = _utc(as_of)
        results: list[dict[str, Any]] = []

        with localcontext() as ctx:
            ctx.prec = _PRECISION
            order_ids = [
                row["id"]
                for row in self._conn.execute(
                    "SELECT id FROM orders WHERE status = 'OPEN' ORDER BY id"
                )
            ]

            for order_id in order_ids:
                with self._txn():
                    row = self._conn.execute(
                        "SELECT * FROM orders WHERE id = ?", (order_id,)
                    ).fetchone()
                    if row is None or row["status"] != "OPEN":
                        continue

                    symbol = row["symbol"]
                    side = row["side"]
                    qty = _dec(row["qty"])
                    limit = _dec(row["limit_price"]) if row["limit_price"] is not None else None
                    if limit is None:
                        continue

                    try:
                        market_price = self._price(symbol, as_of)
                    except PriceUnavailable:
                        results.append(
                            {
                                "order_id": order_id,
                                "status": "OPEN",
                                "reject_reason": None,
                                "reason": "PRICE_UNAVAILABLE",
                            }
                        )
                        continue

                    if not self._is_marketable(side, market_price, limit):
                        results.append(
                            {
                                "order_id": order_id,
                                "status": "OPEN",
                                "reject_reason": None,
                            }
                        )
                        continue

                    price, fee = self._fill_terms(side, qty, market_price, limit)
                    reason = self._unaffordable(symbol, side, qty, price, fee)
                    if reason is not None:
                        self._set_order_status(order_id, "REJECTED", reason, as_of)
                        results.append(
                            {
                                "order_id": order_id,
                                "status": "REJECTED",
                                "reject_reason": reason,
                            }
                        )
                        continue

                    self._set_order_status(order_id, "FILLED", None, as_of)
                    fill = self._apply_fill(
                        order_id=order_id,
                        symbol=symbol,
                        side=side,
                        qty=qty,
                        price=price,
                        fee=fee,
                        as_of=as_of,
                    )
                    results.append(
                        {
                            "order_id": order_id,
                            "status": "FILLED",
                            "reject_reason": None,
                            "fill": fill,
                        }
                    )

        return results

    # ------------------------------------------------------------------
    # invariants
    # ------------------------------------------------------------------
    def check_invariants(self) -> list[str]:
        """Return a list of violations; empty means the ledger is healthy."""
        violations: list[str] = []

        with localcontext() as ctx:
            ctx.prec = _PRECISION
            account = self._account()
            if account is None:
                return ["ACCOUNT_MISSING: no account row"]

            cash = _dec(account["cash"])
            starting_cash = _dec(account["starting_cash"])

            # 1. cash >= 0
            if cash < 0:
                violations.append(f"NEGATIVE_CASH: cash={cash}")

            # Positions, keyed by symbol.
            held: dict[str, Decimal] = {}
            for row in self._conn.execute("SELECT symbol, quantity FROM positions"):
                qty = _dec(row["quantity"])
                held[row["symbol"]] = qty
                # 2. no negative quantity
                if qty < 0:
                    violations.append(f"NEGATIVE_POSITION: {row['symbol']} qty={qty}")

            # 3. cash reconciles against every fill
            expected_cash = starting_cash
            net: dict[str, Decimal] = defaultdict(Decimal)
            for row in self._conn.execute("SELECT symbol, side, qty, price, fee FROM fills"):
                qty = _dec(row["qty"])
                notional = qty * _dec(row["price"])
                fee = _dec(row["fee"])
                if row["side"] == "BUY":
                    expected_cash -= notional + fee
                    net[row["symbol"]] += qty
                else:
                    expected_cash += notional - fee
                    net[row["symbol"]] -= qty

            if cash != expected_cash:
                violations.append(
                    f"CASH_MISMATCH: cash={cash} expected={expected_cash}"
                )

            # 4. each position matches its fills
            for symbol in sorted(set(held) | set(net)):
                position_qty = held.get(symbol, Decimal(0))
                fills_qty = net.get(symbol, Decimal(0))
                if position_qty != fills_qty:
                    violations.append(
                        f"POSITION_MISMATCH: {symbol} position={position_qty} fills={fills_qty}"
                    )

            orders = self._conn.execute(
                "SELECT id, qty, status, limit_price, reject_reason FROM orders"
            ).fetchall()

            # 5. every order has exactly one legal status
            for row in orders:
                if row["status"] not in _VALID_STATUSES:
                    violations.append(
                        f"INVALID_ORDER_STATUS: order={row['id']} status={row['status']!r}"
                    )

            # 7. an OPEN order must be a limit order (only limits can rest)
            for row in orders:
                if row["status"] == "OPEN" and row["limit_price"] is None:
                    violations.append(
                        f"OPEN_ORDER_WITHOUT_LIMIT: order={row['id']}"
                    )

            # 8. a REJECTED order must say why
            for row in orders:
                if row["status"] == "REJECTED" and not row["reject_reason"]:
                    violations.append(
                        f"REJECTED_ORDER_WITHOUT_REASON: order={row['id']}"
                    )

            # 9. fills may only exist for orders that are FILLED
            status_by_order = {row["id"]: row["status"] for row in orders}
            for row in self._conn.execute("SELECT id, order_id FROM fills"):
                order_status = status_by_order.get(row["order_id"])
                if order_status != "FILLED":
                    violations.append(
                        f"FILL_FOR_UNFILLED_ORDER: fill={row['id']} "
                        f"order={row['order_id']} status={order_status!r}"
                    )

            # 6. every FILLED order has fills summing to its qty
            filled_qty: dict[int, Decimal] = defaultdict(Decimal)
            for row in self._conn.execute("SELECT order_id, qty FROM fills"):
                filled_qty[row["order_id"]] += _dec(row["qty"])
            for row in orders:
                if row["status"] == "FILLED":
                    order_qty = _dec(row["qty"])
                    got = filled_qty.get(row["id"], Decimal(0))
                    if got != order_qty:
                        violations.append(
                            f"FILLED_QTY_MISMATCH: order={row['id']} qty={order_qty} fills={got}"
                        )

        return violations

    # ------------------------------------------------------------------
    # row -> dict
    # ------------------------------------------------------------------
    @staticmethod
    def _order_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "symbol": row["symbol"],
            "side": row["side"],
            "qty": _dec(row["qty"]),
            "order_type": row["order_type"],
            "limit_price": (
                _dec(row["limit_price"]) if row["limit_price"] is not None else None
            ),
            "status": row["status"],
            "reject_reason": row["reject_reason"],
            "journal_entry_id": row["journal_entry_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _fill_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "order_id": row["order_id"],
            "symbol": row["symbol"],
            "side": row["side"],
            "qty": _dec(row["qty"]),
            "price": _dec(row["price"]),
            "fee": _dec(row["fee"]),
            "created_at": row["created_at"],
        }
