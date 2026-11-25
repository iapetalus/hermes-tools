"""Ledger configuration."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


def _as_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool):
        raise TypeError(f"{name} must be a number, not bool")
    elif isinstance(value, (int, str)):
        result = Decimal(str(value))
    else:
        # Floats are rejected on purpose: money must never touch binary floats.
        raise TypeError(f"{name} must be Decimal, int or str, not {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class LedgerConfig:
    """Account-wide settings. All money values are Decimals."""

    starting_cash: Decimal = Decimal("100000")
    fee_per_trade: Decimal = Decimal("0")
    fee_bps: Decimal = Decimal("0")
    slippage_bps: Decimal = Decimal("5")

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "starting_cash", _as_decimal(self.starting_cash, "starting_cash")
        )
        object.__setattr__(
            self, "fee_per_trade", _as_decimal(self.fee_per_trade, "fee_per_trade")
        )
        object.__setattr__(self, "fee_bps", _as_decimal(self.fee_bps, "fee_bps"))
        object.__setattr__(
            self, "slippage_bps", _as_decimal(self.slippage_bps, "slippage_bps")
        )
        if self.starting_cash < 0:
            raise ValueError("starting_cash must be >= 0")
        if self.fee_per_trade < 0:
            raise ValueError("fee_per_trade must be >= 0")
        if self.fee_bps < 0:
            raise ValueError("fee_bps must be >= 0")
        if self.slippage_bps < 0:
            raise ValueError("slippage_bps must be >= 0")
