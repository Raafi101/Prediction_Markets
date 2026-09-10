"""Single decision owner. Collection, exits, and settlement continue while entries are paused."""
from __future__ import annotations

import asyncio
from collections import deque
import math
from pathlib import Path
import time

from engine.config import Settings
from engine.kalshi import KalshiClient, SpotFeed
from engine.ledger import Ledger
from engine.broker import Broker
from engine.models import FeatureState, estimate, choose_entry, fee


class Engine:
    def __init__(self, root: Path, mode="paper", accept_unvalidated=False, data_dir=None):
        self.root, self.mode = root, mode
        self.ledger = Ledger(Path(data_dir or root / "data"))
        saved = self.ledger.load_state("settings", {})
        saved["live_enabled"] = mode == "live"
        # Live entry authorization does not persist across process restarts.
        if mode == "live":
            saved["enabled"] = False
        self.settings = Settings(**saved)
        self.client = KalshiClient(root / "keys.txt")
        self.spot = SpotFeed(self.client)
        self.features = FeatureState(grid_seconds=self.settings.grid_seconds, fast_half_life=self.settings.fast_half_life,
                                     slow_half_life=self.settings.slow_half_life)
        self.ledger.max_bytes = int(self.settings.max_data_gb * 1024**3)
        self.ledger.retention_days = self.settings.retention_days
        self.broker = Broker(self.ledger, self.client, self.settings.model_dump(), mode)
        self.accept_unvalidated = accept_unvalidated
        self.stop = asyncio.Event()
        self.lock = asyncio.Lock()
        self.markets, self.rows = [], []
        self.market_cache = {}
        self.series = {}
        self.account = {"blocked": True, "reason": "Checking account"}
        self.status = "Starting data feeds"
        self.last_error = None
        self.last_cycle = 0.0
        self.last_good_cycle = 0.0
        self.latency_ms = 0.0
        self.history = deque(maxlen=720)
        self.weights = self.ledger.load_state("weights", {"fast": 0.4, "slow": 0.4, "stress": 0.2})
        self.model_version = self.ledger.load_state("model_version", 1)
        self.predictions = self.ledger.load_state("pending_predictions", {})
        self.adaptation = self.ledger.load_state("adaptation", {"events": 0, "last_event": None, "scores": {}})
        self.last_entry = self.ledger.load_state(f"last_entry:{mode}", 0)
        self.entry_counts = self.ledger.load_state(f"entry_counts:{mode}", {})
        self.refresh_trade_counters()
        self.next_discovery = self.next_reconcile = self.next_settlement = self.next_snapshot = 0.0
        self.disk_ok = True

    def readiness(self):
        trades = self.ledger.trades(limit=10000, mode="paper")
        grouped = {}
        for trade in trades:
            event = trade.get("event_ticker") or trade.get("ticker", "").rsplit("-T", 1)[0]
            grouped[event] = grouped.get(event, 0.0) + float(trade.get("pnl", 0))
        vals = list(grouped.values())
        n = len(vals)
        avg = sum(vals) / n if n else 0.0
        sd = math.sqrt(sum((x - avg)**2 for x in vals) / (n - 1)) if n > 1 else 0.0
        lower = avg - 2.0 * sd / math.sqrt(n) if n > 1 else None
        passed = len(trades) >= 50 and n >= 20 and lower is not None and lower > 0
        return {"passed": passed, "paper_trades": len(trades), "events": n, "event_mean_pnl": avg,
                "event_mean_lower_bound": lower, "override": self.accept_unvalidated,
                "note": "Screening gate: 50 paper trades, 20 events, positive event mean minus 2 standard errors. This is not proof of a persistent edge."}

    async def apply(self, changes, expected_version):
        async with self.lock:
            if expected_version != self.settings.version:
                raise ValueError("Settings changed since this form opened. Refresh and review again.")
            if set(changes) & {"enabled", "live_enabled"}:
                raise ValueError("Use trading controls to start or pause entries")
            updated = Settings(**(self.settings.model_dump() | changes))
            with self.ledger.transaction():
                self.ledger.save_state("settings", updated.model_dump())
                self.ledger.event("settings_applied", {"before": self.settings.version, "after": updated.version, "changes": changes})
            self.settings = updated
            self.broker.settings = updated.model_dump()
            self.ledger.max_bytes = int(updated.max_data_gb * 1024**3)
            self.ledger.retention_days = updated.retention_days
            if set(changes) & {"grid_seconds", "fast_half_life", "slow_half_life"}:
                self.features = FeatureState(grid_seconds=updated.grid_seconds, fast_half_life=updated.fast_half_life,
                                             slow_half_life=updated.slow_half_life)
                self.ledger.event("feature_warmup_reset", {"reason": "Sampling or volatility memory changed"})
            return self.settings.model_dump()

    async def control(self, action):
        async with self.lock:
            if action == "start":
                if self.mode == "live" and not (self.readiness()["passed"] or self.accept_unvalidated):
                    raise ValueError("Live research gate has not passed. Continue paper trading and review the results.")
                if self.mode == "live" and self.account.get("blocked", True):
                    raise ValueError(self.account.get("reason", "Account reconciliation is not ready"))
            elif action != "pause":
                raise ValueError("Unknown control")
            self.settings = Settings(**(self.settings.model_dump() | {"enabled": action == "start"}))
            self.broker.settings = self.settings.model_dump()
            self.ledger.save_state("settings", self.settings.model_dump())
            self.ledger.event("entry_control", {"action": action, "mode": self.mode})

    async def run(self):
        tasks = [asyncio.create_task(self.spot.run(self.stop)), asyncio.create_task(self.maintenance()),
                 asyncio.create_task(self.reference_collector()), asyncio.create_task(self.settlement_loop())]
        try:
            while not self.stop.is_set():
                began = time.monotonic()
                try:
                    async with self.lock:
                        await self.cycle()
                    self.last_good_cycle = time.time()
                    self.last_error = None
                except Exception as exc:
                    # Exception class alone prevents HTTP/signing objects leaking credentials.
                    self.last_error = type(exc).__name__
                    self.status = "Data or execution error; entries suspended for this cycle"
                    self.ledger.event("cycle_error", {"type": self.last_error})
                self.last_cycle = time.time()
                self.latency_ms = (time.monotonic() - began) * 1000
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=max(0.05, 2 - (time.monotonic() - began)))
                except TimeoutError:
                    pass
        finally:
            self.stop.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.ledger.flush()
            await self.client.close()
            self.ledger.close()

    async def maintenance(self):
        while not self.stop.is_set():
            try:
                health = await asyncio.to_thread(self.ledger.maintain)
                self.disk_ok = not health["storage_pressure"]
            except Exception as exc:
                self.disk_ok = False
                self.ledger.event("storage_error", {"type": type(exc).__name__})
            try:
                await asyncio.wait_for(self.stop.wait(), 60)
            except TimeoutError:
                pass

    async def reference_collector(self):
        last_ts = 0
        while not self.stop.is_set():
            try:
                recent = [p for p in self.spot.history if p["ts"] > last_ts]
                for point in recent:
                    saved = self.ledger.append_snapshot({"kind": "reference", "ts": point["received_ts"],
                        "source_ts": point["ts"], "spot": point["price"], "spot_source": point["source"], "official": True})
                    self.disk_ok = self.disk_ok and saved
                    last_ts = point["ts"]
            except Exception as exc:
                self.disk_ok = False
                self.ledger.event("reference_storage_error", {"type": type(exc).__name__})
            try:
                await asyncio.wait_for(self.stop.wait(), .5)
            except TimeoutError:
                pass

    async def settlement_loop(self):
        while not self.stop.is_set():
            try:
                await self.settlements(time.time())
            except Exception as exc:
                self.ledger.event("settlement_check_error", {"type": type(exc).__name__})
            try:
                await asyncio.wait_for(self.stop.wait(), 30)
            except TimeoutError:
                pass

    async def cycle(self):
        now = time.time()
        cfg = self.settings.model_dump()
        if now >= self.next_reconcile:
            self.account = await self.broker.reconcile()
            self.refresh_trade_counters()
            self.next_reconcile = now + 15
        if now >= self.next_discovery or any(m["close_time"] <= now for m in self.markets):
            if not self.series:
                self.series = await self.client.get_series()
            previous = self.markets[0]["event_ticker"] if self.markets else None
            self.markets = await self.client.discover(now=now)
            self.market_cache.update({m["ticker"]: m for m in self.markets})
            owned_tickers = {p["ticker"] for p in self.ledger.positions(mode=self.mode)}
            self.market_cache = {k: v for k, v in self.market_cache.items()
                                 if v["close_time"] > now - 3600 or k in owned_tickers}
            current = self.markets[0]["event_ticker"] if self.markets else None
            if current and current != previous:
                self.ledger.event("hour_rollover", {"event": current, "close_time": self.markets[0]["close_time"]})
            self.next_discovery = now + 15
        latest = self.spot.latest
        if latest:
            self.features.add(latest)
        feature = self.features.summary()
        price = float(latest["price"]) if latest else 0
        tracked = sorted(self.markets, key=lambda m: abs(m["strike"] - price))[:cfg["tracked_strikes"]]
        positions = self.ledger.positions(mode=self.mode)
        for pos in positions:
            if pos["ticker"] not in {m["ticker"] for m in tracked}:
                market = self.market_cache.get(pos["ticker"])
                if not market:
                    market = await self.client.get_market(pos["ticker"])
                    self.market_cache[pos["ticker"]] = market
                if market["close_time"] > now:
                    tracked.append(market)
        semaphore = asyncio.Semaphore(4)
        async def fetch(m):
            async with semaphore:
                return await self.client.quote(m)
        results = await asyncio.gather(*(fetch(m) for m in tracked), return_exceptions=True)
        rows, best = [], []
        snapshot_due = now >= self.next_snapshot
        freshness = bool(latest and 0 <= now - latest["ts"] <= cfg["max_spot_age_seconds"])
        for market, quote in zip(tracked, results):
            if isinstance(quote, Exception):
                rows.append({**market, "error": "Order book unavailable"})
                continue
            evaluated_at = time.time()
            values = estimate(market, feature, cfg, weights=self.weights,
                              official_samples=self.spot.history, now=evaluated_at)
            candidate = choose_entry(market, quote, values, cfg) if freshness else None
            row = {**market, **quote, "model": values, "candidate": candidate}
            rows.append(row)
            for pos in positions:
                if pos["ticker"] == market["ticker"]:
                    await self.manage_exit(pos, market, quote, values, now)
            if candidate and market["close_time"] > now + cfg["entry_cutoff_seconds"]:
                best.append((candidate.get("net_ev", 0), market, quote, candidate))
            if snapshot_due:
                saved = self.ledger.append_snapshot({**market, **quote, "ts": evaluated_at,
                    "quote_ts": quote["ts"], "kind": "market", "spot": price,
                    "spot_ts": latest.get("ts") if latest else None,
                    "spot_source": latest.get("source") if latest else None,
                    "official": latest.get("official", False) if latest else False,
                    "p_yes": values.get("p_yes"), "components": values.get("components", {}),
                    "features": feature, "config_version": self.settings.version, "model_version": self.model_version,
                    "model": values, "candidate": candidate})
                self.disk_ok = self.disk_ok and saved
            # One eligible pre-close forecast per strike per event; never overwrite with later information.
            event = market["event_ticker"]
            if freshness and values.get("valid") and market["close_time"] - now > cfg["entry_cutoff_seconds"]:
                self.predictions.setdefault(event, {}).setdefault(market["ticker"], {
                    "ts": now, "close_time": market["close_time"], "components": values.get("components", {}),
                    "result": None})
        self.rows = sorted(rows, key=lambda r: r["strike"])
        if snapshot_due:
            self.next_snapshot = now + cfg["snapshot_seconds"]
            self.ledger.save_state("pending_predictions", self.predictions)
            if latest:
                self.history.append({"ts": now, "price": price})
        block = self.entry_block(now, feature, freshness)
        self.status = block or ("Scanning for a fee-adjusted opportunity" if not best else "Opportunity meets research thresholds")
        if not block and best:
            _, market, quote, candidate = max(best, key=lambda item: item[0])
            result = await self.broker.execute(market, quote, candidate["side"], "buy",
                                              candidate["quantity"], candidate["price"], "model_entry")
            if result.get("filled_quantity", 0) > 0 or result.get("status") in {"filled", "partially_filled"}:
                self.last_entry = now
                hour = str(int(now // 3600))
                self.entry_counts = {k: v for k, v in self.entry_counts.items() if int(k) >= int(hour) - 24}
                self.entry_counts[hour] = self.entry_counts.get(hour, 0) + 1
                self.ledger.save_state(f"last_entry:{self.mode}", self.last_entry)
                self.ledger.save_state(f"entry_counts:{self.mode}", self.entry_counts)

    def entry_block(self, now, feature, freshness):
        cfg = self.settings
        if not cfg.enabled:
            return "Entries paused · collection and position management continue"
        if not self.disk_ok:
            return "Storage maintenance failed · entries paused"
        if self.account.get("blocked", True):
            return self.account.get("reason", "Account reconciliation pending")
        if not freshness:
            return "Waiting for a fresh Ethereum price"
        if feature.get("samples", 0) < cfg.min_samples:
            return f"Warming up · {feature.get('samples', 0)} / {cfg.min_samples} return observations"
        if not self.markets:
            return "Waiting for the exact next hourly market"
        if now - self.last_entry < cfg.cooldown_seconds:
            return "Trade cooldown active"
        if self.entry_counts.get(str(int(now // 3600)), 0) >= cfg.max_trades_per_hour:
            return "Hourly trade limit reached"
        if self.mode == "live" and not (self.readiness()["passed"] or self.accept_unvalidated):
            return "Live research gate has not passed"
        return None

    def refresh_trade_counters(self):
        """Rebuild limits from durable fills, including fills learned after a lost response."""
        counts = {}
        last = self.last_entry
        cutoff = time.time() - 86400
        for order in self.ledger.orders():
            if order.get("mode") != self.mode or order.get("action") != "buy" or order.get("applied_quantity", 0) <= 0:
                continue
            stamp = order["ts"]
            last = max(last, stamp)
            if stamp >= cutoff:
                hour = str(int(stamp // 3600))
                counts[hour] = counts.get(hour, 0) + 1
        self.last_entry = last
        self.entry_counts = counts

    async def manage_exit(self, pos, market, quote, values, now):
        cfg = self.settings
        if now - quote["ts"] > cfg.max_quote_age_seconds:
            return
        bid = quote.get(f"{pos['side']}_bid")
        if bid is None:
            return
        q = pos["quantity"]
        expected_fee = fee(q, bid, max(cfg.fee_multiplier, market.get("fee_multiplier", 1)))
        proceeds = q * max(0, bid - cfg.slippage_cents / 100) - expected_fee
        cost = pos.get("cost", q * pos["entry_price"] + pos.get("entry_fee", 0))
        roi = (proceeds - cost) / cost if cost else 0
        reason = None
        if roi >= cfg.take_profit_roi:
            reason = "take_profit"
        elif roi <= -cfg.stop_loss_roi:
            reason = "stop_loss"
        elif now - pos["opened_at"] >= cfg.max_hold_seconds:
            reason = "max_hold"
        elif market["close_time"] - now <= cfg.exit_buffer_seconds:
            probability = values.get("p_low") if pos["side"] == "yes" else 1 - values.get("p_high", 1)
            if not (cfg.allow_settlement and values.get("valid") and not values.get("basis_warning")
                    and probability is not None and probability * q > proceeds + cfg.min_edge * q):
                reason = "expiry_buffer"
        if reason:
            tick = market.get("tick_size", .01)
            limit = max(tick, math.floor((bid - cfg.slippage_cents / 100 + 1e-9) / tick) * tick)
            await self.broker.execute(market, quote, pos["side"], "sell", q, limit, reason)

    async def settlements(self, now):
        positions = [p for p in self.ledger.positions(mode=self.mode) if p["close_time"] <= now]
        due = {event: dict(records) for event, records in self.predictions.items()
               if records and max(r["close_time"] for r in records.values()) <= now}
        for event, records in list(due.items()):
            if max(r["close_time"] for r in records.values()) < now - 7 * 86400:
                self.predictions.pop(event, None)
                due.pop(event)
                self.ledger.event("unscored_event_expired", {"event": event, "reason": "No official outcome after seven days"})
        tickers = {p["ticker"] for p in positions} | {ticker for records in due.values() for ticker in records}
        results = {}
        # Read results off the decision path; failures are retried next pass.
        for ticker in sorted(tickers):
            try:
                result = (await self.client.get_market(ticker)).get("result")
                if result in {"yes", "no"}:
                    results[ticker] = result
            except Exception:
                continue
        async with self.lock:
            for pos in positions:
                if pos["ticker"] in results:
                    await self.broker.settle(pos, results[pos["ticker"]])
            self.apply_outcomes(due, results)

    def apply_outcomes(self, due, results):
        # Score each event once only after every sampled strike has an official result.
        changed = False
        for event in due:
            records = self.predictions.get(event, {})
            if not records:
                continue
            for ticker, record in records.items():
                if record.get("result") is None and ticker in results:
                    record["result"] = int(results[ticker] == "yes")
            if any(r.get("result") is None for r in records.values()):
                continue
            losses = {name: sum((float(r["components"].get(name, .5)) - r["result"])**2
                                for r in records.values()) / len(records) for name in self.weights}
            self.adaptation["events"] += 1
            self.adaptation.update(last_event=event, scores=losses)
            if self.adaptation["events"] >= self.settings.adaptation_min_events:
                raw = {k: max(.10, min(.70, w * math.exp(-self.settings.adaptation_rate * losses[k])))
                       for k, w in self.weights.items()}
                total = sum(raw.values())
                self.weights = {k: v / total for k, v in raw.items()}
                self.model_version += 1
            self.ledger.event("event_scored", {"event": event, "brier": losses, "weights": self.weights,
                                              "model_version": self.model_version, "strikes": len(records)})
            del self.predictions[event]
            changed = True
        if changed:
            with self.ledger.transaction():
                for key, val in [("weights", self.weights), ("model_version", self.model_version),
                                 ("adaptation", self.adaptation), ("pending_predictions", self.predictions)]:
                    self.ledger.save_state(key, val)

    def state(self):
        return {"ts": time.time(), "mode": self.mode, "status": self.status, "last_error": self.last_error,
                "last_cycle": self.last_cycle, "last_good_cycle": self.last_good_cycle, "latency_ms": self.latency_ms,
                "spot": self.spot.latest, "feed": self.spot.status, "features": self.features.summary(),
                "markets": self.rows, "event": self.markets[0] if self.markets else None,
                "positions": self.ledger.positions(mode=self.mode), "stats": self.ledger.stats(mode=self.mode),
                "trades": self.ledger.trades(limit=100, mode=self.mode), "events": self.ledger.list_events(limit=50),
                "account": self.account, "settings": self.settings.model_dump(), "config_version": self.settings.version,
                "weights": self.weights, "model_version": self.model_version, "adaptation": self.adaptation,
                "readiness": self.readiness(), "history": list(self.history), "disk_ok": self.disk_ok,
                "research_status": "Unvalidated price-convergence hypothesis; paper fills are simulations"}
