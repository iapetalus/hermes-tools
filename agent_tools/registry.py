"""The explicit allowlist of tools and their JSON-friendly handlers.

No dynamic discovery is used: every tool here is listed deliberately, and the
handlers reach the packages only through the harness.  Orders always go through
``RiskGuard.guarded_place_order``.
"""

from __future__ import annotations

import copy
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from journal import review_closed_trades
from ledger import PriceUnavailable
from marketdata import asset_class, normalize_symbol

from .serialization import cap_output
from .validation import (
    InvalidArguments,
    strip_optional_nulls,
    validate_arguments,
)

logger = logging.getLogger(__name__)

_SANE_LIMIT = Decimal("1e12")
_SYMBOL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9.\-]{0,19}"
_TAG_PATTERN = r"[a-z0-9_-]{1,32}"


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


def _money(value: Any, name: str, positive: bool = True) -> Decimal:
    if isinstance(value, bool):
        raise InvalidArguments(f"{name} must be a number, not bool")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidArguments(f"{name} is not a valid decimal") from exc
    if not result.is_finite():
        raise InvalidArguments(f"{name} must be finite")
    if abs(result) > _SANE_LIMIT:
        raise InvalidArguments(f"{name} is too large")
    if positive and result <= 0:
        raise InvalidArguments(f"{name} must be greater than zero")
    return result


def _timedelta_seconds(delta: timedelta) -> Decimal:
    return (
        Decimal(delta.days * 86_400 + delta.seconds)
        + Decimal(delta.microseconds) / Decimal(1_000_000)
    )


def _symbol_property(description: str) -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 20,
        "pattern": _SYMBOL_PATTERN,
        "description": description,
    }


def _money_property(description: str) -> dict[str, Any]:
    return {
        "type": ["number", "string"],
        "exclusiveMinimum": 0,
        "maximum": 1_000_000_000_000,
        "description": description,
    }


def _object_schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


_SYMBOL = _symbol_property("Ticker symbol, for example AAPL or BTC-USD.")
_SYMBOL_OPTIONAL = _symbol_property("Optional ticker symbol filter.")

_TOOL_SPECS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        "get_briefing",
        "Read the latest monitor wake-up summary, live portfolio, unprotected "
        "positions, open orders, today's trade count, circuit-breaker state, "
        "market status and effective risk limits. Read-only.",
        _object_schema({}),
    ),
    (
        "get_portfolio",
        "Read the simulated account: cash, open positions with average cost, "
        "last price, market value, unrealized P&L and stop, total equity and "
        "total return percentage. Positions whose last price is unavailable are "
        "marked stale and valued at cost.",
        _object_schema({}),
    ),
    (
        "get_quote",
        "Read the latest price for one symbol, with its UTC timestamp, age in "
        "seconds and a stale flag.",
        _object_schema({"symbol": _SYMBOL.copy()}, ["symbol"]),
    ),
    (
        "get_price_history",
        "Read compact OHLCV bars for one symbol. Rows are "
        "[start, open, high, low, close, volume], oldest first. Use bars to "
        "choose the number of most recent bars, up to 60.",
        _object_schema(
            {
                "symbol": _SYMBOL.copy(),
                "interval": {
                    "type": "string",
                    "enum": ["1h", "1d"],
                    "description": "Bar interval: one hour or one day.",
                },
                "bars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 60,
                    "description": "Number of most recent bars to return (1-60).",
                },
            },
            ["symbol", "interval", "bars"],
        ),
    ),
    (
        "get_open_orders",
        "Read currently open resting LIMIT orders, oldest first.",
        _object_schema({}),
    ),
    (
        "get_trade_history",
        "Read recent fills, newest first, optionally filtered to one symbol.",
        _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Maximum number of fills to return (1-50).",
                },
                "symbol": _SYMBOL_OPTIONAL.copy(),
            },
            ["limit"],
        ),
    ),
    (
        "get_risk_status",
        "Read the effective risk limits, today's BUY counter, circuit-breaker "
        "state with its equity numbers, and any held positions without a stop.",
        _object_schema({}),
    ),
    (
        "search_journal",
        "Search the append-only trade journal, newest first. All filters are "
        "optional; results contain summaries, not full bodies.",
        _object_schema(
            {
                "query": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Text to search in titles, bodies and tags.",
                },
                "symbol": _SYMBOL_OPTIONAL.copy(),
                "kind": {
                    "type": "string",
                    "enum": ["thesis", "exit", "review", "note"],
                    "description": "Optional journal entry kind filter.",
                },
                "tag": {
                    "type": "string",
                    "pattern": _TAG_PATTERN,
                    "description": "Optional exact tag filter.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Maximum number of entries to return (1-20).",
                },
            },
            ["limit"],
        ),
    ),
    (
        "get_journal_entry",
        "Read one full journal entry by id, including its body and rationale.",
        _object_schema(
            {
                "entry_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Journal entry id.",
                }
            },
            ["entry_id"],
        ),
    ),
    (
        "review_closed_trades",
        "Review completed round trips, newest close first, including realized "
        "P&L, return percentage and linked thesis/exit summaries.",
        _object_schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Maximum number of closed trades (1-20).",
                },
                "symbol": _SYMBOL_OPTIONAL.copy(),
            },
            ["limit"],
        ),
    ),
    (
        "write_journal_entry",
        "Append a journal entry. BUY orders need a thesis entry first; SELL "
        "orders need an exit entry first. A thesis requires symbol, "
        "confidence_pct, invalidation and horizon_days. Entries are immutable.",
        _object_schema(
            {
                "kind": {
                    "type": "string",
                    "enum": ["thesis", "exit", "review", "note"],
                    "description": "Entry kind.",
                },
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 120,
                    "description": "Short title, at most 120 characters.",
                },
                "body": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "The reasoning, at most 4000 characters.",
                },
                "symbol": _SYMBOL_OPTIONAL.copy(),
                "tags": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string", "pattern": _TAG_PATTERN},
                    "description": "Up to eight lowercase tags.",
                },
                "confidence_pct": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 99,
                    "description": "Thesis confidence from 1 to 99 percent.",
                },
                "invalidation": {
                    "type": "string",
                    "description": "What would prove the thesis wrong.",
                },
                "horizon_days": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Expected holding period in days.",
                },
                "target_price": _money_property("Optional target price."),
                "stop_price": _money_property("Optional planned stop price."),
                "parent_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional parent journal entry id.",
                },
            },
            ["kind", "title", "body"],
        ),
    ),
    (
        "place_order",
        "Place a paper order through the risk guard. Write a thesis journal "
        "entry first for BUYs and an exit entry first for SELLs; pass its id as "
        "journal_entry_id. BUY orders need a stop price below the current price. "
        "A risk rejection returns status REJECTED_BY_RISK with the rule "
        "violations so you can fix them. MARKET fills immediately when "
        "affordable; LIMIT orders may rest open.",
        _object_schema(
            {
                "symbol": _SYMBOL.copy(),
                "side": {
                    "type": "string",
                    "enum": ["BUY", "SELL"],
                    "description": "Order side.",
                },
                "quantity": _money_property("Number of shares or units."),
                "order_type": {
                    "type": "string",
                    "enum": ["MARKET", "LIMIT"],
                    "description": "MARKET or LIMIT.",
                },
                "limit_price": _money_property(
                    "Required for LIMIT orders; ignored for MARKET."
                ),
                "stop_price": _money_property(
                    "Protective stop; required for BUYs by default and must be "
                    "below the current/reference price."
                ),
                "journal_entry_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Supporting journal entry id (thesis for BUY, "
                    "exit for SELL).",
                },
            },
            ["symbol", "side", "quantity", "order_type", "journal_entry_id"],
        ),
    ),
    (
        "cancel_order",
        "Cancel an OPEN resting LIMIT order. Filled, rejected or already "
        "cancelled orders cannot be cancelled.",
        _object_schema(
            {
                "order_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Order id to cancel.",
                }
            },
            ["order_id"],
        ),
    ),
    (
        "set_stop",
        "Attach a first protective stop to a held position that has none. The "
        "stop must be positive and below the current price. Use raise_stop to "
        "move an existing stop.",
        _object_schema(
            {"symbol": _SYMBOL.copy(), "stop_price": _money_property("Stop price.")},
            ["symbol", "stop_price"],
        ),
    ),
    (
        "raise_stop",
        "Raise an existing protective stop. The new stop must be higher than "
        "the current stop and below the current price.",
        _object_schema(
            {
                "symbol": _SYMBOL.copy(),
                "new_stop": _money_property("New, higher stop price."),
            },
            ["symbol", "new_stop"],
        ),
    ),
)

_HANDLER_NAMES = {
    "get_briefing": "_tool_get_briefing",
    "get_portfolio": "_tool_get_portfolio",
    "get_quote": "_tool_get_quote",
    "get_price_history": "_tool_get_price_history",
    "get_open_orders": "_tool_get_open_orders",
    "get_trade_history": "_tool_get_trade_history",
    "get_risk_status": "_tool_get_risk_status",
    "search_journal": "_tool_search_journal",
    "get_journal_entry": "_tool_get_journal_entry",
    "review_closed_trades": "_tool_review_closed_trades",
    "write_journal_entry": "_tool_write_journal_entry",
    "place_order": "_tool_place_order",
    "cancel_order": "_tool_cancel_order",
    "set_stop": "_tool_set_stop",
    "raise_stop": "_tool_raise_stop",
}

TOOL_NAMES = tuple(spec[0] for spec in _TOOL_SPECS)


class Toolbox:
    """Validated, budgeted, audited access to the allowlisted tools."""

    def __init__(self, harness: Any) -> None:
        self.harness = harness
        self._definitions = {
            name: {
                "name": name,
                "description": description,
                "input_schema": schema,
            }
            for name, description, schema in _TOOL_SPECS
        }
        self._handlers = {
            name: getattr(self, method) for name, method in _HANDLER_NAMES.items()
        }
        self._max_calls = int(harness.settings.max_tool_calls_per_session)
        self._calls = 0
        self._session_id = "unstarted"

    # ------------------------------------------------------------------
    # registry forms
    # ------------------------------------------------------------------
    def tool_definitions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(self._definitions[name]) for name in TOOL_NAMES]

    def to_function_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": item["name"],
                    "description": item["description"],
                    "parameters": copy.deepcopy(item["input_schema"]),
                },
            }
            for item in self.tool_definitions()
        ]

    def to_mcp_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": item["name"],
                "description": item["description"],
                "inputSchema": copy.deepcopy(item["input_schema"]),
            }
            for item in self.tool_definitions()
        ]

    # ------------------------------------------------------------------
    # session and calls
    # ------------------------------------------------------------------
    def start_session(self) -> str:
        self._session_id = uuid.uuid4().hex
        self._calls = 0
        return self._session_id

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            now = self.harness._now()
        except Exception:
            logger.exception("harness clock failed before tool %r", name)
            now = datetime.now(timezone.utc)

        self._calls += 1
        try:
            known = name in self._handlers
        except TypeError:
            known = False
        if self._calls > self._max_calls:
            result = _error(
                "TOOL_BUDGET_EXHAUSTED",
                "the session tool budget is exhausted; start a new session",
            )
        elif not known:
            result = _error("UNKNOWN_TOOL", f"unknown tool: {name}")
        else:
            definition = self._definitions[name]
            try:
                cleaned = strip_optional_nulls(
                    definition["input_schema"], arguments
                )
                validate_arguments(definition["input_schema"], cleaned)
                result = self._handlers[name](cleaned)
            except InvalidArguments as exc:
                result = _error("INVALID_ARGUMENT", str(exc))
            except Exception:
                logger.exception("tool %r failed", name)
                result = _error(
                    "INTERNAL_ERROR", f"{name} failed unexpectedly"
                )

        try:
            result = cap_output(result)
        except Exception:
            logger.exception("cannot serialize the result for tool %r", name)
            result = _error("INTERNAL_ERROR", f"{name} failed unexpectedly")
        if not isinstance(result, dict):
            logger.error("tool %r returned a non-object result", name)
            result = _error("INTERNAL_ERROR", f"{name} failed unexpectedly")
        try:
            self.harness.audit.log(
                timestamp=now,
                session_id=self._session_id,
                tool=str(name),
                arguments=arguments,
                ok=result.get("ok") is True,
                error_code=result.get("error"),
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        except Exception:
            logger.exception("cannot write the audit log for tool %r", name)
        return result

    # ------------------------------------------------------------------
    # read-only tools
    # ------------------------------------------------------------------
    def _tool_get_briefing(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **self.harness.briefing(self._session_id)}

    def _tool_get_portfolio(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        portfolio = harness.ledger.get_portfolio(harness._now())
        for position in portfolio.get("positions", []):
            stop = harness.guard.store.get_stop(position["symbol"])
            position["stop_price"] = (
                None if stop is None else stop["stop_price"]
            )
        return {"ok": True, **portfolio}

    def _tool_get_quote(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        symbol = normalize_symbol(arguments["symbol"])
        now = harness._now()
        stale = False
        try:
            quote = harness.market.get_quote(symbol, now)
        except PriceUnavailable:
            # MarketData refuses stale quotes for trading.  The agent still
            # benefits from seeing the last known price, explicitly marked.
            stale = True
            quote = None
            try:
                cached = harness.cache.get_quote(symbol)
            except Exception:
                cached = None
            if cached is not None:
                quote = cached[0]
            if quote is None:
                try:
                    quote = harness.source.fetch_latest(symbol)
                except Exception:
                    return _error(
                        "PRICE_UNAVAILABLE",
                        f"no quote is available for {symbol}",
                    )
            try:
                price = Decimal(str(quote.price))
            except (InvalidOperation, ValueError):
                return _error(
                    "PRICE_UNAVAILABLE",
                    f"the quote for {symbol} is unusable",
                )
            if not price.is_finite() or price <= 0:
                return _error(
                    "PRICE_UNAVAILABLE",
                    f"the quote for {symbol} is unusable",
                )

        delta = now - quote.timestamp
        max_age = (
            harness.market.config.max_quote_age_crypto
            if asset_class(symbol) == "crypto"
            else harness.market.config.max_quote_age_equity
        )
        return {
            "ok": True,
            "symbol": quote.symbol,
            "price": quote.price,
            "timestamp": quote.timestamp,
            "age_seconds": _timedelta_seconds(delta),
            "stale": stale or delta > max_age,
        }

    def _tool_get_price_history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        symbol = normalize_symbol(arguments["symbol"])
        interval = arguments["interval"]
        count = int(arguments["bars"])
        step = timedelta(hours=1) if interval == "1h" else timedelta(days=1)
        now = harness._now()
        start = now - step * (count * 3 + 1)
        try:
            bars = harness.market.get_bars(
                symbol, interval, start, now, as_of=now
            )
        except PriceUnavailable:
            return _error(
                "PRICE_UNAVAILABLE",
                f"no {interval} bars are available for {symbol}",
            )

        visible = bars[-count:]
        rows = [
            [
                bar.start,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
            ]
            for bar in visible
        ]
        return {
            "ok": True,
            "symbol": symbol,
            "interval": interval,
            "rows": rows,
            "truncated": False,
        }

    def _tool_get_open_orders(self, arguments: dict[str, Any]) -> dict[str, Any]:
        orders = self.harness.ledger.get_orders(status="OPEN")
        limited = orders[:50]
        return {
            "ok": True,
            "orders": limited,
            "truncated": len(orders) > len(limited),
        }

    def _tool_get_trade_history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        limit = int(arguments["limit"])
        symbol = arguments.get("symbol")
        normalized = None if symbol is None else normalize_symbol(symbol)
        fills = self.harness.ledger.get_trade_history(symbol=normalized)
        newest = list(reversed(fills))
        limited = newest[:limit]
        return {
            "ok": True,
            "fills": limited,
            "truncated": len(newest) > len(limited),
        }

    def _tool_get_risk_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **self.harness.risk_status()}

    def _tool_search_journal(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        limit = int(arguments["limit"])
        symbol = arguments.get("symbol")
        found = harness.journal.search(
            arguments.get("query"),
            symbol=None if symbol is None else normalize_symbol(symbol),
            kind=arguments.get("kind"),
            tag=arguments.get("tag"),
            limit=min(limit + 1, 50),
        )
        entries = found[:limit]
        return {
            "ok": True,
            "entries": entries,
            "truncated": len(found) > len(entries),
        }

    def _tool_get_journal_entry(self, arguments: dict[str, Any]) -> dict[str, Any]:
        entry = self.harness.journal.get_entry(int(arguments["entry_id"]))
        if entry is None:
            return _error("NOT_FOUND", "journal entry not found")
        return {"ok": True, "entry": entry}

    def _tool_review_closed_trades(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        limit = int(arguments["limit"])
        symbol = arguments.get("symbol")
        normalized = None if symbol is None else normalize_symbol(symbol)
        trades = review_closed_trades(
            harness.ledger, harness.journal, symbol=normalized
        )
        limited = trades[:limit]
        return {
            "ok": True,
            "trades": limited,
            "truncated": len(trades) > len(limited),
        }

    # ------------------------------------------------------------------
    # write tools
    # ------------------------------------------------------------------
    def _tool_write_journal_entry(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        harness = self.harness
        symbol = arguments.get("symbol")
        target = arguments.get("target_price")
        stop = arguments.get("stop_price")
        result = harness.journal.write_entry(
            arguments["kind"],
            arguments["title"],
            arguments["body"],
            symbol=None if symbol is None else normalize_symbol(symbol),
            tags=arguments.get("tags"),
            confidence_pct=arguments.get("confidence_pct"),
            invalidation=arguments.get("invalidation"),
            horizon_days=arguments.get("horizon_days"),
            target_price=None if target is None else _money(target, "target_price"),
            stop_price=None if stop is None else _money(stop, "stop_price"),
            parent_id=arguments.get("parent_id"),
            as_of=harness._now(),
        )
        if not result.get("ok"):
            reason = str(result.get("reason", "JOURNAL_REJECTED"))
            return _error(reason, f"journal entry rejected: {reason}")
        return {"ok": True, "entry_id": result["entry_id"]}

    def _buy_universe_error(
        self, symbol: str, now: datetime
    ) -> dict[str, Any] | None:
        """Return a BUY refusal from the universe rules, or None to proceed."""
        harness = self.harness
        settings = harness.settings

        if settings.allowed_symbols and symbol not in settings.allowed_symbols:
            return _error(
                "SYMBOL_NOT_ALLOWED",
                f"{symbol} is not in the allowed universe",
            )
        if asset_class(symbol) == "crypto" and not settings.crypto_enabled:
            return _error(
                "CRYPTO_DISABLED",
                "crypto symbols are disabled by the universe settings",
            )

        try:
            quote = harness.market.get_quote(symbol, now)
            price = Decimal(str(quote.price))
        except Exception:
            return _error(
                "UNIVERSE_DATA_UNAVAILABLE",
                f"cannot read a live price for the BUY universe check on {symbol}",
            )
        if not price.is_finite() or price <= 0:
            return _error(
                "UNIVERSE_DATA_UNAVAILABLE",
                f"cannot read a live price for the BUY universe check on {symbol}",
            )
        if price < settings.min_price:
            return _error(
                "BELOW_MIN_PRICE",
                f"{symbol} is priced below the universe minimum",
            )

        try:
            bars = harness.market.get_bars(
                symbol, "1d", now - timedelta(days=60), now, as_of=now
            )
            complete = [bar for bar in bars if bar.end <= now]
        except Exception:
            complete = []
        if len(complete) < 20:
            return _error(
                "UNIVERSE_DATA_UNAVAILABLE",
                f"cannot read 20 complete daily bars for the BUY universe "
                f"check on {symbol}",
            )

        try:
            recent = complete[-20:]
            average = sum(
                (bar.close * bar.volume for bar in recent), Decimal(0)
            ) / Decimal(20)
        except Exception:
            average = Decimal("NaN")
        if not average.is_finite():
            return _error(
                "UNIVERSE_DATA_UNAVAILABLE",
                f"cannot compute average dollar volume for {symbol}",
            )
        if average < settings.min_avg_dollar_volume:
            return _error(
                "ILLIQUID",
                f"{symbol} is below the universe average dollar-volume minimum",
            )
        return None

    def _tool_place_order(self, arguments: dict[str, Any]) -> dict[str, Any]:
        harness = self.harness
        symbol = normalize_symbol(arguments["symbol"])

        if arguments["side"] == "BUY":
            refused = self._buy_universe_error(symbol, harness._now())
            if refused is not None:
                return refused

        quantity = _money(arguments["quantity"], "quantity")
        limit_price = arguments.get("limit_price")
        stop_price = arguments.get("stop_price")
        result = harness.guard.guarded_place_order(
            symbol,
            arguments["side"],
            quantity,
            arguments["order_type"],
            limit_price=(
                None
                if limit_price is None
                else _money(limit_price, "limit_price")
            ),
            stop_price=(
                None if stop_price is None else _money(stop_price, "stop_price")
            ),
            journal_entry_id=int(arguments["journal_entry_id"]),
            as_of=harness._now(),
        )
        return {"ok": True, **result}

    def _tool_cancel_order(self, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.harness.ledger.cancel_order(
            int(arguments["order_id"]), self.harness._now()
        )
        return {"ok": True, **result}

    def _tool_set_stop(self, arguments: dict[str, Any]) -> dict[str, Any]:
        symbol = normalize_symbol(arguments["symbol"])
        result = self.harness.guard.set_stop(
            symbol,
            _money(arguments["stop_price"], "stop_price"),
            as_of=self.harness._now(),
        )
        if not result.get("ok"):
            reason = str(result.get("reason", "STOP_REJECTED"))
            return _error(reason, f"stop rejected: {reason}")
        return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}

    def _tool_raise_stop(self, arguments: dict[str, Any]) -> dict[str, Any]:
        symbol = normalize_symbol(arguments["symbol"])
        result = self.harness.guard.raise_stop(
            symbol,
            _money(arguments["new_stop"], "new_stop"),
            as_of=self.harness._now(),
        )
        if not result.get("ok"):
            reason = str(result.get("reason", "STOP_REJECTED"))
            return _error(reason, f"stop rejected: {reason}")
        return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}
