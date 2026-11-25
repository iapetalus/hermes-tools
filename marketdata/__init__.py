"""Market-data layer: sources, SQLite caching and point-in-time-safe access."""

from .adapter import LedgerPriceAdapter
from .cache import Cache
from .models import Bar, MarketDataConfig, Quote, asset_class, normalize_symbol
from .service import MarketData
from .source import DataSource, FakeDataSource, SourceError
from .yf_source import YFinanceSource

__all__ = [
    "Bar",
    "Cache",
    "DataSource",
    "FakeDataSource",
    "LedgerPriceAdapter",
    "MarketData",
    "MarketDataConfig",
    "Quote",
    "SourceError",
    "YFinanceSource",
    "asset_class",
    "normalize_symbol",
]
