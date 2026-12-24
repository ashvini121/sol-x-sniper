from __future__ import annotations

import asyncio
import logging
import time

from app.config import AppConfig
from app.db import Database, utc_now_iso
from app.dexscreener import DexScreenerClient
from app.paper_trader import PaperTrader

logger = logging.getLogger("sniper.monitor")


class PositionMonitor:
    """Background asyncio supervisor refreshing open positions and checking SL/TP."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        dex: DexScreenerClient,
        trader: PaperTrader,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.dex = dex
        self.trader = trader
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.last_poll_at: str | None = None
        self.last_error: str | None = None
        self.consecutive_errors: int = 0
        self.running: bool = False

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self.running = True
        self._task = asyncio.create_task(self._loop(), name="position-monitor")
        logger.info("Position monitor started (interval=%.1fs)", self.cfg.paper_trading.price_poll_interval_seconds)

    async def stop(self) -> None:
        self.running = False
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Position monitor stopped")

    async def poll_once(self) -> int:
        """Refresh all open paper positions once. Returns number of positions checked."""
        positions = await self.db.get_open_positions()
        checked = 0
        for pos in positions:
            mint = pos["token_mint"]
            try:
                md = await self.dex.fetch_best_solana_token(mint, maybe_pair=False)
                if md is None:
                    logger.warning("No Solana price found for open position #%s (%s)", pos["id"], mint)
                    continue
                await self.trader.mark_position(pos, md.price_usd, liquidity_usd=md.liquidity_usd)
                checked += 1
            except Exception as exc:
                msg = f"Failed updating position #{pos['id']} ({mint}): {exc}"
                logger.warning(msg)
                self.last_error = msg
                await self.db.log_error("position_monitor", msg)

        self.last_poll_at = utc_now_iso()
        return checked

    async def _loop(self) -> None:
        interval = self.cfg.paper_trading.price_poll_interval_seconds
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                await self.poll_once()
                self.consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.consecutive_errors += 1
                self.last_error = str(exc)
                logger.exception("Position monitor loop error (#%s)", self.consecutive_errors)
                await self.db.log_error("position_monitor", str(exc))
                # Exponential reconnect/backoff capped at 120s
                backoff = min(120.0, 2.0 * (2 ** min(self.consecutive_errors, 6)))
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    continue

            elapsed = time.monotonic() - started
            wait_for = max(1.0, interval - elapsed)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass
