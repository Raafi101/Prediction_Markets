import httpx
import pytest
from engine.kalshi import KalshiClient, KalshiError
from engine.models import choose_entry


async def test_series_rule_change_fails_closed(tmp_path):
    client = KalshiClient(tmp_path / 'keys.txt')
    await client.http.aclose()
    current = {"ticker": "KXETHD", "frequency": "hourly", "fee_type": "quadratic", "fee_multiplier": 1,
        "product_metadata": {"important_info": {"id": "KXETHD-2026-04-09",
        "markdown": "CF Benchmarks last minute: 60 RTI prices; average"}}}
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200,json={"series":current})))
    try:
        assert (await client.get_series())["ticker"] == "KXETHD"
        current["product_metadata"]["important_info"]["id"] = 'changed'
        with pytest.raises(KalshiError, match='metadata changed'):
            await client.get_series()
    finally:
        await client.close()


def test_fractional_market_never_generates_an_integer_only_entry():
    assert choose_entry({"fractional_trading_enabled": True}, {}, {"valid":True}, {}) is None
