#!/usr/bin/env python3
"""Phase-1 test: send realistic XActions relay webhook events for all 5 configured accounts.

Verifies:
- Account allowlist (accepts configured 5 accounts, ignores others)
- Duplicate event / post prevention
- Multiple CA extraction & Base58 validation
- Invalid CA rejection & suspected-fake event blocking
- Monitoring status updates

Usage:
    python3 scripts/test_five_accounts.py --url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config  # noqa: E402

SAMPLE_MINTS = [
    "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",  # BONK
    "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm",  # WIF
    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",   # JUP
    "7E3Z4LP9vCchVxkGdTyW5MAF2Kqs81qSdYzLmbRRpump",  # pump-suffix valid 32-byte example
    "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",  # RAY
]


def build_cawatch_event(handle: str, post_id: str, event_id: str, text: str, ca: dict | None = None, event_type: str = "ca_detected", script: str = "caWatch") -> dict:
    now = datetime.now(timezone.utc).isoformat()
    ev = {
        "id": event_id,
        "ts": now,
        "script": script,
        "type": event_type,
        "severity": "urgent" if ca else "notable",
        "account": {"id": "1000000001", "handle": handle, "name": handle},
        "title": f"Test {event_type} from @{handle}",
        "text": text,
        "url": f"https://x.com/{handle}/status/{post_id}",
        "data": {
            "author": {"handle": handle, "followers": 50000, "verified": True, "accountAgeDays": 800},
            "postId": post_id,
            "postUrl": f"https://x.com/{handle}/status/{post_id}",
            "postText": text,
            "postedAt": now,
            "postKind": "post",
        },
    }
    if ca:
        ev["ca"] = ca
    return {"source": "xactions", "v": 1, "kind": "alert", "script": script, "event": ev}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    args = parser.parse_args()

    cfg = load_config(args.config)
    accounts = cfg.monitoring.accounts
    base = args.url.rstrip("/")
    stamp = int(time.time())

    print(f"Testing Phase-1 monitoring & CA extraction against {base}")
    print(f"Configured accounts ({len(accounts)}): {', '.join('@' + h for h in accounts)}\n")

    with httpx.Client(timeout=20.0) as client:
        for i, handle in enumerate(accounts):
            mint = SAMPLE_MINTS[i % len(SAMPLE_MINTS)]
            # Include an invalid address and multiple valid CAs on account #0
            if i == 0:
                text = f"Multi-CA test: {mint} and https://pump.fun/coin/{SAMPLE_MINTS[3]} (bad: 0OIlBADADDR)"
                ca_obj = {"address": mint, "chain": "solana", "source": "post", "pumpfun": False}
            elif i == 1:
                text = f"DexScreener link https://dexscreener.com/solana/{mint}"
                ca_obj = {"address": mint, "chain": "solana", "source": "post_link", "pumpfun": False, "maybePair": True}
            else:
                text = f"Live signal check {mint}"
                ca_obj = {"address": mint, "chain": "solana", "source": "post", "pumpfun": mint.endswith("pump")}

            payload = build_cawatch_event(handle, f"{stamp}{i}", f"smoke-{stamp}-{i}", text, ca=ca_obj)
            resp = client.post(f"{base}/webhook/xactions", json=payload)
            print(f"[{i+1}/{len(accounts)}] @{handle}: HTTP {resp.status_code} -> {resp.json().get('status')} | CAs={len(resp.json().get('extracted_cas', []))}")

            # Verify duplicate protection using exact same event_id
            if i == 0:
                dup = client.post(f"{base}/webhook/xactions", json=payload)
                print(f"      duplicate check: HTTP {dup.status_code} -> {dup.json().get('status')}")

        # Unmonitored account must be ignored
        ign = build_cawatch_event("random_ignored_user", f"{stamp}99", f"smoke-ign-{stamp}", f"CA {SAMPLE_MINTS[0]}")
        r_ign = client.post(f"{base}/webhook/xactions", json=ign)
        print(f"[ignored acct] HTTP {r_ign.status_code} -> {r_ign.json()}")

        # Suspected fake CA event must be ignored
        fake = build_cawatch_event(accounts[0], f"{stamp}98", f"smoke-fake-{stamp}", "fake", ca={"address": SAMPLE_MINTS[0], "chain": "solana"}, event_type="fake_ca_reply", script="fakeCaReplyWatch")
        r_fake = client.post(f"{base}/webhook/xactions", json=fake)
        print(f"[suspected fake] HTTP {r_fake.status_code} -> {r_fake.json()}")

        dash = client.get(f"{base}/api/dashboard").json()
        print("\nSummary:")
        print(f"  Monitoring state : {dash['monitoring']['state']}")
        print(f"  Paper trading ON : {dash['portfolio']['enabled']}")
        print(f"  Posts stored     : {dash['counts']['posts']}")
        print(f"  CAs extracted    : {dash['counts']['extracted_cas']}")
        print(f"  Rejected CAs     : {dash['counts']['rejected_cas']}")
        print(f"  Open positions   : {dash['portfolio']['open_count']} / {dash['portfolio']['max_open_positions']}")


if __name__ == "__main__":
    main()
