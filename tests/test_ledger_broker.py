import asyncio
import time

import pytest

from engine.broker import Broker
from engine.ledger import Ledger


@pytest.fixture
def ledger(tmp_path):
    value = Ledger(tmp_path)
    yield value
    value.close()


@pytest.fixture
def market():
    return {"ticker": "KXETHD-TEST-T3000", "event_ticker": "KXETHD-TEST", "close_time": time.time() + 1800,
            "strike": 3000, "status": "open", "exchange_index": 2, "tick_size": .01, "fee_multiplier": 1}


@pytest.fixture
def quote(market):
    return {"ticker": market["ticker"], "ts": time.time(), "yes_bid": .48, "yes_ask": .50,
            "no_bid": .50, "no_ask": .52, "yes_bid_size": 20, "yes_ask_size": 20,
            "no_bid_size": 20, "no_ask_size": 20}


class FakeClient:
    """Entirely in-memory exchange double; never contacts Kalshi."""
    def __init__(self):
        self.submissions = []
        self.response = {"status": "filled", "filled_quantity": 2, "remaining_quantity": 0,
                         "average_price": .50, "fees": .04, "economics_complete": True, "order_id": "order-1"}
        self.lookup_response = None
        self.account = {"balance": 100, "positions": [], "orders": []}
        self.error = None

    async def submit(self, **kwargs):
        self.submissions.append(kwargs)
        if self.error:
            raise self.error
        return dict(self.response, client_order_id=kwargs["client_order_id"])

    async def lookup(self, client_order_id, exchange_index=2):
        return self.lookup_response

    async def portfolio(self):
        return self.account


def test_transaction_rollback_is_atomic(ledger):
    with pytest.raises(RuntimeError):
        with ledger.transaction():
            ledger.save_state("cash", 12)
            ledger.put_order({"id": "intent", "mode": "paper"})
            raise RuntimeError("power failure before commit")
    assert ledger.load_state("cash") is None
    assert ledger.orders() == []


def test_state_orders_survive_restart(tmp_path):
    first = Ledger(tmp_path)
    first.put_order({"id": "uncertain", "status": "unknown", "mode": "live", "reserved_cost": 2})
    first.save_state("model_version", {"version": 7})
    first.close()
    second = Ledger(tmp_path)
    assert second.orders(True)[0]["reserved_cost"] == 2
    assert second.load_state("model_version") == {"version": 7}
    second.close()


def test_compaction_preserves_nested_rows_and_pages(ledger):
    ts = time.time()
    for i in range(113):
        ledger.append_snapshot({"ts": ts + i / 10, "ticker": f"T{i % 3}", "features": {"volume": i},
                                "components": {"fast": .5}})
    ledger.maintain()
    for i in range(113, 119):
        ledger.append_snapshot({"ts": ts + i / 10, "ticker": "NEW", "features": {"volume": i}})
    rows = list(ledger.iter_snapshots(batch_size=7))
    assert [r["features"]["volume"] for r in rows] == list(range(119))
    assert len(list(ledger.iter_snapshots(start_ts=ts + 11, end_ts=ts + 11.5, batch_size=2))) == 6
    assert ledger.health()["archived_snapshots"] == 113


def test_compaction_crash_after_rename_recovers_without_duplicates(ledger, monkeypatch):
    for i in range(5):
        ledger.append_snapshot({"ts": time.time(), "ticker": "X", "i": i})
    original = ledger.db

    class FailOnce:
        def __getattr__(self, key):
            return getattr(original, key)

        def execute(self, sql, *args):
            if sql.startswith("INSERT OR REPLACE INTO archives"):
                raise RuntimeError("crash after file replacement")
            return original.execute(sql, *args)

    ledger.db = FailOnce()
    with pytest.raises(RuntimeError):
        ledger.maintain()
    ledger.db = original
    ledger.append_snapshot({"ts": time.time(), "ticker": "X", "i": 5})
    ledger.maintain()
    assert [r["i"] for r in ledger.iter_snapshots()] == list(range(6))
    assert ledger.db.execute("SELECT COUNT(*) FROM compactions").fetchone()[0] == 0


def test_snapshot_pressure_never_discards_execution_state(tmp_path):
    ledger = Ledger(tmp_path, max_data_gb=.000001)
    ledger.save_state("paper:cash", 123)
    assert ledger.append_snapshot({"ticker": "X", "ts": time.time()}) is False
    assert ledger.health()["snapshots_dropped"] == 1
    assert ledger.load_state("paper:cash") == 123
    ledger.close()


def test_retention_and_audit_redaction(ledger):
    ledger.append_snapshot({"ts": time.time() - 31 * 86400, "ticker": "OLD"})
    ledger.append_snapshot({"ts": time.time(), "ticker": "CURRENT"})
    ledger.event("request", {"api_key": "never-store-me", "nested": {"Authorization": "Bearer abc"}})
    ledger.maintain()
    assert [r["ticker"] for r in ledger.iter_snapshots()] == ["CURRENT"]
    assert ledger.list_events()[0]["payload"]["api_key"] == "[REDACTED]"


async def test_paper_round_trip_cash_and_partial_exit(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 1})
    buy = await broker.execute(market, quote, "yes", "buy", 3, .51, "test")
    assert buy["filled_quantity"] == 3
    position = ledger.positions()[0]
    assert position["cost"] == pytest.approx(1.59)
    assert ledger.stats()["cash"] == pytest.approx(998.41)
    quote.update(yes_bid=.65)
    sell = await broker.execute(market, quote, "yes", "sell", 2, .64, "take profit")
    assert sell["filled_quantity"] == 2
    assert ledger.positions()[0]["quantity"] == 1
    assert ledger.positions()[0]["cost"] == pytest.approx(.53)
    assert ledger.trades()[0]["pnl"] == pytest.approx(.18)
    assert ledger.stats()["cash"] == pytest.approx(999.65)


async def test_paper_depth_limit_and_cash_reservation(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 0})
    quote["yes_ask_size"] = 1
    result = await broker.execute(market, quote, "yes", "buy", 3, .5, "depth")
    assert result["filled_quantity"] == 1
    assert result["status"] == "canceled"
    assert result["reserved_cost"] == 0
    assert ledger.positions()[0]["quantity"] == 1
    quote["yes_ask"] = .60
    result = await broker.execute(market, quote, "yes", "buy", 1, .50, "limit")
    assert result["filled_quantity"] == 0
    assert ledger.positions()[0]["quantity"] == 1


async def test_maximum_cost_includes_fragmented_fee_rounding(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 0})
    quote["yes_ask"] = .65
    # 3*.65 + a single rounded fee is $2.00; three separately rounded fees is $2.01.
    result = await broker.execute(market, quote, "yes", "buy", 3, .65, "max cost")
    assert result["status"] == "rejected"
    assert ledger.positions() == []


async def test_fee_aware_cash_and_exposure_gates(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 0, "max_exposure_dollars": 1})
    ledger.save_state("paper:cash", .50)
    assert (await broker.execute(market, quote, "yes", "buy", 1, .50, "cash"))["status"] == "rejected"
    ledger.save_state("paper:cash", 1000)
    assert (await broker.execute(market, quote, "yes", "buy", 2, .50, "risk"))["status"] == "rejected"


async def test_no_short_or_opposite_position(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 0})
    assert (await broker.execute(market, quote, "yes", "sell", 1, .48, "short"))["status"] == "rejected"
    await broker.execute(market, quote, "yes", "buy", 1, .50, "owned")
    assert (await broker.execute(market, quote, "yes", "sell", 2, .48, "oversell"))["status"] == "rejected"
    assert (await broker.execute(market, quote, "no", "buy", 1, .52, "opposite"))["status"] == "rejected"


async def test_stale_and_missing_book_fail_closed(ledger, market, quote):
    broker = Broker(ledger, None, {})
    quote["ts"] = time.time() - 20
    assert (await broker.execute(market, quote, "yes", "buy", 1, .51, "stale"))["status"] == "rejected"
    quote.update(ts=time.time(), yes_ask=None)
    assert (await broker.execute(market, quote, "yes", "buy", 1, .51, "missing"))["filled_quantity"] == 0


async def test_decimal_slippage_does_not_round_an_extra_tick(ledger, market, quote):
    broker = Broker(ledger, None, {})
    quote["yes_ask"] = .28
    result = await broker.execute(market, quote, "yes", "buy", 1, .29, "float")
    assert result["average_price"] == .29


async def test_settlement_is_idempotent_and_requires_expiry(ledger, market, quote):
    broker = Broker(ledger, None, {"slippage_cents": 0})
    await broker.execute(market, quote, "yes", "buy", 2, .50, "settlement")
    position = ledger.positions()[0]
    assert (await broker.settle(position, "yes"))["status"] == "rejected"
    position["close_time"] = time.time() - 1
    ledger.save_position(position)
    result = await broker.settle(position, "yes")
    assert result["pnl"] == pytest.approx(.96)
    assert ledger.stats()["cash"] == pytest.approx(1000.96)
    assert (await broker.settle(position, "yes"))["status"] == "already_settled"
    assert ledger.stats()["total_trades"] == 1


async def test_live_disabled_never_submits(ledger, market, quote):
    client = FakeClient()
    broker = Broker(ledger, client, {}, "live")
    assert (await broker.execute(market, quote, "yes", "buy", 2, .51, "disabled"))["status"] == "rejected"
    assert client.submissions == []


async def test_ambiguous_submit_restart_no_duplicate(tmp_path, market, quote):
    ledger = Ledger(tmp_path)
    client = FakeClient()
    client.error = TimeoutError("response lost after exchange accepted")
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    first = await broker.execute(market, quote, "yes", "buy", 2, .51, "ambiguous")
    assert first["status"] == "unknown"
    assert ledger.orders(True)[0]["reserved_cost"] > 1
    identity = first["client_order_id"]
    ledger.close()
    ledger = Ledger(tmp_path)
    restarted = Broker(ledger, client, {"live_enabled": True}, "live")
    assert (await restarted.reconcile())["blocked"] is True
    assert (await restarted.execute(market, quote, "yes", "buy", 2, .51, "retry"))["status"] == "rejected"
    assert len(client.submissions) == 1
    client.lookup_response = dict(client.response, client_order_id=identity)
    client.account["positions"] = [{"ticker": market["ticker"], "position_fp": "2.00", "exchange_index": 2}]
    assert (await restarted.reconcile())["blocked"] is False
    assert ledger.positions("live")[0]["quantity"] == 2
    await restarted.reconcile()
    assert ledger.positions("live")[0]["quantity"] == 2
    ledger.close()


async def test_cancelled_task_persists_uncertainty(ledger, market, quote):
    client = FakeClient()
    client.error = asyncio.CancelledError()
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    with pytest.raises(asyncio.CancelledError):
        await broker.execute(market, quote, "yes", "buy", 2, .51, "cancel")
    assert ledger.orders(True)[0]["status"] == "unknown"


async def test_live_partial_fill_reconciles_exact_cumulative_economics(ledger, market, quote):
    client = FakeClient()
    client.response.update(status="pending", filled_quantity=1, remaining_quantity=1, average_price=.50, fees=.02)
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    result = await broker.execute(market, quote, "yes", "buy", 2, .51, "partial")
    assert ledger.positions("live")[0]["cost"] == pytest.approx(.52)
    assert result["reserved_cost"] > .5
    client.lookup_response = {"status": "filled", "filled_quantity": 2, "remaining_quantity": 0,
        "average_price": None, "average_price_yes": .505, "average_price_no": .495,
        "fees": .04, "economics_complete": True}
    client.account["positions"] = [{"ticker": market["ticker"], "position_fp": "2.00"}]
    assert (await broker.reconcile())["blocked"] is False
    position = ledger.positions("live")[0]
    assert position["quantity"] == 2
    assert position["entry_price"] == pytest.approx(.505)
    assert position["cost"] == pytest.approx(1.05)
    assert ledger.orders()[0]["reserved_cost"] == 0


async def test_no_side_lookup_uses_persisted_side(ledger, market, quote):
    client = FakeClient()
    client.error = TimeoutError()
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    await broker.execute(market, quote, "no", "buy", 2, .53, "no-side")
    client.lookup_response = {"status": "filled", "filled_quantity": 2, "remaining_quantity": 0,
        "average_price": None, "average_price_yes": .48, "average_price_no": .52,
        "fees": .04, "economics_complete": True}
    client.account["positions"] = [{"ticker": market["ticker"], "position_fp": "-2.00"}]
    assert (await broker.reconcile())["blocked"] is False
    assert ledger.positions("live")[0]["entry_price"] == .52


@pytest.mark.parametrize("response", [
    {"filled_quantity": .5, "economics_complete": True},
    {"filled_quantity": 2, "economics_complete": False},
    {"filled_quantity": 2, "average_price": None},
    {"filled_quantity": 2, "fees": None},
])
async def test_incomplete_or_fractional_fills_block_without_truncation(ledger, market, quote, response):
    client = FakeClient()
    client.response.update(response)
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    result = await broker.execute(market, quote, "yes", "buy", 2, .51, "bad economics")
    assert result["status"] == "unknown"
    assert ledger.positions("live") == []
    assert len(ledger.orders(True)) == 1


@pytest.mark.parametrize("external", ["position", "order", "missing-positions"])
async def test_external_account_activity_blocks_entries(ledger, market, quote, external):
    client = FakeClient()
    if external == "position":
        client.account["positions"] = [{"ticker": "OTHER", "position_fp": "1.00"}]
    elif external == "order":
        client.account["orders"] = [{"order_id": "external", "status": "resting"}]
    else:
        del client.account["positions"]
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    assert (await broker.execute(market, quote, "yes", "buy", 2, .51, "external"))["status"] == "rejected"
    assert client.submissions == []


async def test_external_position_change_blocks_owned_exit(ledger, market, quote):
    client = FakeClient()
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    await broker.execute(market, quote, "yes", "buy", 2, .51, "buy")
    # Exchange position was independently closed. Stale ledger ownership cannot authorize a new sell.
    client.account["positions"] = []
    result = await broker.execute(market, quote, "yes", "sell", 2, .47, "stale owned")
    assert result["status"] == "rejected"
    assert len(client.submissions) == 1


async def test_fill_commit_failure_preserves_unapplied_intent(ledger, market, quote, monkeypatch):
    client = FakeClient()
    broker = Broker(ledger, client, {"live_enabled": True}, "live")
    write = ledger.put_order
    failed = False
    def fail_once(order):
        nonlocal failed
        if order.get("applied_quantity", 0) > 0 and not failed:
            failed = True
            raise RuntimeError("simulated commit-path failure")
        write(order)
    monkeypatch.setattr(ledger, "put_order", fail_once)
    result = await broker.execute(market, quote, "yes", "buy", 2, .51, "commit-failure")
    assert result["status"] == "unknown"
    assert ledger.positions("live") == []
    assert ledger.orders(True)[0]["applied_quantity"] == 0
    client.lookup_response = dict(client.response, client_order_id=result["client_order_id"])
    client.account["positions"] = [{"ticker":market["ticker"], "position_fp":"2.00"}]
    assert not (await broker.reconcile())["blocked"]
    assert ledger.positions("live")[0]["quantity"] == 2
    assert len(client.submissions) == 1
