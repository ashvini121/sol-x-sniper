from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.config import PaperTradingConfig
from app.db import Database, utc_now_iso
from app.dexscreener import TokenMarketData

logger = logging.getLogger("sniper.paper_trader")


@dataclass
class TradeDecision:
    executed: bool
    reason: str
    position_id: int | None = None
    position: dict[str, Any] | None = None


def compute_simulated_slippage_pct(
    trade_size_usd: float,
    liquidity_usd: float,
    max_slippage_pct: float,
) -> float:
    """Estimate simulated price impact/slippage capped at max_slippage_pct."""
    if max_slippage_pct <= 0:
        return 0.0
    if liquidity_usd <= 0:
        return max_slippage_pct
    # Simple constant-product inspired approximation + small baseline (0.15%)
    impact_pct = 0.15 + (trade_size_usd / max(liquidity_usd, 1.0)) * 100.0
    return round(min(max_slippage_pct, max(0.0, impact_pct)), 4)


def compute_buy_fill(
    market_price_usd: float,
    cost_usd: float,
    slippage_pct: float,
    fee_pct_per_side: float,
) -> tuple[float, float, float]:
    """Return (entry_price_usd, entry_fee_usd, quantity)."""
    entry_price = market_price_usd * (1.0 + slippage_pct / 100.0)
    entry_fee = cost_usd * (fee_pct_per_side / 100.0)
    net_notional = max(0.0, cost_usd - entry_fee)
    quantity = net_notional / entry_price
    return entry_price, entry_fee, quantity


def compute_sell_fill(
    market_price_usd: float,
    quantity: float,
    cost_usd: float,
    slippage_pct: float,
    fee_pct_per_side: float,
) -> tuple[float, float, float, float, float]:
    """Return (exit_price_usd, exit_fee_usd, net_proceeds_usd, realized_pnl_usd, realized_pnl_pct)."""
    exit_price = market_price_usd * (1.0 - slippage_pct / 100.0)
    gross_proceeds = quantity * exit_price
    exit_fee = gross_proceeds * (fee_pct_per_side / 100.0)
    net_proceeds = max(0.0, gross_proceeds - exit_fee)
    realized_pnl_usd = net_proceeds - cost_usd
    realized_pnl_pct = (realized_pnl_usd / cost_usd * 100.0) if cost_usd > 0 else 0.0
    return exit_price, exit_fee, net_proceeds, realized_pnl_usd, realized_pnl_pct


class PaperTrader:
    """PAPER TRADING ONLY engine. Never touches wallets, keys, or real transactions."""

    def __init__(self, db: Database, cfg: PaperTradingConfig) -> None:
        self.db = db
        self.cfg = cfg

    async def is_enabled(self) -> bool:
        stored = await self.db.get_state("paper_trading_enabled")
        if stored is not None:
            return stored.lower() in {"1", "true", "yes", "on"}
        return self.cfg.enabled

    async def set_enabled(self, enabled: bool) -> None:
        await self.db.set_state("paper_trading_enabled", "true" if enabled else "false")
        logger.info("Paper trading mode set to: %s", "ENABLED" if enabled else "PAUSED (monitoring only)")

    async def get_portfolio_summary(self) -> dict[str, Any]:
        open_positions = await self.db.get_open_positions()
        closed_positions = await self.db.get_closed_positions(limit=1000)

        realized_pnl = sum(float(p.get("realized_pnl_usd") or 0.0) for p in closed_positions)
        open_cost = sum(float(p.get("cost_usd") or 0.0) for p in open_positions)
        unrealized_pnl = sum(float(p.get("unrealized_pnl_usd") or 0.0) for p in open_positions)

        wins = sum(1 for p in closed_positions if float(p.get("realized_pnl_usd") or 0.0) > 0)
        losses = sum(1 for p in closed_positions if float(p.get("realized_pnl_usd") or 0.0) < 0)

        cash_balance = self.cfg.starting_balance_usd + realized_pnl - open_cost
        total_pnl = realized_pnl + unrealized_pnl
        equity = self.cfg.starting_balance_usd + total_pnl
        win_rate = (wins / len(closed_positions) * 100.0) if closed_positions else 0.0

        return {
            "paper_trading_only": True,
            "enabled": await self.is_enabled(),
            "starting_balance_usd": round(self.cfg.starting_balance_usd, 4),
            "cash_balance_usd": round(cash_balance, 4),
            "open_cost_usd": round(open_cost, 4),
            "equity_usd": round(equity, 4),
            "realized_pnl_usd": round(realized_pnl, 4),
            "unrealized_pnl_usd": round(unrealized_pnl, 4),
            "total_pnl_usd": round(total_pnl, 4),
            "total_pnl_pct": round((total_pnl / self.cfg.starting_balance_usd) * 100.0, 2),
            "open_count": len(open_positions),
            "closed_count": len(closed_positions),
            "max_open_positions": self.cfg.max_open_positions,
            "trade_size_usd": self.cfg.trade_size_usd,
            "max_slippage_pct": self.cfg.max_slippage_pct,
            "fee_pct_per_side": self.cfg.fee_pct_per_side,
            "stop_loss_pct": self.cfg.stop_loss_pct,
            "take_profit_pct": self.cfg.take_profit_pct,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(win_rate, 1),
        }

    async def try_open_position(
        self,
        token: TokenMarketData,
        author_handle: str,
        post_id: str,
        post_url: str,
    ) -> TradeDecision:
        if not await self.is_enabled():
            return TradeDecision(executed=False, reason="paper_trading_disabled")

        summary = await self.get_portfolio_summary()
        if summary["open_count"] >= self.cfg.max_open_positions:
            return TradeDecision(executed=False, reason="max_open_positions_reached")

        if summary["cash_balance_usd"] < self.cfg.trade_size_usd:
            return TradeDecision(executed=False, reason="insufficient_paper_balance")

        open_positions = await self.db.get_open_positions()
        if not self.cfg.allow_multiple_entries_per_token:
            if any(p["token_mint"] == token.mint_address for p in open_positions):
                return TradeDecision(executed=False, reason="position_already_open")

        if self.cfg.reentry_cooldown_seconds > 0:
            last_opened = await self.db.get_last_position_time_for_mint(token.mint_address)
            if last_opened:
                try:
                    dt = datetime.fromisoformat(last_opened.replace("Z", "+00:00"))
                    elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
                    if elapsed < self.cfg.reentry_cooldown_seconds:
                        return TradeDecision(executed=False, reason="reentry_cooldown_active")
                except ValueError:
                    pass

        slippage_pct = compute_simulated_slippage_pct(
            trade_size_usd=self.cfg.trade_size_usd,
            liquidity_usd=token.liquidity_usd,
            max_slippage_pct=self.cfg.max_slippage_pct,
        )
        entry_price, entry_fee, qty = compute_buy_fill(
            market_price_usd=token.price_usd,
            cost_usd=self.cfg.trade_size_usd,
            slippage_pct=slippage_pct,
            fee_pct_per_side=self.cfg.fee_pct_per_side,
        )
        stop_loss_price = entry_price * (1.0 - self.cfg.stop_loss_pct / 100.0)
        take_profit_price = entry_price * (1.0 + self.cfg.take_profit_pct / 100.0)

        now = utc_now_iso()
        # Mark immediately at market price after simulated entry slippage & entry fee
        _, _, est_proceeds, init_pnl, init_pnl_pct = compute_sell_fill(
            market_price_usd=token.price_usd,
            quantity=qty,
            cost_usd=self.cfg.trade_size_usd,
            slippage_pct=0.0,
            fee_pct_per_side=self.cfg.fee_pct_per_side,
        )

        pos_fields = {
            "token_mint": token.mint_address,
            "token_symbol": token.symbol,
            "token_name": token.name,
            "pair_address": token.pair_address,
            "dex_id": token.dex_id,
            "author_handle": author_handle,
            "post_id": post_id,
            "post_url": post_url,
            "status": "OPEN",
            "side": "LONG",
            "entry_market_price_usd": token.price_usd,
            "entry_price_usd": entry_price,
            "quantity": qty,
            "cost_usd": self.cfg.trade_size_usd,
            "entry_fee_usd": entry_fee,
            "slippage_pct": slippage_pct,
            "stop_loss_pct": self.cfg.stop_loss_pct,
            "take_profit_pct": self.cfg.take_profit_pct,
            "stop_loss_price_usd": stop_loss_price,
            "take_profit_price_usd": take_profit_price,
            "current_price_usd": token.price_usd,
            "unrealized_pnl_usd": init_pnl,
            "unrealized_pnl_pct": init_pnl_pct,
            "opened_at": now,
            "updated_at": now,
        }
        pos_id = await self.db.insert_position(pos_fields)
        saved = await self.db.get_position(pos_id)
        logger.info(
            "PAPER BUY #%s %s (%s) from @%s | mkt=$%.8f entry=$%.8f qty=%.4f cost=$%.2f fee=$%.4f slip=%.2f%% SL=$%.8f TP=$%.8f",
            pos_id,
            token.symbol,
            token.mint_address,
            author_handle,
            token.price_usd,
            entry_price,
            qty,
            self.cfg.trade_size_usd,
            entry_fee,
            slippage_pct,
            stop_loss_price,
            take_profit_price,
        )
        return TradeDecision(executed=True, reason="opened", position_id=pos_id, position=saved)

    async def mark_position(self, pos: dict[str, Any], market_price_usd: float, liquidity_usd: float = 0.0) -> str | None:
        """Update unrealized PnL and auto-close on stop-loss or take-profit.

        Returns close_reason if closed, otherwise None.
        """
        if pos.get("status") != "OPEN" or market_price_usd <= 0:
            return None

        qty = float(pos["quantity"])
        cost_usd = float(pos["cost_usd"])
        sl_price = float(pos["stop_loss_price_usd"])
        tp_price = float(pos["take_profit_price_usd"])

        if market_price_usd <= sl_price:
            await self.close_position(int(pos["id"]), market_price_usd, "STOP_LOSS", liquidity_usd=liquidity_usd)
            return "STOP_LOSS"

        if market_price_usd >= tp_price:
            await self.close_position(int(pos["id"]), market_price_usd, "TAKE_PROFIT", liquidity_usd=liquidity_usd)
            return "TAKE_PROFIT"

        _, _, _, upnl_usd, upnl_pct = compute_sell_fill(
            market_price_usd=market_price_usd,
            quantity=qty,
            cost_usd=cost_usd,
            slippage_pct=0.0,
            fee_pct_per_side=self.cfg.fee_pct_per_side,
        )
        await self.db.update_position_mark(int(pos["id"]), market_price_usd, upnl_usd, upnl_pct)
        return None

    async def close_position(
        self,
        pos_id: int,
        market_price_usd: float,
        reason: str,
        liquidity_usd: float = 0.0,
    ) -> dict[str, Any] | None:
        pos = await self.db.get_position(pos_id)
        if not pos or pos["status"] != "OPEN":
            return None

        slippage_pct = compute_simulated_slippage_pct(
            trade_size_usd=float(pos["cost_usd"]),
            liquidity_usd=liquidity_usd,
            max_slippage_pct=self.cfg.max_slippage_pct,
        ) if liquidity_usd > 0 else min(self.cfg.max_slippage_pct, float(pos.get("slippage_pct") or 0.0))

        exit_price, exit_fee, proceeds, rpnl_usd, rpnl_pct = compute_sell_fill(
            market_price_usd=market_price_usd,
            quantity=float(pos["quantity"]),
            cost_usd=float(pos["cost_usd"]),
            slippage_pct=slippage_pct,
            fee_pct_per_side=self.cfg.fee_pct_per_side,
        )
        await self.db.close_position(
            pos_id=pos_id,
            exit_market_price_usd=market_price_usd,
            exit_price_usd=exit_price,
            exit_fee_usd=exit_fee,
            proceeds_usd=proceeds,
            realized_pnl_usd=rpnl_usd,
            realized_pnl_pct=rpnl_pct,
            close_reason=reason,
        )
        logger.info(
            "PAPER SELL #%s %s (%s) reason=%s | mkt=$%.8f exit=$%.8f proceeds=$%.2f fee=$%.4f PnL=$%+.4f (%+.2f%%)",
            pos_id,
            pos.get("token_symbol"),
            pos["token_mint"],
            reason,
            market_price_usd,
            exit_price,
            proceeds,
            exit_fee,
            rpnl_usd,
            rpnl_pct,
        )
        return await self.db.get_position(pos_id)
