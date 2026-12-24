from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.ca_extractor import extract_solana_cas
from app.config import AppConfig, load_config
from app.db import Database, utc_now_iso
from app.dexscreener import DexScreenerClient
from app.logging_setup import setup_logging
from app.monitor import PositionMonitor
from app.paper_trader import PaperTrader
from app.xactions_adapter import (
    NormalizedXActionsEvent,
    parse_raw_json_body,
    parse_xactions_envelope,
    verify_xactions_signature,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class TradingToggleRequest(BaseModel):
    enabled: bool


class BotContext:
    def __init__(self, cfg: AppConfig, dex_client: DexScreenerClient | None = None) -> None:
        self.cfg = cfg
        self.logger = logging.getLogger("sniper.app")
        self.db = Database(cfg.server.db_path)
        self.dex = dex_client or DexScreenerClient(cfg.dexscreener)
        self.trader = PaperTrader(self.db, cfg.paper_trading)
        self.monitor = PositionMonitor(cfg, self.db, self.dex, self.trader)
        self.last_webhook_at: str | None = None
        self.last_webhook_script: str | None = None
        self.last_webhook_type: str | None = None
        self.started_at: str = utc_now_iso()

    async def startup(self) -> None:
        await self.db.connect()
        await self.dex.start()

        # Restore persisted webhook & mode metadata for restart recovery
        self.last_webhook_at = await self.db.get_state("last_webhook_at")
        self.last_webhook_script = await self.db.get_state("last_webhook_script")
        self.last_webhook_type = await self.db.get_state("last_webhook_type")

        open_positions = await self.db.get_open_positions()
        enabled = await self.trader.is_enabled()
        self.logger.info(
            "Startup recovery complete: %d open paper position(s), paper_trading=%s, watching=%s",
            len(open_positions),
            "ENABLED" if enabled else "PAUSED",
            ", ".join(f"@{h}" for h in self.cfg.monitoring.accounts),
        )
        await self.monitor.start()

    async def shutdown(self) -> None:
        await self.monitor.stop()
        await self.dex.close()
        await self.db.close()

    def _monitoring_status(self) -> dict[str, Any]:
        stale_after = self.cfg.monitoring.stale_after_seconds
        age_seconds: float | None = None
        state = "waiting"
        if self.last_webhook_at:
            try:
                dt = datetime.fromisoformat(self.last_webhook_at.replace("Z", "+00:00"))
                age_seconds = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
                state = "active" if age_seconds <= stale_after else "stale"
            except ValueError:
                state = "waiting"

        return {
            "state": state,
            "started_at": self.started_at,
            "last_webhook_at": self.last_webhook_at,
            "last_webhook_age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
            "last_webhook_script": self.last_webhook_script,
            "last_webhook_type": self.last_webhook_type,
            "stale_after_seconds": stale_after,
            "monitor_loop_running": self.monitor.running,
            "last_price_poll_at": self.monitor.last_poll_at,
            "price_poll_errors": self.monitor.consecutive_errors,
            "last_error": self.monitor.last_error,
        }

    def _event_age_too_old(self, ev: NormalizedXActionsEvent) -> bool:
        max_min = self.cfg.monitoring.max_post_age_minutes
        if max_min <= 0 or ev.is_test:
            return False
        try:
            dt = datetime.fromisoformat(ev.post_ts.replace("Z", "+00:00"))
            age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
            return age_min > max_min
        except ValueError:
            return False

    async def process_xactions_event(self, ev: NormalizedXActionsEvent) -> dict[str, Any]:
        now_iso = utc_now_iso()
        self.last_webhook_at = now_iso
        self.last_webhook_script = ev.script
        self.last_webhook_type = ev.event_type
        await self.db.set_state("last_webhook_at", now_iso)
        await self.db.set_state("last_webhook_script", ev.script)
        await self.db.set_state("last_webhook_type", ev.event_type)

        # Always handle XActions relay test button cleanly
        if ev.is_test:
            inserted = await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "test_ok", "relay_test", ev.raw_payload,
            )
            self.logger.info("Received XActions relay test event (%s)", ev.event_id)
            return {"status": "test_ok", "duplicate": not inserted, "event_id": ev.event_id}

        # Filter disallowed scripts / event types (and never act on suspected fake CA alerts)
        if ev.is_suspected_fake:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", "suspected_fake_ca_event", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "suspected_fake_ca_event", "event_id": ev.event_id}

        if self.cfg.monitoring.allowed_scripts and ev.script not in self.cfg.monitoring.allowed_scripts:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", f"script_not_allowed:{ev.script}", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "script_not_allowed", "event_id": ev.event_id}

        if self.cfg.monitoring.allowed_event_types and ev.event_type not in self.cfg.monitoring.allowed_event_types:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", f"event_type_not_allowed:{ev.event_type}", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "event_type_not_allowed", "event_id": ev.event_id}

        if ev.is_reply and not self.cfg.monitoring.include_replies:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", "replies_disabled", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "replies_disabled", "event_id": ev.event_id}

        if ev.is_repost and not self.cfg.monitoring.include_reposts:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", "reposts_disabled", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "reposts_disabled", "event_id": ev.event_id}

        # Enforce 4-5 configured public accounts strictly
        if ev.author_handle.lower() not in self.cfg.monitoring.account_set_lower:
            await self.db.record_webhook_event(
                ev.event_id, ev.script, ev.event_type, ev.severity,
                ev.author_handle, ev.post_id, ev.event_ts, "ignored", "account_not_monitored", ev.raw_payload,
            )
            return {"status": "ignored", "reason": "account_not_monitored", "author": ev.author_handle}

        # Event-level idempotency check
        is_new_event = await self.db.record_webhook_event(
            ev.event_id, ev.script, ev.event_type, ev.severity,
            ev.author_handle, ev.post_id, ev.event_ts, "accepted", "queued", ev.raw_payload,
        )
        if not is_new_event:
            return {"status": "duplicate", "reason": "duplicate_event_id", "event_id": ev.event_id}

        if self._event_age_too_old(ev):
            self.logger.info("Skipping stale post %s from @%s (ts=%s)", ev.post_id, ev.author_handle, ev.post_ts)
            return {"status": "ignored", "reason": "post_too_old", "post_id": ev.post_id}

        # Extract & validate Solana CAs (supports multiple per post)
        extraction = extract_solana_cas(
            text=ev.text,
            urls=ev.urls,
            structured_ca=ev.structured_ca,
            ignore_addresses=self.cfg.ca_extraction.ignore_addresses,
            max_cas=self.cfg.ca_extraction.max_cas_per_post,
        )

        post_inserted = await self.db.insert_post_if_new(
            post_id=ev.post_id,
            author_handle=ev.author_handle,
            author_id=ev.author_id,
            author_name=ev.author_name,
            post_url=ev.post_url,
            post_ts=ev.post_ts,
            event_type=ev.event_type,
            script=ev.script,
            text=ev.text,
            urls=ev.urls,
            cas_found_count=0,
            source_event_id=ev.event_id,
        )

        for rej in extraction.rejected:
            await self.db.insert_rejected_ca(ev.post_id, rej["address"], rej["reason"], ev.author_handle)

        extracted_summary: list[dict[str, Any]] = []
        trades_opened: list[dict[str, Any]] = []
        buy_signal_allowed = ev.event_type in self.cfg.monitoring.buy_signal_event_types

        for ca in extraction.valid_solana:
            ca_row_id = await self.db.insert_extracted_ca(
                post_id=ev.post_id,
                address=ca.address,
                chain=ca.chain,
                source=ca.source,
                via=ca.via,
                pumpfun=ca.pumpfun,
                maybe_pair=ca.maybe_pair,
                author_handle=ev.author_handle,
                post_url=ev.post_url,
                post_ts=ev.post_ts,
                validation_status="pending",
                validation_reason="awaiting_dexscreener",
            )
            if ca_row_id is None:
                # Duplicate (post_id, address) — already processed from an earlier event
                continue

            await self.db.update_post_ca_count(ev.post_id, delta=1)
            self.logger.info(
                "CA EXTRACTED from @%s (post=%s): %s (pumpfun=%s, maybe_pair=%s, via=%s)",
                ev.author_handle,
                ev.post_id,
                ca.address,
                ca.pumpfun,
                ca.maybe_pair,
                ca.via or ca.source,
            )

            # Validate against DexScreener API
            vres = await self.dex.validate_token(ca.address, maybe_pair=ca.maybe_pair)
            tok = vres.token
            trade_info: dict[str, Any] = {"executed": False, "reason": "not_attempted"}

            if vres.valid and tok is not None:
                await self.db.update_ca_validation(
                    ca_id=ca_row_id,
                    validation_status="valid",
                    validation_reason=vres.reason,
                    resolved_mint=tok.mint_address,
                    token_symbol=tok.symbol,
                    token_name=tok.name,
                    price_usd=tok.price_usd,
                    liquidity_usd=tok.liquidity_usd,
                    market_cap_usd=tok.market_cap_usd,
                    volume_24h_usd=tok.volume_24h_usd,
                    pair_address=tok.pair_address,
                    dex_id=tok.dex_id,
                    dex_url=tok.dex_url,
                )
                if buy_signal_allowed:
                    decision = await self.trader.try_open_position(
                        token=tok,
                        author_handle=ev.author_handle,
                        post_id=ev.post_id,
                        post_url=ev.post_url,
                    )
                    trade_info = {"executed": decision.executed, "reason": decision.reason, "position_id": decision.position_id}
                    if decision.executed and decision.position:
                        trades_opened.append(decision.position)
                else:
                    trade_info = {"executed": False, "reason": "event_type_not_buy_signal"}
            else:
                await self.db.update_ca_validation(
                    ca_id=ca_row_id,
                    validation_status="rejected",
                    validation_reason=vres.reason,
                    resolved_mint=tok.mint_address if tok else None,
                    token_symbol=tok.symbol if tok else None,
                    token_name=tok.name if tok else None,
                    price_usd=tok.price_usd if tok else None,
                    liquidity_usd=tok.liquidity_usd if tok else None,
                    market_cap_usd=tok.market_cap_usd if tok else None,
                    volume_24h_usd=tok.volume_24h_usd if tok else None,
                    pair_address=tok.pair_address if tok else None,
                    dex_id=tok.dex_id if tok else None,
                    dex_url=tok.dex_url if tok else None,
                )

            extracted_summary.append({
                "address": ca.address,
                "resolved_mint": tok.mint_address if tok else None,
                "symbol": tok.symbol if tok else None,
                "validation_status": "valid" if vres.valid else "rejected",
                "validation_reason": vres.reason,
                "price_usd": tok.price_usd if tok else None,
                "trade": trade_info,
            })

        return {
            "status": "processed",
            "event_id": ev.event_id,
            "post_id": ev.post_id,
            "post_is_new": post_inserted,
            "author": ev.author_handle,
            "extracted_cas": extracted_summary,
            "rejected_candidates": extraction.rejected,
            "trades_opened": len(trades_opened),
        }


def create_app(
    config: AppConfig | None = None,
    dex_client: DexScreenerClient | None = None,
) -> FastAPI:
    cfg = config or load_config()
    setup_logging(cfg.server.log_file, cfg.server.log_level)
    ctx = BotContext(cfg, dex_client=dex_client)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await ctx.startup()
        try:
            yield
        finally:
            await ctx.shutdown()

    app = FastAPI(
        title="Solana X Account Sniper (Paper Trading Only)",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.ctx = ctx

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.webhook.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    # Chrome Private Network Access header so https://xactions.app/relay can reach http://127.0.0.1:8000
    @app.middleware("http")
    async def add_private_network_header(request: Request, call_next):
        if request.method == "OPTIONS" and request.headers.get("access-control-request-private-network") == "true":
            origin = request.headers.get("origin", "")
            allow_origin = origin if origin in cfg.webhook.allowed_origins else cfg.webhook.allowed_origins[0]
            return Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": allow_origin,
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "Content-Type"),
                    "Access-Control-Allow-Private-Network": "true",
                },
            )
        response = await call_next(request)
        if request.headers.get("origin") in cfg.webhook.allowed_origins:
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "paper_trading_only": True,
            "paper_trading_enabled": await ctx.trader.is_enabled(),
            "monitoring": ctx._monitoring_status(),
            "accounts": cfg.monitoring.accounts,
        }

    @app.post("/webhook/xactions")
    async def receive_xactions_webhook(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if not raw_body:
            raise HTTPException(status_code=400, detail="Empty request body")

        secret = cfg.webhook.secret
        if secret:
            ok, reason = verify_xactions_signature(
                raw_body=raw_body,
                headers=dict(request.headers),
                secret=secret,
                tolerance_seconds=cfg.webhook.timestamp_tolerance_seconds,
            )
            if not ok:
                ctx.logger.warning("Rejected XActions webhook signature: %s", reason)
                await ctx.db.log_error("webhook_auth", f"Signature verification failed: {reason}")
                raise HTTPException(status_code=401, detail=f"Invalid signature: {reason}")

        try:
            payload = parse_raw_json_body(raw_body)
            ev = parse_xactions_envelope(payload)
        except ValueError as exc:
            ctx.logger.warning("Invalid XActions webhook payload: %s", exc)
            await ctx.db.log_error("webhook_parse", str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        result = await ctx.process_xactions_event(ev)
        return JSONResponse(status_code=200, content=result)

    @app.get("/api/dashboard")
    async def dashboard_state() -> dict[str, Any]:
        account_stats = await ctx.db.get_account_stats()
        accounts = [
            {
                "handle": handle,
                "url": f"https://x.com/{handle}",
                "post_count": account_stats.get(handle.lower(), {}).get("post_count", 0),
                "ca_count": account_stats.get(handle.lower(), {}).get("ca_count", 0),
                "last_post_at": account_stats.get(handle.lower(), {}).get("last_post_at"),
            }
            for handle in cfg.monitoring.accounts
        ]
        return {
            "paper_trading_only": True,
            "monitoring": ctx._monitoring_status(),
            "portfolio": await ctx.trader.get_portfolio_summary(),
            "counts": await ctx.db.get_summary_counts(),
            "accounts": accounts,
            "posts": await ctx.db.get_recent_posts(limit=30),
            "extracted_cas": await ctx.db.get_recent_cas(limit=50),
            "rejected_cas": await ctx.db.get_recent_rejected_cas(limit=25),
            "open_positions": await ctx.db.get_open_positions(),
            "closed_positions": await ctx.db.get_closed_positions(limit=50),
            "errors": await ctx.db.get_recent_errors(limit=20),
            "webhook_endpoint": f"http://{cfg.server.host}:{cfg.server.port}/webhook/xactions",
        }

    @app.post("/api/paper-trading/toggle")
    async def toggle_paper_trading(body: TradingToggleRequest) -> dict[str, Any]:
        await ctx.trader.set_enabled(body.enabled)
        return {"enabled": await ctx.trader.is_enabled()}

    @app.post("/api/positions/refresh")
    async def refresh_positions() -> dict[str, Any]:
        checked = await ctx.monitor.poll_once()
        return {"checked": checked, "last_poll_at": ctx.monitor.last_poll_at}

    @app.post("/api/positions/{pos_id}/close")
    async def manual_close_position(pos_id: int) -> dict[str, Any]:
        pos = await ctx.db.get_position(pos_id)
        if not pos:
            raise HTTPException(status_code=404, detail="Position not found")
        if pos["status"] != "OPEN":
            raise HTTPException(status_code=409, detail="Position already closed")

        md = await ctx.dex.fetch_best_solana_token(pos["token_mint"], maybe_pair=False)
        exit_mkt = md.price_usd if md else float(pos["current_price_usd"])
        liq = md.liquidity_usd if md else 0.0
        closed = await ctx.trader.close_position(pos_id, exit_mkt, "MANUAL_CLOSE", liquidity_usd=liq)
        return {"closed": closed}

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app


app = create_app()
