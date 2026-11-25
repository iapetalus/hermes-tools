"""The pre-trade risk guard.

Every proposed order is checked against the limits in ``risk_config.toml``
before it reaches the ledger.  The guard only returns data for rule outcomes;
programmer errors (floats for money, wrong types, naive symbols) still raise.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import ConfigError, RiskConfig, load_config, write_default_config
from .store import RiskStore

logger = logging.getLogger(__name__)

_PRECISION = 50
_ZERO = Decimal(0)
_ONE = Decimal(1)


def _utc(value: datetime, name: str = "as_of") -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, not {type(value).__name__}")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _symbol(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"symbol must be a string, not {type(value).__name__}")
    normalized = value.strip().upper()
    if not normalized:
        raise ValueError("symbol must be a non-empty string")
    return normalized


def _decimal(value: Any, name: str) -> Decimal:
    """Coerce an agent-facing number; floats are never allowed for money."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    if isinstance(value, float):
        raise TypeError(f"{name} must be Decimal, int or str, not float")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value)
        except Exception as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    raise TypeError(
        f"{name} must be Decimal, int or str, not {type(value).__name__}"
    )


def _violation(
    rule: str,
    message: str,
    *,
    limit: Any = None,
    actual: Any = None,
) -> dict[str, Any]:
    return {"rule": rule, "message": message, "limit": limit, "actual": actual}


def _side(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"side must be a string, not {type(value).__name__}")
    normalized = value.strip().upper()
    if normalized not in ("BUY", "SELL"):
        raise ValueError(f"unsupported side {value!r}; use 'BUY' or 'SELL'")
    return normalized


def _order_type(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"order_type must be a string, not {type(value).__name__}")
    normalized = value.strip().upper()
    if normalized not in ("MARKET", "LIMIT"):
        raise ValueError(f"unsupported order_type {value!r}; use 'MARKET' or 'LIMIT'")
    return normalized


class PortfolioUnavailable(RuntimeError):
    """The ledger could not value the portfolio; stop state is unknowable."""


class RiskGuard:
    """Checks orders, stores stops and runs the daily circuit breaker."""

    def __init__(
        self,
        config_path: str | Path,
        ledger: Any,
        price_provider: Any,
        store_path: str,
        journal: Any | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.ledger = ledger
        self.price_provider = price_provider
        self.journal = journal

        # Fail closed: worst-case BUY sizing depends on a valid ledger setting.
        self._slippage_bps()

        if not self.config_path.exists():
            write_default_config(self.config_path)

        self._config: RiskConfig = load_config(self.config_path)
        self._mtime_ns = os.stat(self.config_path).st_mtime_ns
        self._config_error: str | None = None
        self.store = RiskStore(str(store_path))

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------------
    # config reloading
    # ------------------------------------------------------------------
    @property
    def config(self) -> RiskConfig:
        self._refresh_config()
        return self._config

    def _refresh_config(self) -> None:
        try:
            stat = os.stat(self.config_path)
        except FileNotFoundError:
            self._config_error = f"risk config not found: {self.config_path}"
            logger.error("%s; keeping the previous valid config", self._config_error)
            return
        except OSError as exc:
            self._config_error = f"cannot stat risk config {self.config_path}: {exc}"
            logger.error("%s; keeping the previous valid config", self._config_error)
            return

        if stat.st_mtime_ns == self._mtime_ns:
            return

        try:
            config = load_config(self.config_path)
        except Exception as exc:
            # Never fall back to looser settings: keep what was already valid.
            self._config_error = str(exc)
            self._mtime_ns = stat.st_mtime_ns
            logger.error(
                "invalid risk config in %s: %s; keeping the previous valid config",
                self.config_path,
                exc,
            )
            return

        self._config = config
        self._mtime_ns = stat.st_mtime_ns
        self._config_error = None

    # ------------------------------------------------------------------
    # time helpers
    # ------------------------------------------------------------------
    def trading_day(self, *, as_of: datetime) -> str:
        """The ISO date of ``as_of`` in the configured trading timezone."""
        self._refresh_config()
        return self._day_key(_utc(as_of), self._config)

    @staticmethod
    def _day_key(as_of: datetime, config: RiskConfig) -> str:
        return as_of.astimezone(ZoneInfo(config.trading_day_timezone)).date().isoformat()

    def _day(self, as_of: datetime, config: RiskConfig) -> date:
        return as_of.astimezone(ZoneInfo(config.trading_day_timezone)).date()

    # ------------------------------------------------------------------
    # prices / equity
    # ------------------------------------------------------------------
    def _live_price(self, symbol: str, as_of: datetime) -> Decimal | None:
        try:
            raw = self.price_provider.get_price(symbol, as_of)
        except Exception:
            logger.warning("no price for %s at %s", symbol, as_of, exc_info=True)
            return None
        try:
            price = _decimal(raw, "price")
        except (TypeError, ValueError):
            logger.warning("invalid price %r for %s at %s", raw, symbol, as_of)
            return None
        if not price.is_finite() or price <= 0:
            return None
        return price

    def _portfolio(self, as_of: datetime) -> dict[str, Any] | None:
        try:
            return self.ledger.get_portfolio(as_of)
        except Exception:
            logger.warning("cannot value the portfolio at %s", as_of, exc_info=True)
            return None

    @staticmethod
    def _held(portfolio: dict[str, Any] | None) -> tuple[dict[str, Decimal], Decimal, int]:
        held: dict[str, Decimal] = {}
        invested = _ZERO
        count = 0
        if portfolio is None:
            return held, invested, count
        for position in portfolio.get("positions", []):
            qty = _decimal(position["qty"], "qty")
            if qty > 0:
                held[position["symbol"]] = qty
                invested += _decimal(position["market_value"], "market_value")
                count += 1
        return held, invested, count

    def _buys_today(self, as_of: datetime, config: RiskConfig) -> int:
        today = self._day(as_of, config)
        count = 0
        for order in self.ledger.get_orders():
            if order.get("side") != "BUY" or order.get("status") == "REJECTED":
                continue
            try:
                created = _utc(datetime.fromisoformat(order["created_at"]))
            except (TypeError, ValueError):
                continue
            if self._day(created, config) == today:
                count += 1
        return count

    # ------------------------------------------------------------------
    # equity snapshots
    # ------------------------------------------------------------------
    def record_equity_snapshot(self, *, as_of: datetime) -> dict[str, Any]:
        """Store the first equity seen for the trading day, if none exists."""
        as_of = _utc(as_of)
        self._refresh_config()
        config = self._config
        portfolio = self._portfolio(as_of)
        if portfolio is None:
            return {
                "day": self._day_key(as_of, config),
                "equity": None,
                "recorded": False,
                "error": "EQUITY_UNAVAILABLE",
            }

        equity = _decimal(portfolio["total_equity"], "total_equity")
        day = self._day_key(as_of, config)
        recorded = self.store.record_day_start(day, equity, as_of.isoformat())
        result: dict[str, Any] = {
            "day": day,
            "equity": equity,
            "recorded": recorded,
        }
        if self._config_error is not None:
            result["config_error"] = self._config_error
        return result

    # ------------------------------------------------------------------
    # checks
    # ------------------------------------------------------------------
    def check_order(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        order_type: str = "MARKET",
        limit_price: Decimal | None = None,
        stop_price: Decimal | None = None,
        journal_entry_id: int | None = None,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        """Evaluate every rule and return all violations together."""
        symbol = _symbol(symbol)
        side_norm = _side(side)
        type_norm = _order_type(order_type)
        as_of = _utc(as_of)
        qty_d = _decimal(qty, "qty")
        limit_d = None if limit_price is None else _decimal(limit_price, "limit_price")
        stop_d = None if stop_price is None else _decimal(stop_price, "stop_price")
        if journal_entry_id is not None and (
            isinstance(journal_entry_id, bool) or not isinstance(journal_entry_id, int)
        ):
            raise TypeError("journal_entry_id must be an int")

        self._refresh_config()
        config = self._config
        violations: list[dict[str, Any]] = []

        with localcontext() as ctx:
            ctx.prec = _PRECISION

            qty_invalid = not qty_d.is_finite() or qty_d <= 0
            if qty_invalid:
                violations.append(
                    _violation(
                        "INVALID_QTY",
                        f"qty {qty_d} must be positive and finite",
                        actual=qty_d,
                    )
                )

            if side_norm == "BUY" and not qty_invalid:
                violations.extend(
                    self._check_buy(
                        symbol=symbol,
                        qty=qty_d,
                        type_norm=type_norm,
                        limit_d=limit_d,
                        stop_d=stop_d,
                        as_of=as_of,
                        config=config,
                    )
                )

            if config.require_journal_entry:
                if self.journal is None:
                    violations.append(
                        _violation(
                            "JOURNAL_UNAVAILABLE",
                            "the journal is required but no journal is configured; "
                            f"refusing the {side_norm}",
                        )
                    )
                elif journal_entry_id is None:
                    violations.append(
                        _violation(
                            "JOURNAL_ENTRY_MISSING",
                            f"a {side_norm} needs a journal entry id",
                        )
                    )
                else:
                    reason = self.journal.check_entry_for_order(
                        journal_entry_id, symbol, side_norm
                    )
                    if reason is not None:
                        violations.append(
                            _violation(
                                reason,
                                f"journal entry {journal_entry_id} is not valid "
                                f"support for {side_norm} {symbol}: {reason}",
                            )
                        )

            result: dict[str, Any] = {
                "allowed": not violations,
                "violations": violations,
                "config_fingerprint": config.fingerprint(),
            }
            if self._config_error is not None:
                result["config_error"] = self._config_error

            self.store.log_decision(
                as_of=as_of.isoformat(),
                symbol=symbol,
                side=side_norm,
                qty=qty_d,
                allowed=not violations,
                violations=violations,
                config_fingerprint=result["config_fingerprint"],
            )
            return result

    def _slippage_bps(self) -> Decimal:
        """Read the ledger's slippage setting, refusing any unusable value."""
        try:
            raw = self.ledger.config.slippage_bps
        except AttributeError as exc:
            raise ConfigError(
                "ledger.config.slippage_bps is required for worst-case BUY sizing"
            ) from exc
        try:
            bps = _decimal(raw, "ledger.config.slippage_bps")
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                "ledger.config.slippage_bps must be a number, "
                f"not {type(raw).__name__}"
            ) from exc
        if not bps.is_finite() or bps < 0:
            raise ConfigError(
                "ledger.config.slippage_bps must be finite and non-negative, "
                f"got {raw!r}"
            )
        return bps

    def _check_buy(
        self,
        *,
        symbol: str,
        qty: Decimal,
        type_norm: str,
        limit_d: Decimal | None,
        stop_d: Decimal | None,
        as_of: datetime,
        config: RiskConfig,
    ) -> list[dict[str, Any]]:
        violations: list[dict[str, Any]] = []

        # Reference price: the limit for LIMIT orders, otherwise the live
        # price marked up by the ledger's slippage so BUY sizing is worst-case.
        if type_norm == "LIMIT":
            reference = (
                limit_d
                if limit_d is not None and limit_d.is_finite() and limit_d > 0
                else None
            )
        else:
            live = self._live_price(symbol, as_of)
            reference = (
                None
                if live is None
                else live * (_ONE + self._slippage_bps() / Decimal(10000))
            )

        if reference is None:
            violations.append(
                _violation(
                    "PRICE_UNAVAILABLE",
                    f"no usable reference price for {symbol}; refusing the BUY",
                )
            )

        portfolio = self._portfolio(as_of)
        equity: Decimal | None = None
        if portfolio is not None:
            equity = _decimal(portfolio["total_equity"], "total_equity")
            if equity <= 0:
                violations.append(
                    _violation(
                        "EQUITY_NOT_POSITIVE",
                        f"total equity is {equity}; refusing the BUY",
                        actual=equity,
                    )
                )
                equity = None
        else:
            violations.append(
                _violation(
                    "EQUITY_NOT_POSITIVE",
                    "total equity is unavailable; refusing the BUY",
                )
            )

        held, invested, _ = self._held(portfolio)
        position_qty = held.get(symbol, _ZERO)

        # Resting BUY orders are committed exposure even before they fill.
        pending_qty: dict[str, Decimal] = {}
        pending_notional: dict[str, Decimal] = {}
        for order in self.ledger.get_orders(status="OPEN"):
            if order.get("side") != "BUY" or order.get("limit_price") is None:
                continue
            try:
                order_qty = _decimal(order["qty"], "qty")
                order_price = _decimal(order["limit_price"], "limit_price")
            except (KeyError, TypeError, ValueError):
                continue
            if (
                not order_qty.is_finite()
                or order_qty <= 0
                or not order_price.is_finite()
                or order_price <= 0
            ):
                continue
            order_symbol = str(order.get("symbol", "")).strip().upper()
            if not order_symbol:
                continue
            pending_qty[order_symbol] = (
                pending_qty.get(order_symbol, _ZERO) + order_qty
            )
            pending_notional[order_symbol] = (
                pending_notional.get(order_symbol, _ZERO) + order_qty * order_price
            )
        total_pending_notional = sum(pending_notional.values(), _ZERO)

        if reference is not None and equity is not None:
            position_value = (
                position_qty * reference
                + pending_notional.get(symbol, _ZERO)
                + qty * reference
            )
            actual_position = position_value / equity
            if actual_position > config.max_position_pct:
                violations.append(
                    _violation(
                        "MAX_POSITION_PCT",
                        f"{symbol} would be {actual_position:.6f} of equity, "
                        f"limit {config.max_position_pct}",
                        limit=config.max_position_pct,
                        actual=actual_position,
                    )
                )

            invested_value = invested + total_pending_notional + qty * reference
            actual_invested = invested_value / equity
            if actual_invested > config.max_invested_pct:
                violations.append(
                    _violation(
                        "MAX_INVESTED_PCT",
                        f"invested value would be {actual_invested:.6f} of equity, "
                        f"limit {config.max_invested_pct}",
                        limit=config.max_invested_pct,
                        actual=actual_invested,
                    )
                )

        exposure_symbols = set(held) | set(pending_qty)
        if (
            symbol not in exposure_symbols
            and len(exposure_symbols) >= config.max_open_positions
        ):
            violations.append(
                _violation(
                    "MAX_OPEN_POSITIONS",
                    f"already tracking {len(exposure_symbols)} symbols, "
                    f"limit {config.max_open_positions}",
                    limit=config.max_open_positions,
                    actual=len(exposure_symbols),
                )
            )

        buys_today = self._buys_today(as_of, config)
        if buys_today >= config.max_trades_per_day:
            violations.append(
                _violation(
                    "MAX_TRADES_PER_DAY",
                    f"already {buys_today} BUY orders today, "
                    f"limit {config.max_trades_per_day}",
                    limit=config.max_trades_per_day,
                    actual=buys_today,
                )
            )

        stop_valid = (
            stop_d is not None and stop_d.is_finite() and stop_d > 0
        )
        if config.require_stop and stop_d is None:
            violations.append(
                _violation(
                    "STOP_REQUIRED",
                    f"{symbol} BUY has no stop price",
                )
            )
        if stop_d is not None and not stop_valid:
            violations.append(
                _violation(
                    "STOP_INVALID",
                    f"stop price {stop_d} must be a positive finite number",
                    actual=stop_d,
                )
            )
        if stop_valid:
            if reference is not None and stop_d >= reference:
                violations.append(
                    _violation(
                        "STOP_NOT_BELOW_PRICE",
                        f"stop {stop_d} must be below reference price {reference}",
                        limit=reference,
                        actual=stop_d,
                    )
                )

            existing = self.store.get_stop(symbol)
            if existing is not None and stop_d < existing["stop_price"]:
                violations.append(
                    _violation(
                        "STOP_LOWERED",
                        f"existing stop {existing['stop_price']} for {symbol} "
                        f"may not be lowered to {stop_d}",
                        limit=existing["stop_price"],
                        actual=stop_d,
                    )
                )

            if (
                reference is not None
                and equity is not None
                and reference > stop_d
            ):
                protected_qty = (
                    position_qty + pending_qty.get(symbol, _ZERO) + qty
                )
                loss_pct = protected_qty * (reference - stop_d) / equity
                if loss_pct > config.max_loss_per_trade_pct:
                    violations.append(
                        _violation(
                            "MAX_LOSS_PER_TRADE",
                            f"entry-to-stop loss would be {loss_pct:.6f} of "
                            f"equity, limit {config.max_loss_per_trade_pct}",
                            limit=config.max_loss_per_trade_pct,
                            actual=loss_pct,
                        )
                    )

        if equity is not None:
            day = self._day_key(as_of, config)
            snapshot = self.store.get_day_start(day)
            if snapshot is None:
                # The harness records one at every wake-up; on the first check
                # of a day, adopt the current equity so no false trip occurs.
                self.store.record_day_start(day, equity, as_of.isoformat())
                day_equity = equity
            else:
                day_equity = snapshot["equity"]
            threshold = day_equity * (_ONE - config.daily_loss_pct)
            if equity <= threshold:
                violations.append(
                    _violation(
                        "CIRCUIT_BREAKER",
                        f"equity {equity} is at or below the day-start "
                        f"threshold {threshold}",
                        limit=threshold,
                        actual=equity,
                    )
                )

        return violations

    # ------------------------------------------------------------------
    # guarded placement
    # ------------------------------------------------------------------
    def guarded_place_order(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        order_type: str = "MARKET",
        limit_price: Decimal | None = None,
        stop_price: Decimal | None = None,
        journal_entry_id: int | None = None,
        *,
        as_of: datetime,
    ) -> dict[str, Any]:
        """Check the order, then place it only when every rule passes."""
        check = self.check_order(
            symbol,
            side,
            qty,
            order_type,
            limit_price,
            stop_price,
            journal_entry_id,
            as_of=as_of,
        )
        if not check["allowed"]:
            rejected: dict[str, Any] = {
                "status": "REJECTED_BY_RISK",
                "violations": check["violations"],
                "config_fingerprint": check["config_fingerprint"],
                "warnings": [],
            }
            if "config_error" in check:
                rejected["config_error"] = check["config_error"]
            return rejected

        symbol_norm = _symbol(symbol)
        side_norm = _side(side)
        as_of = _utc(as_of)
        result = self.ledger.place_order(
            symbol_norm,
            side_norm,
            qty,
            order_type,
            limit_price=limit_price,
            journal_entry_id=journal_entry_id,
            as_of=as_of,
        )
        warnings: list[str] = []
        status = result.get("status")

        if (
            self.journal is not None
            and journal_entry_id is not None
            and status in ("FILLED", "OPEN")
        ):
            try:
                link = self.journal.link_order(
                    journal_entry_id, result["order_id"], as_of=as_of
                )
                if not link.get("ok"):
                    warnings.append(
                        f"journal link failed: {link.get('reason', 'unknown')}"
                    )
            except Exception as exc:
                logger.error("journal link failed for order %s", result.get("order_id"), exc_info=True)
                warnings.append(f"journal link failed: {exc}")

        if (
            side_norm == "BUY"
            and stop_price is not None
            and status in ("FILLED", "OPEN")
        ):
            stop_d = _decimal(stop_price, "stop_price")
            try:
                if status == "FILLED":
                    existing = self.store.get_stop(symbol_norm)
                    if existing is not None and stop_d < existing["stop_price"]:
                        warnings.append(
                            f"stop not stored: {stop_d} is below existing stop "
                            f"{existing['stop_price']}"
                        )
                    else:
                        self.store.set_stop(
                            symbol_norm, stop_d, result["order_id"], as_of.isoformat()
                        )
                else:
                    self.store.add_pending(
                        result["order_id"], symbol_norm, stop_d, as_of.isoformat()
                    )
            except Exception as exc:
                logger.error("stop write failed for %s", symbol_norm, exc_info=True)
                warnings.append(f"stop write failed: {exc}")

        combined = dict(result)
        combined["allowed"] = check["allowed"]
        combined["violations"] = check["violations"]
        combined["config_fingerprint"] = check["config_fingerprint"]
        combined["warnings"] = warnings
        if "config_error" in check:
            combined["config_error"] = check["config_error"]
        return combined

    # ------------------------------------------------------------------
    # stops
    # ------------------------------------------------------------------
    def sync_stops(self, *, as_of: datetime) -> dict[str, Any]:
        """Activate filled pending stops and forget dead or unheld ones."""
        as_of = _utc(as_of)
        orders = {order["id"]: order for order in self.ledger.get_orders()}
        activated: list[dict[str, Any]] = []
        dropped: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []

        for pending in self.store.pending_stops():
            order = orders.get(pending["order_id"])
            status = None if order is None else order["status"]

            if status == "FILLED":
                existing = self.store.get_stop(pending["symbol"])
                if existing is None or pending["stop_price"] >= existing["stop_price"]:
                    self.store.set_stop(
                        pending["symbol"],
                        pending["stop_price"],
                        pending["order_id"],
                        as_of.isoformat(),
                    )
                    activated.append(
                        {
                            "symbol": pending["symbol"],
                            "stop_price": pending["stop_price"],
                            "order_id": pending["order_id"],
                        }
                    )
                else:
                    dropped.append(
                        {
                            "symbol": pending["symbol"],
                            "order_id": pending["order_id"],
                            "reason": "LOWER_THAN_ACTIVE_STOP",
                        }
                    )
                self.store.delete_pending(pending["order_id"])
            elif status in (None, "CANCELLED", "REJECTED"):
                self.store.delete_pending(pending["order_id"])
                dropped.append(
                    {
                        "symbol": pending["symbol"],
                        "order_id": pending["order_id"],
                        "reason": status or "ORDER_MISSING",
                    }
                )

        portfolio = self._portfolio(as_of)
        if portfolio is None:
            # Never treat an unavailable valuation as "no positions": that
            # would silently delete every stop.
            return {
                "activated": activated,
                "dropped": dropped,
                "removed": [],
                "error": "PORTFOLIO_UNAVAILABLE",
            }
        held, _, _ = self._held(portfolio)
        for stop in self.store.all_stops():
            if stop["symbol"] not in held:
                self.store.delete_stop(stop["symbol"])
                removed.append(
                    {"symbol": stop["symbol"], "stop_price": stop["stop_price"]}
                )

        return {"activated": activated, "dropped": dropped, "removed": removed}

    def raise_stop(
        self, symbol: str, new_stop: Decimal, *, as_of: datetime
    ) -> dict[str, Any]:
        """Move an existing stop up; lowering (or equalling) it is refused."""
        symbol = _symbol(symbol)
        new_stop = _decimal(new_stop, "new_stop")
        as_of = _utc(as_of)

        if not new_stop.is_finite() or new_stop <= 0:
            return {"ok": False, "reason": "INVALID_STOP", "actual": new_stop}

        existing = self.store.get_stop(symbol)
        if existing is None:
            return {"ok": False, "reason": "NO_STOP", "symbol": symbol}
        if new_stop <= existing["stop_price"]:
            return {
                "ok": False,
                "reason": "NOT_HIGHER",
                "symbol": symbol,
                "limit": existing["stop_price"],
                "actual": new_stop,
            }

        price = self._live_price(symbol, as_of)
        if price is None:
            return {
                "ok": False,
                "reason": "PRICE_UNAVAILABLE",
                "symbol": symbol,
            }
        if new_stop >= price:
            return {
                "ok": False,
                "reason": "STOP_NOT_BELOW_PRICE",
                "symbol": symbol,
                "limit": price,
                "actual": new_stop,
            }

        self.store.set_stop(
            symbol, new_stop, existing["entry_order_id"], as_of.isoformat()
        )
        return {
            "ok": True,
            "symbol": symbol,
            "stop_price": new_stop,
            "previous_stop": existing["stop_price"],
        }

    def set_stop(
        self, symbol: str, stop_price: Decimal, *, as_of: datetime
    ) -> dict[str, Any]:
        """Attach a first stop to a held, currently unprotected position."""
        symbol = _symbol(symbol)
        stop_price = _decimal(stop_price, "stop_price")
        as_of = _utc(as_of)

        if not stop_price.is_finite() or stop_price <= 0:
            return {"ok": False, "reason": "INVALID_STOP"}

        portfolio = self._portfolio(as_of)
        if portfolio is None:
            # Without a valuation we cannot confirm the position is held.
            return {"ok": False, "reason": "NOT_HELD"}
        held, _, _ = self._held(portfolio)
        if symbol not in held:
            return {"ok": False, "reason": "NOT_HELD"}
        if self.store.get_stop(symbol) is not None:
            return {"ok": False, "reason": "STOP_EXISTS"}

        price = self._live_price(symbol, as_of)
        if price is None:
            return {"ok": False, "reason": "PRICE_UNAVAILABLE"}
        if stop_price >= price:
            return {"ok": False, "reason": "STOP_NOT_BELOW_PRICE"}

        # This call only adds protection, so the entry-loss budget does not
        # apply; there is no new entry to size.
        self.store.set_stop(symbol, stop_price, None, as_of.isoformat())
        return {"ok": True, "symbol": symbol, "stop_price": stop_price}

    def check_stops(self, *, as_of: datetime) -> list[dict[str, Any]]:
        """Held positions at or below their stop (and those with no stop)."""
        as_of = _utc(as_of)
        self.sync_stops(as_of=as_of)
        portfolio = self._portfolio(as_of)
        if portfolio is None:
            raise PortfolioUnavailable(
                f"cannot value the portfolio at {as_of.isoformat()}"
            )
        held, _, _ = self._held(portfolio)
        triggered: list[dict[str, Any]] = []

        for symbol in sorted(held):
            qty = held[symbol]
            stop = self.store.get_stop(symbol)
            price = self._live_price(symbol, as_of)
            if stop is None:
                # An unprotected position is always surfaced, even if priced.
                triggered.append(
                    {
                        "symbol": symbol,
                        "qty": qty,
                        "stop_price": None,
                        "price": price,
                    }
                )
            elif price is not None and price <= stop["stop_price"]:
                triggered.append(
                    {
                        "symbol": symbol,
                        "qty": qty,
                        "stop_price": stop["stop_price"],
                        "price": price,
                    }
                )
        return triggered

    def execute_stops(self, *, as_of: datetime) -> list[dict[str, Any]]:
        """Sell every triggered position at market, journaling the exit."""
        as_of = _utc(as_of)
        self._refresh_config()
        self.sync_stops(as_of=as_of)
        if not self._config.auto_execute_stops:
            return []

        actions: list[dict[str, Any]] = []
        for hit in self.check_stops(as_of=as_of):
            if hit["stop_price"] is None:
                continue

            symbol = hit["symbol"]
            qty = hit["qty"]
            stop_price = hit["stop_price"]
            price = hit["price"]
            warnings: list[str] = []
            entry_id: int | None = None

            if self.journal is not None:
                title = f"Stop triggered: {symbol}"
                body = (
                    f"Stop {stop_price} triggered at {price}; selling {qty} "
                    f"{symbol} at market."
                )
                try:
                    written = self.journal.write_entry(
                        "exit",
                        title,
                        body,
                        symbol=symbol,
                        as_of=as_of,
                    )
                    if written.get("ok"):
                        entry_id = written["entry_id"]
                    else:
                        warnings.append(
                            f"automatic exit entry rejected: {written.get('reason')}"
                        )
                except Exception as exc:
                    logger.error("cannot write stop exit entry for %s", symbol, exc_info=True)
                    warnings.append(f"automatic exit entry failed: {exc}")

            order = self.ledger.place_order(
                symbol,
                "SELL",
                qty,
                "MARKET",
                journal_entry_id=entry_id,
                as_of=as_of,
            )

            if (
                self.journal is not None
                and entry_id is not None
                and order.get("status") in ("FILLED", "OPEN")
            ):
                try:
                    link = self.journal.link_order(
                        entry_id, order["order_id"], as_of=as_of
                    )
                    if not link.get("ok"):
                        warnings.append(
                            f"journal link failed: {link.get('reason', 'unknown')}"
                        )
                except Exception as exc:
                    logger.error("journal link failed for stop order", exc_info=True)
                    warnings.append(f"journal link failed: {exc}")

            if order.get("status") == "FILLED":
                self.store.delete_stop(symbol)
            elif order.get("status") == "REJECTED":
                warnings.append(
                    f"ledger rejected the stop sell: {order.get('reject_reason')}"
                )

            actions.append(
                {
                    "symbol": symbol,
                    "qty": qty,
                    "stop_price": stop_price,
                    "price": price,
                    "order_id": order.get("order_id"),
                    "status": order.get("status"),
                    "journal_entry_id": entry_id,
                    "warnings": warnings,
                }
            )
        return actions
