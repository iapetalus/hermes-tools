# Project notes

An agent-facing paper-trading system: ledger, market data, an immutable trade
journal, and a human-owned risk guard. Python 3.11+ and the standard library
(`sqlite3`, `tomllib`, `zoneinfo`), with the optional official `mcp` SDK for the
Hermes adapter and `pytest` for tests. No network access in the default test
run.

## Repository layout

```text
.
├── agent_tools/              harness, CLI monitor, MCP server, toolbox
├── ledger/                   simulated single-account broker
├── marketdata/               cached point-in-time market data
├── journal/                  append-only trade journal
├── risk/                     risk rules, stops and circuit breaker
├── scripts/                  live_check.py, mcp_smoke.py, status.py
├── tests/                    offline test suite
├── docs/TRIAL_RUN.md         supervised trial checklist
├── settings.example.toml     commit-ready settings template
├── risk_config.example.toml  default risk rules template
├── requirements.txt          pinned runtime dependencies
├── requirements-dev.txt      runtime dependencies plus pinned pytest
├── pytest.ini                test markers
├── README.md                 package documentation and setup
├── PROJECT_NOTES.md          implementation notes
└── system-prompt.txt         agent instructions for Hermes context
```

`settings.toml`, `risk_config.toml`, `data/`, databases, logs, monitor locks,
virtual environments and caches are local-only and ignored by git. Copy the two
example files to create a live installation; startup never creates
`settings.toml`. `RiskGuard` keeps its existing behavior of writing
`risk_config.toml` from validated defaults only when that file is absent.

## Packages

### `ledger/`
Single-account simulated broker backed by SQLite. All cash, prices, quantities
and fees are `Decimal`, stored as TEXT; mutations happen in one
`BEGIN IMMEDIATE` transaction. Public API: `Ledger(db_path, price_provider,
config)`, `LedgerConfig`, `PriceProvider`, `PriceUnavailable`,
`FakePriceProvider`. Methods: `place_order`, `get_portfolio`, `get_orders`,
`cancel_order`, `get_trade_history`, `process_open_orders`, `check_invariants`,
`close`. Orders are MARKET or LIMIT; rejections return data (`REJECTED` plus a
reason), never raise.

### `marketdata/`
Cached, point-in-time-safe prices. `MarketData(source, cache, config)` exposes
`get_quote`, `get_bars`, `get_price_historical`; `Cache` owns its SQLite file
and coverage ranges; `YFinanceSource` is the live source and `FakeDataSource`
keeps tests offline; `LedgerPriceAdapter` turns market data into a ledger
`PriceProvider`. Values are `Decimal`; stale quotes raise `PriceUnavailable`.

### `journal/`
Append-only trade journal in its own SQLite file (no update/delete API). Public
API: `Journal(db_path)`, `review_closed_trades(ledger, journal, symbol=None)`.
Methods: `write_entry` (`thesis`, `exit`, `review`, `note`),
`link_order`, `get_entry`, `search`, `entries_for_order`,
`check_entry_for_order`. Agent content problems return `{"ok": False,
"reason": ...}`; wrong Python types raise. `review_closed_trades` replays fills
with average-cost accounting and pairs closed round trips with journal entries.

### `risk/`
Pre-trade rules engine and mandatory stops. Public API: `RiskConfig`,
`ConfigError`, `PortfolioUnavailable`, `load_config`, `write_default_config`,
`RiskGuard`, `RiskStore`. `RiskGuard(config_path, ledger, price_provider,
store_path, journal=None)`: `check_order`, `guarded_place_order`,
`record_equity_snapshot`, `sync_stops`, `set_stop`, `raise_stop`, `check_stops`,
`execute_stops`, `trading_day`, `close`. `PortfolioUnavailable` is raised when
a portfolio cannot be valued. Re-reads `risk_config.toml` when its mtime
changes; an invalid edit keeps the last valid rules and reports `config_error`.
`python -m risk.show_config [path]` prints the effective rules and fingerprint.

### `agent_tools/`
The only surface the AI agent can touch. `Harness(settings_path, source=None,
clock=None)` wires the four packages together, owns the clock and builds
`Toolbox`. Public harness API: `registry`, `start_session`, `run_wakeup`,
`briefing`, `market_status`, `close`; `settings.toml` must already exist and is strict like
`risk_config.toml`; a missing file prints the example-copy instruction to
stderr and fails. The toolbox exposes read tools, guarded write tools,
OpenAI/MCP schema forms, per-session call budgets, JSON-schema argument
validation, Decimal-safe output, and a SQLite audit row for every call.
`run_wakeup` records equity, processes resting orders, syncs and optionally
executes stops, then returns a briefing. `market_status` applies the
`[monitor]` timezone, hours, weekend flag and holiday list. `get_briefing`
returns the live read-only briefing, including the newest monitor row. Orders
only use `RiskGuard.guarded_place_order`.

`python -m agent_tools.monitor` runs the same wake-up without an agent, guarded
by `<data dir>/monitor.lock`; it records `monitor`/`skipped` rows in the audit
database's `wakeup_log` table. `agent_tools.mcp_server` is the optional stdio
MCP adapter; it imports `mcp` lazily, exposes only the registry allowlist and
resets the tool budget after the configured idle gap. Both CLIs log to files
and stderr, never stdout.

## Conventions

- Money, quantities, prices, ratios and fees are `Decimal`; never float.
  Floats at a data boundary are converted with `Decimal(str(x))` (config, market
  data) or rejected (ledger, journal, risk order arguments).
- Every time-dependent API takes a keyword-only `as_of` (UTC); code never calls
  `now()` except actual data-source adapters and the live smoke script.
- Rejections are data, not exceptions. Only programmer errors (wrong types,
  floats for money, bad sides/symbols) raise.
- Percentages in `risk_config.toml` are fractions: `0.20` means 20%.
- Symbols are stripped and upper-cased at package boundaries.
- SQLite connections set `busy_timeout = 5000` and WAL for file-backed stores;
  schema creation is idempotent.
- The journal is append-only. The agent cannot change risk rules: only a human
  edits `risk_config.toml`.
- Security: the agent's tools must call `RiskGuard.guarded_place_order` only,
  never `Ledger.place_order` directly. Direct ledger access bypasses every risk
  rule.
- Journal writes/links and ledger writes require non-decreasing `as_of`;
  rewriting history raises `ValueError`.

## Fresh clone setup

```bash
git clone <YOUR_REPOSITORY_URL> swingbot
cd swingbot
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp settings.example.toml settings.toml
cp risk_config.example.toml risk_config.toml
# Review every value in both live files before starting.
```

The examples contain the current defaults, including the 2026 holidays and
early closes. Keep the live files and `data/` out of git. On the machine that
runs Hermes, use absolute paths in its `config.yaml` and point them at this
clone's `.venv/bin/python` and `settings.toml`.

## Running

```bash
.venv/bin/python -m pytest -q                  # default suite, no network
.venv/bin/python -m pytest -q -m network       # live provider tests (skipped by default)
.venv/bin/python scripts/live_check.py         # market-data smoke check, temp cache
.venv/bin/python -m risk.show_config risk_config.toml
.venv/bin/python -m agent_tools.monitor --settings settings.toml --force
.venv/bin/python scripts/mcp_smoke.py --settings settings.toml
.venv/bin/python scripts/status.py --settings settings.toml
.venv/bin/python -m agent_tools.mcp_server --settings settings.toml
```

Test layout: `tests/test_ledger.py`, `tests/test_marketdata.py`,
`tests/test_journal.py`, `tests/test_risk.py`, `tests/test_agent_tools.py`;
`tests/conftest.py` puts the project root on `sys.path`.

## Build order and status

1. `ledger` — done: orders, fills, fees/slippage, invariants, randomized tests.
2. `marketdata` — done: cache/coverage, quotes, bars, historical prices,
   live-source adapter, offline fake.
3. `journal` — done: validated append-only entries, order links, search,
   closed-trade review.
4. `risk` — done: config validation and fingerprint, SQLite risk store,
   all listed pre-trade rules, pending/active stops, daily circuit breaker,
   guarded placement, stop execution, property test.
5. `agent_tools` — done: explicit tool allowlist, strict settings, harness
   wake-up, BUY universe checks, market status, read-only briefing, budget,
   audit and fakes-based tests.
6. Hermes adapter + monitor — this task: optional stdio MCP server, idle-session
   reset, file-locked monitor, skip rows and `wakeup_log`.
7. `screener`/`indicators` — planned.

Known limitation: stops are checked against the latest price at call time, not
intraday lows; automatic exits fill at market with ledger slippage.
