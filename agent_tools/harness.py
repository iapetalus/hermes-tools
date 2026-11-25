"""The harness that owns the clock and wires the packages together."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from journal import Journal
from ledger import Ledger, LedgerConfig
from marketdata import (
    Cache,
    LedgerPriceAdapter,
    MarketData,
    YFinanceSource,
    asset_class,
)
from risk import PortfolioUnavailable, RiskGuard

from .audit import AuditLog
from .registry import Toolbox
from .serialization import cap_output
from .settings import Settings, load_settings

logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("clock must return a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class Harness:
    """Owns the clock, the packages and the one registry exposed to the agent."""

    def __init__(
        self,
        settings_path: str | Path,
        source: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings_path = Path(settings_path)
        self.settings: Settings = load_settings(self.settings_path)
        self.base_dir = self.settings_path.resolve().parent
        self._clock = clock or (lambda: datetime.now(timezone.utc))

        ledger_path = self._resolve(self.settings.ledger_db)
        marketdata_path = self._resolve(self.settings.marketdata_db)
        journal_path = self._resolve(self.settings.journal_db)
        risk_path = self._resolve(self.settings.risk_db)
        config_path = self._resolve(self.settings.risk_config)
        audit_path = self._resolve(self.settings.audit_db)
        for path in (
            ledger_path,
            marketdata_path,
            journal_path,
            risk_path,
            config_path,
            audit_path,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)

        self.source = source if source is not None else YFinanceSource()
        self.cache = Cache(str(marketdata_path), clock=self._clock)
        self.market = MarketData(self.source, self.cache, clock=self._clock)
        self.prices = LedgerPriceAdapter(self.market, "live")
        self.ledger = Ledger(
            str(ledger_path),
            self.prices,
            LedgerConfig(starting_cash=self.settings.starting_cash),
        )
        self.journal = Journal(str(journal_path))
        self.guard = RiskGuard(
            config_path,
            self.ledger,
            self.prices,
            str(risk_path),
            self.journal,
        )
        self.audit = AuditLog(audit_path)
        self.registry = Toolbox(self)
        self._closed = False
        self._mcp_last_call_at: datetime | None = None

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def _resolve(self, value: str) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.base_dir / path

    def _now(self) -> datetime:
        return _utc(self._clock())

    def start_session(self) -> str:
        return self.registry.start_session()

    def market_status(self, now: datetime) -> dict[str, Any]:
        """Return the configured regular-session status at ``now``."""
        now = _utc(now)
        zone = ZoneInfo(self.settings.monitor_timezone)
        local = now.astimezone(zone)
        open_clock = time.fromisoformat(self.settings.market_open)
        close_clock = time.fromisoformat(
            self.settings.early_closes.get(
                local.date().isoformat(), self.settings.market_close
            )
        )
        holidays = set(self.settings.holidays)

        def is_trading_day(day: date) -> bool:
            if day.isoformat() in holidays:
                return False
            return not (
                day.weekday() >= 5 and not self.settings.run_on_weekends
            )

        if local.date().isoformat() in holidays:
            reason = "HOLIDAY"
        elif local.weekday() >= 5 and not self.settings.run_on_weekends:
            reason = "WEEKEND"
        elif not (open_clock <= local.time() < close_clock):
            reason = "CLOSED_HOURS"
        else:
            reason = "OPEN"

        candidate = local.date()
        next_open: datetime | None = None
        for _ in range(3660):
            if is_trading_day(candidate):
                opening = datetime.combine(candidate, open_clock, tzinfo=zone)
                if opening > local:
                    next_open = opening
                    break
            candidate += timedelta(days=1)
        if next_open is None:
            raise RuntimeError("cannot find the next market open")

        return {
            "open": reason == "OPEN",
            "reason": reason,
            "local_time": local.isoformat(),
            "close_time": close_clock.strftime("%H:%M"),
            "next_open": next_open.isoformat(),
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for closer in (
            self.guard.close,
            self.journal.close,
            self.ledger.close,
            self.cache.close,
            self.audit.close,
        ):
            try:
                closer()
            except Exception:
                logger.exception("error while closing the harness")

    # ------------------------------------------------------------------
    # risk status / briefing
    # ------------------------------------------------------------------
    def risk_status(
        self, as_of: datetime | None = None, portfolio: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        now = self._now() if as_of is None else _utc(as_of)
        config = self.guard.config
        warnings: list[str] = []

        if portfolio is None:
            try:
                portfolio = self.ledger.get_portfolio(now)
            except Exception:
                logger.exception("cannot value the portfolio for risk status")
                portfolio = None
                warnings.append("portfolio valuation is unavailable")

        try:
            day = self.guard.trading_day(as_of=now)
            buys_today = self.guard._buys_today(now, config)
        except Exception:
            logger.exception("cannot read today's trade counter")
            day = None
            buys_today = 0
            warnings.append("today's trade counter is unavailable")

        snapshot = None
        try:
            if day is not None:
                snapshot = self.guard.store.get_day_start(day)
        except Exception:
            logger.exception("cannot read the day-start equity")
            warnings.append("the day-start equity is unavailable")

        current_equity = (
            None if portfolio is None else portfolio.get("total_equity")
        )
        if snapshot is None or current_equity is None:
            breaker = {
                "tripped": False,
                "day_start_equity": None,
                "current_equity": current_equity,
                "threshold": None,
                "daily_loss_pct": config.daily_loss_pct,
            }
        else:
            day_start = snapshot["equity"]
            threshold = day_start * (Decimal(1) - config.daily_loss_pct)
            breaker = {
                "tripped": current_equity <= threshold,
                "day_start_equity": day_start,
                "current_equity": current_equity,
                "threshold": threshold,
                "daily_loss_pct": config.daily_loss_pct,
            }

        unprotected: list[dict[str, Any]] = []
        if portfolio is None:
            warnings.append("unprotected positions cannot be determined")
        else:
            for position in portfolio.get("positions", []):
                if position.get("qty", Decimal(0)) <= 0:
                    continue
                stop = self.guard.store.get_stop(position["symbol"])
                if stop is None:
                    unprotected.append(
                        {
                            "symbol": position["symbol"],
                            "qty": position["qty"],
                            "last_price": position.get("last_price"),
                            "market_value": position.get("market_value"),
                            "stop_price": None,
                        }
                    )

        limits = {
            "max_position_pct": config.max_position_pct,
            "max_invested_pct": config.max_invested_pct,
            "max_open_positions": config.max_open_positions,
            "max_trades_per_day": config.max_trades_per_day,
            "require_stop": config.require_stop,
            "max_loss_per_trade_pct": config.max_loss_per_trade_pct,
            "auto_execute_stops": config.auto_execute_stops,
            "daily_loss_pct": config.daily_loss_pct,
            "require_journal_entry": config.require_journal_entry,
            "trading_day_timezone": config.trading_day_timezone,
        }
        counters = {
            "trading_day": day,
            "buys_today": buys_today,
            "max_trades_per_day": config.max_trades_per_day,
            "buys_remaining": max(
                0, config.max_trades_per_day - buys_today
            ),
        }

        config_error = getattr(self.guard, "_config_error", None)
        if config_error:
            warnings.append(f"risk config error: {config_error}")

        return {
            "limits": limits,
            "counters": counters,
            "circuit_breaker": breaker,
            "unprotected_positions": unprotected,
            "warnings": warnings,
        }

    def _latest_wakeup_summary(
        self, session_id: str
    ) -> dict[str, Any]:
        latest = self.audit.latest_wakeup()
        if latest is None:
            return {
                "time": None,
                "kind": None,
                "failed_steps": [],
                "stops_executed": [],
                "warnings": [],
            }
        steps = latest.get("steps")
        failed_steps = (
            [
                name
                for name, step in steps.items()
                if isinstance(step, dict) and not step.get("ok")
            ]
            if isinstance(steps, dict)
            else []
        )
        cutoff = self.audit.last_tool_call_before_session(session_id)
        return {
            "time": latest.get("ran_at"),
            "kind": latest.get("kind"),
            "failed_steps": failed_steps,
            "stops_executed": self.audit.executed_since(cutoff),
            "warnings": latest.get("warnings", []),
        }

    def _journal_count_last_7_days(
        self, now: datetime, warnings: list[str]
    ) -> int:
        try:
            entries = self.journal.search(
                since=now - timedelta(days=7), limit=50
            )
            return len(entries)
        except Exception:
            logger.exception("cannot count recent journal entries")
            warnings.append("recent journal entry count is unavailable")
            return 0

    def _build_briefing(
        self,
        now: datetime,
        session_id: str,
        steps: dict[str, Any],
        executed: list[dict[str, Any]],
        warnings: list[str],
    ) -> dict[str, Any]:
        try:
            portfolio = self.ledger.get_portfolio(now)
        except Exception:
            logger.exception("cannot build the portfolio briefing")
            portfolio = None
            warnings.append("portfolio valuation is unavailable")

        status = self.risk_status(now, portfolio=portfolio)
        for warning in status.get("warnings", []):
            if warning not in warnings:
                warnings.append(warning)

        try:
            orders = self.ledger.get_orders(status="OPEN")
        except Exception:
            logger.exception("cannot read open orders for the briefing")
            orders = []
            warnings.append("open orders are unavailable")
        open_orders = orders[:50]
        if len(orders) > len(open_orders):
            warnings.append("open orders were truncated in the briefing")

        unprotected = status.get("unprotected_positions", [])
        if unprotected:
            symbols = ", ".join(item["symbol"] for item in unprotected)
            warnings.append(f"unprotected positions: {symbols}")

        for name, step in steps.items():
            if not step.get("ok"):
                warnings.append(f"{name}: {step.get('error', 'FAILED')}")

        journal_count = self._journal_count_last_7_days(now, warnings)
        counters = status["counters"]
        return {
            "session_id": session_id,
            "as_of": now,
            "portfolio": portfolio,
            "unprotected_positions": unprotected,
            "stops_executed": executed,
            "open_orders": open_orders,
            "trades_used_today": counters["buys_today"],
            "max_trades_per_day": counters["max_trades_per_day"],
            "counters": counters,
            "circuit_breaker": status["circuit_breaker"],
            "limits": status["limits"],
            "market_status": self.market_status(now),
            "latest_wakeup": self._latest_wakeup_summary(session_id),
            "journal_entries_last_7_days": journal_count,
            "warnings": warnings,
        }

    def briefing(self, session_id: str) -> dict[str, Any]:
        """Build a read-only briefing without running wake-up steps."""
        now = self._now()
        result = self._build_briefing(now, session_id, {}, [], [])
        for warning in result["latest_wakeup"].get("warnings", []):
            if warning not in result["warnings"]:
                result["warnings"].append(warning)
        return result

    # ------------------------------------------------------------------
    # wake-up
    # ------------------------------------------------------------------
    def run_wakeup(self, session_id: str) -> dict[str, Any]:
        now = self._now()
        steps: dict[str, Any] = {}
        warnings: list[str] = []
        executed: list[dict[str, Any]] = []

        def run_step(name: str, action: Callable[[], Any]) -> Any:
            try:
                value = action()
            except PortfolioUnavailable:
                logger.exception("wake-up step %s has no portfolio", name)
                steps[name] = {
                    "ok": False,
                    "error": "PORTFOLIO_UNAVAILABLE",
                    "message": f"{name} could not value the portfolio",
                }
                return None
            except Exception:
                logger.exception("wake-up step %s failed", name)
                steps[name] = {
                    "ok": False,
                    "error": "INTERNAL_ERROR",
                    "message": f"{name} failed",
                }
                return None
            steps[name] = {"ok": True, "result": value}
            return value

        run_step(
            "record_equity_snapshot",
            lambda: self.guard.record_equity_snapshot(as_of=now),
        )
        run_step(
            "process_open_orders", lambda: self.ledger.process_open_orders(now)
        )
        run_step("sync_stops", lambda: self.guard.sync_stops(as_of=now))

        if self.guard.config.auto_execute_stops:
            actions = run_step(
                "execute_stops", lambda: self.guard.execute_stops(as_of=now)
            )
            if isinstance(actions, list):
                executed = actions
        else:
            steps["execute_stops"] = {
                "ok": True,
                "skipped": "AUTO_EXECUTE_STOPS_DISABLED",
                "result": [],
            }

        briefing = self._build_briefing(
            now, session_id, steps, executed, warnings
        )
        return cap_output({"steps": steps, "briefing": briefing})
