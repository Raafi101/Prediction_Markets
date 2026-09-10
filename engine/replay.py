"""Chronological, delayed executable-book replay. No midpoint or invented depth fills."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math

from engine.config import Settings
from engine.models import choose_entry, estimate, fee


def tick_price(price, tick, buy):
    return float((Decimal(str(price)) / Decimal(str(tick))).to_integral_value(
        rounding=ROUND_CEILING if buy else ROUND_FLOOR) * Decimal(str(tick)))


def replay(rows, settings=None, latency_seconds=1.0):
    cfg = Settings(**(settings or {})).model_dump()
    if latency_seconds < 0 or not math.isfinite(latency_seconds):
        raise ValueError("Latency must be finite and nonnegative")
    positions, pending, trades, decisions = {}, {}, [], 0
    last_ts, last_entry, peak, drawdown, pnl, cash = 0, -math.inf, 0, 0, 0, 1000.0
    counters = defaultdict(int)
    hourly, daily = defaultdict(int), defaultdict(float)
    seen_events = set()

    for row in rows:
        if row.get("kind") == "reference":
            continue
        counters["rows"] += 1
        now, ticker = row.get("ts"), row.get("ticker")
        if not ticker or not isinstance(now, (int, float)) or not math.isfinite(now):
            counters["malformed"] += 1
            continue
        if now < last_ts:
            counters["out_of_order_skipped"] += 1
            continue
        last_ts = now
        for key, old in list(pending.items()):
            if now - old["due"] > cfg["max_quote_age_seconds"]:
                del pending[key]
                counters["expired_without_quote"] += 1
        event = row.get("event_ticker")
        if event:
            seen_events.add(event)
        # Fail closed on data that cannot reconstruct executable depth/provenance.
        required = [f"{side}_{field}" for side in ("yes", "no") for field in ("bid", "ask", "bid_size", "ask_size")]
        if any(row.get(key) is None for key in required) or not row.get("features"):
            counters["incomplete_market_rows"] += 1
            continue
        quote = dict(row, ts=row.get("quote_ts", now))
        fresh = 0 <= now - quote["ts"] <= cfg["max_quote_age_seconds"]
        close, tick = row["close_time"], row.get("tick_size", .01)
        slip = cfg["slippage_cents"] / 100
        multiplier = max(row.get("fee_multiplier", 1), cfg["fee_multiplier"])
        intent = pending.get(ticker)
        if intent and now >= intent["due"]:
            del pending[ticker]
            action, side = intent["action"], intent["side"]
            size = max(0, int(row[f"{side}_{'ask' if action == 'buy' else 'bid'}_size"]))
            raw_price = Decimal(str(row[f"{side}_{'ask' if action == 'buy' else 'bid'}"]))
            price = tick_price(raw_price + Decimal(str(slip)) * (1 if action == "buy" else -1), tick, action == "buy")
            executable = fresh and now < close and now - intent["due"] <= cfg["max_quote_age_seconds"] and 0 < price < 1
            executable = executable and (price <= intent["limit"] + 1e-9 if action == "buy" else price >= intent["limit"] - 1e-9)
            q = min(intent["quantity"], size) if executable else 0
            if q:
                paid = q * fee(1, price, multiplier)  # Conservative fragmented-fill reserve.
                if action == "buy":
                    cost = q * price + paid
                    if cost > cfg["max_trade_dollars"] + 1e-9 or cost > cash:
                        counters["budget_rejected"] += 1
                        continue
                    positions[ticker] = {"ticker": ticker, "event_ticker": event, "side": side, "quantity": q,
                                         "entry_price": price, "entry_fee": paid, "cost": cost, "opened_at": now}
                    cash -= cost
                    last_entry = now
                    hourly[int(now // 3600)] += 1
                    counters["entry_fills"] += 1
                else:
                    position = positions[ticker]
                    fraction = q / position["quantity"]
                    basis = position["cost"] * fraction
                    entry_fee = position["entry_fee"] * fraction
                    net = q * price - paid - basis
                    trades.append({"ts": now, "ticker": ticker, "event_ticker": event, "side": side,
                        "quantity": q, "entry_price": position["entry_price"], "exit_price": price,
                        "pnl": net, "fees": paid + entry_fee, "reason": intent["reason"]})
                    cash += q * price - paid
                    pnl += net
                    daily[int(now // 86400)] += net
                    peak = max(peak, pnl)
                    drawdown = max(drawdown, peak - pnl)
                    position["quantity"] -= q
                    position["cost"] -= basis
                    position["entry_fee"] -= entry_fee
                    if not position["quantity"]:
                        del positions[ticker]
                counters["filled_contracts"] += q
            else:
                counters["unfilled_ioc"] += 1

        position = positions.get(ticker)
        if position and ticker not in pending and fresh and now < close:
            side, q = position["side"], position["quantity"]
            bid = row[f"{side}_bid"]
            limit = tick_price(max(tick, bid - slip), tick, False)
            proceeds = q * limit - q * fee(1, limit, multiplier)
            roi = (proceeds - position["cost"]) / position["cost"]
            reason = ("take_profit" if roi >= cfg["take_profit_roi"] else
                      "stop_loss" if roi <= -cfg["stop_loss_roi"] else
                      "expiry_buffer" if close - now <= cfg["exit_buffer_seconds"] else
                      "max_hold" if now - position["opened_at"] >= cfg["max_hold_seconds"] else None)
            if reason:
                pending[ticker] = {"due": now + latency_seconds, "action": "sell", "side": side,
                                   "quantity": q, "limit": limit, "reason": reason}
        elif not position and not pending and fresh and now - last_entry >= cfg["cooldown_seconds"]:
            if hourly[int(now // 3600)] >= cfg["max_trades_per_hour"] or daily[int(now // 86400)] <= -cfg["daily_loss_limit"]:
                continue
            values = estimate(row, row["features"], cfg, weights=row.get("model", {}).get("weights"), now=now)
            candidate = choose_entry(row, quote, values, cfg)
            if candidate and sum(p["cost"] for p in positions.values()) + candidate["cost"] <= cfg["max_exposure_dollars"]:
                pending[ticker] = {"due": now + latency_seconds, "action": "buy", "side": candidate["side"],
                    "quantity": candidate["quantity"], "limit": candidate["price"], "reason": "model_entry"}
                decisions += 1

    unresolved_cost = sum(p["cost"] for p in positions.values())
    event_pnl = defaultdict(float)
    for trade in trades:
        event_pnl[trade["event_ticker"]] += trade["pnl"]
    vals = list(event_pnl.values())
    avg = sum(vals) / len(vals) if vals else None
    stderr = math.sqrt(sum((x-avg)**2 for x in vals) / (len(vals)-1) / len(vals)) if len(vals) > 1 else None
    return {"status": "complete_replay" if not positions else "incomplete_exits",
        "assumptions": ["Delayed next recorded executable quote; no same-snapshot fills", "Adverse slippage and per-contract rounded fees",
                        "No passive queue fills", "Unresolved positions are not marked as wins or midpoint exits", "Historical results do not establish future edge"],
        "settings": cfg, "latency_seconds": latency_seconds, "counts": dict(counters), "events_seen": len(seen_events),
        "entry_decisions": decisions, "completed_trades": len(trades), "realized_pnl": round(pnl, 8),
        "cash": round(cash, 8), "max_realized_drawdown": drawdown, "win_rate": sum(t["pnl"] > 0 for t in trades) / len(trades) if trades else None,
        "unresolved_positions": list(positions.values()), "unresolved_cost": unresolved_cost,
        "worst_case_pnl_including_unresolved": pnl - unresolved_cost, "pending_orders_at_end": len(pending),
        "closed_event_count": len(vals), "mean_event_pnl": avg, "event_mean_minus_2se": avg - 2*stderr if stderr is not None else None,
        "trades": trades}
