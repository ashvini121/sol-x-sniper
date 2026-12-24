# Solana X Account Sniper — Paper Trading Bot

Lightweight Python/FastAPI bot that receives **real XActions watcher relay webhooks** for **4–5 selected public X accounts**, extracts & validates Solana contract addresses (Base58 32-byte decoding), validates tokens via the **DexScreener API**, and simulates paper trades (**paper trading only — never touches wallet keys or real swaps**).

---

## Verified XActions Integration (from `nirholas/XActions`)

After inspecting `docs/watchers.md`, `browser/accountWatch.js`, `browser/caWatch.js`, `dashboard/relay.html`, and `src/notifications/webhook.js`:

1. **Browser watchers** (`browser/caWatch.js` and `browser/accountWatch.js`) run inside a logged-in `x.com/home` tab. They read X's own GraphQL responses (`UserByScreenName`, `UserTweets`, etc.) via a hidden same-origin iframe (with automatic tab-mode fallback).
2. Because `x.com` CSP blocks direct outbound requests to external webhooks, watchers send `postMessage` events to the **XActions Alert Relay** (`https://xactions.app/relay`, window name `xactions-relay`).
3. The relay forwards alerts as JSON to a **Generic webhook (JSON)** destination (`http://127.0.0.1:8000/webhook/xactions` is explicitly allowed by the relay without HTTPS):
   ```json
   {
     "source": "xactions",
     "v": 1,
     "kind": "alert",
     "script": "caWatch",
     "event": {
       "id": "caWatch-m4x2k1-8f3a1c",
       "ts": "2026-12-13T14:02:11.512Z",
       "script": "caWatch",
       "type": "ca_detected",
       "severity": "urgent",
       "account": { "id": "...", "handle": "someone", "name": "Some One" },
       "title": "New Solana address (pump.fun) from @someone",
       "text": "<mint>",
       "url": "https://x.com/someone/status/...",
       "data": { "postId": "...", "postUrl": "...", "postText": "...", "postedAt": "..." },
       "ca": { "address": "<mint>", "chain": "solana", "source": "post", "pumpfun": true, "maybePair": false }
     }
   }
   ```
4. If CORS fails in the browser, the relay retries once as `text/plain` in `no-cors` mode. Our receiver (`/webhook/xactions`) sets CORS + Chrome Private Network Access headers (`Access-Control-Allow-Private-Network: true`) and parses raw JSON regardless of `Content-Type`.
5. **Security & signal safety** (per `docs/watchers.md`):
   - Always rejects suspected-fake event types (`fake_ca_reply`, `fake_ca_post`, `official_new_ca`).
   - Resolves `ca.maybePair === true` (DexScreener / Photon pool URLs) via DexScreener pair lookup before validating the token mint.
   - Optionally verifies HMAC-SHA256 signatures (`X-XActions-Signature`, `X-XActions-Timestamp`) matching `src/notifications/webhook.js` if `XACTIONS_WEBHOOK_SECRET` is set.
   - Deduplicates by `event.id`, `post_id`, and `(post_id, address)` in SQLite.

---

## Project Layout

```text
sol-x-sniper/
├── config.yaml                       # 4–5 accounts, DexScreener filters, paper trading settings
├── .env.example                      # Optional env overrides
├── requirements.txt
├── app/
│   ├── main.py                       # FastAPI webhook receiver, dashboard API, restart recovery
│   ├── config.py                     # Typed config loader (enforces 1–5 unique X handles)
│   ├── db.py                         # Async SQLite (WAL mode) persistence & deduplication
│   ├── logging_setup.py              # Rotating file + console logger
│   ├── xactions_adapter.py           # Real XActions relay envelope parser + HMAC verifier
│   ├── ca_extractor.py               # Pure Python Base58 32-byte decoder + token URL parser
│   ├── dexscreener.py                # Async DexScreener validator (liquidity, mcap, vol, staleness)
│   ├── paper_trader.py               # Paper trading engine ($300, $10/trade, max 5, 2% slip, SL/TP)
│   └── monitor.py                    # Asyncio price refresh & SL/TP supervisor with backoff
├── static/
│   └── index.html                    # Lightweight dark dashboard
├── scripts/
│   ├── run.sh                        # Ubuntu startup script
│   ├── generate_watcher_snippet.py   # Injects your 5 accounts into XActions caWatch/accountWatch
│   └── test_five_accounts.py         # Phase-1 5-account smoke test
└── tests/                            # Unit & end-to-end async tests
```

---

## Quick Start on Ubuntu

```bash
cd sol-x-sniper
chmod +x scripts/run.sh
./scripts/run.sh
```

Open the dark dashboard at `http://127.0.0.1:8000`.

---

## Phase 1: Test Monitoring & CA Extraction First (Paper Trading Paused)

By default `config.yaml` ships with `paper_trading.enabled: false` so you can verify monitoring and CA extraction across all 5 accounts before activating simulated buys.

1. Edit `monitoring.accounts` in `config.yaml` with your 4–5 target public X handles (without `@`).
2. Start the server (`./scripts/run.sh`).
3. Run the 5-account smoke test in another terminal:
   ```bash
   .venv/bin/python scripts/test_five_accounts.py --url http://127.0.0.1:8000
   ```
4. Connect the **real XActions browser watcher**:
   ```bash
   git clone --depth 1 https://github.com/nirholas/XActions ~/XActions
   .venv/bin/python scripts/generate_watcher_snippet.py --xactions-dir ~/XActions --watcher caWatch
   ```
   - Open `https://x.com/home` in Chrome (dedicated window so timers aren't throttled).
   - Open DevTools Console (`F12`), paste `data/caWatch.configured.js`, press Enter.
   - Click **Start**, then click **Connect relay** (opens `https://xactions.app/relay`).
   - Add destination **Generic webhook (JSON)**: `http://127.0.0.1:8000/webhook/xactions`.
   - Click **Send test alert** — it will appear as `test_ok` and mark the dashboard status **Watcher Active**.

> **Tip:** To also detect posts without CAs, generate and run `accountWatch` the same way (`--watcher accountWatch`).

---

## Phase 2: Activate Paper Trading

Once Phase-1 monitoring looks right:
- Click **Enable Paper Trading** in the dashboard (persisted across restarts in SQLite), **or** set `paper_trading.enabled: true` in `config.yaml`.

Defaults:
- Starting balance: `$300.00`
- Trade size: `$10.00`
- Max open positions: `5`
- Max simulated slippage: `2.0%`
- Simulated fees: `0.5%` per side
- Stop-loss: `-25%` | Take-profit: `+50%`
- Refresh interval: `20s`

---

## Run Tests

```bash
.venv/bin/pytest -v
```

---

## Safety Disclaimer

**PAPER TRADING ONLY.** This tool never asks for, stores, or uses Solana wallet private keys, and never signs or broadcasts real blockchain transactions.
