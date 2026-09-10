"""Conservative paper fills and durable, fail-closed live execution.

Never repeats a submission after transport ambiguity. Cumulative confirmed fills
and their cash/position changes are committed in the same SQLite transaction.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
import time
import uuid

from engine.kalshi import OrderRejected


TERMINAL = {"filled", "executed", "canceled", "cancelled", "rejected", "settled"}


def _number(value, label="number"):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite {label}")
    return value


def _integer(value, label="quantity"):
    value = _number(value, label)
    if value < 0 or value != int(value):
        raise ValueError(f"{label} must be a nonnegative integer")
    return int(value)


def _fee(quantity, price, multiplier=1):
    value = Decimal("0.07") * Decimal(str(quantity)) * Decimal(str(price)) * (1 - Decimal(str(price)))
    return float((value * Decimal(str(multiplier)) * 100).to_integral_value(rounding=ROUND_CEILING) / 100)


def _reserved_fee(quantity, price, multiplier=1):
    # Separate fills can round each fee upward. Reserve the integer-contract
    # worst case rather than assuming the order fills in one match.
    return round(quantity * _fee(1, price, multiplier), 8)


class Broker:
    def __init__(self, ledger, client, settings, mode="paper"):
        if mode not in {"paper", "live"}:
            raise ValueError("Broker mode must be paper or live")
        self.ledger, self.client, self.settings, self.mode = ledger, client, settings, mode
        self._lock = asyncio.Lock()
        self._reconciled = False
        self._balance = None
        self._blocked_reason = "Startup reconciliation required" if mode == "live" else ""
        if mode == "paper" and ledger.load_state("paper:cash") is None:
            ledger.save_state("paper:cash", 1000.0)

    def _pending(self):
        return [o for o in self.ledger.orders(True) if o.get("mode") == self.mode]

    def _reject(self, reason):
        self.ledger.event("order_rejected", {"mode": self.mode, "reason": reason})
        return {"status": "rejected", "reason": reason, "filled_quantity": 0}

    async def execute(self, market, quote, side, action, quantity, price, reason):
        async with self._lock:
            try:
                quantity = _integer(quantity)
                price = _number(price, "limit price")
                if quantity <= 0 or not 0 < price < 1 or side not in {"yes", "no"} or action not in {"buy", "sell"}:
                    return self._reject("Invalid side, action, quantity, or limit price")
                now = time.time()
                ticker = market["ticker"]
                if quote.get("ticker") != ticker or not 0 <= now - _number(quote["ts"]) <= self.settings.get("max_quote_age_seconds", 5):
                    return self._reject("Quote missing, stale, or mismatched")
                close_time = _number(market["close_time"])
                if close_time <= now or market.get("status", "open") not in {"open", "active"}:
                    return self._reject("Market closed or unavailable")
                if action == "buy" and close_time - now <= self.settings.get("entry_cutoff_seconds", 180):
                    return self._reject("Entry cutoff reached")
                multiplier = max(_number(self.settings.get("fee_multiplier", 1)),
                                 _number(market.get("fee_multiplier", 1)))
                if multiplier <= 0:
                    return self._reject("Invalid fee multiplier")
                tick = _number(market.get("tick_size", .01))
                if tick <= 0 or abs(price / tick - round(price / tick)) > 1e-7:
                    return self._reject("Limit price must match market tick size")
                if self.mode == "live":
                    if self.settings.get("live_enabled") is not True:
                        return self._reject("Live execution is disabled")
                    result = await self._reconcile()
                    if action == "buy" and result["blocked"]:
                        return self._reject(result["reason"])
                    if action == "sell" and any(s in result["reason"] for s in
                            ("positions differ", "unavailable", "Unmatched external")):
                        return self._reject(result["reason"])
                pending = self._pending()
                positions = self.ledger.positions(self.mode)
                position = next((p for p in positions if p["ticker"] == ticker and p["side"] == side), None)
                if action == "sell":
                    reserved_size = sum(o["quantity"] - o.get("applied_quantity", 0) for o in pending
                                        if o["ticker"] == ticker and o["side"] == side and o["action"] == "sell")
                    if position is None or quantity > position["quantity"] - reserved_size:
                        return self._reject("Exit exceeds owned, unreserved contracts")
                    if any(o["ticker"] == ticker and o["side"] == side and o["action"] == "buy" for o in pending):
                        return self._reject("Entry fill unresolved; wait before exiting")
                else:
                    if market.get("fractional_trading_enabled", False):
                        return self._reject("Fractional-trading markets require a supported execution upgrade")
                    if pending:
                        return self._reject("Unresolved submission or working order blocks new entries")
                    if any(p["ticker"] == ticker and p["side"] != side for p in positions):
                        return self._reject("Opposite side position must be exited first")
                    cost = quantity * price + _reserved_fee(quantity, price, multiplier)
                    reserved = sum(o.get("reserved_cost", 0) for o in pending if o["action"] == "buy")
                    if cost > self.settings.get("max_trade_dollars", 2) + 1e-9:
                        return self._reject("Trade cost including fees exceeds maximum")
                    exposure = sum(p["cost"] for p in positions) + reserved
                    if exposure + cost > self.settings.get("max_exposure_dollars", 6) + 1e-9:
                        return self._reject("Global exposure budget exceeded")
                    event_exposure = sum(p["cost"] for p in positions if p.get("event_ticker") == market.get("event_ticker"))
                    event_exposure += sum(o.get("reserved_cost", 0) for o in pending if o.get("event_ticker") == market.get("event_ticker") and o["action"] == "buy")
                    if event_exposure + cost > self.settings.get("max_event_exposure_dollars", self.settings.get("max_exposure_dollars", 6)) + 1e-9:
                        return self._reject("Event exposure budget exceeded")
                    cash = self.ledger.load_state("paper:cash", 1000) if self.mode == "paper" else self._balance
                    if cash is None or cost + reserved > cash + 1e-9:
                        return self._reject("Insufficient available cash including fees")
                    if self.ledger.stats(self.mode)["daily_pnl"] <= -self.settings.get("daily_loss_limit", 10):
                        return self._reject("Daily realized loss limit reached")
                identity = str(uuid.uuid4())
                order = {"id": identity, "client_order_id": identity, "order_id": None, "ts": now,
                         "mode": self.mode, "ticker": ticker, "event_ticker": market.get("event_ticker", ""),
                         "exchange_index": market.get("exchange_index", 2), "close_time": close_time,
                         "side": side, "action": action, "quantity": quantity, "price": price, "reason": reason,
                         "status": "intent", "applied_quantity": 0, "applied_notional": 0.0, "applied_fees": 0.0,
                         "filled_quantity": 0, "remaining_quantity": quantity,
                         "reserved_cost": quantity * price + _reserved_fee(quantity, price, multiplier) if action == "buy" else 0}
                self.ledger.put_order(order)
                self.ledger.flush()
                if self.mode == "paper":
                    book_price = quote.get(f"{side}_{'ask' if action == 'buy' else 'bid'}")
                    size = quote.get(f"{side}_{'ask' if action == 'buy' else 'bid'}_size")
                    if book_price is None or size is None:
                        response = {"status": "canceled", "filled_quantity": 0, "remaining_quantity": quantity,
                                    "average_price": None, "fees": 0, "economics_complete": True}
                    else:
                        observed = _number(book_price)
                        if not 0 < observed < 1:
                            raise ValueError("Invalid executable book price")
                        slip = _number(self.settings.get("slippage_cents", 1)) / 100
                        adjusted = Decimal(str(observed)) + Decimal(str(slip)) * (1 if action == "buy" else -1)
                        units = adjusted / Decimal(str(tick))
                        fill_price = float(units.to_integral_value(rounding=ROUND_CEILING if action == "buy" else ROUND_FLOOR) * Decimal(str(tick)))
                        executable = 0 < fill_price < 1 and (fill_price <= price + 1e-9 if action == "buy" else fill_price >= price - 1e-9)
                        filled = min(quantity, _integer(size, "book size")) if executable else 0
                        response = {"status": "filled" if filled == quantity else "canceled", "filled_quantity": filled,
                                    "remaining_quantity": quantity - filled, "average_price": fill_price if filled else None,
                                    "fees": _fee(filled, fill_price, multiplier) if filled else 0, "economics_complete": True}
                    self._apply_response(order, response)
                    return self._public(order)
                order["status"] = "submitting"
                self.ledger.put_order(order)
                self.ledger.flush()
                try:
                    response = await self.client.submit(ticker=ticker, side=side, action=action, quantity=quantity,
                        price=price, client_order_id=identity, exchange_index=order["exchange_index"])
                    self._apply_response(order, response)
                except asyncio.CancelledError:
                    self._unknown(order, "Submission interrupted; lookup required")
                    raise
                except OrderRejected:
                    order["status"], order["reserved_cost"] = "rejected", 0.0
                    self.ledger.put_order(order)
                    self.ledger.event("exchange_rejected", {"client_order_id": identity})
                except Exception:
                    self._unknown(order, "Submission outcome or fill economics uncertain; lookup required")
                self._reconciled = False
                return self._public(order)
            except (ValueError, KeyError, TypeError) as exc:
                if self.mode == "paper" and "order" in locals() and order.get("status") == "intent":
                    order["status"], order["reserved_cost"] = "canceled", 0
                    self.ledger.put_order(order)
                return self._reject(str(exc))

    def _public(self, order):
        return {k: v for k, v in order.items() if k != "raw"}

    def _unknown(self, order, reason):
        order["status"], order["error"] = "unknown", reason
        self.ledger.put_order(order)
        self.ledger.flush()
        self._blocked_reason = reason
        self.ledger.event("submission_uncertain", {"client_order_id": order["id"], "reason": reason})

    def _apply_response(self, order, response):
        if response.get("client_order_id") not in {None, "", order["client_order_id"]}:
            raise ValueError("Order response identity mismatch")
        if response.get("economics_complete") is False:
            raise ValueError("Fill economics not yet complete")
        filled = _integer(response.get("filled_quantity", 0), "confirmed fill quantity")
        if filled and self.mode == "live" and response.get("economics_complete") is not True:
            raise ValueError("Live fill economics must be explicitly verified")
        previous = order.get("applied_quantity", 0)
        if filled < previous or filled > order["quantity"]:
            raise ValueError("Nonmonotonic or excessive cumulative fill")
        average = response.get(f"average_price_{order['side']}")
        if average is None:
            average = response.get("average_price")
        average = _number(average, "actual fill average") if filled else 0.0
        if filled and not 0 <= average <= 1:
            raise ValueError("Invalid actual fill average")
        if filled and response.get("fees") is None:
            raise ValueError("Actual fee total missing")
        fees = _number(response.get("fees", 0), "fee total")
        if fees < 0 or fees + 1e-8 < order.get("applied_fees", 0):
            raise ValueError("Invalid or regressing cumulative fees")
        notional = filled * average
        delta_quantity = filled - previous
        delta_notional = notional - order.get("applied_notional", 0)
        delta_fees = fees - order.get("applied_fees", 0)
        if delta_notional < -1e-8 or delta_notional > delta_quantity + 1e-8:
            raise ValueError("Invalid cumulative notional")
        if not delta_quantity and (abs(delta_notional) > 1e-8 or abs(delta_fees) > 1e-8):
            raise ValueError("Late economic revision requires review")
        status = str(response.get("status", "unknown")).lower()
        if status in {"resting", "open", "pending", "partially_filled"}:
            status = "pending"
        elif status in {"filled", "executed"}:
            if filled != order["quantity"]:
                raise ValueError("Terminal fill count inconsistent with requested quantity")
            status = "filled"
        elif status in {"cancelled", "canceled", "rejected"}:
            status = "canceled" if status != "rejected" else "rejected"
        else:
            status = "unknown"
        if delta_quantity:
            incremental_price = delta_notional / delta_quantity
            if order["action"] == "buy" and incremental_price > order["price"] + 1e-7:
                raise ValueError("Confirmed buy fill exceeded limit")
            if order["action"] == "sell" and incremental_price < order["price"] - 1e-7:
                raise ValueError("Confirmed sell fill violated limit")
        updated = dict(order)
        with self.ledger.transaction():
            if delta_quantity:
                self._book_fill(order, delta_quantity, delta_notional, delta_fees, filled)
            updated.update({"order_id": response.get("order_id") or order.get("order_id"), "status": status,
                          "filled_quantity": filled, "remaining_quantity": order["quantity"] - filled,
                          "applied_quantity": filled, "applied_notional": notional, "applied_fees": fees,
                          "average_price": average if filled else None, "fees": fees,
                          "updated_at": time.time()})
            if status in TERMINAL:
                updated["reserved_cost"] = 0.0
            elif order["action"] == "buy":
                updated["reserved_cost"] = max(0.0, order["reserved_cost"] - delta_notional - delta_fees)
            self.ledger.put_order(updated)
        order.update(updated)

    def _book_fill(self, order, quantity, notional, fee, cumulative):
        position_id = f"{self.mode}:{order['ticker']}:{order['side']}"
        position = next((p for p in self.ledger.positions(self.mode) if p["id"] == position_id), None)
        if order["action"] == "buy":
            position = position or {"id": position_id, "mode": self.mode, "ticker": order["ticker"],
                "event_ticker": order["event_ticker"], "side": order["side"], "quantity": 0,
                "entry_price": 0.0, "entry_fee": 0.0, "cost": 0.0, "opened_at": time.time(),
                "close_time": order["close_time"], "exchange_index": order["exchange_index"]}
            total = position["quantity"] + quantity
            position["entry_price"] = (position["entry_price"] * position["quantity"] + notional) / total
            position["entry_fee"] += fee
            position["quantity"] = total
            position["cost"] += notional + fee
            self.ledger.save_position(position)
            cash_delta = -notional - fee
        else:
            if position is None or quantity > position["quantity"]:
                raise ValueError("Confirmed exit exceeds owned position")
            fraction = quantity / position["quantity"]
            entry_fee = position["entry_fee"] * fraction
            basis = position["cost"] * fraction
            self.ledger.record_trade({"id": f"{order['id']}:{cumulative}", "ts": time.time(), "mode": self.mode,
                "ticker": order["ticker"], "event_ticker": order["event_ticker"], "side": order["side"],
                "quantity": quantity, "entry_price": position["entry_price"], "exit_price": notional / quantity,
                "fees": entry_fee + fee, "pnl": notional - fee - basis, "reason": order["reason"],
                "opened_at": position["opened_at"]})
            position["quantity"] -= quantity
            position["entry_fee"] -= entry_fee
            position["cost"] -= basis
            if position["quantity"]:
                self.ledger.save_position(position)
            else:
                self.ledger.remove_position(position_id)
            cash_delta = notional - fee
        if self.mode == "paper":
            cash = self.ledger.load_state("paper:cash", 1000) + cash_delta
            if cash < -1e-8:
                raise ValueError("Fill would overdraw paper account")
            self.ledger.save_state("paper:cash", cash)
        self.ledger.event("fill", {"mode": self.mode, "client_order_id": order["id"], "ticker": order["ticker"],
            "side": order["side"], "action": order["action"], "quantity": quantity, "price": notional / quantity, "fee": fee})

    async def reconcile(self):
        async with self._lock:
            return await self._reconcile()

    async def _reconcile(self):
        if self.mode == "paper":
            # A paper intent has no exchange side effect and can safely expire on restart.
            for order in self._pending():
                order["status"], order["reserved_cost"] = "canceled", 0
                self.ledger.put_order(order)
            return {"blocked": False, "reason": "", "balance": self.ledger.load_state("paper:cash", 1000),
                    "exposure": self.ledger.stats("paper")["exposure"]}
        reasons = []
        for order in self._pending():
            try:
                response = await self.client.lookup(order["client_order_id"], exchange_index=order.get("exchange_index", 2))
                if response is None:
                    self._unknown(order, "Durable intent not found; exchange outcome remains uncertain")
                else:
                    self._apply_response(order, response)
            except Exception:
                self._unknown(order, "Order reconciliation unavailable or economics inconsistent")
        if self._pending():
            reasons.append("Unresolved submission or working order")
        try:
            portfolio = await self.client.portfolio()
            if not isinstance(portfolio.get("positions"), list) or not isinstance(portfolio.get("orders"), list):
                raise ValueError("Incomplete portfolio reconciliation")
            self._balance = _number(portfolio["balance"], "account balance")
            if self._balance < 0:
                raise ValueError("Negative account balance")
            self.ledger.save_state("live:balance", self._balance)
            expected = {}
            for position in self.ledger.positions("live"):
                key = (position["ticker"], int(position.get("exchange_index", 2)))
                expected[key] = expected.get(key, 0) + position["quantity"] * (1 if position["side"] == "yes" else -1)
            actual = {}
            for position in portfolio.get("positions", []):
                ticker = position.get("ticker") or position.get("market_ticker")
                value = position.get("position_fp", position.get("position", position.get("quantity")))
                count = _number(value, "portfolio position")
                if "position_fp" not in position and "position" not in position and position.get("side") == "no":
                    count *= -1
                key = (ticker, int(position.get("exchange_index", 2)))
                actual[key] = actual.get(key, 0) + count
            if any(abs(actual.get(k, 0) - expected.get(k, 0)) > 1e-8 for k in actual.keys() | expected.keys()):
                reasons.append("Account positions differ from owned ledger positions")
            known = {o.get("client_order_id") for o in self.ledger.orders() if o.get("mode") == "live"}
            known_ids = {o.get("order_id") for o in self.ledger.orders() if o.get("mode") == "live" and o.get("order_id")}
            for order in portfolio.get("orders", []):
                if str(order.get("status", "unknown")).lower() in TERMINAL:
                    continue
                if not ((order.get("client_order_id") and order["client_order_id"] in known)
                        or (order.get("order_id") and order["order_id"] in known_ids)):
                    reasons.append("Unmatched external working order")
                    break
                # Any resting order blocks entry, including an unexpected reappearing terminal order.
                reasons.append("Account has a working order")
        except Exception:
            self._balance = None
            reasons.append("Account reconciliation unavailable or malformed")
        self._blocked_reason = "; ".join(dict.fromkeys(reasons))
        self._reconciled = not reasons
        self.ledger.save_state("live:reconciliation", {"ts": time.time(), "blocked": bool(reasons), "reason": self._blocked_reason})
        return {"blocked": bool(reasons), "reason": self._blocked_reason, "balance": self._balance,
                "exposure": self.ledger.stats("live")["exposure"]}

    async def settle(self, position, result):
        async with self._lock:
            if result not in {"yes", "no"}:
                return self._reject("Settlement requires official yes/no result")
            owned = next((p for p in self.ledger.positions(self.mode) if p["id"] == position.get("id")), None)
            if owned is None:
                return {"status": "already_settled", "filled_quantity": 0}
            if time.time() < owned.get("close_time", math.inf):
                return self._reject("Cannot settle before market close")
            if any(o["ticker"] == owned["ticker"] for o in self._pending()):
                return self._reject("Unresolved order blocks settlement accounting")
            payout = float(owned["side"] == result)
            quantity = owned["quantity"]
            trade = {"id": f"settlement:{owned['id']}:{owned['opened_at']}", "ts": time.time(), "mode": self.mode,
                     "ticker": owned["ticker"], "event_ticker": owned.get("event_ticker", ""), "side": owned["side"],
                     "quantity": quantity, "entry_price": owned["entry_price"], "exit_price": payout,
                     "fees": owned["entry_fee"], "pnl": payout * quantity - owned["cost"], "reason": "settlement",
                     "opened_at": owned["opened_at"]}
            with self.ledger.transaction():
                self.ledger.record_trade(trade)
                self.ledger.remove_position(owned["id"])
                if self.mode == "paper":
                    self.ledger.save_state("paper:cash", self.ledger.load_state("paper:cash", 1000) + payout * quantity)
                self.ledger.event("settlement", trade)
            return {"status": "settled", "pnl": trade["pnl"], "payout": payout * quantity}
