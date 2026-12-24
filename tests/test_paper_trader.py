import time

import pytest

from app.config import PaperTradingConfig
from app.db import Database
from app.dexscreener import TokenMarketData
from app.paper_trader import PaperTrader, compute_simulated_slippage_pct


def _token(mint: str, symbol: str = "MEME", price: float = 1.0, liq: float = 50_000.0) -> TokenMarketData:
    return TokenMarketData(
        mint_address=mint,
        symbol=symbol,
        name=f"{symbol} Token",
        pair_address=f"pair-{symbol}",
        dex_id="raydium",
        dex_url="https://dexscreener.com/solana/pair",
        price_usd=price,
        liquidity_usd=liq,
        market_cap_usd=200_000.0,
        volume_24h_usd=50_000.0,
        volume_1h_usd=5_000.0,
        txns_24h=120,
        price_change_1h_pct=5.0,
        price_change_24h_pct=20.0,
        pair_created_at_ms=None,
        fetched_at=time.time(),
    )


def test_slippage_capped_at_max():
    assert compute_simulated_slippage_pct(10.0, 100.0, 2.0) == 2.0
    assert compute_simulated_slippage_pct(10.0, 100_000.0, 2.0) < 0.2


@pytest.mark.asyncio
async def test_paper_trading_lifecycle_sl_tp_and_restart_recovery(tmp_path):
    db_file = tmp_path / "paper.db"
    cfg = PaperTradingConfig(
        enabled=True,
        starting_balance_usd=300.0,
        trade_size_usd=10.0,
        max_open_positions=5,
        max_slippage_pct=2.0,
        fee_pct_per_side=0.5,
        stop_loss_pct=25.0,
        take_profit_pct=50.0,
    )

    db = Database(db_file)
    await db.connect()
    trader = PaperTrader(db, cfg)

    # Open position #1
    d1 = await trader.try_open_position(_token("Mint1", "TK1", price=1.0), "solana", "p1", "https://x.com/solana/status/1")
    assert d1.executed is True
    assert d1.position is not None
    assert d1.position["entry_price_usd"] > 1.0  # slippage applied
    assert d1.position["cost_usd"] == 10.0
    assert d1.position["entry_fee_usd"] == pytest.approx(0.05)

    # Duplicate mint blocked
    d_dup = await trader.try_open_position(_token("Mint1", "TK1", price=1.0), "solana", "p1b", "")
    assert d_dup.executed is False
    assert d_dup.reason == "position_already_open"

    # Simulate restart recovery: close DB and reopen
    await db.close()
    db2 = Database(db_file)
    await db2.connect()
    trader2 = PaperTrader(db2, cfg)

    summary = await trader2.get_portfolio_summary()
    assert summary["open_count"] == 1
    assert summary["cash_balance_usd"] == pytest.approx(290.0)

    # Open 4 more to reach max 5
    for idx in range(2, 6):
        di = await trader2.try_open_position(_token(f"Mint{idx}", f"TK{idx}", price=1.0), "solana", f"p{idx}", "")
        assert di.executed is True

    # 6th position rejected by max_open_positions=5
    d6 = await trader2.try_open_position(_token("Mint6", "TK6", price=1.0), "solana", "p6", "")
    assert d6.executed is False
    assert d6.reason == "max_open_positions_reached"

    # Trigger take-profit on position #1
    open_list = await db2.get_open_positions()
    pos1 = next(p for p in open_list if p["token_mint"] == "Mint1")
    closed_reason = await trader2.mark_position(pos1, market_price_usd=1.80, liquidity_usd=50_000.0)
    assert closed_reason == "TAKE_PROFIT"

    # Trigger stop-loss on position #2
    pos2 = next(p for p in open_list if p["token_mint"] == "Mint2")
    closed_reason2 = await trader2.mark_position(pos2, market_price_usd=0.60, liquidity_usd=50_000.0)
    assert closed_reason2 == "STOP_LOSS"

    final_summary = await trader2.get_portfolio_summary()
    assert final_summary["open_count"] == 3
    assert final_summary["closed_count"] == 2
    assert final_summary["wins"] == 1
    assert final_summary["losses"] == 1
    assert final_summary["realized_pnl_usd"] > 0  # +50%+ win > -25%- loss
    await db2.close()
