#!/usr/bin/env python3
"""Generate a pre-configured XActions browser watcher script using your config.yaml handles.

Usage:
    python3 scripts/generate_watcher_snippet.py --xactions-dir /path/to/XActions --watcher caWatch
    python3 scripts/generate_watcher_snippet.py --xactions-dir /path/to/XActions --watcher accountWatch
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Inject configured accounts into XActions browser watcher scripts.")
    parser.add_argument("--xactions-dir", required=True, help="Path to cloned https://github.com/nirholas/XActions")
    parser.add_argument("--watcher", choices=["caWatch", "accountWatch"], default="caWatch")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--out", default="", help="Output file path (defaults to data/<watcher>.configured.js)")
    args = parser.parse_args()

    cfg = load_config(args.config)
    src = Path(args.xactions_dir) / "browser" / f"{args.watcher}.js"
    if not src.exists():
        raise SystemExit(f"Watcher file not found: {src}")

    content = src.read_text(encoding="utf-8")
    handles = cfg.monitoring.accounts

    if args.watcher == "caWatch":
        targets = [f"@{h}" for h in handles]
        content, n = re.subn(
            r"targets:\s*\[\],",
            f"targets: {json.dumps(targets)},",
            content,
            count=1,
        )
        if n != 1:
            raise SystemExit("Could not locate `targets: [],` in caWatch.js")
        content = re.sub(r"minCycleSeconds:\s*\d+,", "minCycleSeconds: 45,", content, count=1)
        content = re.sub(r"targetDelaySeconds:\s*\d+,", "targetDelaySeconds: 4,", content, count=1)
        content = re.sub(r"ignoreReplies:\s*(?:true|false),", f"ignoreReplies: {'false' if cfg.monitoring.include_replies else 'true'},", content, count=1)
    else:
        content, n = re.subn(
            r"accounts:\s*\[\],",
            f"accounts: {json.dumps(handles)},",
            content,
            count=1,
        )
        if n != 1:
            raise SystemExit("Could not locate `accounts: [],` in accountWatch.js")
        content = re.sub(r"minCycleSeconds:\s*\d+,", "minCycleSeconds: 60,", content, count=1)
        content = re.sub(r"targetDelaySeconds:\s*\d+,", "targetDelaySeconds: 4,", content, count=1)
        content = re.sub(r"includeReplies:\s*(?:true|false),", f"includeReplies: {'true' if cfg.monitoring.include_replies else 'false'},", content, count=1)

    out_path = Path(args.out) if args.out else ROOT / "data" / f"{args.watcher}.configured.js"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    print(f"Wrote {out_path}")
    print(f"Configured {len(handles)} accounts: {', '.join('@' + h for h in handles)}")
    print("Next steps:")
    print("  1. Open https://x.com/home in Chrome and paste the contents of that file into DevTools Console.")
    print("  2. Click 'Start' in the watcher panel.")
    print("  3. Click 'Connect relay' to open https://xactions.app/relay.")
    print(f"  4. In the relay, add destination 'Generic webhook (JSON)': http://{cfg.server.host}:{cfg.server.port}/webhook/xactions")


if __name__ == "__main__":
    main()
