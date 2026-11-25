"""Print the effective risk configuration and its fingerprint.

    python -m risk.show_config [path]
"""

from __future__ import annotations

import sys
from pathlib import Path

from .config import load_config


def _line(label: str, value: object) -> str:
    return f"{label:<28} {value}"


def render(path: str | Path) -> str:
    config = load_config(path)
    lines = [
        f"# effective risk config from {path}",
        _line("max_position_pct", config.max_position_pct),
        _line("max_invested_pct", config.max_invested_pct),
        _line("max_open_positions", config.max_open_positions),
        _line("max_trades_per_day", config.max_trades_per_day),
        _line("require_stop", str(config.require_stop).lower()),
        _line("max_loss_per_trade_pct", config.max_loss_per_trade_pct),
        _line("auto_execute_stops", str(config.auto_execute_stops).lower()),
        _line("daily_loss_pct", config.daily_loss_pct),
        _line("require_journal_entry", str(config.require_journal_entry).lower()),
        _line("trading_day_timezone", config.trading_day_timezone),
        _line("fingerprint", config.fingerprint()),
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    path = args[0] if args else "risk_config.toml"
    try:
        print(render(path))
    except Exception as exc:
        print(f"risk config error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
