from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import DexScreenerConfig

logger = logging.getLogger("sniper.dexscreener")


@dataclass
class TokenMarketData:
    mint_address: str
    symbol: str
    name: str
    pair_address: str
    dex_id: str
    dex_url: str
    price_usd: float
    liquidity_usd: float
    market_cap_usd: float
    volume_24h_usd: float
    volume_1h_usd: float
    txns_24h: int
    price_change_1h_pct: float | None
    price_change_24h_pct: float | None
    pair_created_at_ms: int | None
    fetched_at: float


@dataclass
class ValidationResult:
    valid: bool
    reason: str
    token: TokenMarketData | None = None


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def parse_pair_to_market_data(pair: dict[str, Any], fetched_at: float | None = None) -> TokenMarketData | None:
    if not isinstance(pair, dict):
        return None
    if str(pair.get("chainId") or "").lower() != "solana":
        return None

    base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
    mint = str(base.get("address") or "").strip()
    if not mint:
        return None

    price = _to_float(pair.get("priceUsd"))
    if price is None or price <= 0:
        return None

    liq = pair.get("liquidity") if isinstance(pair.get("liquidity"), dict) else {}
    vol = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    h24_txns = txns.get("h24") if isinstance(txns.get("h24"), dict) else {}
    pc = pair.get("priceChange") if isinstance(pair.get("priceChange"), dict) else {}

    market_cap = _to_float(pair.get("marketCap"))
    if market_cap is None or market_cap <= 0:
        market_cap = _to_float(pair.get("fdv")) or 0.0

    created_raw = pair.get("pairCreatedAt")
    pair_created_ms = _to_int(created_raw) if created_raw is not None else None

    return TokenMarketData(
        mint_address=mint,
        symbol=str(base.get("symbol") or "UNKNOWN")[:24],
        name=str(base.get("name") or "Unknown Token")[:80],
        pair_address=str(pair.get("pairAddress") or ""),
        dex_id=str(pair.get("dexId") or ""),
        dex_url=str(pair.get("url") or ""),
        price_usd=price,
        liquidity_usd=max(0.0, _to_float(liq.get("usd")) or 0.0),
        market_cap_usd=max(0.0, market_cap),
        volume_24h_usd=max(0.0, _to_float(vol.get("h24")) or 0.0),
        volume_1h_usd=max(0.0, _to_float(vol.get("h1")) or 0.0),
        txns_24h=_to_int(h24_txns.get("buys")) + _to_int(h24_txns.get("sells")),
        price_change_1h_pct=_to_float(pc.get("h1")),
        price_change_24h_pct=_to_float(pc.get("h24")),
        pair_created_at_ms=pair_created_ms,
        fetched_at=fetched_at if fetched_at is not None else time.time(),
    )


def evaluate_token_filters(data: TokenMarketData, cfg: DexScreenerConfig) -> tuple[bool, str]:
    """Check liquidity, market cap, volume, tx activity, and suspicious/stale heuristics."""
    if data.price_usd <= 0 or not math.isfinite(data.price_usd):
        return False, "invalid_price"

    if data.liquidity_usd < cfg.min_liquidity_usd:
        return False, f"low_liquidity_{data.liquidity_usd:.0f}<{cfg.min_liquidity_usd:.0f}"

    if data.volume_24h_usd < cfg.min_volume_24h_usd:
        return False, f"low_volume_24h_{data.volume_24h_usd:.0f}<{cfg.min_volume_24h_usd:.0f}"

    if cfg.min_volume_1h_usd > 0 and data.volume_1h_usd < cfg.min_volume_1h_usd:
        return False, f"stale_volume_1h_{data.volume_1h_usd:.0f}<{cfg.min_volume_1h_usd:.0f}"

    if data.market_cap_usd < cfg.min_market_cap_usd:
        return False, f"low_mcap_{data.market_cap_usd:.0f}<{cfg.min_market_cap_usd:.0f}"

    if cfg.max_market_cap_usd > 0 and data.market_cap_usd > cfg.max_market_cap_usd:
        return False, f"high_mcap_{data.market_cap_usd:.0f}>{cfg.max_market_cap_usd:.0f}"

    if data.txns_24h < cfg.min_txns_24h:
        return False, f"low_txns_24h_{data.txns_24h}<{cfg.min_txns_24h}"

    if cfg.max_volume_to_liquidity_ratio > 0 and data.liquidity_usd > 0:
        ratio = data.volume_24h_usd / data.liquidity_usd
        if ratio > cfg.max_volume_to_liquidity_ratio:
            return False, f"suspicious_vol_liq_ratio_{ratio:.1f}"

    if cfg.require_price_change_present and data.price_change_1h_pct is None and data.price_change_24h_pct is None:
        return False, "stale_missing_price_change"

    if data.price_change_1h_pct is not None:
        if data.price_change_1h_pct > cfg.max_abs_price_change_1h_pct:
            return False, f"suspicious_pump_1h_{data.price_change_1h_pct:.1f}pct"
        if data.price_change_1h_pct < cfg.min_price_change_1h_pct:
            return False, f"suspicious_dump_1h_{data.price_change_1h_pct:.1f}pct"

    return True, "passed"


class DexScreenerClient:
    """Async DexScreener API client with retry/backoff and TTL cache."""

    def __init__(self, cfg: DexScreenerConfig, client: httpx.AsyncClient | None = None) -> None:
        self.cfg = cfg
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.cfg.base_url.rstrip("/"),
                timeout=self.cfg.timeout_seconds,
                headers={"Accept": "application/json", "User-Agent": "sol-x-sniper-paper/1.0"},
            )

    async def close(self) -> None:
        if self._client is not None and self._external_client is None:
            await self._client.aclose()
            self._client = None

    async def _get_json(self, path: str) -> dict[str, Any] | None:
        if self._client is None:
            await self.start()
        assert self._client is not None

        url = path if path.startswith("http") else f"{self.cfg.base_url.rstrip('/')}{path}"
        last_exc: Exception | None = None
        for attempt in range(1, self.cfg.max_retries + 1):
            try:
                resp = await self._client.get(url)
                if resp.status_code == 429 or resp.status_code >= 500:
                    delay = self.cfg.backoff_base_seconds * (2 ** (attempt - 1))
                    logger.warning("DexScreener HTTP %s for %s (attempt %s/%s); sleeping %.1fs", resp.status_code, path, attempt, self.cfg.max_retries, delay)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else None
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt < self.cfg.max_retries:
                    delay = self.cfg.backoff_base_seconds * (2 ** (attempt - 1))
                    logger.warning("DexScreener error %s on %s (attempt %s/%s); retrying in %.1fs", exc, path, attempt, self.cfg.max_retries, delay)
                    await asyncio.sleep(delay)
        if last_exc:
            raise RuntimeError(f"DexScreener request failed for {path}: {last_exc}") from last_exc
        return None

    async def fetch_pairs(self, address: str, maybe_pair: bool = False) -> list[dict[str, Any]]:
        cache_key = f"{'pair' if maybe_pair else 'token'}:{address}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < self.cfg.cache_ttl_seconds:
            return cached[1]

        pairs: list[dict[str, Any]] = []
        if maybe_pair:
            # Resolve DexScreener / Photon link address as a Solana pair first
            pair_data = await self._get_json(f"/latest/dex/pairs/solana/{address}")
            if pair_data:
                if isinstance(pair_data.get("pairs"), list):
                    pairs = pair_data["pairs"]
                elif isinstance(pair_data.get("pair"), dict):
                    pairs = [pair_data["pair"]]

        if not pairs:
            tok_data = await self._get_json(f"/latest/dex/tokens/{address}")
            if tok_data and isinstance(tok_data.get("pairs"), list):
                pairs = tok_data["pairs"]

        self._cache[cache_key] = (now, pairs)
        return pairs

    def _select_best_solana_pair(self, pairs: list[dict[str, Any]]) -> TokenMarketData | None:
        now = time.time()
        candidates: list[TokenMarketData] = []
        for p in pairs:
            md = parse_pair_to_market_data(p, fetched_at=now)
            if md is not None:
                candidates.append(md)
        if not candidates:
            return None
        # Highest liquidity Solana pair gives the cleanest price/slippage baseline
        candidates.sort(key=lambda x: (x.liquidity_usd, x.volume_24h_usd), reverse=True)
        return candidates[0]

    async def fetch_best_solana_token(self, address: str, maybe_pair: bool = False) -> TokenMarketData | None:
        pairs = await self.fetch_pairs(address, maybe_pair=maybe_pair)
        return self._select_best_solana_pair(pairs)

    async def validate_token(self, address: str, maybe_pair: bool = False) -> ValidationResult:
        try:
            best = await self.fetch_best_solana_token(address, maybe_pair=maybe_pair)
        except Exception as exc:
            logger.error("DexScreener validation failed for %s: %s", address, exc)
            return ValidationResult(valid=False, reason=f"dexscreener_error: {exc}")

        if best is None:
            return ValidationResult(valid=False, reason="no_solana_pair_found")

        # Verify that the returned mint itself looks like a Solana token mint
        if maybe_pair and best.mint_address == address:
            # Fine: it was actually a mint address inside the URL
            pass

        ok, reason = evaluate_token_filters(best, self.cfg)
        return ValidationResult(valid=ok, reason=reason, token=best)
