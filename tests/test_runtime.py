import asyncio
import time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from engine.app import create_app
from engine.config import Settings
from engine.runtime import Engine
from engine.broker import Broker
from engine.ledger import Ledger


class Client:
    def __init__(self, keys_path):
        self.ts = (int(time.time() // 3600) + 1) * 3600
        self.generation = 1
    async def get_series(self):
        return {"ticker": "KXETHD", "frequency": "hourly"}
    async def discover(self, now=None):
        return [{"ticker": f"KXETHD-TEST{self.generation}-T2000", "event_ticker": f"KXETHD-TEST{self.generation}",
            "close_time": self.ts, "strike": 2000, "status": "active", "tick_size": .01, "exchange_index": 2}]
    async def quote(self, m):
        return {"ticker": m["ticker"], "ts": time.time(), "yes_bid": .39, "yes_ask": .4, "no_bid": .6, "no_ask": .61,
                "yes_bid_size": 100, "yes_ask_size": 100, "no_bid_size": 100, "no_ask_size": 100}
    async def close(self):
        pass


class Feed:
    def __init__(self, client):
        self.latest = {"price": 2005, "ts": time.time(), "received_ts": time.time(), "official": True, "source": "test"}
        self.history, self.status = [], {}
    async def run(self, stop):
        await stop.wait()


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr("engine.runtime.KalshiClient", Client)
    monkeypatch.setattr("engine.runtime.SpotFeed", Feed)
    result = Engine(tmp_path)
    yield result
    result.ledger.close()


async def test_paused_cycle_collects_and_hour_rolls_over(engine):
    await engine.cycle()
    assert len(engine.rows) == 1
    assert engine.ledger.health()["staged_snapshots"] == 1
    assert engine.ledger.positions() == []
    engine.client.generation = 2
    engine.next_discovery = 0
    await engine.cycle()
    assert engine.rows[0]["event_ticker"] == "KXETHD-TEST2"
    assert len([e for e in engine.ledger.list_events() if e["kind"] == "hour_rollover"]) == 2


async def test_fresh_quote_can_generate_entry_after_fetch(engine, monkeypatch):
    engine.settings = Settings(enabled=True, min_samples=30)
    engine.broker.settings = engine.settings.model_dump()
    now = time.time()
    engine.client.ts = now + 1800
    for i in range(40):
        engine.features.add({"price": 2020, "ts": now - (40-i)*5, "received_ts": now, "official": True, "source": "test"})
    engine.spot.latest.update(price=2020)
    await engine.cycle()
    assert engine.rows[0]["model"]["as_of"] >= engine.rows[0]["ts"]
    assert engine.rows[0]["candidate"] is not None
    assert engine.ledger.positions()[0]["cost"] <= 2


async def test_settings_atomic_validation_and_concurrent_version(engine):
    version = engine.settings.version
    with pytest.raises(ValueError):
        await engine.apply({"max_trade_dollars": 99}, version)
    assert engine.settings.max_trade_dollars == 2
    await engine.apply({"take_profit_roi": .1}, version)
    assert engine.broker.settings["take_profit_roi"] == .1
    with pytest.raises(ValueError):
        await engine.apply({"max_trade_dollars": 1}, version)
    with pytest.raises(ValueError):
        await engine.apply({"live_enabled": True}, engine.settings.version)


async def test_paused_engine_still_exits_at_profit(engine):
    market = (await engine.client.discover())[0]
    market["close_time"] = time.time() + 1800
    quote = await engine.client.quote(market)
    await engine.broker.execute(market, quote, "yes", "buy", 2, .41, "test")
    position = engine.ledger.positions()[0]
    quote.update(yes_bid=.7)
    await engine.manage_exit(position, market, quote, {}, time.time())
    assert not engine.ledger.positions()
    assert engine.ledger.stats()["realized_pnl"] > 0


def test_one_adaptation_vote_per_event_and_idempotent(engine):
    engine.adaptation["events"] = 24
    records = {f"T{i}": {"close_time": 0, "components": {"fast": .9, "slow": .6, "stress": .5}, "result": None} for i in range(10)}
    engine.predictions["E"] = records
    before = engine.weights["fast"]
    engine.apply_outcomes({"E": records}, {ticker: "yes" for ticker in records})
    assert engine.adaptation["events"] == 25
    assert engine.weights["fast"] > before
    assert sum(engine.weights.values()) == pytest.approx(1)
    assert "E" not in engine.predictions


def test_authenticated_api_and_settings_body(engine, tmp_path):
    root = Path(__file__).resolve().parents[1]
    app = create_app(root, data_dir=tmp_path / "api", engine_factory=lambda *a, **kw: engine)
    access = (tmp_path / "api" / "dashboard.token").read_text()
    headers = {"Authorization": "Bearer " + access}
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/state").status_code == 401
        assert client.get("/keys.txt").status_code == 404
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 200
        body = response.json()
        response = client.post("/api/settings", headers=headers, json={"expected_version": body["version"], "changes": {"max_trade_dollars": 1}})
        assert response.status_code == 200
        assert response.json()["settings"]["max_trade_dollars"] == 1
        assert client.post("/api/control", headers=headers, json={"action":"pause"}).status_code == 200
        assert client.get("/api/state", headers=headers).status_code == 200


def test_risk_settings_reject_nan_unknown_or_inconsistent_values():
    for change in [{"min_edge": float("nan")}, {"mystery": 1}, {"exit_buffer_seconds": 500}, {"max_trade_dollars": 0}]:
        with pytest.raises(ValueError):
            Settings(**change)


def test_reconciled_fills_restore_cooldown_and_hourly_limit(engine):
    stamp = time.time() - 10
    engine.ledger.put_order({"id":"recovered", "mode":"paper", "ts":stamp, "status":"filled",
                             "action":"buy", "applied_quantity":2})
    engine.refresh_trade_counters()
    assert engine.last_entry == stamp
    assert engine.entry_counts[str(int(stamp // 3600))] == 1
