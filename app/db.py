from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    script TEXT NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    author_handle TEXT,
    post_id TEXT,
    event_ts TEXT NOT NULL,
    received_at TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posts (
    post_id TEXT PRIMARY KEY,
    author_handle TEXT NOT NULL,
    author_id TEXT,
    author_name TEXT,
    post_url TEXT,
    post_ts TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    script TEXT NOT NULL,
    text TEXT NOT NULL,
    urls_json TEXT NOT NULL DEFAULT '[]',
    cas_found_count INTEGER NOT NULL DEFAULT 0,
    source_event_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_detected_at ON posts(detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_posts_author ON posts(LOWER(author_handle));

CREATE TABLE IF NOT EXISTS extracted_cas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL,
    address TEXT NOT NULL,
    chain TEXT NOT NULL,
    source TEXT NOT NULL,
    via TEXT,
    pumpfun INTEGER NOT NULL DEFAULT 0,
    maybe_pair INTEGER NOT NULL DEFAULT 0,
    resolved_mint TEXT,
    author_handle TEXT NOT NULL,
    post_url TEXT,
    post_ts TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    validation_status TEXT NOT NULL DEFAULT 'pending',
    validation_reason TEXT,
    token_symbol TEXT,
    token_name TEXT,
    price_usd REAL,
    liquidity_usd REAL,
    market_cap_usd REAL,
    volume_24h_usd REAL,
    pair_address TEXT,
    dex_id TEXT,
    dex_url TEXT,
    validated_at TEXT,
    UNIQUE(post_id, address)
);

CREATE INDEX IF NOT EXISTS idx_cas_detected_at ON extracted_cas(detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_cas_address ON extracted_cas(address);

CREATE TABLE IF NOT EXISTS rejected_cas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL,
    candidate TEXT NOT NULL,
    reason TEXT NOT NULL,
    author_handle TEXT,
    detected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_mint TEXT NOT NULL,
    token_symbol TEXT,
    token_name TEXT,
    pair_address TEXT,
    dex_id TEXT,
    author_handle TEXT NOT NULL,
    post_id TEXT NOT NULL,
    post_url TEXT,
    status TEXT NOT NULL, -- OPEN | CLOSED
    side TEXT NOT NULL DEFAULT 'LONG',
    entry_market_price_usd REAL NOT NULL,
    entry_price_usd REAL NOT NULL, -- after simulated buy slippage
    quantity REAL NOT NULL,
    cost_usd REAL NOT NULL,        -- notional allocated (e.g. $10)
    entry_fee_usd REAL NOT NULL,
    slippage_pct REAL NOT NULL,
    stop_loss_pct REAL NOT NULL,
    take_profit_pct REAL NOT NULL,
    stop_loss_price_usd REAL NOT NULL,
    take_profit_price_usd REAL NOT NULL,
    current_price_usd REAL NOT NULL,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_pct REAL NOT NULL DEFAULT 0.0,
    exit_market_price_usd REAL,
    exit_price_usd REAL,
    exit_fee_usd REAL,
    proceeds_usd REAL,
    realized_pnl_usd REAL,
    realized_pnl_pct REAL,
    close_reason TEXT,
    opened_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_positions_mint ON positions(token_mint);

CREATE TABLE IF NOT EXISTS error_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    component TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class Database:
    """Async SQLite persistence layer with WAL mode and restart recovery."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not connected")
        return self._conn

    # ── State helpers ──────────────────────────────────────────────────────────

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        async with self.conn.execute("SELECT value FROM bot_state WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return str(row["value"]) if row else default

    async def set_state(self, key: str, value: str) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO bot_state(key, value, updated_at)
            VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now),
        )
        await self.conn.commit()

    async def log_error(self, component: str, message: str) -> None:
        await self.conn.execute(
            "INSERT INTO error_logs(component, message, created_at) VALUES(?, ?, ?)",
            (component, message[:2000], utc_now_iso()),
        )
        await self.conn.commit()

    # ── Webhook / Post deduplication & storage ─────────────────────────────────

    async def record_webhook_event(
        self,
        event_id: str,
        script: str,
        event_type: str,
        severity: str,
        author_handle: str,
        post_id: str,
        event_ts: str,
        status: str,
        reason: str,
        raw_payload: dict[str, Any],
    ) -> bool:
        """Insert a webhook event. Returns False if event_id was already seen (duplicate)."""
        try:
            await self.conn.execute(
                """
                INSERT INTO webhook_events(
                    event_id, script, event_type, severity, author_handle,
                    post_id, event_ts, received_at, status, reason, raw_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    script,
                    event_type,
                    severity,
                    author_handle,
                    post_id,
                    event_ts,
                    utc_now_iso(),
                    status,
                    reason,
                    json.dumps(raw_payload),
                ),
            )
            await self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    async def insert_post_if_new(
        self,
        post_id: str,
        author_handle: str,
        author_id: str,
        author_name: str,
        post_url: str,
        post_ts: str,
        event_type: str,
        script: str,
        text: str,
        urls: list[str],
        cas_found_count: int,
        source_event_id: str,
    ) -> bool:
        """Store post only once. Returns False if post_id already exists."""
        try:
            await self.conn.execute(
                """
                INSERT INTO posts(
                    post_id, author_handle, author_id, author_name, post_url,
                    post_ts, detected_at, event_type, script, text, urls_json,
                    cas_found_count, source_event_id
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    author_handle,
                    author_id,
                    author_name,
                    post_url,
                    post_ts,
                    utc_now_iso(),
                    event_type,
                    script,
                    text,
                    json.dumps(urls),
                    cas_found_count,
                    source_event_id,
                ),
            )
            await self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    async def update_post_ca_count(self, post_id: str, delta: int = 1) -> None:
        await self.conn.execute(
            "UPDATE posts SET cas_found_count = cas_found_count + ? WHERE post_id = ?",
            (delta, post_id),
        )
        await self.conn.commit()

    async def insert_extracted_ca(
        self,
        post_id: str,
        address: str,
        chain: str,
        source: str,
        via: str,
        pumpfun: bool,
        maybe_pair: bool,
        author_handle: str,
        post_url: str,
        post_ts: str,
        validation_status: str = "pending",
        validation_reason: str = "",
    ) -> int | None:
        """Insert extracted CA. Returns row id, or None if (post_id, address) already stored."""
        try:
            cur = await self.conn.execute(
                """
                INSERT INTO extracted_cas(
                    post_id, address, chain, source, via, pumpfun, maybe_pair,
                    author_handle, post_url, post_ts, detected_at,
                    validation_status, validation_reason
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    address,
                    chain,
                    source,
                    via,
                    int(pumpfun),
                    int(maybe_pair),
                    author_handle,
                    post_url,
                    post_ts,
                    utc_now_iso(),
                    validation_status,
                    validation_reason,
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid) if cur.lastrowid is not None else None
        except sqlite3.IntegrityError:
            return None

    async def update_ca_validation(
        self,
        ca_id: int,
        validation_status: str,
        validation_reason: str,
        resolved_mint: str | None = None,
        token_symbol: str | None = None,
        token_name: str | None = None,
        price_usd: float | None = None,
        liquidity_usd: float | None = None,
        market_cap_usd: float | None = None,
        volume_24h_usd: float | None = None,
        pair_address: str | None = None,
        dex_id: str | None = None,
        dex_url: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE extracted_cas SET
                validation_status = ?,
                validation_reason = ?,
                resolved_mint = COALESCE(?, resolved_mint),
                token_symbol = ?,
                token_name = ?,
                price_usd = ?,
                liquidity_usd = ?,
                market_cap_usd = ?,
                volume_24h_usd = ?,
                pair_address = ?,
                dex_id = ?,
                dex_url = ?,
                validated_at = ?
            WHERE id = ?
            """,
            (
                validation_status,
                validation_reason,
                resolved_mint,
                token_symbol,
                token_name,
                price_usd,
                liquidity_usd,
                market_cap_usd,
                volume_24h_usd,
                pair_address,
                dex_id,
                dex_url,
                utc_now_iso(),
                ca_id,
            ),
        )
        await self.conn.commit()

    async def insert_rejected_ca(
        self,
        post_id: str,
        candidate: str,
        reason: str,
        author_handle: str,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO rejected_cas(post_id, candidate, reason, author_handle, detected_at)
            VALUES(?, ?, ?, ?, ?)
            """,
            (post_id, candidate[:120], reason[:120], author_handle, utc_now_iso()),
        )
        await self.conn.commit()

    # ── Positions & paper trading persistence ──────────────────────────────────

    async def get_open_positions(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_closed_positions(self, limit: int = 100) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM positions WHERE status = 'CLOSED' ORDER BY closed_at DESC LIMIT ?",
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_position(self, pos_id: int) -> dict[str, Any] | None:
        async with self.conn.execute("SELECT * FROM positions WHERE id = ?", (pos_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_last_position_time_for_mint(self, token_mint: str) -> str | None:
        async with self.conn.execute(
            "SELECT opened_at FROM positions WHERE token_mint = ? ORDER BY opened_at DESC LIMIT 1",
            (token_mint,),
        ) as cur:
            row = await cur.fetchone()
            return str(row["opened_at"]) if row else None

    async def insert_position(self, fields: dict[str, Any]) -> int:
        cols = list(fields.keys())
        placeholders = ", ".join("?" for _ in cols)
        col_sql = ", ".join(cols)
        cur = await self.conn.execute(
            f"INSERT INTO positions({col_sql}) VALUES({placeholders})",
            tuple(fields[c] for c in cols),
        )
        await self.conn.commit()
        return int(cur.lastrowid)

    async def update_position_mark(
        self,
        pos_id: int,
        current_price_usd: float,
        unrealized_pnl_usd: float,
        unrealized_pnl_pct: float,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE positions
            SET current_price_usd = ?, unrealized_pnl_usd = ?, unrealized_pnl_pct = ?, updated_at = ?
            WHERE id = ? AND status = 'OPEN'
            """,
            (current_price_usd, unrealized_pnl_usd, unrealized_pnl_pct, utc_now_iso(), pos_id),
        )
        await self.conn.commit()

    async def close_position(
        self,
        pos_id: int,
        exit_market_price_usd: float,
        exit_price_usd: float,
        exit_fee_usd: float,
        proceeds_usd: float,
        realized_pnl_usd: float,
        realized_pnl_pct: float,
        close_reason: str,
    ) -> None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            UPDATE positions SET
                status = 'CLOSED',
                current_price_usd = ?,
                unrealized_pnl_usd = 0.0,
                unrealized_pnl_pct = 0.0,
                exit_market_price_usd = ?,
                exit_price_usd = ?,
                exit_fee_usd = ?,
                proceeds_usd = ?,
                realized_pnl_usd = ?,
                realized_pnl_pct = ?,
                close_reason = ?,
                updated_at = ?,
                closed_at = ?
            WHERE id = ? AND status = 'OPEN'
            """,
            (
                exit_market_price_usd,
                exit_market_price_usd,
                exit_price_usd,
                exit_fee_usd,
                proceeds_usd,
                realized_pnl_usd,
                realized_pnl_pct,
                close_reason,
                now,
                now,
                pos_id,
            ),
        )
        await self.conn.commit()

    # ── Dashboard query helpers ────────────────────────────────────────────────

    async def get_recent_posts(self, limit: int = 30) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM posts ORDER BY detected_at DESC LIMIT ?", (limit,)
        ) as cur:
            rows = []
            for r in await cur.fetchall():
                d = dict(r)
                d["urls"] = json.loads(d.pop("urls_json", "[]") or "[]")
                rows.append(d)
            return rows

    async def get_recent_cas(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM extracted_cas ORDER BY detected_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_recent_rejected_cas(self, limit: int = 30) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM rejected_cas ORDER BY detected_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_account_stats(self) -> dict[str, dict[str, Any]]:
        stats: dict[str, dict[str, Any]] = {}
        async with self.conn.execute(
            """
            SELECT LOWER(author_handle) AS h,
                   COUNT(*) AS post_count,
                   MAX(detected_at) AS last_post_at
            FROM posts
            GROUP BY LOWER(author_handle)
            """
        ) as cur:
            for r in await cur.fetchall():
                stats[r["h"]] = {
                    "post_count": r["post_count"],
                    "last_post_at": r["last_post_at"],
                    "ca_count": 0,
                }
        async with self.conn.execute(
            """
            SELECT LOWER(author_handle) AS h, COUNT(*) AS ca_count
            FROM extracted_cas
            GROUP BY LOWER(author_handle)
            """
        ) as cur:
            for r in await cur.fetchall():
                entry = stats.setdefault(r["h"], {"post_count": 0, "last_post_at": None, "ca_count": 0})
                entry["ca_count"] = r["ca_count"]
        return stats

    async def get_recent_errors(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM error_logs ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_summary_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table, key in [
            ("webhook_events", "webhook_events"),
            ("posts", "posts"),
            ("extracted_cas", "extracted_cas"),
            ("rejected_cas", "rejected_cas"),
        ]:
            async with self.conn.execute(f"SELECT COUNT(*) AS c FROM {table}") as cur:
                row = await cur.fetchone()
                counts[key] = int(row["c"]) if row else 0
        return counts
