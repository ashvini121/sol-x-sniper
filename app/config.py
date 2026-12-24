from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator

HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000
    db_path: str = "data/sniper.db"
    log_file: str = "logs/sniper.log"
    log_level: str = "INFO"


class MonitoringConfig(BaseModel):
    accounts: list[str] = Field(default_factory=list)
    allowed_scripts: list[str] = Field(default_factory=lambda: ["accountWatch", "caWatch", "relay-test"])
    allowed_event_types: list[str] = Field(
        default_factory=lambda: ["new_post", "new_quote", "new_repost", "new_reply", "ca_detected", "test"]
    )
    buy_signal_event_types: list[str] = Field(default_factory=lambda: ["new_post", "new_quote", "ca_detected"])
    include_replies: bool = False
    include_reposts: bool = False
    stale_after_seconds: int = 600
    max_post_age_minutes: int = 60

    @field_validator("accounts")
    @classmethod
    def validate_accounts(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            h = raw.strip().lstrip("@")
            if not HANDLE_RE.match(h):
                raise ValueError(f"Invalid X handle in monitoring.accounts: {raw!r}")
            low = h.lower()
            if low not in seen:
                seen.add(low)
                cleaned.append(h)
        if not (1 <= len(cleaned) <= 5):
            raise ValueError(f"monitoring.accounts must contain 1 to 5 unique handles (got {len(cleaned)})")
        return cleaned

    @property
    def account_set_lower(self) -> set[str]:
        return {a.lower() for a in self.accounts}


class WebhookConfig(BaseModel):
    secret_env: str = "XACTIONS_WEBHOOK_SECRET"
    timestamp_tolerance_seconds: int = 300
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["https://xactions.app", "http://localhost:8000", "http://127.0.0.1:8000"]
    )

    @property
    def secret(self) -> str | None:
        val = os.getenv(self.secret_env, "").strip()
        return val or None


class CAExtractionConfig(BaseModel):
    ignore_addresses: list[str] = Field(default_factory=list)
    max_cas_per_post: int = 5


class DexScreenerConfig(BaseModel):
    base_url: str = "https://api.dexscreener.com"
    timeout_seconds: float = 10.0
    min_liquidity_usd: float = 15000.0
    min_volume_24h_usd: float = 5000.0
    min_market_cap_usd: float = 20000.0
    max_market_cap_usd: float = 500_000_000.0
    max_volume_to_liquidity_ratio: float = 50.0
    min_txns_24h: int = 10
    min_volume_1h_usd: float = 0.0
    require_price_change_present: bool = False
    max_abs_price_change_1h_pct: float = 5000.0
    min_price_change_1h_pct: float = -90.0
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    cache_ttl_seconds: float = 15.0


class PaperTradingConfig(BaseModel):
    enabled: bool = False
    starting_balance_usd: float = Field(default=300.0, gt=0)
    trade_size_usd: float = Field(default=10.0, gt=0)
    max_open_positions: int = Field(default=5, ge=1, le=50)
    max_slippage_pct: float = Field(default=2.0, ge=0.0, le=20.0)
    fee_pct_per_side: float = Field(default=0.5, ge=0.0, le=10.0)
    stop_loss_pct: float = Field(default=25.0, gt=0.0, lt=100.0)
    take_profit_pct: float = Field(default=50.0, gt=0.0)
    price_poll_interval_seconds: float = Field(default=20.0, ge=5.0)
    reentry_cooldown_seconds: int = Field(default=3600, ge=0)
    allow_multiple_entries_per_token: bool = False


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    ca_extraction: CAExtractionConfig = Field(default_factory=CAExtractionConfig)
    dexscreener: DexScreenerConfig = Field(default_factory=DexScreenerConfig)
    paper_trading: PaperTradingConfig = Field(default_factory=PaperTradingConfig)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    path = Path(config_path or os.getenv("SNIPER_CONFIG_PATH", "config.yaml"))
    data: dict[str, Any] = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Config file {path} must contain a YAML mapping")
        data = raw

    cfg = AppConfig.model_validate(data)

    # Environment variable overrides
    if os.getenv("SNIPER_HOST"):
        cfg.server.host = os.environ["SNIPER_HOST"].strip()
    if os.getenv("SNIPER_PORT"):
        cfg.server.port = int(os.environ["SNIPER_PORT"])
    if os.getenv("SNIPER_DB_PATH"):
        cfg.server.db_path = os.environ["SNIPER_DB_PATH"].strip()
    if os.getenv("SNIPER_PAPER_TRADING_ENABLED") is not None:
        val = os.environ["SNIPER_PAPER_TRADING_ENABLED"].strip().lower()
        cfg.paper_trading.enabled = val in {"1", "true", "yes", "on"}

    return cfg
