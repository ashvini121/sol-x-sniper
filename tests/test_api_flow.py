import time
from datetime import datetime, timezone

import httpx
import pytest

from app.config import AppConfig, DexScreenerConfig, MonitoringConfig, PaperTradingConfig, ServerConfig
from app.dexscreener import DexScreenerClient
from app.main import create_app

BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
WIF_MINT = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
ACCOUNTS = ["solana", "pumpdotfun", "JupiterExchange", "RaydiumProtocol", "orca_so"]


def _mock_dex() -> DexScreenerClient:
    def handler(request: httpx.Request) -> httpx.Response:
        mint = request.url.path.split("/")[-1]
        symbol = "BONK" if mint == BONK_MINT else "WIF"
        return httpx.Response(
            200,
            json={
                "pairs": [
                    {
                        "chainId": "solana",
                        "dexId": "raydium",
                        "url": f"https://dexscreener.com/solana/pair-{symbol}",
                        "pairAddress": f"pair-{symbol}",
                        "baseToken": {"address": mint, "name": symbol, "symbol": symbol},
                        "priceUsd": "0.01",
                        "liquidity": {"usd": 120000},
                        "marketCap": 500000,
                        "volume": {"h24": 80000, "h1": 8000},
                        "txns": {"h24": {"buys": 100, "sells": 80}},
                        "priceChange": {"h1": 4.2, "h24": 15.0},
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.dexscreener.com")
    return DexScreenerClient(DexScreenerConfig(cache_ttl_seconds=0), client=client)


def _envelope(handle: str, post_id: str, event_id: str, text: str, ca: dict | None = None, ev_type: str = "ca_detected", script: str = "caWatch"):
    now = datetime.now(timezone.utc).isoformat()
    ev = {
        "id": event_id,
        "ts": now,
        "script": script,
        "type": ev_type,
        "severity": "urgent",
        "account": {"id": "123", "handle": handle, "name": handle},
        "title": f"Alert from @{handle}",
        "text": text,
        "url": f"https://x.com/{handle}/status/{post_id}",
        "data": {"postId": post_id, "postUrl": f"https://x.com/{handle}/status/{post_id}", "postText": text, "postedAt": now, "postKind": "post"},
    }
    if ca:
        ev["ca"] = ca
    return {"source": "xactions", "v": 1, "kind": "alert", "script": script, "event": ev}


@pytest.mark.asyncio
async def test_full_phase1_and_phase2_api_flow(tmp_path):
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "test.db"), log_file=str(tmp_path / "test.log")),
        monitoring=MonitoringConfig(accounts=ACCOUNTS),
        paper_trading=PaperTradingConfig(enabled=False, starting_balance_usd=300.0, trade_size_usd=10.0),
    )
    app = create_app(config=cfg, dex_client=_mock_dex())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Chrome Private Network Access preflight from https://xactions.app
            pre = await client.options(
                "/webhook/xactions",
                headers={
                    "Origin": "https://xactions.app",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            assert pre.status_code == 204
            assert pre.headers.get("access-control-allow-private-network") == "true"

            # 2. Relay test button event
            r_test = await client.post(
                "/webhook/xactions",
                json=_envelope("", "0", "relay-test-1", "test", ev_type="test", script="relay-test"),
            )
            assert r_test.status_code == 200
            assert r_test.json()["status"] == "test_ok"

            # 3. Phase 1: Paper trading disabled -> extracts & validates CA, does NOT open trade
            payload = _envelope(
                "solana",
                f"{int(time.time())}1",
                "ev-1",
                f"Check {BONK_MINT}",
                ca={"address": BONK_MINT, "chain": "solana", "source": "post", "pumpfun": False},
            )
            r1 = await client.post("/webhook/xactions", content=__import__("json").dumps(payload), headers={"Content-Type": "text/plain"})
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["status"] == "processed"
            assert d1["trades_opened"] == 0
            assert d1["extracted_cas"][0]["validation_status"] == "valid"
            assert d1["extracted_cas"][0]["trade"]["reason"] == "paper_trading_disabled"

            # 4. Duplicate event blocked
            r_dup = await client.post("/webhook/xactions", json=payload)
            assert r_dup.json()["status"] == "duplicate"

            # 5. Unmonitored account ignored
            r_ign = await client.post("/webhook/xactions", json=_envelope("stranger", "999", "ev-stranger", f"{WIF_MINT}"))
            assert r_ign.json()["status"] == "ignored"
            assert r_ign.json()["reason"] == "account_not_monitored"

            # 6. Enable paper trading (Phase 2) via API
            tog = await client.post("/api/paper-trading/toggle", json={"enabled": True})
            assert tog.json()["enabled"] is True

            # 7. New post from monitored account opens paper position automatically
            r2 = await client.post(
                "/webhook/xactions",
                json=_envelope(
                    "JupiterExchange",
                    f"{int(time.time())}2",
                    "ev-2",
                    f"New listing {WIF_MINT}",
                    ca={"address": WIF_MINT, "chain": "solana", "source": "post", "pumpfun": False},
                ),
            )
            assert r2.status_code == 200
            assert r2.json()["trades_opened"] == 1

            # 8. Dashboard reflects monitoring active, 5 accounts, 1 open position
            dash = (await client.get("/api/dashboard")).json()
            assert dash["monitoring"]["state"] == "active"
            assert len(dash["accounts"]) == 5
            assert dash["portfolio"]["open_count"] == 1
            assert dash["portfolio"]["cash_balance_usd"] == pytest.approx(290.0)

            # 9. Manual close works
            pos_id = dash["open_positions"][0]["id"]
            r_close = await client.post(f"/api/positions/{pos_id}/close")
            assert r_close.status_code == 200
            assert r_close.json()["closed"]["status"] == "CLOSED"

            # 10. Dashboard HTML serves cleanly
            html = await client.get("/")
            assert html.status_code == 200
            assert "Solana X Account Sniper" in html.text
