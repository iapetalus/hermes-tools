"""Bridge from MarketData to the ledger's PriceProvider protocol."""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from ledger import PriceUnavailable

from .service import MarketData

logger = logging.getLogger(__name__)


class LedgerPriceAdapter:
    """A `PriceProvider` whose prices come from live quotes or history."""

    def __init__(self, market_data: MarketData, mode: str) -> None:
        if mode not in ("live", "historical"):
            raise ValueError(f"mode must be 'live' or 'historical', not {mode!r}")
        self.market_data = market_data
        self.mode = mode

    def get_price(self, symbol: str, as_of: datetime) -> Decimal:
        try:
            if self.mode == "live":
                price = self.market_data.get_quote(symbol, as_of).price
            else:
                price = self.market_data.get_price_historical(symbol, as_of)
        except Exception as exc:  # every failure is "no price" to the ledger
            logger.warning(
                "no %s price for %s at %s; reporting unavailable",
                self.mode,
                symbol,
                as_of,
                exc_info=True,
            )
            raise PriceUnavailable(symbol, as_of) from exc

        if not isinstance(price, Decimal):
            logger.warning(
                "non-Decimal %s price for %s at %s; reporting unavailable",
                self.mode,
                symbol,
                as_of,
            )
            raise PriceUnavailable(symbol, as_of)
        return price
