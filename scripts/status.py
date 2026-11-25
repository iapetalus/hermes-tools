#!/usr/bin/env python3
"""Print a read-only operator status report.

Run from the project root:

    python scripts/status.py --settings /ABSOLUTE/PATH/settings.toml
    python scripts/status.py --settings /ABSOLUTE/PATH/settings.toml --calls 50

Every SQLite database is opened with a ``file:...?mode=ro`` URI.  This script
never creates, migrates or writes a database.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_tools.settings import load_settings  # noqa: E402
from ledger import Ledger  # noqa: E402

_DB_KEYS = ("ledger", "marketdata", "journal", "risk", "audit")
_DB_PATH_ATTRS = {
    "ledger": "ledger_db",
    "marketdata": "marketdata_db",
    "journal": "journal_db",
    "risk": "risk_db",
    "audit": "audit_db",
}


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Open a database read-only, even if it does not exist."""
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _load_json(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return fallback


def _cached_prices(
    conn: sqlite3.Connection | None,
    warnings: list[str],
) -> dict[str, Decimal]:
    if conn is None:
        warnings.append("cached market prices unavailable")
        return {}
    try:
        rows = conn.execute("SELECT symbol, price FROM quotes").fetchall()
    except sqlite3.Error as exc:
        warnings.append(f"cached market prices unavailable: {_error(exc)}")
        return {}
    return {row["symbol"]: Decimal(str(row["price"])) for row in rows}


def _stops(
    conn: sqlite3.Connection | None,
    warnings: list[str],
) -> dict[str, Decimal]:
    if conn is None:
        warnings.append("risk stops unavailable")
        return {}
    try:
        rows = conn.execute("SELECT symbol, stop_price FROM stops").fetchall()
    except sqlite3.Error as exc:
        warnings.append(f"risk stops unavailable: {_error(exc)}")
        return {}
    return {row["symbol"]: Decimal(str(row["stop_price"])) for row in rows}


def _print_portfolio(
    connections: dict[str, sqlite3.Connection],
    connection_errors: dict[str, str],
) -> None:
    print("\nPortfolio")
    ledger = connections.get("ledger")
    if ledger is None:
        print(f"  unavailable: {connection_errors.get('ledger', 'no database')}")
        return

    warnings: list[str] = []
    prices = _cached_prices(connections.get("marketdata"), warnings)
    stops = _stops(connections.get("risk"), warnings)

    try:
        account = ledger.execute(
            "SELECT starting_cash, cash FROM account WHERE id = 1"
        ).fetchone()
        if account is None:
            print("  unavailable: account row is missing")
            return
        cash = Decimal(str(account["cash"]))
        starting_cash = Decimal(str(account["starting_cash"]))
        position_rows = ledger.execute(
            "SELECT symbol, quantity, avg_cost FROM positions ORDER BY symbol"
        ).fetchall()
    except (sqlite3.Error, ValueError) as exc:
        print(f"  unavailable: {_error(exc)}")
        return

    positions: list[tuple[str, Decimal, Decimal, Decimal | None, Decimal, Decimal]] = []
    market_total = Decimal(0)
    for row in position_rows:
        symbol = row["symbol"]
        qty = Decimal(str(row["quantity"]))
        avg_cost = Decimal(str(row["avg_cost"]))
        last_price = prices.get(symbol)
        if last_price is None:
            market_value = qty * avg_cost
            unrealized = Decimal(0)
        else:
            market_value = qty * last_price
            unrealized = (last_price - avg_cost) * qty
        market_total += market_value
        positions.append((symbol, qty, avg_cost, last_price, unrealized, stops.get(symbol, Decimal("0"))))

    equity = cash + market_total
    return_pct = (
        (equity - starting_cash) / starting_cash * Decimal(100)
        if starting_cash != 0
        else Decimal(0)
    )

    print(f"  cash: {cash}")
    print(f"  equity: {equity}")
    print(f"  return: {return_pct:.2f}%")
    if not positions:
        print("  positions: (none)")
    else:
        print("  positions:")
        for symbol, qty, avg_cost, last_price, unrealized, stop in positions:
            shown_price = "N/A" if last_price is None else str(last_price)
            shown_stop = "NO STOP" if stop == 0 else str(stop)
            print(
                f"    {symbol}: qty={qty} avg_cost={avg_cost} "
                f"last_price={shown_price} unrealized_pnl={unrealized} "
                f"stop_price={shown_stop}"
            )
    for warning in warnings:
        print(f"  warning: {warning}")


def _print_invariants(connections: dict[str, sqlite3.Connection]) -> None:
    print("\nLedger invariants (read-only)")
    ledger_conn = connections.get("ledger")
    if ledger_conn is None:
        print("  unavailable: ledger database could not be opened read-only")
        return
    try:
        # check_invariants() only reads through self._conn.  Giving it a
        # read-only connection runs the real ledger check without writes.
        view = Ledger.__new__(Ledger)
        view._conn = ledger_conn
        violations = view.check_invariants()
    except Exception as exc:
        print(
            "  unavailable: could not run Ledger.check_invariants() "
            f"read-only: {_error(exc)}"
        )
        return

    if not violations:
        print("  OK")
    else:
        for violation in violations:
            print(f"  FAIL: {violation}")


def _print_audit(
    conn: sqlite3.Connection | None,
    calls: int,
    cutoff: datetime,
) -> None:
    print(f"\nAudit (last {calls} calls)")
    if conn is None:
        print("  unavailable: audit database could not be opened read-only")
        return
    try:
        rows = conn.execute(
            "SELECT timestamp, tool, ok, error_code, duration_ms "
            "FROM tool_calls ORDER BY id DESC LIMIT ?",
            (calls,),
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unavailable: {_error(exc)}")
        return

    if not rows:
        print("  (none)")
    for row in rows:
        print(
            f"  {row['timestamp']}  tool={row['tool']}  "
            f"ok={bool(row['ok'])}  error={row['error_code'] or '-'}  "
            f"duration={row['duration_ms']:.1f}ms"
        )

    print("\nAudit error counts (last 7 days)")
    try:
        counts = conn.execute(
            "SELECT error_code, COUNT(*) AS n FROM tool_calls "
            "WHERE timestamp >= ? AND error_code IS NOT NULL "
            "GROUP BY error_code ORDER BY n DESC, error_code",
            (cutoff.isoformat(),),
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unavailable: {_error(exc)}")
        return
    if not counts:
        print("  (none)")
    for row in counts:
        print(f"  {row['error_code']}: {row['n']}")


def _print_journal(conn: sqlite3.Connection | None) -> None:
    print("\nJournal (last 10 entries)")
    if conn is None:
        print("  unavailable: journal database could not be opened read-only")
        return
    try:
        rows = conn.execute(
            "SELECT created_at, kind, symbol, title, confidence_pct "
            "FROM entries ORDER BY created_at DESC, id DESC LIMIT 10"
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unavailable: {_error(exc)}")
        return
    if not rows:
        print("  (none)")
    for row in rows:
        print(
            f"  {row['created_at']}  kind={row['kind']}  "
            f"symbol={row['symbol'] or '-'}  title={row['title']}  "
            f"confidence={row['confidence_pct'] if row['confidence_pct'] is not None else '-'}"
        )


def _print_wakeups(conn: sqlite3.Connection | None) -> None:
    print("\nWake-ups (last 5)")
    if conn is None:
        print("  unavailable: audit database could not be opened read-only")
        return
    try:
        rows = conn.execute(
            "SELECT ran_at, kind, steps_json, warnings_json "
            "FROM wakeup_log ORDER BY id DESC LIMIT 5"
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unavailable: {_error(exc)}")
        return
    if not rows:
        print("  (none)")
    for row in rows:
        steps = _load_json(row["steps_json"], {})
        failed = (
            [
                name
                for name, step in steps.items()
                if isinstance(step, dict) and not step.get("ok")
            ]
            if isinstance(steps, dict)
            else []
        )
        warnings = _load_json(row["warnings_json"], [])
        if not isinstance(warnings, list):
            warnings = [warnings]
        print(
            f"  {row['ran_at']}  kind={row['kind']}  "
            f"failed_steps={', '.join(failed) or '-'}  "
            f"warnings={'; '.join(str(item) for item in warnings) or '-'}"
        )


def _print_risk_decisions(
    conn: sqlite3.Connection | None,
    cutoff: datetime,
) -> None:
    print("\nRisk decisions (last 7 days)")
    if conn is None:
        print("  unavailable: risk database could not be opened read-only")
        return
    try:
        rows = conn.execute(
            "SELECT allowed, violations_json FROM decisions WHERE as_of >= ?",
            (cutoff.isoformat(),),
        ).fetchall()
    except sqlite3.Error as exc:
        print(f"  unavailable: {_error(exc)}")
        return

    allowed = sum(1 for row in rows if row["allowed"])
    rejected = len(rows) - allowed
    rules: Counter[str] = Counter()
    for row in rows:
        violations = _load_json(row["violations_json"], [])
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if isinstance(violation, dict) and violation.get("rule"):
                rules[str(violation["rule"])] += 1

    print(f"  allowed: {allowed}")
    print(f"  rejected: {rejected}")
    if not rules:
        print("  violation rules: (none)")
    else:
        print("  most common violation rules:")
        for rule, count in sorted(rules.items(), key=lambda item: (-item[1], item[0])):
            print(f"    {rule}: {count}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print a strictly read-only paper-trading status report."
    )
    parser.add_argument("--settings", required=True, help="Path to settings.toml")
    parser.add_argument(
        "--calls",
        type=_positive_int,
        default=25,
        help="number of recent audit calls to show (default: 25)",
    )
    args = parser.parse_args(argv)

    try:
        settings = load_settings(Path(args.settings).expanduser())
    except Exception as exc:
        print(f"cannot load settings: {_error(exc)}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    connections: dict[str, sqlite3.Connection] = {}
    connection_errors: dict[str, str] = {}
    try:
        for key in _DB_KEYS:
            path = settings.resolve(getattr(settings, _DB_PATH_ATTRS[key]))
            try:
                connections[key] = _connect_ro(path)
            except sqlite3.Error as exc:
                connection_errors[key] = _error(exc)

        print(f"Status as of {now.isoformat()}")
        _print_portfolio(connections, connection_errors)
        _print_invariants(connections)
        _print_audit(connections.get("audit"), args.calls, cutoff)
        _print_journal(connections.get("journal"))
        _print_wakeups(connections.get("audit"))
        _print_risk_decisions(connections.get("risk"), cutoff)
    finally:
        for conn in connections.values():
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
