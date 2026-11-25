"""Risk-rule configuration.

The only way to change the risk rules is for a human to edit the TOML file.
This module validates that file strictly: unknown sections or keys, wrong
types, out-of-range percentages and bad timezones are all rejected with a
`ConfigError`, so a typo can never silently loosen a limit.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(Exception):
    """The risk configuration is missing, malformed or invalid."""


_DEFAULT_LIMITS = {
    "max_position_pct": Decimal("0.20"),
    "max_invested_pct": Decimal("0.80"),
    "max_open_positions": 8,
    "max_trades_per_day": 5,
}
_DEFAULT_STOPS = {
    "require_stop": True,
    "max_loss_per_trade_pct": Decimal("0.02"),
    "auto_execute_stops": True,
}
_DEFAULT_BREAKER = {
    "daily_loss_pct": Decimal("0.05"),
}
_DEFAULT_RULES = {
    "require_journal_entry": True,
    "trading_day_timezone": "America/New_York",
}

_ALLOWED = {
    "limits": set(_DEFAULT_LIMITS),
    "stops": set(_DEFAULT_STOPS),
    "circuit_breaker": set(_DEFAULT_BREAKER),
    "rules": set(_DEFAULT_RULES),
}

# name -> kind.  Percentages are fractions of one.
_SCHEMA = {
    "limits": {
        "max_position_pct": "pct",
        "max_invested_pct": "pct",
        "max_open_positions": "count",
        "max_trades_per_day": "count",
    },
    "stops": {
        "require_stop": "bool",
        "max_loss_per_trade_pct": "pct",
        "auto_execute_stops": "bool",
    },
    "circuit_breaker": {
        "daily_loss_pct": "pct",
    },
    "rules": {
        "require_journal_entry": "bool",
        "trading_day_timezone": "timezone",
    },
}


def _pct(section: str, key: str, value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ConfigError(
            f"{section}.{key} must be a number (a fraction of 1), "
            f"not {type(value).__name__}"
        )
    # A TOML float becomes Decimal through its shortest repr, exactly as the
    # rest of the project does at data boundaries.
    result = value if isinstance(value, Decimal) else Decimal(str(value))
    if not result.is_finite() or not (Decimal(0) < result <= Decimal(1)):
        raise ConfigError(
            f"{section}.{key} must be in (0, 1], got {value!r}"
        )
    return result


def _count(section: str, key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{section}.{key} must be an integer, not {type(value).__name__}")
    if value < 1:
        raise ConfigError(f"{section}.{key} must be >= 1, got {value}")
    return value


def _bool(section: str, key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{section}.{key} must be true or false, not {type(value).__name__}")
    return value


def _timezone(section: str, key: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{section}.{key} must be a timezone name, not {type(value).__name__}")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"{section}.{key} is not a known timezone: {value!r}") from exc
    return value


_CONVERTERS = {"pct": _pct, "count": _count, "bool": _bool, "timezone": _timezone}


@dataclass(frozen=True)
class RiskConfig:
    """Effective risk rules, entirely `Decimal`/int/bool."""

    max_position_pct: Decimal = _DEFAULT_LIMITS["max_position_pct"]
    max_invested_pct: Decimal = _DEFAULT_LIMITS["max_invested_pct"]
    max_open_positions: int = _DEFAULT_LIMITS["max_open_positions"]
    max_trades_per_day: int = _DEFAULT_LIMITS["max_trades_per_day"]
    require_stop: bool = _DEFAULT_STOPS["require_stop"]
    max_loss_per_trade_pct: Decimal = _DEFAULT_STOPS["max_loss_per_trade_pct"]
    auto_execute_stops: bool = _DEFAULT_STOPS["auto_execute_stops"]
    daily_loss_pct: Decimal = _DEFAULT_BREAKER["daily_loss_pct"]
    require_journal_entry: bool = _DEFAULT_RULES["require_journal_entry"]
    trading_day_timezone: str = _DEFAULT_RULES["trading_day_timezone"]

    def __post_init__(self) -> None:
        # Direct construction gets the same guarantees as a loaded file.
        values = {
            "limits": {
                "max_position_pct": self.max_position_pct,
                "max_invested_pct": self.max_invested_pct,
                "max_open_positions": self.max_open_positions,
                "max_trades_per_day": self.max_trades_per_day,
            },
            "stops": {
                "require_stop": self.require_stop,
                "max_loss_per_trade_pct": self.max_loss_per_trade_pct,
                "auto_execute_stops": self.auto_execute_stops,
            },
            "circuit_breaker": {"daily_loss_pct": self.daily_loss_pct},
            "rules": {
                "require_journal_entry": self.require_journal_entry,
                "trading_day_timezone": self.trading_day_timezone,
            },
        }
        converted: dict[str, Any] = {}
        for section, table in values.items():
            for key, value in table.items():
                converted[key] = _CONVERTERS[_SCHEMA[section][key]](
                    section, key, value
                )
        for key, value in converted.items():
            object.__setattr__(self, key, value)

        if self.max_invested_pct < self.max_position_pct:
            raise ConfigError(
                "limits.max_invested_pct must be >= limits.max_position_pct "
                f"({self.max_invested_pct} < {self.max_position_pct})"
            )

    def fingerprint(self) -> str:
        """A short stable hash of the effective values."""

        def decimal_text(value: Decimal) -> str:
            # 0.20 and 0.2 are the same limit and must hash identically.
            return format(value.normalize(), "f")

        payload = {
            "limits": {
                "max_position_pct": decimal_text(self.max_position_pct),
                "max_invested_pct": decimal_text(self.max_invested_pct),
                "max_open_positions": self.max_open_positions,
                "max_trades_per_day": self.max_trades_per_day,
            },
            "stops": {
                "require_stop": self.require_stop,
                "max_loss_per_trade_pct": decimal_text(self.max_loss_per_trade_pct),
                "auto_execute_stops": self.auto_execute_stops,
            },
            "circuit_breaker": {"daily_loss_pct": decimal_text(self.daily_loss_pct)},
            "rules": {
                "require_journal_entry": self.require_journal_entry,
                "trading_day_timezone": self.trading_day_timezone,
            },
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def load_config(path: str | Path) -> RiskConfig:
    """Load and strictly validate a TOML risk file."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"risk config not found: {path}") from exc
    except Exception as exc:
        raise ConfigError(f"cannot read risk config {path}: {exc}") from exc

    try:
        data = tomllib.loads(raw)
    except Exception as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    for section, table in data.items():
        if section not in _ALLOWED:
            raise ConfigError(f"unknown section [{section}] in {path}")
        if not isinstance(table, dict):
            raise ConfigError(f"[{section}] must be a table in {path}")
        for key in table:
            if key not in _ALLOWED[section]:
                raise ConfigError(f"unknown key {section}.{key} in {path}")

    missing: list[str] = []
    for section, keys in _SCHEMA.items():
        table = data.get(section)
        if not isinstance(table, dict):
            missing.extend(f"{section}.{key}" for key in keys)
            continue
        missing.extend(f"{section}.{key}" for key in keys if key not in table)
    if missing:
        raise ConfigError(
            "missing required risk config keys: "
            + ", ".join(missing)
            + f" in {path}"
        )

    values: dict[str, Any] = {}
    for section, keys in _SCHEMA.items():
        table = data[section]
        for key in keys:
            values[key] = _CONVERTERS[_SCHEMA[section][key]](
                section, key, table[key]
            )

    return RiskConfig(**values)


_DEFAULT_TOML = """\
# Risk rules for the paper-trading agent.
#
# This file is the ONLY place the rules can be changed, and only a human
# should edit it.  Percentages are fractions: 0.20 means 20%.

[limits]
# Largest single position after the order, as a fraction of total equity.
max_position_pct = 0.20
# Largest total invested value after the order, as a fraction of equity.
max_invested_pct = 0.80
# Maximum number of distinct symbols held at once.
max_open_positions = 8
# New BUY orders allowed per trading day; rejected orders do not count.
max_trades_per_day = 5

[stops]
# Every BUY must carry a stop price.
require_stop = true
# Maximum loss from entry to stop, as a fraction of total equity.
max_loss_per_trade_pct = 0.02
# Automatically sell positions whose stop is hit during execute_stops().
auto_execute_stops = true

[circuit_breaker]
# Block new BUYs when equity falls this far below the day-start equity.
daily_loss_pct = 0.05

[rules]
# BUYs need a thesis entry and SELLs need an exit entry in the journal.
require_journal_entry = true
# Timezone whose calendar defines "today" for trade counts and the breaker.
trading_day_timezone = "America/New_York"
"""


def write_default_config(path: str | Path) -> None:
    """Write a fully commented file that loads back to the defaults."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_DEFAULT_TOML, encoding="utf-8")
