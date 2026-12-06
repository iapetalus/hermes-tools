All ai-generated btw, so it is just slop that may work? Idk, tryna have fun rn, got bored.
# Paper-trading ledger

A single-account, simulated ($100,000 by default) paper-trading ledger backed by
SQLite. An agent talks to it only through the methods below, so every change to
cash or positions is recorded as an order/fill and verified by invariants.

Requires Python 3.11+, with `pytest` for the tests. The core packages use only
the standard library; the optional Hermes adapter requires the official `mcp`
SDK.

## Quick start

```bash
git clone <YOUR_REPOSITORY_URL> swingbot
cd swingbot
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp settings.example.toml settings.toml
cp risk_config.example.toml risk_config.toml
# Review every value in both live files before using the account.
.venv/bin/python -m pytest -q
.venv/bin/python -m agent_tools.monitor --settings settings.toml --force
.venv/bin/python scripts/mcp_smoke.py --settings settings.toml
.venv/bin/python scripts/status.py --settings settings.toml
```

`settings.toml`, `risk_config.toml`, `data/` and runtime logs are local-only.
If `settings.toml` is missing, startup writes instructions to stderr and exits;
it is never created automatically. `RiskGuard` still writes a default
`risk_config.toml` only when that file does not exist.

## Usage

```python
from datetime import datetime, timezone
from decimal import Decimal

from ledger import FakePriceProvider, Ledger, LedgerConfig

as_of = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)

prices = FakePriceProvider({"AAPL": "100", "BTC-USD": "40000"})
ledger = Ledger(
    "paper.db",                      # or ":memory:"
    prices,
    LedgerConfig(
        starting_cash=Decimal("100000"),
        fee_per_trade=Decimal("0"),
        fee_bps=Decimal("0"),
        slippage_bps=Decimal("5"),
    ),
)

# Market buy: fills immediately at price * (1 + slippage).
print(ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=as_of))
# {'order_id': 1, 'status': 'FILLED', 'reject_reason': None,
#  'fill': {'id': 1, 'order_id': 1, 'symbol': 'AAPL', 'side': 'BUY',
#           'qty': Decimal('10'), 'price': Decimal('100.05'),
#           'fee': Decimal('0'), 'created_at': '2026-01-02T15:30:00+00:00'}}

# Limit buy that is not marketable yet: rests as OPEN, no cash reserved.
rested = ledger.place_order(
    "AAPL", "BUY", Decimal("5"), "LIMIT", limit_price=Decimal("95"), as_of=as_of
)
# {'order_id': 2, 'status': 'OPEN', 'reject_reason': None}

prices.set_price("AAPL", "94")
ledger.process_open_orders(as_of)      # fills the resting order at 94.047

print(ledger.get_portfolio(as_of))
# {'cash': Decimal('...'), 'positions': [{'symbol': 'AAPL', 'qty': Decimal('15'),
#  'avg_cost': ..., 'last_price': Decimal('94'), 'market_value': ...,
#  'unrealized_pnl': ...}], 'total_equity': ..., 'starting_cash': Decimal('100000'),
#  'total_return_pct': ...}

# Fractional quantities are fine (crypto-ready).
ledger.place_order("BTC-USD", "BUY", Decimal("0.00125"), "MARKET", as_of=as_of)

print(ledger.get_orders(status="FILLED"))
print(ledger.get_trade_history(symbol="AAPL"))
print(ledger.cancel_order(rested["order_id"], as_of))   # refused unless still OPEN
print(ledger.check_invariants())                        # [] means healthy
```

## API

| Method | Notes |
| --- | --- |
| `get_portfolio(as_of)` | Cash, per-position marks and unrealized P&L, equity, return %. |
| `place_order(symbol, side, qty, order_type, limit_price=None, journal_entry_id=None, *, as_of)` | Returns `{order_id, status, reject_reason, fill?}`. `as_of` is a required keyword argument. Rejections never raise. |
| `get_orders(status=None)` | All orders, or filtered by `FILLED` / `OPEN` / `CANCELLED` / `REJECTED`. |
| `cancel_order(order_id, as_of)` | Only `OPEN` orders can be cancelled. |
| `get_trade_history(symbol=None, since=None)` | Fills, oldest first. |
| `process_open_orders(as_of)` | Re-marks every `OPEN` limit order and fills those that qualify. |
| `check_invariants()` | List of violation strings; empty means healthy. |

Order semantics:

- `MARKET` fills at the current price adjusted for slippage (BUY `price * (1 + slip)`,
  SELL `price * (1 - slip)`).
- `LIMIT BUY` fills when market price <= limit; `LIMIT SELL` when market >= limit.
  The fill uses the better of limit and market, then slippage, but is never worse
  than the limit. Unmarketable limits rest as `OPEN`.
- Fees are `fee_per_trade + fee_bps` of notional; on a BUY cash goes down by
  `qty * price + fee`, on a SELL it goes up by `qty * price - fee`.
- Open limit orders do not reserve cash; affordability is re-checked at fill time
  and the order is `REJECTED` with `INSUFFICIENT_CASH` / `INSUFFICIENT_POSITION`
  if it no longer qualifies.

Rejection reasons: `INVALID_QTY`, `INVALID_SIDE`, `INVALID_TYPE`,
`MISSING_LIMIT_PRICE`, `INVALID_LIMIT_PRICE`, `INSUFFICIENT_CASH`,
`INSUFFICIENT_POSITION`, `PRICE_UNAVAILABLE`. Every attempted order, including
rejected ones, is stored in `orders`. (A limit price that is missing or `<= 0`
is reported as `MISSING_LIMIT_PRICE`; a limit with more than 8 decimal places as
`INVALID_LIMIT_PRICE`.)

Only programmer errors raise: passing floats or non-finite values for
money/quantity, a non-`datetime` `as_of`, an empty symbol, calling a method that
needs prices without a provider, or an `as_of` earlier than the latest recorded
order/fill timestamp.

## Storage and precision

- All money/quantities are `Decimal`, stored as TEXT. Floats are rejected.
- Arithmetic runs at 50 significant digits. Fill prices and fees are quantized to
  8 decimal places, rounding against the trader (BUY prices up, SELL prices down)
  and then clamped to the limit, so a fill never violates its limit; cash and
  quantities are stored exactly, so `check_invariants()` can reconcile cash to
  the last digit.
- Each mutation is one `BEGIN IMMEDIATE ... COMMIT`; any exception rolls the whole
  change back.

## Tests

```bash
python -m pytest -q
```

`tests/test_ledger.py` covers buying/selling, rejection reasons, fees and
slippage, resting and filling limit orders, cancellation, fractional quantities,
rollback on failure, 500 randomized operations under invariant checks, and
corruption detection.

## Market data

`marketdata/` gives the ledger real prices and the agent price history. It owns
its own SQLite cache file and every value it returns is a `Decimal`.

```python
from datetime import datetime, timezone
from decimal import Decimal

from ledger import Ledger
from marketdata import Cache, LedgerPriceAdapter, MarketData, YFinanceSource

as_of = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
cache = Cache("marketdata.db")
market = MarketData(YFinanceSource(), cache)
ledger = Ledger("paper.db", LedgerPriceAdapter(market, "live"))

ledger.place_order("AAPL", "BUY", Decimal("10"), "MARKET", as_of=as_of)

market.get_quote("AAPL", as_of)                  # latest quote, Decimal price
market.get_bars("AAPL", "1d", start, as_of, as_of)  # complete bars only
market.get_price_historical("AAPL", as_of)       # last complete close
LedgerPriceAdapter(market, "historical")         # backtest fills
```

- `get_bars` returns only bars that ended by `as_of` (and by now), clipped to
  the requested window, newest `max_bars_returned` kept. The cache tracks
  covered ranges rather than individual bars, so weekends and ranges that
  legitimately have no bars are never refetched.
- Coverage is recorded only for settled history: a fetched range is marked
  covered up to `now - coverage_settle_delay` (6 hours by default), so a
  just-completed range that a provider may still fill in is refetched until it
  settles. Bars themselves are cached as soon as they end.
- An empty source result (`[]`) is normal; `PriceUnavailable` means a source
  failure or a window that produced no bars. `Bar.adj_close` is optional and
  currently always `None`.
- Quotes are served from cache for `quote_cache_ttl`; anything older than 4 days
  (equities) or 15 minutes (`-USD` crypto) raises `PriceUnavailable`.
- `YFinanceSource` retries with exponential backoff, then raises `SourceError`;
  the adapter turns every failure into the ledger's `PriceUnavailable`.
- `FakeDataSource` keeps the tests offline. The live smoke test is
  `@pytest.mark.network` and skipped by default: run `python -m pytest -m network`.

## Trade journal

`journal/` records *why* a trade was taken in its own `journal.db` (never the
ledger's file). Entries are append-only: there is no update or delete API, so a
correction is a new entry. Every write takes a timezone-aware `as_of`, and an
`as_of` earlier than the latest stored entry or link raises `ValueError`.

```python
from datetime import datetime, timezone
from decimal import Decimal

from journal import Journal, review_closed_trades

as_of = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
journal = Journal("journal.db")

result = journal.write_entry(
    "thesis",
    "AI capex cycle",
    "Buying the memory supplier on datacenter demand.",
    symbol="MU",
    tags=["ai", "semis"],
    confidence_pct=65,
    invalidation="Hyperscaler capex guidance is cut",
    horizon_days=90,
    target_price=Decimal("150"),
    stop_price=Decimal("95"),
    as_of=as_of,
)
# {'ok': True, 'entry_id': 1}

journal.link_order(result["entry_id"], order_id=1, as_of=as_of)
journal.check_entry_for_order(1, "MU", "BUY")   # None = acceptable support

journal.search("capex", symbol="MU", tag="ai")  # newest first, body previews
journal.entries_for_order(1)                     # entries linked to an order

trades = review_closed_trades(ledger, journal)   # closed trades + journal context
```

Entry kinds and their required fields: `thesis` (symbol, title, body,
`confidence_pct` 1-99, `invalidation`, `horizon_days` >= 1; optional target/stop
prices), `exit` (symbol, title, body), `review` and `note` (title, body).
Titles are limited to 120 characters, bodies to 4000, and tags to 8 lowercase
`[a-z0-9_-]{1,32}` values. Agent content problems come back as
`{"ok": False, "reason": "..."}`; wrong Python types, floats for money and
naive datetimes raise.

`review_closed_trades` replays fills with average-cost accounting (fees
included) and returns one record per position that went from zero back to
exactly zero, newest close first, with `realized_pnl`, `return_pct`, holding
period, and the linked thesis/exit summaries. Open positions and the ledger
itself are never modified.

Order links are owned by the journal's `entry_orders` table; the review never
reads the ledger's `orders.journal_entry_id` column, so the two stay decoupled.
The connection sets `busy_timeout = 5000` and, for file-backed databases, WAL
journaling; schema creation is idempotent, so an existing `journal.db` can be
closed and reopened with its entries, tags and links intact.

## Risk guard

`risk/` sits between the agent and the ledger. Every proposed order is checked
against `risk_config.toml`; only a human should edit that file. The guard owns
its own `risk.db` (WAL, `busy_timeout = 5000`) for equity snapshots, stops and
an audit row for every check. It never writes to the ledger or journal except
through `guarded_place_order`, `sync_stops` and `execute_stops`.

```python
from datetime import datetime, timezone
from decimal import Decimal

from risk import RiskGuard

as_of = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
guard = RiskGuard("risk_config.toml", ledger, prices, "risk.db", journal)

guard.record_equity_snapshot(as_of=as_of)   # first value per trading day wins
check = guard.check_order(
    "AAPL", "BUY", Decimal("10"),
    stop_price=Decimal("90"), journal_entry_id=1, as_of=as_of,
)
# {'allowed': False, 'violations': [{'rule': ..., 'message': ...,
#   'limit': ..., 'actual': ...}], 'config_fingerprint': '...'}

placed = guard.guarded_place_order(
    "AAPL", "BUY", Decimal("10"),
    stop_price=Decimal("90"), journal_entry_id=1, as_of=as_of,
)
# Risk refusal: {'status': 'REJECTED_BY_RISK', 'violations': [...], ...}
# Otherwise the ledger result plus allowed/violations/fingerprint/warnings.

guard.sync_stops(as_of=as_of)               # pending -> active, drop dead ones
guard.check_stops(as_of=as_of)              # hits and unprotected positions
guard.execute_stops(as_of=as_of)            # sells hits, journals the exit
guard.set_stop("AAPL", Decimal("92"), as_of=as_of)     # first stop for a held position
guard.raise_stop("AAPL", Decimal("95"), as_of=as_of)   # up only
```

Checks report every violation at once. BUY rules are position value, total
invested value, open-position count, new BUYs per trading day, stop presence /
validity / not-below-price / not-lowered, entry-to-stop loss, and the daily
circuit breaker. Resting LIMIT BUYs count as committed exposure: their quantity
and notional are included in the position, invested and open-position limits,
and the loss rule covers the whole position the stop protects. MARKET reference
prices are marked up by the ledger's `slippage_bps`, so sizing is worst-case.
SELLs only need the journal check, so risk-reducing exits are allowed,
including while the breaker is tripped; if journaling is required but no
journal is configured, both sides get `JOURNAL_UNAVAILABLE`. Percentages are
fractions (`0.20` = 20%), boundaries are inclusive, and a non-positive or
non-finite quantity is reported as `INVALID_QTY`.

Fail safe: an unavailable price, non-positive equity, or missing stop rejects
the BUY rather than letting it through. The guard refuses to start if the
ledger's `slippage_bps` is missing, non-numeric, non-finite or negative. An
unavailable valuation is never treated as "no positions": stop sync leaves
active stops intact and reports `PORTFOLIO_UNAVAILABLE`, while
`check_stops`/`execute_stops` raise `PortfolioUnavailable`. Limits, stops and
equity are exact `Decimal`s, and `as_of` is always injected. Every known key
must be present in the file; missing keys are named in the `ConfigError`. An
invalid edit to the file keeps the previous valid rules, logs an error, and adds
`config_error` to results; the guard never silently loosens a limit.
`python -m risk.show_config [path]` prints the effective rules and their
fingerprint.

`set_stop` attaches a first stop to a held position that has none; it does not
raise an existing stop (use `raise_stop`) or apply the entry-loss budget, since
it adds protection without a new entry. `check_stops` and `execute_stops` call
`sync_stops` first, so a pending stop becomes active as soon as its LIMIT order
fills. Limitation: stops are evaluated against the latest price at check time,
not intraday lows, and `execute_stops` sells at market with the ledger's
configured slippage.

## Agent tool layer

`agent_tools/` is the only surface the AI agent can touch. It wraps the four
packages in an explicit, JSON-friendly toolbox and owns the clock. The agent
cannot pass `as_of`, edit risk rules, reach a store or file path, or call
`Ledger.place_order` directly.

```python
from datetime import datetime, timezone

from agent_tools import Harness

harness = Harness("settings.toml")
session = harness.start_session()

wakeup = harness.run_wakeup(session)
# {'steps': {'record_equity_snapshot': {'ok': True, ...}, ...},
#  'briefing': {'portfolio': ..., 'unprotected_positions': [...], ...}}

harness.registry.call("get_quote", {"symbol": "AAPL"})
harness.registry.call(
    "write_journal_entry",
    {
        "kind": "thesis",
        "title": "AI capex cycle",
        "body": "Buying the memory supplier on datacenter demand.",
        "symbol": "MU",
        "confidence_pct": 65,
        "invalidation": "Hyperscaler capex guidance is cut",
        "horizon_days": 90,
    },
)
harness.close()
````settings.toml` is human-edited and strict: unknown or missing sections/keys,
wrong types, bad symbols and non-positive budgets are all `ConfigError`.
Copy `settings.example.toml` and review it; startup never creates
`settings.toml`. `write_default_settings(path)` remains an explicit helper for
tests and scripts. Relative database, risk-config and audit paths are resolved
against the settings file's directory.
 The `[session]` section controls the tool
budget and the MCP idle timeout; `[monitor]` holds the timezone, regular-session
hours, weekend flag, hand-maintained holiday dates and optional early-close
dates.

The 15 allowlisted tools are `get_briefing`, `get_portfolio`, `get_quote`,
`get_price_history`, `get_open_orders`, `get_trade_history`,
`get_risk_status`, `search_journal`, `get_journal_entry`,
`review_closed_trades`, `write_journal_entry`, `place_order`, `cancel_order`,
`set_stop` and `raise_stop`. Every call validates its arguments against the
tool's JSON schema (including `additionalProperties: false`), returns a
JSON-serializable dict, and is capped at 20,000 characters. List tools enforce
hard item limits and report `truncated`. Money/quantity arguments accept JSON
numbers or strings, convert through `Decimal(str(x))`, and reject bool, NaN,
infinity and magnitudes over 1e12; all Decimals in results are strings. Every
call, including a refused one, appends a row to the SQLite audit table with its
session, tool, truncated arguments, outcome and duration. After
`max_tool_calls_per_session` calls, the session returns
`TOOL_BUDGET_EXHAUSTED` until `start_session()` resets it.

`Harness.run_wakeup(session_id)` isolates each step: record the equity
snapshot, process open orders, sync stops, then execute stops when
`auto_execute_stops` is enabled. `PortfolioUnavailable` is recorded rather than
raised. It returns per-step results plus a briefing with the portfolio,
unprotected positions, stops executed during the wake-up, open orders, today's
BUY count versus the limit, circuit-breaker numbers, effective limits, market
status, the latest monitor wake-up summary, the last-7-day journal count and
warnings. `get_briefing` returns the same live summary without running any
wake-up steps. BUY orders first pass the configured universe rules: an optional
allowlist, the crypto flag, the live minimum price and the 20-day average dollar
volume from complete daily bars. Missing universe data is refused with
`UNIVERSE_DATA_UNAVAILABLE`; SELLs are never blocked by universe rules. Orders
then call `RiskGuard.guarded_place_order`. A risk rejection is still `ok: true`
with `status: "REJECTED_BY_RISK"` and the violations list, so the agent can
correct its thesis or sizing.

`harness.market_status(now)` reports `OPEN`, `CLOSED_HOURS`, `WEEKEND` or
`HOLIDAY`, with the local time, effective `close_time` and next scheduled open.
The open interval is inclusive at the open and exclusive at the effective
close. `[monitor].early_closes` maps ISO dates to an earlier `HH:MM` close in
the monitor timezone; holidays are read from `[monitor].holidays` and take
precedence over an early close. `zoneinfo` handles daylight-saving transitions.

## Monitor

The monitor runs the same wake-up path as `Harness.run_wakeup`, without an
agent. It takes a non-blocking `monitor.lock` beside the audit database, skips
closed markets unless `--force` is passed, appends each run to `wakeup_log`, and
logs only to `<data dir>/monitor.log` and stderr:

```bash
python -m agent_tools.monitor --settings /ABSOLUTE/PATH/settings.toml
python -m agent_tools.monitor --settings /ABSOLUTE/PATH/settings.toml --force
```

A run exits 0 when every step succeeds or the market is closed, 1 when a step
failed or the harness crashed, and 2 when held positions cannot be monitored
because their live prices are unavailable or stale. Failed steps do not prevent
later steps from running. Stop-blindness produces
`STOP_UNMONITORED:<SYMBOL>` warnings in `wakeup_log` and in the latest
`get_briefing` output.

## Helper scripts

`scripts/status.py` prints a strictly read-only operator view of the account,
ledger invariants, recent audit calls and error counts, journal entries, monitor
wake-ups and risk decisions. Every SQLite database is opened with a
`file:...?mode=ro` URI, so it never creates or changes a database:

```bash
python scripts/status.py --settings /ABSOLUTE/PATH/settings.toml
python scripts/status.py --settings /ABSOLUTE/PATH/settings.toml --calls 50
```

`scripts/mcp_smoke.py` starts the stdio MCP server with the official `mcp`
client, initializes it, lists the tools, and calls `get_briefing`, `get_quote`
for AAPL and `get_risk_status`. It exits 0 only when all three calls succeed:

```bash
python scripts/mcp_smoke.py --settings /ABSOLUTE/PATH/settings.toml
```

## Two machines

The repository is cloned on the machine that runs Hermes, and that clone and
its `.venv` are the live installation. The live `settings.toml`,
`risk_config.toml`, and `data/` stay out of git so a pull can never replace the
real risk rules or account history. If you edit on another machine, move only
tracked files and the examples through git; copy live configuration and data
separately and deliberately.

Every path in Hermes's `~/.hermes/config.yaml` must be absolute for the machine
that runs Hermes, including the Python executable, `PYTHONPATH`, and the
settings file. Do not rely on the shell's current directory or `~` expansion in
that file.

## Connecting Hermes

Install the optional official MCP SDK in the same environment:

```bash
/ABSOLUTE/PATH/TO/.venv/bin/pip install "mcp==2.3.0"
```

Add the server to Hermes `config.yaml`, replacing the example paths with
absolute paths for the environment and project:

```yaml
mcp_servers:
  swingbot:
    command: "/ABSOLUTE/PATH/TO/.venv/bin/python"
    args: ["-m", "agent_tools.mcp_server", "--settings", "/ABSOLUTE/PATH/settings.toml"]
    env:
      PYTHONPATH: "/ABSOLUTE/PATH/TO/PROJECT"
    timeout: 120
    tools:
      include: [get_briefing, get_portfolio, get_quote, get_price_history, get_open_orders, get_trade_history, get_risk_status, search_journal, get_journal_entry, review_closed_trades, write_journal_entry, place_order, cancel_order, set_stop, raise_stop]
      resources: false
      prompts: false
```

Ask Hermes to list its tools; you should see names like
`mcp_swingbot_get_briefing`. The server exposes only the registry allowlist,
starts a fresh session after more than
`[session].idle_minutes_for_new_session` without an MCP call, and closes the
harness when stdio shuts down. stdout is reserved for the protocol; diagnostic
logs go to `<data dir>/mcp_server.log` and stderr.

Run Hermes with its terminal, file and code-execution tools disabled for this
agent. Enable only the MCP tools above: Hermes itself must not gain direct file
or shell access to the project.

Run the monitor every 15 minutes on weekdays with cron (the monitor also skips
market holidays and closed hours):

```cron
*/15 * * * 1-5 cd /ABSOLUTE/PATH/TO/PROJECT && PYTHONPATH=/ABSOLUTE/PATH/TO/PROJECT /ABSOLUTE/PATH/TO/.venv/bin/python -m agent_tools.monitor --settings /ABSOLUTE/PATH/settings.toml >> /ABSOLUTE/PATH/TO/PROJECT/data/monitor.stderr.log 2>&1
```
