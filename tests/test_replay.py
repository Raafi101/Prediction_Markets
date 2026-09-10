from engine.replay import replay


NOW = 1800000000


def row(i, bid=.39, ask=.40, **extra):
    ts = NOW + i
    return {"kind": "market", "ts": ts, "quote_ts": ts, "ticker": "KXETHD-TEST-T2000",
        "event_ticker": "KXETHD-TEST", "close_time": NOW + 1800, "strike": 2000,
        "status": "active", "tick_size": .01, "yes_bid": bid, "yes_ask": ask,
        "no_bid": 1-ask, "no_ask": 1-bid, "yes_bid_size": 100, "yes_ask_size": 100,
        "no_bid_size": 100, "no_ask_size": 100,
        "features": {"samples": 200, "price": 2020, "ts": ts, "official": True,
                     "vol_fast": .6, "vol_slow": .6}, **extra}


def test_replay_requires_later_executable_quote():
    result = replay([row(0)])
    assert result["completed_trades"] == 0
    assert result["counts"].get("entry_fills", 0) == 0
    result = replay([row(0), row(1), row(2, .70, .71), row(3, .70, .71)])
    assert result["counts"]["entry_fills"] == 1
    assert result["completed_trades"] == 1
    trade = result["trades"][0]
    assert trade["entry_price"] == .41 and trade["exit_price"] == .69
    assert trade["fees"] > 0 and trade["pnl"] > 0
    assert result["status"] == "complete_replay"


def test_missing_depth_and_adverse_price_do_not_become_fills():
    result = replay([row(0, yes_bid_size=None), row(1, yes_bid_size=None)])
    assert result["entry_decisions"] == 0
    assert result["counts"]["incomplete_market_rows"] == 2
    result = replay([row(0), row(1, .7, .71)])
    assert result["counts"].get("entry_fills", 0) == 0
    assert result["counts"]["unfilled_ioc"] == 1


def test_unresolved_inventory_is_not_fabricated_profit():
    result = replay([row(0), row(1)])
    assert result["status"] == "incomplete_exits"
    assert result["unresolved_cost"] > 0
    assert result["realized_pnl"] == 0
    assert result["worst_case_pnl_including_unresolved"] < 0


def test_latency_and_out_of_order_handling():
    result = replay([row(0), row(1)], latency_seconds=2)
    assert result["counts"].get("entry_fills", 0) == 0
    result = replay([row(1), row(0), row(10)])
    assert result["counts"]["out_of_order_skipped"] == 1
    assert result["counts"]["expired_without_quote"] == 1
