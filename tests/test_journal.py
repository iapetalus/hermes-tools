"""Tests for the trade journal and the closed-trade review."""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

import journal.journal as journal_module
from journal import Journal, review_closed_trades
from ledger import FakePriceProvider, Ledger, LedgerConfig

NOW = datetime(2026, 1, 2, 15, 30, tzinfo=timezone.utc)
T0 = datetime(2026, 3, 2, 14, 0, tzinfo=timezone.utc)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def write(journal: Journal, kind: str = "note", *, title="Title", body="Body", as_of=NOW, **kwargs):
    return journal.write_entry(kind, title, body, as_of=as_of, **kwargs)


def thesis(journal: Journal, *, symbol="AAPL", title="Thesis", as_of=NOW, **kwargs):
    fields = {
        "symbol": symbol,
        "confidence_pct": 60,
        "invalidation": "Guidance cut",
        "horizon_days": 30,
    }
    fields.update(kwargs)
    return journal.write_entry("thesis", title, "Body", as_of=as_of, **fields)


def empty_journal() -> Journal:
    return Journal(":memory:")


@pytest.fixture
def journal(tmp_path):
    store = Journal(str(tmp_path / "journal.db"))
    yield store
    store.close()


@pytest.fixture
def book(tmp_path):
    def make(prices=None, *, slippage="0", fee_per_trade="0", fee_bps="0"):
        provider = FakePriceProvider(prices or {"AAPL": "100"})
        ledger = Ledger(
            str(tmp_path / "paper.db"),
            provider,
            LedgerConfig(
                slippage_bps=Decimal(slippage),
                fee_per_trade=Decimal(fee_per_trade),
                fee_bps=Decimal(fee_bps),
            ),
        )
        return ledger, provider

    return make


def order(
    ledger: Ledger,
    prices: FakePriceProvider,
    symbol: str,
    side: str,
    qty: str,
    price: str,
    minute: int,
    journal_entry_id: int | None = None,
) -> int:
    prices.set_price(symbol, price)
    result = ledger.place_order(
        symbol,
        side,
        Decimal(qty),
        "MARKET",
        journal_entry_id=journal_entry_id,
        as_of=at(minute),
    )
    assert result["status"] == "FILLED"
    return result["order_id"]


def assert_identity(trade):
    """Realized PnL is always exactly proceeds minus buy cost."""
    assert trade["realized_pnl"] == trade["total_proceeds"] - trade["total_buy_cost"]


# ---------------------------------------------------------------------------
# writing entries
# ---------------------------------------------------------------------------
def test_each_kind_can_be_written(journal):
    result = thesis(
        journal,
        tags=["ai", "growth"],
        target_price=Decimal("150"),
        stop_price="90",
    )
    assert result["ok"] is True
    entry = journal.get_entry(result["entry_id"])
    assert entry["kind"] == "thesis"
    assert entry["symbol"] == "AAPL"
    assert entry["title"] == "Thesis"
    assert entry["tags"] == ["ai", "growth"]
    assert entry["confidence_pct"] == 60
    assert entry["invalidation"] == "Guidance cut"
    assert entry["horizon_days"] == 30
    assert entry["target_price"] == Decimal("150")
    assert entry["stop_price"] == Decimal("90")
    assert isinstance(entry["target_price"], Decimal)

    exit_result = journal.write_entry("exit", "Exit", "Sold", symbol=" aapl ", as_of=NOW)
    assert exit_result["ok"] is True
    assert journal.get_entry(exit_result["entry_id"])["symbol"] == "AAPL"

    review = write(journal, "review", title="Lesson", body="Wait for confirmation")
    assert review["ok"] is True
    assert journal.get_entry(review["entry_id"])["symbol"] is None

    note = write(journal, title="Rates", body="Yields rising")
    assert note["ok"] is True
    assert journal.get_entry(note["entry_id"])["kind"] == "note"


def test_unknown_kind_is_rejected(journal):
    assert write(journal, "trade") == {"ok": False, "reason": "INVALID_KIND"}


@pytest.mark.parametrize(
    "missing",
    ["symbol", "title", "body", "confidence_pct", "invalidation", "horizon_days"],
)
def test_thesis_missing_fields(journal, missing):
    values = {
        "symbol": "AAPL",
        "title": "T",
        "body": "B",
        "confidence_pct": 60,
        "invalidation": "I",
        "horizon_days": 30,
    }
    values.pop(missing)
    title = values.pop("title", None)
    body = values.pop("body", None)

    result = journal.write_entry("thesis", title, body, as_of=NOW, **values)

    assert result == {"ok": False, "reason": f"MISSING_FIELD:{missing}"}


def test_exit_review_and_note_missing_fields(journal):
    assert journal.write_entry("exit", "T", "B", as_of=NOW) == {
        "ok": False,
        "reason": "MISSING_FIELD:symbol",
    }
    assert journal.write_entry("review", None, "B", as_of=NOW) == {
        "ok": False,
        "reason": "MISSING_FIELD:title",
    }
    assert journal.write_entry("note", "T", None, as_of=NOW) == {
        "ok": False,
        "reason": "MISSING_FIELD:body",
    }


def test_field_formats_and_limits(journal):
    assert write(journal, title="x" * 121)["reason"] == "TOO_LONG:title"
    assert write(journal, body="x" * 4001)["reason"] == "TOO_LONG:body"
    assert write(journal, title="   ")["reason"] == "INVALID_FIELD:title"
    assert write(journal, body="")["reason"] == "INVALID_FIELD:body"
    assert write(journal, kind="exit", symbol="   ")["reason"] == "INVALID_FIELD:symbol"

    assert thesis(journal, confidence_pct=0)["reason"] == "INVALID_FIELD:confidence_pct"
    assert thesis(journal, confidence_pct=100)["reason"] == "INVALID_FIELD:confidence_pct"
    assert thesis(journal, horizon_days=0)["reason"] == "INVALID_FIELD:horizon_days"
    assert thesis(journal, invalidation="")["reason"] == "INVALID_FIELD:invalidation"


def test_wrong_types_are_programmer_errors(journal):
    with pytest.raises(TypeError):
        thesis(journal, confidence_pct=60.0)
    with pytest.raises(TypeError):
        thesis(journal, confidence_pct=True)
    with pytest.raises(TypeError):
        thesis(journal, horizon_days="30")
    with pytest.raises(TypeError):
        write(journal, title=123)
    with pytest.raises(TypeError):
        write(journal, symbol=123)
    with pytest.raises(TypeError):
        write(journal, tags="ai")
    with pytest.raises(TypeError):
        write(journal, tags=["ai", 7])
    with pytest.raises(TypeError):
        write(journal, target_price=1.5)
    with pytest.raises(TypeError):
        write(journal, parent_id="1")


def test_money_must_be_positive_and_finite(journal):
    assert write(journal, target_price=0)["reason"] == "INVALID_FIELD:target_price"
    assert write(journal, stop_price="-5")["reason"] == "INVALID_FIELD:stop_price"
    assert write(journal, target_price="abc")["reason"] == "INVALID_FIELD:target_price"
    with pytest.raises(ValueError):
        write(journal, target_price=Decimal("NaN"))
    with pytest.raises(ValueError):
        write(journal, stop_price=Decimal("Infinity"))


def test_tags_are_validated(journal):
    assert write(journal, tags=["AI"])["reason"] == "INVALID_FIELD:tags"
    assert write(journal, tags=["bad tag"])["reason"] == "INVALID_FIELD:tags"
    assert write(journal, tags=["x" * 33])["reason"] == "INVALID_FIELD:tags"
    assert write(journal, tags=[f"t{i}" for i in range(9)])["reason"] == "TOO_LONG:tags"
    result = write(journal, tags=["ai", "ai", "growth"])
    assert result["ok"] is True
    assert journal.get_entry(result["entry_id"])["tags"] == ["ai", "growth"]


def test_parent_links_are_validated(journal):
    parent = thesis(journal, title="Parent")
    parent_id = parent["entry_id"]

    missing = journal.write_entry(
        "exit", "Exit", "Body", symbol="AAPL", parent_id=999999, as_of=NOW
    )
    assert missing == {"ok": False, "reason": "PARENT_NOT_FOUND"}

    mismatch = journal.write_entry(
        "exit", "Exit", "Body", symbol="MSFT", parent_id=parent_id, as_of=NOW
    )
    assert mismatch == {"ok": False, "reason": "PARENT_SYMBOL_MISMATCH"}

    review_mismatch = journal.write_entry(
        "review", "R", "Body", symbol="MSFT", parent_id=parent_id, as_of=NOW
    )
    assert review_mismatch == {"ok": False, "reason": "PARENT_SYMBOL_MISMATCH"}

    linked = journal.write_entry(
        "exit", "Exit", "Body", symbol="aapl", parent_id=parent_id, as_of=NOW
    )
    assert linked["ok"] is True
    assert journal.get_entry(linked["entry_id"])["parent_id"] == parent_id


# ---------------------------------------------------------------------------
# append-only guarantees
# ---------------------------------------------------------------------------
def test_journal_exposes_no_update_or_delete(journal):
    public = {name.lower() for name in dir(Journal) if not name.startswith("_")}
    forbidden = ("update", "delete", "edit", "remove", "replace")
    assert not any(word in name for name in public for word in forbidden)

    source = inspect.getsource(journal_module).upper()
    assert "UPDATE ENTRIES" not in source
    assert "DELETE FROM" not in source


def test_as_of_must_be_aware(journal):
    with pytest.raises(TypeError):
        journal.write_entry("note", "T", "B", as_of="2026-01-02")
    with pytest.raises(ValueError):
        journal.write_entry("note", "T", "B", as_of=datetime(2026, 1, 2, 15, 30))


def test_as_of_cannot_precede_the_latest_timestamp(journal):
    assert write(journal, as_of=NOW)["ok"] is True
    with pytest.raises(ValueError):
        write(journal, title="Earlier", as_of=NOW - timedelta(seconds=1))

    entry_id = write(journal, title="Later")["entry_id"]
    with pytest.raises(ValueError):
        journal.link_order(entry_id, 1, as_of=NOW - timedelta(seconds=1))

    # Equal timestamps are allowed: it is not rewriting history.
    assert journal.link_order(entry_id, 1, as_of=NOW)["ok"] is True
    with pytest.raises(ValueError):
        journal.link_order(entry_id, 2, as_of=NOW - timedelta(microseconds=1))


def test_get_entry_returns_none_for_unknown_ids(journal):
    assert journal.get_entry(12345) is None


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------
def test_search_filters_and_ordering(journal):
    write(journal, title="RSI divergence on AAPL", symbol="aapl", tags=["momentum"], as_of=NOW)
    write(
        journal,
        "review",
        title="Earnings review",
        symbol="MSFT",
        tags=["fundamental"],
        as_of=NOW + timedelta(minutes=1),
    )
    thesis(
        journal,
        symbol="NVDA",
        title="AI capex cycle",
        tags=["growth", "ai"],
        as_of=NOW + timedelta(minutes=2),
    )

    assert [e["title"] for e in journal.search("rsi")] == ["RSI divergence on AAPL"]
    assert [e["title"] for e in journal.search("RSI")] == ["RSI divergence on AAPL"]
    assert [e["title"] for e in journal.search(symbol=" msft ")] == ["Earnings review"]
    assert [e["title"] for e in journal.search(kind="thesis")] == ["AI capex cycle"]
    assert [e["title"] for e in journal.search(tag="growth")] == ["AI capex cycle"]
    assert [e["title"] for e in journal.search(tag="ai")] == ["AI capex cycle"]
    assert journal.search(tag="missing") == []
    assert journal.search(kind="thesis", symbol="AAPL") == []

    assert [e["title"] for e in journal.search()] == [
        "AI capex cycle",
        "Earnings review",
        "RSI divergence on AAPL",
    ]
    assert "body_preview" in journal.search()[0]
    assert "body" not in journal.search()[0]

    assert [e["title"] for e in journal.search(since=NOW + timedelta(minutes=1))] == [
        "AI capex cycle",
        "Earnings review",
    ]
    assert [e["title"] for e in journal.search(until=NOW)] == ["RSI divergence on AAPL"]


def test_search_treats_like_wildcards_literally(journal):
    write(journal, title="100% gain", as_of=NOW)
    write(journal, title="100x gain", as_of=NOW + timedelta(seconds=1))
    write(journal, title="a_b setup", as_of=NOW + timedelta(seconds=2))
    write(journal, title="axb setup", as_of=NOW + timedelta(seconds=3))

    assert [e["title"] for e in journal.search("100%")] == ["100% gain"]
    assert [e["title"] for e in journal.search("a_b")] == ["a_b setup"]
    assert [e["title"] for e in journal.search("%")] == ["100% gain"]
    assert [e["title"] for e in journal.search("_")] == ["a_b setup"]


def test_search_previews_and_caps(journal):
    write(journal, body="x" * 500)
    preview = journal.search()[0]["body_preview"]
    assert len(preview) == 300
    assert preview == "x" * 300

    for i in range(52):
        write(journal, title=f"note {i}", as_of=NOW + timedelta(seconds=i + 1))

    assert len(journal.search(limit=100)) == 50
    assert [e["title"] for e in journal.search(limit=3)] == [
        "note 51",
        "note 50",
        "note 49",
    ]
    with pytest.raises(ValueError):
        journal.search(limit=0)


# ---------------------------------------------------------------------------
# order links and the pre-trade check
# ---------------------------------------------------------------------------
def test_link_order_is_idempotent(journal):
    entry_id = write(journal, title="Link me")["entry_id"]

    first = journal.link_order(entry_id, 42, as_of=NOW)
    second = journal.link_order(entry_id, 42, as_of=NOW)

    assert first == {
        "ok": True,
        "entry_id": entry_id,
        "order_id": 42,
        "linked": True,
    }
    assert second["ok"] is True
    assert second["linked"] is False
    assert [e["id"] for e in journal.entries_for_order(42)] == [entry_id]
    assert journal.entries_for_order(999) == []
    assert journal.link_order(9999, 42, as_of=NOW) == {
        "ok": False,
        "reason": "ENTRY_NOT_FOUND",
    }


def test_check_entry_for_order(journal):
    thesis_id = thesis(journal)["entry_id"]
    note_id = write(journal, title="Just a note")["entry_id"]
    exit_id = journal.write_entry("exit", "Exit", "Body", symbol="AAPL", as_of=NOW)["entry_id"]

    assert journal.check_entry_for_order(999, "AAPL", "BUY") == "JOURNAL_ENTRY_MISSING"
    assert journal.check_entry_for_order(note_id, "AAPL", "BUY") == "JOURNAL_WRONG_KIND"
    assert journal.check_entry_for_order(thesis_id, "AAPL", "SELL") == "JOURNAL_WRONG_KIND"
    assert journal.check_entry_for_order(thesis_id, "MSFT", "BUY") == "JOURNAL_WRONG_SYMBOL"
    assert journal.check_entry_for_order(thesis_id, "aapl", "buy") is None
    assert journal.check_entry_for_order(exit_id, "AAPL", "SELL") is None


# ---------------------------------------------------------------------------
# review: hand-calculated closed trades
# ---------------------------------------------------------------------------
def test_review_simple_win(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "SELL", "10", "120", 1)

    trades = review_closed_trades(ledger, empty_journal())

    assert len(trades) == 1
    trade = trades[0]
    assert trade["symbol"] == "AAPL"
    assert trade["opened_at"] == at(0)
    assert trade["closed_at"] == at(1)
    assert trade["total_buy_cost"] == Decimal("1000")
    assert trade["total_proceeds"] == Decimal("1200")
    assert trade["realized_pnl"] == Decimal("200")
    assert_identity(trade)
    assert trade["return_pct"] == Decimal("20")
    assert trade["order_ids"] == [1, 2]
    assert trade["outcome"] == "win"
    assert trade["thesis"] is None
    assert trade["exit"] is None
    assert trade["thesis_confidence_pct"] is None
    assert trade["thesis_invalidation"] is None
    with localcontext() as ctx:
        ctx.prec = 50
        assert trade["holding_days"] == Decimal(60) / Decimal(86400)


def test_review_loss(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "SELL", "10", "80", 1)

    trade = review_closed_trades(ledger, empty_journal())[0]

    assert trade["realized_pnl"] == Decimal("-200")
    assert_identity(trade)
    assert trade["return_pct"] == Decimal("-20")
    assert trade["outcome"] == "loss"


def test_review_average_cost_across_two_buys(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "BUY", "10", "120", 1)
    order(ledger, prices, "AAPL", "SELL", "20", "130", 2)

    trade = review_closed_trades(ledger, empty_journal())[0]

    assert trade["total_buy_cost"] == Decimal("2200")
    assert trade["total_proceeds"] == Decimal("2600")
    assert trade["realized_pnl"] == Decimal("400")
    assert_identity(trade)
    with localcontext() as ctx:
        ctx.prec = 50
        assert trade["return_pct"] == Decimal("400") / Decimal("2200") * 100
    assert trade["order_ids"] == [1, 2, 3]


def test_review_two_partial_sells_keep_average_cost(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "SELL", "4", "120", 1)
    order(ledger, prices, "AAPL", "SELL", "6", "90", 2)

    trade = review_closed_trades(ledger, empty_journal())[0]

    # 4 @ 120 from a 100 cost basis = +80; the last 6 @ 90 = -60.
    assert trade["realized_pnl"] == Decimal("20")
    assert_identity(trade)
    assert trade["total_proceeds"] == Decimal("1020")
    assert trade["total_buy_cost"] == Decimal("1000")
    assert trade["return_pct"] == Decimal("2")
    assert trade["outcome"] == "win"


def test_review_includes_fees_and_slippage(book):
    ledger, prices = book(fee_per_trade="1", slippage="5")
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)  # fill 100.05, fee 1
    order(ledger, prices, "AAPL", "SELL", "10", "110", 1)  # fill 109.945, fee 1

    trade = review_closed_trades(ledger, empty_journal())[0]

    assert trade["total_buy_cost"] == Decimal("1001.5")
    assert trade["total_proceeds"] == Decimal("1098.45")
    assert trade["realized_pnl"] == Decimal("96.95")
    assert_identity(trade)
    with localcontext() as ctx:
        ctx.prec = 50
        assert trade["return_pct"] == Decimal("96.95") / Decimal("1001.5") * 100


def test_review_reentry_is_two_trades(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "SELL", "10", "110", 1)
    order(ledger, prices, "AAPL", "BUY", "5", "50", 2)
    order(ledger, prices, "AAPL", "SELL", "5", "60", 3)

    trades = review_closed_trades(ledger, empty_journal())

    assert [trade["realized_pnl"] for trade in trades] == [
        Decimal("50"),
        Decimal("100"),
    ]
    for trade in trades:
        assert_identity(trade)
    assert trades[0]["order_ids"] == [3, 4]
    assert trades[1]["order_ids"] == [1, 2]


def test_review_excludes_open_positions(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)

    assert review_closed_trades(ledger, empty_journal()) == []


def test_review_fractional_quantities(book):
    ledger, prices = book(prices={"BTC-USD": "40000"}, slippage="0")
    order(ledger, prices, "BTC-USD", "BUY", "0.5", "40000", 0)
    order(ledger, prices, "BTC-USD", "SELL", "0.25", "50000", 1)
    order(ledger, prices, "BTC-USD", "SELL", "0.25", "30000", 2)

    trade = review_closed_trades(ledger, empty_journal())[0]

    assert trade["total_buy_cost"] == Decimal("20000")
    assert trade["total_proceeds"] == Decimal("20000")
    assert trade["realized_pnl"] == Decimal("0")
    assert_identity(trade)
    assert trade["return_pct"] == Decimal("0")
    assert trade["outcome"] == "flat"


def test_review_interleaved_symbols_and_symbol_filter(book):
    ledger, prices = book(prices={"AAPL": "100", "MSFT": "50"})
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "MSFT", "BUY", "10", "50", 1)
    order(ledger, prices, "AAPL", "SELL", "10", "110", 2)
    order(ledger, prices, "MSFT", "SELL", "10", "40", 3)

    trades = review_closed_trades(ledger, empty_journal())

    assert [trade["symbol"] for trade in trades] == ["MSFT", "AAPL"]
    assert [trade["realized_pnl"] for trade in trades] == [
        Decimal("-100"),
        Decimal("100"),
    ]
    for trade in trades:
        assert_identity(trade)

    only_aapl = review_closed_trades(ledger, empty_journal(), symbol="aapl")
    assert [trade["symbol"] for trade in only_aapl] == ["AAPL"]


def test_review_attaches_journal_entries_to_the_right_trade(book):
    ledger, prices = book()
    journal = empty_journal()

    first = thesis(journal, title="First thesis", as_of=NOW)
    second = thesis(journal, title="Second thesis", as_of=NOW + timedelta(seconds=1))

    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "SELL", "10", "110", 1)
    order(ledger, prices, "AAPL", "BUY", "10", "100", 2)
    order(ledger, prices, "AAPL", "SELL", "10", "90", 3)

    assert journal.link_order(first["entry_id"], 1, as_of=NOW + timedelta(seconds=2))["ok"]
    assert journal.link_order(second["entry_id"], 3, as_of=NOW + timedelta(seconds=3))["ok"]

    trades = review_closed_trades(ledger, journal)

    for trade in trades:
        assert_identity(trade)
    assert [trade["closed_at"] for trade in trades] == [at(3), at(1)]
    assert trades[0]["thesis"]["id"] == second["entry_id"]
    assert trades[0]["thesis"]["title"] == "Second thesis"
    assert trades[1]["thesis"]["id"] == first["entry_id"]
    assert trades[1]["thesis"]["title"] == "First thesis"


def test_end_to_end_thesis_trade_exit_review(book):
    ledger, prices = book()
    journal = empty_journal()

    thesis_result = journal.write_entry(
        "thesis",
        "Breakout",
        "Buying the range break.",
        symbol="AAPL",
        tags=["momentum"],
        confidence_pct=65,
        invalidation="Close below 95",
        horizon_days=10,
        target_price=Decimal("120"),
        stop_price=Decimal("95"),
        as_of=NOW,
    )
    entry_id = thesis_result["entry_id"]
    assert journal.check_entry_for_order(entry_id, "AAPL", "BUY") is None

    prices.set_price("AAPL", "100")
    buy = ledger.place_order(
        "AAPL",
        "BUY",
        Decimal("10"),
        "MARKET",
        journal_entry_id=entry_id,
        as_of=at(0),
    )
    assert buy["status"] == "FILLED"
    assert journal.link_order(entry_id, buy["order_id"], as_of=NOW + timedelta(seconds=1))["ok"]

    exit_result = journal.write_entry(
        "exit",
        "Target hit",
        "Sold into strength.",
        symbol="AAPL",
        parent_id=entry_id,
        as_of=NOW + timedelta(seconds=2),
    )
    prices.set_price("AAPL", "120")
    sell = ledger.place_order(
        "AAPL",
        "SELL",
        Decimal("10"),
        "MARKET",
        journal_entry_id=exit_result["entry_id"],
        as_of=at(1),
    )
    assert sell["status"] == "FILLED"
    assert journal.link_order(
        exit_result["entry_id"], sell["order_id"], as_of=NOW + timedelta(seconds=3)
    )["ok"]

    trades = review_closed_trades(ledger, journal)

    assert len(trades) == 1
    trade = trades[0]
    assert trade["realized_pnl"] == Decimal("200")
    assert_identity(trade)
    assert trade["return_pct"] == Decimal("20")
    assert trade["outcome"] == "win"
    assert trade["thesis"]["id"] == entry_id
    assert trade["thesis"]["title"] == "Breakout"
    assert trade["thesis_confidence_pct"] == 65
    assert trade["thesis_invalidation"] == "Close below 95"
    assert trade["exit"]["id"] == exit_result["entry_id"]
    assert trade["exit"]["title"] == "Target hit"


def test_review_uses_journal_links_not_the_ledger_column(book):
    ledger, prices = book()
    journal = empty_journal()

    decoy = thesis(journal, title="Decoy thesis")
    prices.set_price("AAPL", "100")
    ledger.place_order(
        "AAPL", "BUY", Decimal("10"), "MARKET", journal_entry_id=decoy["entry_id"], as_of=at(0)
    )
    prices.set_price("AAPL", "110")
    ledger.place_order(
        "AAPL", "SELL", Decimal("10"), "MARKET", journal_entry_id=decoy["entry_id"], as_of=at(1)
    )

    # The ledger names the entry, but entry_orders has no row for these orders.
    assert review_closed_trades(ledger, journal)[0]["thesis"] is None

    buy_id = order(ledger, prices, "AAPL", "BUY", "10", "100", 2)
    order(ledger, prices, "AAPL", "SELL", "10", "120", 3)
    linked = thesis(journal, title="Linked thesis", as_of=NOW + timedelta(minutes=1))
    assert journal.link_order(
        linked["entry_id"], buy_id, as_of=NOW + timedelta(minutes=2)
    )["ok"]

    trades = review_closed_trades(ledger, journal)
    for trade in trades:
        assert_identity(trade)
    assert trades[0]["thesis"]["id"] == linked["entry_id"]
    assert trades[0]["thesis"]["title"] == "Linked thesis"
    assert trades[1]["thesis"] is None


# ---------------------------------------------------------------------------
# connection setup and persistence
# ---------------------------------------------------------------------------
def test_connection_pragmas(journal):
    assert journal._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert journal._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    memory = empty_journal()
    try:
        assert memory._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert memory._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"
    finally:
        memory.close()


def test_journal_persists_entries_tags_and_links(tmp_path):
    path = str(tmp_path / "journal.db")
    first = Journal(path)
    parent = first.write_entry(
        "thesis",
        "Parent",
        "Body",
        symbol=" aapl ",
        tags=["ai", "growth"],
        confidence_pct=70,
        invalidation="Guidance cut",
        horizon_days=30,
        target_price=Decimal("150"),
        as_of=NOW,
    )
    child = first.write_entry(
        "exit",
        "Child",
        "Body",
        symbol="AAPL",
        parent_id=parent["entry_id"],
        as_of=NOW + timedelta(seconds=1),
    )
    first.link_order(parent["entry_id"], 7, as_of=NOW + timedelta(seconds=2))
    first.link_order(child["entry_id"], 8, as_of=NOW + timedelta(seconds=3))
    first.close()

    # Reopening also re-runs the schema, which has to be idempotent.
    second = Journal(path)
    try:
        entry = second.get_entry(parent["entry_id"])
        assert entry["title"] == "Parent"
        assert entry["symbol"] == "AAPL"
        assert entry["tags"] == ["ai", "growth"]
        assert entry["confidence_pct"] == 70
        assert entry["target_price"] == Decimal("150")
        assert second.get_entry(child["entry_id"])["parent_id"] == parent["entry_id"]
        assert [e["id"] for e in second.entries_for_order(7)] == [parent["entry_id"]]
        assert [e["id"] for e in second.entries_for_order(8)] == [child["entry_id"]]
        assert [e["title"] for e in second.search("parent")] == ["Parent"]

        later = second.write_entry(
            "note", "After reopen", "Body", as_of=NOW + timedelta(seconds=4)
        )
        assert later["ok"] is True
        assert later["entry_id"] > child["entry_id"]
        assert second.link_order(
            later["entry_id"], 9, as_of=NOW + timedelta(seconds=5)
        )["linked"] is True
    finally:
        second.close()


# ---------------------------------------------------------------------------
# replay order and partial-sale accounting
# ---------------------------------------------------------------------------
def _fill(fill_id: int, order_id: int, side: str, qty: str, price: str, minute: int):
    return {
        "id": fill_id,
        "order_id": order_id,
        "symbol": "AAPL",
        "side": side,
        "qty": Decimal(qty),
        "price": Decimal(price),
        "fee": Decimal("0"),
        "created_at": at(minute).isoformat(),
    }


class _StubLedger:
    """Minimal read-only ledger surface for fills with odd timestamps."""

    def __init__(self, fills):
        self._fills = fills
        self._order_ids = sorted({fill["order_id"] for fill in fills})

    def get_trade_history(self, symbol=None):
        if symbol is None:
            return list(self._fills)
        return [fill for fill in self._fills if fill["symbol"] == symbol.upper()]

    def get_orders(self, status=None):
        ids = self._order_ids if status in (None, "FILLED") else []
        return [{"id": order_id, "status": "FILLED"} for order_id in ids]


def test_review_replays_in_fill_id_order_not_timestamp_order():
    stub = _StubLedger(
        [
            _fill(1, 1, "BUY", "10", "100", minute=3),
            _fill(2, 2, "SELL", "10", "150", minute=1),
            _fill(3, 3, "BUY", "5", "200", minute=0),
            _fill(4, 4, "SELL", "5", "250", minute=2),
        ]
    )

    trades = review_closed_trades(stub, empty_journal())

    # Replaying by created_at would try to sell 10 shares of a 5-share position.
    assert [trade["realized_pnl"] for trade in trades] == [
        Decimal("250"),
        Decimal("500"),
    ]
    assert trades[0]["order_ids"] == [3, 4]
    assert trades[1]["order_ids"] == [1, 2]
    for trade in trades:
        assert_identity(trade)


def test_review_partial_sells_across_three_buys(book):
    ledger, prices = book()
    order(ledger, prices, "AAPL", "BUY", "10", "100", 0)
    order(ledger, prices, "AAPL", "BUY", "5", "120", 1)
    order(ledger, prices, "AAPL", "BUY", "5", "90", 2)
    order(ledger, prices, "AAPL", "SELL", "6", "130", 3)
    order(ledger, prices, "AAPL", "SELL", "4", "110", 4)
    order(ledger, prices, "AAPL", "SELL", "5", "80", 5)
    order(ledger, prices, "AAPL", "SELL", "5", "95", 6)

    trades = review_closed_trades(ledger, empty_journal())

    assert len(trades) == 1
    trade = trades[0]
    assert trade["total_buy_cost"] == Decimal("2050")
    assert trade["total_proceeds"] == Decimal("2095")
    assert trade["realized_pnl"] == Decimal("45")
    assert_identity(trade)
    with localcontext() as ctx:
        ctx.prec = 50
        assert trade["return_pct"] == Decimal("45") / Decimal("2050") * 100
