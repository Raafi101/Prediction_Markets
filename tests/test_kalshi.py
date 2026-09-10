import base64
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from engine.kalshi import (
    AmbiguousOrderError, CredentialError, KalshiClient, KalshiError,
    OrderRejected, ReloadingKeys, SpotFeed, next_hour, order_direction,
)

KEY_ID = "8c35ecb3-328f-4f52-8c7c-0f4b9862f8d1"


@pytest.fixture
def credentials(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    path = tmp_path / "keys.txt"
    path.write_text(f"Public:\n{KEY_ID}\nPrivate:\n{pem}")
    return path, key, pem


def market_raw(close=None, ticker="KXETHD-26SEP1001-T3244.99", **changes):
    close = next_hour(time.time()) if close is None else close
    iso = lambda stamp: datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    market = {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "market_type": "binary",
              "status": "active", "floor_strike": 3244.99, "strike_type": "greater",
              "close_time": iso(close), "open_time": iso(close - 3600),
              "expiration_time": iso(close + 7 * 86400), "exchange_index": 2,
              "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}],
              "rules_primary": "60-second ERTI average strictly above strike", "result": ""}
    market.update(changes)
    return market


def test_public_private_multiline_key_and_signature(credentials):
    path, key, _ = credentials
    headers = ReloadingKeys(path).headers("GET", "/trade-api/v2/portfolio/orders?limit=5", 1700000000123)
    assert headers["KALSHI-ACCESS-KEY"] == KEY_ID
    key.public_key().verify(base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]),
                            b"1700000000123GET/trade-api/v2/portfolio/orders",
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())


def test_key_replacement_and_invalid_file_fail_closed(credentials):
    path, key, pem = credentials
    loader = ReloadingKeys(path)
    assert loader.read()[0] == KEY_ID
    replacement = "11111111-1111-1111-1111-111111111111"
    path.write_text(f"KALSHI_API_KEY_ID={replacement}\n{pem}")
    assert loader.read()[0] == replacement
    path.write_text("Private: invalid secret that must not be printed")
    with pytest.raises(CredentialError, match="keys.txt is missing or invalid") as error:
        loader.read()
    assert "secret" not in str(error.value)
    assert loader._key is None


@pytest.mark.parametrize("side,action,expected", [
    ("yes", "buy", ("bid", "0.3000")), ("yes", "sell", ("ask", "0.3000")),
    ("no", "buy", ("ask", "0.7000")), ("no", "sell", ("bid", "0.7000")),
])
def test_order_book_direction(side, action, expected):
    assert order_direction(side, action, .3) == expected


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0, 1, -.1, .50001])
def test_invalid_price_is_rejected(value):
    with pytest.raises((ValueError, KalshiError)):
        order_direction("yes", "buy", value)


@pytest.mark.asyncio
async def test_discover_uses_next_close_not_expiration_or_open_duration(credentials):
    client = KalshiClient(credentials[0])
    # At 4:30pm EDT, the 5pm daily listing is also the correct hourly event.
    now = datetime(2026, 9, 10, 20, 30, tzinfo=timezone.utc).timestamp()
    close = next_hour(now)
    current = market_raw(close, "KXETHD-26SEP1017-T3244.99", open_time="2026-09-09T20:00:00Z")
    later = market_raw(close + 86400, "KXETHD-26SEP1117-T3244.99")
    old = market_raw(close - 3600, "KXETHD-26SEP1016-T3244.99")
    client._series = {"fee_multiplier": 1}
    client._series_at = time.time()
    client._pages = AsyncMock(side_effect=[[later, old, current], []])
    found = await client.discover(now)
    assert len(found) == 1
    assert found[0]["close_time"] == close
    assert found[0]["strike"] == 3244.99
    assert found[0]["exchange_index"] == 2
    assert found[0]["status"] == "active"
    await client.close()


@pytest.mark.asyncio
async def test_hour_rollover_does_not_choose_far_future_if_next_event_missing(credentials):
    client = KalshiClient(credentials[0])
    now = datetime(2026, 9, 10, 5, 0, tzinfo=timezone.utc).timestamp()
    client._series = {"fee_multiplier": 1}
    client._series_at = time.time()
    client._pages = AsyncMock(return_value=[market_raw(now), market_raw(now + 16 * 3600)])
    assert await client.discover(now) == []
    await client.close()


@pytest.mark.asyncio
async def test_discovery_fee_override_and_invalid_schedule(credentials):
    client = KalshiClient(credentials[0])
    client._series = {"fee_multiplier": 1}
    client._series_at = time.time()
    raw = market_raw()
    changes = [{"event_ticker": raw["event_ticker"], "scheduled_ts": "2026-01-01T00:00:00Z",
                "fee_type_override": "quadratic", "fee_multiplier_override": 2}]
    client._pages = AsyncMock(side_effect=[[raw], changes])
    assert (await client.discover())[0]["fee_multiplier"] == 2
    await client.close()


@pytest.mark.asyncio
async def test_quote_complement_missing_liquidity_and_fractional_depth(credentials):
    client = KalshiClient(credentials[0])
    client._request = AsyncMock(return_value={"orderbook_fp": {
        "yes_dollars": [["0.3000", "4.75"], ["0.3100", "3.50"]],
        "no_dollars": [["0.6500", "2.20"]],
    }})
    quote = await client.quote({"ticker": "KXETHD-T"})
    assert quote["yes_bid"] == .31 and quote["yes_ask"] == .35
    assert quote["no_bid"] == .65 and quote["no_ask"] == .69
    assert quote["yes_bid_size"] == 3 and quote["yes_ask_size"] == 2
    client._request = AsyncMock(return_value={"orderbook_fp": {
        "yes_dollars": [["0.3000", "4.00"], ["0.3100", "0.50"]], "no_dollars": []}})
    quote = await client.quote({"ticker": "KXETHD-T"})
    assert quote["yes_bid"] == .31 and quote["yes_bid_size"] == 0
    client._request = AsyncMock(return_value={"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})
    quote = await client.quote({"ticker": "KXETHD-T"})
    assert all(quote[k] is None for k in ["yes_bid", "yes_ask", "no_bid", "no_ask"])
    await client.close()


@pytest.mark.asyncio
async def test_pagination_continues_and_detects_repeated_cursor(credentials):
    client = KalshiClient(credentials[0])
    client._request = AsyncMock(side_effect=[{"orders": [{"id": 1}], "cursor": "next"},
                                           {"orders": [{"id": 2}], "cursor": ""}])
    assert await client._pages("/portfolio/orders", "orders") == [{"id": 1}, {"id": 2}]
    client._request = AsyncMock(return_value={"orders": [], "cursor": "same"})
    with pytest.raises(KalshiError, match="did not advance"):
        await client._pages("/portfolio/orders", "orders")
    await client.close()


@pytest.mark.parametrize("side,action,book,limit,average", [
    ("yes", "buy", "bid", "0.3000", .29), ("yes", "sell", "ask", "0.3000", .29),
    ("no", "buy", "ask", "0.7000", .71), ("no", "sell", "bid", "0.7000", .71),
])
@pytest.mark.asyncio
async def test_v2_ioc_request_and_response(credentials, side, action, book, limit, average):
    client = KalshiClient(credentials[0])
    market = client._market(market_raw())
    client._request = AsyncMock(return_value={"order_id": "server-id", "fill_count": "1.00",
                                             "remaining_count": "0.00", "average_fill_price": "0.2900",
                                             "average_fee_paid": "0.014413", "ts_ms": 123})
    result = await client.submit(market["ticker"], side, action, 2, .3, KEY_ID, 2)
    request = client._request.call_args
    assert request.args == ("POST", "/portfolio/events/orders")
    body = request.kwargs["data"]
    assert body["side"] == book and body["price"] == limit
    assert body["count"] == "2.00" and body["reduce_only"] is (action == "sell")
    assert body["time_in_force"] == "immediate_or_cancel" and "expiration_time" not in body
    assert result["filled_quantity"] == 1 and result["status"] == "canceled"
    assert result["average_price"] == average
    assert result["fees"] == .014413
    await client.close()


@pytest.mark.asyncio
async def test_submit_missing_fee_never_guesses(credentials):
    client = KalshiClient(credentials[0])
    market = client._market(market_raw())
    client._request = AsyncMock(return_value={"order_id": "server-id", "fill_count": "1.00",
                                             "remaining_count": "0.00", "average_fill_price": "0.2900"})
    with pytest.raises(AmbiguousOrderError):
        await client.submit(market["ticker"], "yes", "buy", 2, .3, KEY_ID)
    await client.close()


@pytest.mark.asyncio
async def test_write_timeout_not_retried_and_read_retries(credentials):
    client = KalshiClient(credentials[0])
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("simulated", request=request)
    await client.http.aclose()
    client.http = httpx.AsyncClient(verify=client.tls, transport=httpx.MockTransport(handler))
    with pytest.raises(AmbiguousOrderError):
        await client._request("POST", "/portfolio/events/orders", private=True, write=True, data={})
    assert len(calls) == 1
    with pytest.raises(KalshiError):
        await client._request("GET", "/exchange/status")
    assert len(calls) == 4
    await client.close()


@pytest.mark.asyncio
async def test_explicit_rejection_is_distinct_from_ambiguous(credentials):
    client = KalshiClient(credentials[0])
    await client.http.aclose()
    client.http = httpx.AsyncClient(verify=client.tls, transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"error": "x"})))
    with pytest.raises(OrderRejected):
        await client._request("POST", "/portfolio/events/orders", private=True, write=True, data={})
    await client.close()


@pytest.mark.asyncio
async def test_lookup_recovers_exact_both_side_economics_after_restart(credentials):
    client = KalshiClient(credentials[0])
    order = {"order_id": "order", "client_order_id": KEY_ID, "book_side": "ask", "status": "canceled",
             "yes_price_dollars": ".7", "fill_count_fp": "2.00", "remaining_count_fp": "0.00"}
    fills = [{"fill_id": "a", "order_id": "order", "count_fp": "1.00", "yes_price_dollars": ".69",
              "no_price_dollars": ".31", "fee_cost": ".014974"},
             {"fill_id": "b", "order_id": "order", "count_fp": "1.00", "yes_price_dollars": ".70",
              "no_price_dollars": ".30", "fee_cost": ".014700"}]
    client._pages = AsyncMock(side_effect=[[order], fills + [fills[0]]])
    result = await client.lookup(KEY_ID)
    assert result["average_price"] is None  # Original buy NO versus sell YES is unknowable without intent.
    assert result["average_price_yes"] == .695 and result["average_price_no"] == .305
    assert result["fees"] == .029674 and result["economics_complete"]
    await client.close()


@pytest.mark.asyncio
async def test_lookup_missing_fill_stays_unknown_and_fractional_not_truncated(credentials):
    client = KalshiClient(credentials[0])
    order = {"order_id": "order", "client_order_id": KEY_ID, "status": "canceled",
             "fill_count_fp": "0.50", "remaining_count_fp": "0.00"}
    client._pages = AsyncMock(side_effect=[[order], []])
    result = await client.lookup(KEY_ID)
    assert result["filled_quantity"] == .5
    assert result["status"] == "unknown" and result["fees"] is None
    assert result["economics_complete"] is False
    await client.close()


def test_benchmark_source_time_duplicate_rejection_and_provenance():
    feed = SpotFeed(None)
    now = 1789000000
    frame = {"type": "cfbenchmarks_value", "msg": {"index_id": "ETHUSD_RTI",
             "data": json.dumps({"time": now * 1000, "value": "2345.12"})}}
    assert feed._accept_official(frame, received=now + .5)
    assert feed.latest["ts"] == now and feed.latest["received_ts"] == now + .5
    assert feed.latest["official"] is True and feed.latest["price"] == 2345.12
    assert not feed._accept_official(frame, received=now + 1)
    assert len(feed.history) == 1
    stale = {"type": "cfbenchmarks_value", "msg": {"index_id": "ETHUSD_RTI",
             "data": json.dumps({"time": (now + 1) * 1000, "value": "2346"})}}
    assert not feed._accept_official(stale, received=now + 15)


def test_nonofficial_base_url_rejected():
    with pytest.raises(ValueError):
        KalshiClient(Path("keys.txt"), "https://untrusted.invalid/trade-api/v2")
