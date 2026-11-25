"""Strict, human-edited settings for the agent tool layer.

The file format mirrors ``risk_config.toml``: unknown sections or keys and any
missing known key are rejected with :class:`ConfigError`.  Paths are kept as
written so callers can resolve them relative to the settings file.
"""

from __future__ import annotations

import re
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from risk import ConfigError

_PATH_KEYS = (
    "ledger_db",
    "marketdata_db",
    "journal_db",
    "risk_db",
    "risk_config",
    "audit_db",
)
_SCHEMA = {
    "paths": {key: "path" for key in _PATH_KEYS},
    "account": {"starting_cash": "money"},
    "universe": {
        "allowed_symbols": "symbols",
        "min_price": "money",
        "min_avg_dollar_volume": "money",
        "crypto_enabled": "bool",
    },
    "session": {
        "max_tool_calls_per_session": "count",
        "idle_minutes_for_new_session": "count",
    },
    "monitor": {
        "timezone": "timezone",
        "market_open": "clock_time",
        "market_close": "clock_time",
        "run_on_weekends": "bool",
        "holidays": "dates",
        "early_closes": "early_closes",
    },
}
_ALLOWED = {section: set(keys) for section, keys in _SCHEMA.items()}
_FIELD_NAMES = {("monitor", "timezone"): "monitor_timezone"}

_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,19}$")
_LIMIT = Decimal("1e12")


def _path(section: str, key: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{section}.{key} must be a non-empty path string")
    return value


def _money(section: str, key: str, value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError(f"{section}.{key} must be a number or numeric string")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ConfigError(f"{section}.{key} is not a valid number: {value!r}") from exc
    if not result.is_finite() or result < 0 or abs(result) > _LIMIT:
        raise ConfigError(f"{section}.{key} must be finite, non-negative and sane")
    return result


def _symbols(section: str, key: str, value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{section}.{key} must be a list of symbols")
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise ConfigError(f"{section}.{key} must contain only strings")
        symbol = raw.strip().upper()
        if not _SYMBOL.match(symbol):
            raise ConfigError(f"{section}.{key} contains an invalid symbol: {raw!r}")
        if symbol not in result:
            result.append(symbol)
    return result


def _bool(section: str, key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{section}.{key} must be true or false")
    return value


def _count(section: str, key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{section}.{key} must be an integer")
    if value < 1:
        raise ConfigError(f"{section}.{key} must be >= 1")
    return value


def _timezone(section: str, key: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{section}.{key} must be a timezone name")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            f"{section}.{key} is not a known timezone: {value!r}"
        ) from exc
    return value


def _clock_time(section: str, key: str, value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", value
    ):
        raise ConfigError(f"{section}.{key} must be HH:MM in 24-hour time")
    return value


def _early_closes(section: str, key: str, value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(
            f"{section}.{key} must be a table mapping ISO dates to HH:MM"
        )
    result: dict[str, str] = {}
    for raw_day, raw_close in value.items():
        if not isinstance(raw_day, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", raw_day
        ):
            raise ConfigError(
                f"{section}.{key} contains an invalid ISO date: {raw_day!r}"
            )
        try:
            date.fromisoformat(raw_day)
        except ValueError as exc:
            raise ConfigError(
                f"{section}.{key} contains an invalid ISO date: {raw_day!r}"
            ) from exc
        result[raw_day] = _clock_time(
            section, f"{key}[{raw_day!r}]", raw_close
        )
    return result


def _dates(section: str, key: str, value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{section}.{key} must be a list of ISO dates")
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", raw
        ):
            raise ConfigError(
                f"{section}.{key} contains an invalid ISO date: {raw!r}"
            )
        try:
            date.fromisoformat(raw)
        except ValueError as exc:
            raise ConfigError(
                f"{section}.{key} contains an invalid ISO date: {raw!r}"
            ) from exc
        if raw not in result:
            result.append(raw)
    return result


_CONVERTERS = {
    "path": _path,
    "money": _money,
    "symbols": _symbols,
    "bool": _bool,
    "count": _count,
    "timezone": _timezone,
    "clock_time": _clock_time,
    "dates": _dates,
    "early_closes": _early_closes,
}


@dataclass
class Settings:
    """Validated settings, with paths still relative to the TOML file."""

    ledger_db: str = "data/ledger.db"
    marketdata_db: str = "data/marketdata.db"
    journal_db: str = "data/journal.db"
    risk_db: str = "data/risk.db"
    risk_config: str = "risk_config.toml"
    audit_db: str = "data/audit.db"
    starting_cash: Decimal = Decimal("100000")
    allowed_symbols: list[str] = field(default_factory=list)
    min_price: Decimal = Decimal("5")
    min_avg_dollar_volume: Decimal = Decimal("5000000")
    crypto_enabled: bool = False
    max_tool_calls_per_session: int = 60
    idle_minutes_for_new_session: int = 30
    monitor_timezone: str = "America/New_York"
    market_open: str = "09:30"
    market_close: str = "16:00"
    run_on_weekends: bool = False
    holidays: list[str] = field(default_factory=list)
    early_closes: dict[str, str] = field(default_factory=dict)
    # Runtime context, not part of the file's contents.
    base_dir: Path = field(
        default_factory=lambda: Path.cwd(), compare=False, repr=False
    )

    def resolve(self, value: str) -> Path:
        """Resolve one stored path against the settings file's directory."""
        path = Path(value)
        return path if path.is_absolute() else self.base_dir / path

    @property
    def timezone(self) -> str:
        """The `[monitor].timezone` value under its TOML key name."""
        return self.monitor_timezone


def load_settings(path: str | Path) -> Settings:
    """Load and strictly validate a settings file."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        example = path.parent / "settings.example.toml"
        sys.stderr.write(
            f"settings file not found: {path}\n"
            f"Copy {example} to {path.name} and review it before starting.\n"
        )
        raise ConfigError(
            f"settings file not found: {path}; copy settings.example.toml "
            "to settings.toml and review it"
        ) from exc
    except Exception as exc:
        raise ConfigError(f"cannot read settings file {path}: {exc}") from exc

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
            "missing required settings keys: "
            + ", ".join(missing)
            + f" in {path}"
        )

    values: dict[str, Any] = {}
    for section, keys in _SCHEMA.items():
        table = data[section]
        for key, kind in keys.items():
            field_name = _FIELD_NAMES.get((section, key), key)
            values[field_name] = _CONVERTERS[kind](
                section, key, table[key]
            )

    open_clock = time.fromisoformat(values["market_open"])
    for day, close in values["early_closes"].items():
        if time.fromisoformat(close) <= open_clock:
            raise ConfigError(
                f"monitor.early_closes[{day!r}] must be after "
                f"monitor.market_open ({values['market_open']})"
            )

    return Settings(**values, base_dir=path.resolve().parent)


_DEFAULT_TOML = """\
# Settings for the agent tool layer.
#
# This file is human-edited.  Unknown or missing keys are rejected, just like
# risk_config.toml.  Paths are resolved relative to this file.

[paths]
ledger_db = "data/ledger.db"
marketdata_db = "data/marketdata.db"
journal_db = "data/journal.db"
risk_db = "data/risk.db"
risk_config = "risk_config.toml"
audit_db = "data/audit.db"

[account]
# Starting cash for a brand-new ledger.  It never changes an existing account.
starting_cash = "100000"

[universe]
allowed_symbols = []                  # empty = any symbol that passes the liquidity checks
min_price = "5"                       # refuse BUYs of symbols priced below this
min_avg_dollar_volume = "5000000"     # 20-day average of close*volume from daily bars; refuse BUYs below this
crypto_enabled = false

[session]
max_tool_calls_per_session = 60
idle_minutes_for_new_session = 30

[monitor]
timezone = "America/New_York"
market_open = "09:30"
market_close = "16:00"
run_on_weekends = false
holidays = []                 # ISO dates (YYYY-MM-DD) maintained by hand
early_closes = {}             # ISO date -> earlier HH:MM close, maintained by hand
"""


def write_default_settings(path: str | Path) -> None:
    """Write the complete default settings file, creating parent directories."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_DEFAULT_TOML, encoding="utf-8")
