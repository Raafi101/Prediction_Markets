"""Kalshi V2 transport and reference data. Never automatically retries order writes.

API contracts verified 2026-09-10 against docs.kalshi.com and public KXETHD.
Prices are converted using Decimal at the transport boundary; public values are
finite JSON numbers. All private credentials stay in this server process.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import ssl
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import certifi
import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

PRODUCTION = "https://external-api.kalshi.com/trade-api/v2"
SERIES = "KXETHD"
ONE = Decimal("1")


def tls_context():
    """Verified TLS without inheriting SSLKEYLOGFILE from the desktop host.

    Explicit construction also avoids an OpenSSL keylog-file crash in bundled
    Windows Python. Certificate and hostname verification remain mandatory.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.load_verify_locations(cadata=Path(certifi.where()).read_text(encoding="ascii"))
    return context


class KalshiError(RuntimeError):
    """A sanitized exchange/read/schema failure."""


class CredentialError(KalshiError):
    pass


class OrderRejected(KalshiError):
    """Exchange explicitly rejected this submission; no retry is performed."""


class AmbiguousOrderError(KalshiError):
    """Submission may have reached the exchange: reconcile the same intent."""


def _decimal(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise KalshiError("Invalid numeric exchange data") from None
    if not number.is_finite():
        raise KalshiError("Nonfinite exchange data")
    return number


def _number(value) -> float:
    return float(_decimal(value))


def _quantity(value):
    number = _decimal(value)
    if number < 0:
        raise KalshiError("Negative exchange quantity")
    return int(number) if number == number.to_integral_value() else float(number)


def epoch(value) -> float:
    if isinstance(value, (float, int)):
        number = float(value)
        if not math.isfinite(number):
            raise KalshiError("Invalid exchange timestamp")
        return number
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        raise KalshiError("Invalid exchange timestamp") from None


def next_hour(now: float) -> float:
    return (math.floor(now / 3600) + 1) * 3600.0


def order_direction(side: str, action: str, price: float) -> tuple[str, str]:
    """Map owned outcome and action to V2's single YES order book."""
    if side not in {"yes", "no"} or action not in {"buy", "sell"}:
        raise ValueError("side must be yes/no and action buy/sell")
    amount = _decimal(price)
    if not 0 < amount < ONE:
        raise ValueError("Order price must be strictly between zero and one")
    yes_price = amount if side == "yes" else ONE - amount
    book_side = "bid" if (side == "yes") == (action == "buy") else "ask"
    if yes_price != yes_price.quantize(Decimal("0.0001")):
        raise ValueError("Order price has unsupported precision")
    return book_side, format(yes_price, ".4f")


class ReloadingKeys:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._digest = None
        self._key = None
        self._key_id = None

    def read(self):
        # Read on every authenticated request, so atomic credential replacement
        # takes effect immediately; only expensive PEM parsing is cached.
        try:
            with self.path.open("rb") as handle:
                blob = handle.read(65537)
            if len(blob) > 65536:
                raise ValueError()
            digest = hashlib.sha256(blob).digest()
            if self._digest == digest and self._key is not None:
                return self._key_id, self._key
            text = blob.decode("utf-8-sig")
            pem = re.search(
                r"-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----[\s\S]+?-----END \1-----", text
            )
            if not pem:
                raise ValueError()
            remaining = text[:pem.start()] + text[pem.end():]
            identifiers = set(re.findall(
                r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
                remaining,
            ))
            if len(identifiers) != 1:
                raise ValueError()
            key = serialization.load_pem_private_key(pem.group().encode(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
                raise ValueError()
            self._key_id, self._key, self._digest = identifiers.pop(), key, digest
            return self._key_id, self._key
        except Exception:
            self._digest = self._key = self._key_id = None
            raise CredentialError("keys.txt is missing or invalid; private access stopped") from None

    def headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict:
        key_id, private_key = self.read()
        stamp = str(int(time.time() * 1000) if timestamp_ms is None else timestamp_ms)
        message = (stamp + method.upper() + path.split("?", 1)[0]).encode()
        signature = private_key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": stamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode()}


class KalshiClient:
    def __init__(self, keys_path: Path, base_url: str = PRODUCTION):
        parsed = urlsplit(base_url)
        allowed = {"external-api.kalshi.com", "api.elections.kalshi.com",
                   "external-api.demo.kalshi.co", "demo-api.kalshi.co"}
        if parsed.scheme != "https" or parsed.hostname not in allowed or parsed.path.rstrip("/") != "/trade-api/v2":
            raise ValueError("Use an official Kalshi HTTPS API base URL")
        self.base_url = base_url.rstrip("/")
        self.keys = ReloadingKeys(keys_path)
        self.tls = tls_context()
        self.http = httpx.AsyncClient(verify=self.tls, timeout=httpx.Timeout(8.0, connect=4.0),
                                      limits=httpx.Limits(max_connections=12, max_keepalive_connections=8),
                                      follow_redirects=False)
        self._series = None
        self._series_at = 0.0
        self._markets = {}
        self._intents = {}
        self._event_fees = {}
        self._read_lock = asyncio.Lock()
        self._last_read = 0.0

    async def close(self):
        await self.http.aclose()

    @property
    def ws_url(self):
        if "demo" in self.base_url:
            return "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
        return "wss://external-api-ws.kalshi.com/trade-api/ws/v2"

    async def _request(self, method, path, *, params=None, data=None, private=False, write=False):
        for attempt in range(1 if write else 3):
            if not write:
                async with self._read_lock:
                    delay = 0.06 - (time.monotonic() - self._last_read)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    self._last_read = time.monotonic()
            headers = self.keys.headers(method, "/trade-api/v2" + path) if private else {}
            try:
                response = await self.http.request(method, self.base_url + path, params=params,
                                                   json=data, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError):
                if write:
                    raise AmbiguousOrderError("Order transport interrupted; reconciliation required") from None
                if attempt < 2:
                    await asyncio.sleep(0.25 * 2**attempt)
                    continue
                raise KalshiError("Exchange read transport unavailable") from None
            if response.status_code in {429, 500, 502, 503, 504} and not write and attempt < 2:
                await asyncio.sleep(0.25 * 2**attempt)
                continue
            if response.status_code >= 300:
                if write and response.status_code in {400, 401, 403, 404, 409, 422, 429}:
                    raise OrderRejected(f"Exchange rejected order (HTTP {response.status_code})")
                if write:
                    raise AmbiguousOrderError(f"Uncertain order response (HTTP {response.status_code})")
                raise KalshiError(f"Exchange read failed (HTTP {response.status_code})")
            try:
                result = response.json()
                if not isinstance(result, dict):
                    raise ValueError()
                return result
            except (ValueError, TypeError):
                if write:
                    raise AmbiguousOrderError("Order response unreadable; reconciliation required") from None
                raise KalshiError("Exchange response unreadable") from None
        raise KalshiError("Exchange read unavailable")

    async def _pages(self, path, key, *, params=None, private=False):
        query = dict(params or {})
        query.setdefault("limit", 1000)
        items, seen = [], set()
        for _ in range(100):
            response = await self._request("GET", path, params=query, private=private)
            page = response.get(key)
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise KalshiError("Invalid paginated exchange response")
            items.extend(page)
            cursor = response.get("cursor")
            if not cursor:
                return items
            if not isinstance(cursor, str) or cursor in seen:
                raise KalshiError("Exchange pagination did not advance")
            seen.add(cursor)
            query["cursor"] = cursor
        raise KalshiError("Exchange pagination safety limit reached")

    async def get_series(self):
        result = await self._request("GET", "/series/KXETHD")
        series = result.get("series", {})
        if series.get("ticker") != SERIES or series.get("frequency") != "hourly":
            raise KalshiError("Unexpected KXETHD series identity or frequency")
        if series.get("fee_type") not in {"quadratic", "quadratic_with_maker_fees"}:
            raise KalshiError("Unsupported KXETHD fee schedule")
        info = series.get("product_metadata", {}).get("important_info", {})
        wording = str(info.get("markdown", "")).lower()
        if info.get("id") != "KXETHD-2026-04-09" or not all(part in wording for part in ("60 rti prices", "last minute", "average", "cf benchmarks")):
            raise KalshiError("KXETHD settlement metadata changed; supported-rule review required")
        self._series, self._series_at = series, time.time()
        return series

    def _market(self, raw, multiplier=1.0):
        ticker = raw.get("ticker", "")
        event = raw.get("event_ticker", "")
        if not ticker.startswith(SERIES + "-") or not event.startswith(SERIES + "-"):
            raise KalshiError("Unexpected market series")
        if raw.get("market_type", "binary") != "binary" or raw.get("strike_type") != "greater":
            raise KalshiError("Unsupported market payoff")
        strike = _number(raw.get("floor_strike"))
        ranges = raw.get("price_ranges") or []
        if not ranges:
            raise KalshiError("Market tick grid unavailable")
        tick_size = min(_number(item["step"]) for item in ranges)
        if tick_size <= 0:
            raise KalshiError("Invalid market tick grid")
        market = {"ticker": ticker, "event_ticker": event, "close_time": epoch(raw["close_time"]),
                  "open_time": epoch(raw["open_time"]), "strike": strike, "status": raw["status"],
                  "exchange_index": int(raw["exchange_index"]), "tick_size": tick_size,
                  "fee_multiplier": float(multiplier), "rules": raw.get("rules_primary", "") + " " + raw.get("rules_secondary", ""),
                  "result": raw.get("result") if raw.get("result") in {"yes", "no"} else None,
                  "price_ranges": ranges, "fractional_trading_enabled": bool(raw.get("fractional_trading_enabled", False)),
                  "expiration_value": raw.get("expiration_value") or None}
        self._markets[ticker] = market
        if len(self._markets) > 5000:
            for old_ticker in list(self._markets)[:len(self._markets) - 5000]:
                self._markets.pop(old_ticker, None)
        return market

    async def discover(self, now=None):
        stamp = time.time() if now is None else float(now)
        if self._series is None or time.time() - self._series_at > 300:
            await self.get_series()
        rows = await self._pages("/markets", "markets", params={"series_ticker": SERIES, "status": "open"})
        close = next_hour(stamp)
        chosen = []
        for raw in rows:
            if raw.get("status") not in {"active", "open"}:
                continue
            if epoch(raw["close_time"]) != close or epoch(raw["open_time"]) > stamp:
                continue
            chosen.append(raw)
        events = {raw["event_ticker"] for raw in chosen}
        if len(events) > 1:
            raise KalshiError("Multiple KXETHD events share next hourly close")
        multiplier = _number(self._series.get("fee_multiplier", 1))
        for event in events:
            cached = self._event_fees.get(event)
            if cached is None or time.time() - cached[0] > 60:
                changes = await self._pages("/events/fee_changes", "event_fee_changes", params={"event_ticker": event})
                self._event_fees[event] = (time.time(), changes)
                if len(self._event_fees) > 48:
                    self._event_fees.pop(next(iter(self._event_fees)))
            else:
                changes = cached[1]
            applicable = [c for c in changes if c.get("event_ticker") == event and epoch(c["scheduled_ts"]) <= stamp]
            if applicable:
                newest = max(applicable, key=lambda c: epoch(c["scheduled_ts"]))
                if newest.get("fee_type_override") not in {None, "quadratic", "quadratic_with_maker_fees"}:
                    raise KalshiError("Unsupported event fee override")
                if newest.get("fee_multiplier_override") is not None:
                    multiplier = _number(newest["fee_multiplier_override"])
        if multiplier < 0:
            raise KalshiError("Invalid market fee multiplier")
        return sorted((self._market(raw, multiplier) for raw in chosen), key=lambda item: item["strike"])

    async def get_market(self, ticker):
        response = await self._request("GET", "/markets/" + quote(ticker, safe=""))
        raw = response.get("market")
        if not isinstance(raw, dict):
            raise KalshiError("Missing market response")
        return self._market(raw, self._markets.get(ticker, {}).get("fee_multiplier", 1))

    async def quote(self, market):
        response = await self._request("GET", "/markets/" + quote(market["ticker"], safe="") + "/orderbook",
                                       params={"depth": 5})
        received = time.time()
        book = response.get("orderbook_fp")
        if not isinstance(book, dict):
            raise KalshiError("Fixed-point order book missing")

        def best(name):
            levels = book.get(name)
            if levels is None or not isinstance(levels, list):
                raise KalshiError("Order book side missing")
            parsed = []
            for row in levels:
                if not isinstance(row, (list, tuple)) or len(row) != 2:
                    raise KalshiError("Malformed order book level")
                price, size = _decimal(row[0]), _decimal(row[1])
                if not 0 < price < 1 or size < 0:
                    raise KalshiError("Invalid order book level")
                if size > 0:
                    parsed.append((price, math.floor(size)))
            return max(parsed, default=(None, 0), key=lambda item: item[0])

        yes, yes_size = best("yes_dollars")
        no, no_size = best("no_dollars")
        if yes is not None and no is not None and yes + no > ONE:
            raise KalshiError("Crossed exchange order book")
        return {"ticker": market["ticker"], "ts": received,
                "yes_bid": float(yes) if yes is not None else None,
                "yes_ask": float(ONE - no) if no is not None else None,
                "no_bid": float(no) if no is not None else None,
                "no_ask": float(ONE - yes) if yes is not None else None,
                "yes_bid_size": yes_size, "yes_ask_size": no_size,
                "no_bid_size": no_size, "no_ask_size": yes_size}

    async def portfolio(self):
        balance, positions, orders = await asyncio.gather(
            self._request("GET", "/portfolio/balance", params={"subaccount": 0, "exchange_index": 2}, private=True),
            self._pages("/portfolio/positions", "market_positions", params={"subaccount": 0}, private=True),
            self._pages("/portfolio/orders", "orders", params={"subaccount": 0, "status": "resting"}, private=True),
        )
        if "balance_dollars" not in balance:
            raise KalshiError("Fixed-point shard balance unavailable")
        return {"balance": _number(balance["balance_dollars"]), "positions": positions,
                "orders": orders, "exchange_index": 2, "updated_ts": balance.get("updated_ts")}

    async def submit(self, ticker, side, action, quantity, price, client_order_id, exchange_index=2):
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("Order quantity must be a positive integer")
        if not isinstance(client_order_id, str) or not client_order_id:
            raise ValueError("Persisted client order ID required")
        if not ticker.startswith(SERIES + "-"):
            raise ValueError("Only KXETHD markets supported")
        direction, yes_price = order_direction(side, action, price)
        market = self._markets.get(ticker)
        if market is None:
            market = await self.get_market(ticker)
        if market["exchange_index"] != exchange_index:
            raise ValueError("Order shard does not match market")
        if market["status"] not in {"active", "open"} or not market["open_time"] <= time.time() < market["close_time"]:
            raise OrderRejected("Market is not currently open for trading")
        value = _decimal(yes_price)
        if not any(_decimal(r["start"]) <= value <= _decimal(r["end"]) and
                   (value - _decimal(r["start"])) % _decimal(r["step"]) == 0 for r in market["price_ranges"]):
            raise ValueError("Order price is outside the market tick grid")
        self._intents[client_order_id] = {"side": side, "action": action}
        if len(self._intents) > 4096:
            self._intents.pop(next(iter(self._intents)))
        payload = {"ticker": ticker, "client_order_id": client_order_id, "side": direction,
                   "count": f"{quantity}.00", "price": yes_price, "time_in_force": "immediate_or_cancel",
                   "self_trade_prevention_type": "taker_at_cross", "reduce_only": action == "sell",
                   "cancel_order_on_pause": True, "subaccount": 0, "exchange_index": exchange_index}
        response = await self._request("POST", "/portfolio/events/orders", data=payload, private=True, write=True)
        try:
            filled = _quantity(response["fill_count"])
            remaining = _quantity(response["remaining_count"])
            if filled > quantity or remaining > quantity or not response.get("order_id"):
                raise KalshiError("Invalid order acknowledgement")
            yes_average = _number(response["average_fill_price"]) if filled else None
            fees = _number(response["average_fee_paid"]) * filled if filled else 0.0
            if filled and not 0 <= yes_average <= 1 or fees < 0:
                raise KalshiError("Invalid fill economics")
            no_average = float(ONE - _decimal(response["average_fill_price"])) if filled else None
            return {"order_id": response["order_id"], "client_order_id": client_order_id,
                    "status": "resting" if remaining else ("executed" if filled == quantity else "canceled"),
                    "filled_quantity": filled, "remaining_quantity": remaining,
                    "average_price": yes_average if side == "yes" else no_average,
                    "average_price_yes": yes_average, "average_price_no": no_average,
                    "fees": fees, "economics_complete": True, "raw": response}
        except (KeyError, ValueError, TypeError, KalshiError):
            raise AmbiguousOrderError("Order acknowledged without complete fill economics; reconcile") from None

    async def lookup(self, client_order_id, exchange_index=2):
        orders = await self._pages("/portfolio/orders", "orders",
                                   params={"subaccount": 0, "exchange_index": exchange_index}, private=True)
        found = [o for o in orders if o.get("client_order_id") == client_order_id]
        if not found:
            return None  # Verified absence in live tier; never permission to resubmit.
        if len(found) != 1:
            raise KalshiError("Client order ID matched multiple orders")
        raw = found[0]
        fills = await self._pages("/portfolio/fills", "fills", params={"order_id": raw["order_id"],
                                  "subaccount": 0, "exchange_index": exchange_index}, private=True)
        filled, remaining = _quantity(raw["fill_count_fp"]), _quantity(raw["remaining_count_fp"])
        total, yes_cost, no_cost, fees = Decimal(0), Decimal(0), Decimal(0), Decimal(0)
        seen = set()
        complete = True
        for fill in fills:
            fill_id = fill.get("fill_id") or fill.get("trade_id")
            if not fill_id or fill.get("order_id") != raw["order_id"]:
                complete = False
                continue
            if fill_id in seen:
                continue
            seen.add(fill_id)
            try:
                count = _decimal(fill["count_fp"])
                yp, np = _decimal(fill["yes_price_dollars"]), _decimal(fill["no_price_dollars"])
                paid = _decimal(fill["fee_cost"])
                if count <= 0 or not 0 <= yp <= 1 or not 0 <= np <= 1 or yp + np != ONE or paid < 0:
                    raise ValueError()
                total += count
                yes_cost += yp * count
                no_cost += np * count
                fees += paid
            except (KeyError, ValueError, KalshiError):
                complete = False
        complete = complete and total == _decimal(filled)
        yes_average = float(yes_cost / total) if complete and total else None
        no_average = float(no_cost / total) if complete and total else None
        side = self._intents.get(client_order_id, {}).get("side")
        status = raw.get("status") if complete else "unknown"
        if status not in {"resting", "executed", "canceled"}:
            status = "unknown"
        return {"order_id": raw["order_id"], "client_order_id": client_order_id, "status": status,
                "filled_quantity": filled, "remaining_quantity": remaining,
                "average_price": (yes_average if side == "yes" else no_average) if side else None,
                "average_price_yes": yes_average, "average_price_no": no_average,
                "fees": float(fees) if complete else None, "economics_complete": complete,
                "raw": raw}


class SpotFeed:
    """Official benchmark WS with explicitly labelled Coinbase proxy fallback."""
    def __init__(self, client: KalshiClient):
        self.client = client
        self.latest = None
        self._history = deque(maxlen=7200)
        self.status = {"source": "waiting", "official": False, "error": None}

    @property
    def history(self):
        return list(self._history)

    def _accept_official(self, frame, received=None):
        if frame.get("type") != "cfbenchmarks_value":
            return False
        msg = frame.get("msg", {})
        if msg.get("index_id") != "ETHUSD_RTI":
            return False
        raw = json.loads(msg["data"]) if isinstance(msg.get("data"), str) else msg.get("data", {})
        stamp = raw.get("time")
        source_ts = float(stamp) / 1000 if isinstance(stamp, (int, float)) else epoch(stamp)
        price = _number(raw.get("value"))
        received = time.time() if received is None else received
        if price <= 0 or source_ts > received + 2 or received - source_ts > 10:
            return False
        if self._history and source_ts <= self._history[-1]["ts"]:
            return False
        point = {"price": price, "ts": source_ts, "received_ts": received,
                 "source": "CF Benchmarks ETHUSD_RTI", "official": True}
        self._history.append(point)
        self.latest = point
        self.status = {"source": point["source"], "official": True, "error": None}
        return True

    async def _official(self, stop):
        backoff = 1
        while not stop.is_set():
            try:
                headers = self.client.keys.headers("GET", "/trade-api/ws/v2")
                async with websockets.connect(self.client.ws_url, additional_headers=headers,
                                               ssl=self.client.tls,
                                               open_timeout=8, ping_interval=20, ping_timeout=20,
                                               max_size=1_000_000) as socket:
                    await socket.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["cfbenchmarks_value"], "index_ids": ["ETHUSD_RTI"]}}))
                    last_tick = time.monotonic()
                    key_check = time.monotonic()
                    initial_digest = self.client.keys._digest
                    while not stop.is_set():
                        message = await asyncio.wait_for(socket.recv(), timeout=12)
                        frame = json.loads(message)
                        if frame.get("type") == "error":
                            raise KalshiError("Benchmark subscription unavailable")
                        if self._accept_official(frame):
                            last_tick, backoff = time.monotonic(), 1
                        if time.monotonic() - last_tick > 12:
                            raise KalshiError("Benchmark source stalled")
                        if time.monotonic() - key_check > 5:
                            self.client.keys.read()
                            key_check = time.monotonic()
                            if self.client.keys._digest != initial_digest:
                                raise KalshiError("Benchmark reconnecting after credential change")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.status = {"source": self.latest.get("source", "waiting") if self.latest else "waiting",
                               "official": False, "error": "Official benchmark unavailable; using labelled proxy when available"}
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30)

    async def _proxy(self, stop):
        async with httpx.AsyncClient(verify=self.client.tls, timeout=5, follow_redirects=False) as http:
            while not stop.is_set():
                official_fresh = self.latest and self.latest.get("official") and time.time() - self.latest["ts"] <= 5
                if not official_fresh:
                    try:
                        response = await http.get("https://api.exchange.coinbase.com/products/ETH-USD/ticker")
                        response.raise_for_status()
                        raw, received = response.json(), time.time()
                        stamp, price = epoch(raw["time"]), _number(raw["price"])
                        if price > 0 and -2 <= received - stamp <= 10:
                            # Recheck after awaiting HTTP so proxy cannot replace a fresh official tick.
                            if not self.latest or not self.latest.get("official") or received - self.latest["ts"] > 5:
                                self.latest = {"price": price, "ts": stamp, "received_ts": received,
                                               "source": "Coinbase ETH-USD proxy", "official": False}
                                self.status.update(source=self.latest["source"], official=False)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        self.status["error"] = "Reference feeds unavailable or stale"
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass

    async def run(self, stop: asyncio.Event):
        tasks = [asyncio.create_task(self._official(stop)), asyncio.create_task(self._proxy(stop))]
        try:
            await stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
