"""Price provider interface used by the ledger.

The ledger never fetches prices itself; callers inject a provider.  The only
implementation shipped here is `FakePriceProvider`, used by tests and demos.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable


class PriceUnavailable(Exception):
    """Raised by a provider when it has no price for a symbol at a time."""

    def __init__(self, symbol: str, as_of: datetime | None = None) -> None:
        self.symbol = symbol
        self.as_of = as_of
        super().__init__(f"no price for {symbol!r} at {as_of.isoformat() if as_of else 'unknown'}")


@runtime_checkable
class PriceProvider(Protocol):
    def get_price(self, symbol: str, as_of: datetime) -> Decimal:
        """Return the price of `symbol` as of `as_of`, or raise PriceUnavailable."""
        ...


class FakePriceProvider:
    """In-memory provider for tests and examples."""

    def __init__(self, prices: dict[str, Decimal | int | str] | None = None) -> None:
        self._prices: dict[str, Decimal] = {
            symbol: Decimal(str(price)) for symbol, price in (prices or {}).items()
        }

    def set_price(self, symbol: str, price: Decimal | int | str) -> None:
        self._prices[symbol] = Decimal(str(price))

    def get_price(self, symbol: str, as_of: datetime) -> Decimal:
        try:
            return self._prices[symbol]
        except KeyError:
            raise PriceUnavailable(symbol, as_of) from None
