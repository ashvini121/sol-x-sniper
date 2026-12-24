import httpx
import pytest

from app.config import DexScreenerConfig
from app.dexscreener import DexScreenerClient, evaluate_token_filters, parse_pair_to_market_data


def _sample_pair(
    chain_id: str = "solana",
    mint: str = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
    symbol: str = "TEST",
    price: str = "0.00125",
    liq: float = 50000.0,
    mcap: float = 250000.0,
    vol24: float = 120000.0,
    vol1: float = 12000.0,
    buys: int = 80,
    sells: int = 60,
    pc1h: float | None = 12.5,
):
    return {
        "chainId": chain_id,
        "dexId": "raydium",
        "url": f"https://dexscreener.com/{chain_id}/pair123",
        "pairAddress": "pair123",
        "baseToken": {"address": mint, "name": "Test Token", "symbol": symbol},
        "priceUsd": price,
        "liquidity": {"usd": liq},
        "marketCap": mcap,
        "volume": {"h24": vol24, "h1": vol1},
        "txns": {"h24": {"buys": buys, "sells": sells}},
        "priceChange": {"h1": pc1h, "h24": 30.0},
    }


def test_parse_and_filter_valid_solana_pair():
    cfg = DexScreenerConfig()
    md = parse_pair_to_market_data(_sample_pair())
    assert md is not None
    assert md.symbol == "TEST"
    ok, reason = evaluate_token_filters(md, cfg)
    assert ok is True
    assert reason == "passed"


def test_reject_non_solana_and_suspicious_data():
    cfg = DexScreenerConfig()
    assert parse_pair_to_market_data(_sample_pair(chain_id="ethereum")) is None

    low_liq = parse_pair_to_market_data(_sample_pair(liq=5000))
    ok, reason = evaluate_token_filters(low_liq, cfg)
    assert not ok and reason.startswith("low_liquidity")

    wash_vol = parse_pair_to_market_data(_sample_pair(liq=20000, vol24=2_000_000))
    ok, reason = evaluate_token_filters(wash_vol, cfg)
    assert not ok and reason.startswith("suspicious_vol_liq_ratio")

    extreme_pump = parse_pair_to_market_data(_sample_pair(pc1h=9000.0))
    ok, reason = evaluate_token_filters(extreme_pump, cfg)
    assert not ok and reason.startswith("suspicious_pump_1h")

    low_tx = parse_pair_to_market_data(_sample_pair(buys=2, sells=1))
    ok, reason = evaluate_token_filters(low_tx, cfg)
    assert not ok and reason.startswith("low_txns_24h")


@pytest.mark.asyncio
async def test_client_selects_highest_liquidity_pair_and_resolves_pair_url():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.startswith("/latest/dex/pairs/solana/"):
            return httpx.Response(200, json={"pairs": [_sample_pair(liq=85000, symbol="RESOLVED")]})
        return httpx.Response(
            200,
            json={"pairs": [_sample_pair(chain_id="ethereum", liq=999999), _sample_pair(liq=20000, symbol="LOW"), _sample_pair(liq=90000, symbol="HIGH")]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.dexscreener.com") as hc:
        client = DexScreenerClient(DexScreenerConfig(cache_ttl_seconds=0), client=hc)
        res = await client.validate_token("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", maybe_pair=False)
        assert res.valid is True
        assert res.token is not None
        assert res.token.symbol == "HIGH"

        res_pair = await client.validate_token("SomePairAddr1111111111111111111111111111111", maybe_pair=True)
        assert res_pair.valid is True
        assert res_pair.token.symbol == "RESOLVED"
        assert any(p.startswith("/latest/dex/pairs/solana/") for p in calls)


@pytest.mark.asyncio
async def test_client_retries_on_429():
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json={"pairs": [_sample_pair(symbol="OK")]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.dexscreener.com") as hc:
        client = DexScreenerClient(
            DexScreenerConfig(max_retries=2, backoff_base_seconds=0.01, cache_ttl_seconds=0),
            client=hc,
        )
        res = await client.validate_token("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263")
        assert res.valid is True
        assert attempts == 2
