from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

# Exact header names from XActions src/notifications/webhook.js
HEADER_SIGNATURE = "x-xactions-signature"
HEADER_TIMESTAMP = "x-xactions-timestamp"
HEADER_EVENT = "x-xactions-event"
HEADER_DELIVERY = "x-xactions-delivery"

# Suspected-fake event types documented in XActions docs/watchers.md and dashboard/relay.html
FAKE_CA_EVENT_TYPES = frozenset({"fake_ca_reply", "fake_ca_post", "official_new_ca"})
POST_ID_FROM_URL_RE = re.compile(r"/status/(\d+)")


def verify_xactions_signature(
    raw_body: bytes,
    headers: dict[str, str],
    secret: str,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> tuple[bool, str]:
    """Verify HMAC-SHA256 signature matching XActions src/notifications/webhook.js.

    Signed payload format: `<unix_timestamp>.<raw_body>`
    Signature header format: `sha256=<hex>`
    """
    if not secret:
        return False, "no_secret_configured"

    norm = {k.lower(): v for k, v in headers.items()}
    sig = norm.get(HEADER_SIGNATURE, "").strip()
    ts_raw = norm.get(HEADER_TIMESTAMP, "").strip()

    if not sig:
        return False, f"missing_{HEADER_SIGNATURE}"
    if not ts_raw:
        return False, f"missing_{HEADER_TIMESTAMP}"

    try:
        ts_num = float(ts_raw)
    except ValueError:
        return False, f"invalid_{HEADER_TIMESTAMP}"

    signed_bytes = f"{ts_raw}.".encode("utf-8") + raw_body
    expected_hex = hmac.new(secret.encode("utf-8"), signed_bytes, hashlib.sha256).hexdigest()
    expected_sig = f"sha256={expected_hex}"

    if not hmac.compare_digest(expected_sig, sig):
        return False, "signature_mismatch"

    if tolerance_seconds > 0:
        current = now if now is not None else time.time()
        if abs(current - ts_num) > tolerance_seconds:
            return False, f"timestamp_outside_{tolerance_seconds}s_tolerance"

    return True, "valid"


def _safe_http_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        return raw if parsed.scheme in {"http", "https"} and parsed.netloc else ""
    except ValueError:
        return ""


def _parse_iso_ts(value: Any) -> str:
    if not value:
        return datetime.now(timezone.utc).isoformat()
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return datetime.now(timezone.utc).isoformat()


def _extract_post_id(data: dict[str, Any], url: str, event_id: str) -> str:
    pid = data.get("postId")
    if pid:
        return str(pid).strip()
    m = POST_ID_FROM_URL_RE.search(url)
    if m:
        return m.group(1)
    # Fallback to event_id so deduplication always has a stable key
    return f"evt:{event_id}"


@dataclass
class NormalizedXActionsEvent:
    """Normalized representation of an incoming XActions relay webhook event."""

    event_id: str
    script: str
    event_type: str
    severity: str
    event_ts: str
    post_id: str
    post_ts: str
    post_url: str
    author_id: str
    author_handle: str
    author_name: str
    title: str
    text: str
    urls: list[str] = field(default_factory=list)
    structured_ca: dict[str, Any] | None = None
    is_reply: bool = False
    is_repost: bool = False
    is_test: bool = False
    is_suspected_fake: bool = False
    raw_payload: dict[str, Any] = field(default_factory=dict)


def parse_xactions_envelope(payload: dict[str, Any]) -> NormalizedXActionsEvent:
    """Parse and validate a real XActions browser-relay JSON envelope.

    Matches the schema verified in XActions `dashboard/relay.html`,
    `browser/accountWatch.js`, and `browser/caWatch.js`.
    """
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")

    source = payload.get("source")
    if source != "xactions":
        raise ValueError(f"Unsupported webhook source {source!r}; expected 'xactions'")

    version = payload.get("v")
    if version != 1:
        raise ValueError(f"Unsupported XActions envelope version {version!r}; expected 1")

    kind = payload.get("kind")
    if kind != "alert":
        raise ValueError(f"Unsupported XActions message kind {kind!r}; expected 'alert'")

    ev = payload.get("event")
    if not isinstance(ev, dict):
        raise ValueError("Missing or invalid 'event' object in XActions envelope")

    event_id = str(ev.get("id") or "").strip()
    if not event_id:
        raise ValueError("Missing 'event.id' in XActions envelope")

    script = str(ev.get("script") or payload.get("script") or "unknown").strip()
    event_type = str(ev.get("type") or "").strip().lower()
    if not re.match(r"^[a-z_]{1,40}$", event_type):
        raise ValueError(f"Invalid 'event.type': {event_type!r}")

    severity = str(ev.get("severity") or "info").strip().lower()
    if severity not in {"info", "notable", "urgent"}:
        severity = "info"

    event_ts = _parse_iso_ts(ev.get("ts"))
    account = ev.get("account") if isinstance(ev.get("account"), dict) else {}
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    author_data = data.get("author") if isinstance(data.get("author"), dict) else {}

    author_handle = str(account.get("handle") or author_data.get("handle") or "").strip().lstrip("@")
    author_id = str(account.get("id") or author_data.get("id") or "").strip()
    author_name = str(account.get("name") or author_data.get("name") or "").strip()

    post_url = _safe_http_url(data.get("postUrl") or ev.get("url"))
    post_id = _extract_post_id(data, post_url, event_id)
    post_ts = _parse_iso_ts(data.get("postedAt") or data.get("createdAt") or ev.get("ts"))

    # Collect text from the real fields emitted by accountWatch.js & caWatch.js
    text_parts: list[str] = []
    full_text = data.get("fullText") or data.get("postText")
    if full_text:
        text_parts.append(str(full_text))
    ev_text = str(ev.get("text") or "").strip()
    if ev_text and ev_text not in text_parts:
        text_parts.append(ev_text)

    # Also inspect quoted / reposted nested post text if present (accountWatch.js shape)
    urls: list[str] = []
    raw_urls = data.get("urls")
    if isinstance(raw_urls, list):
        for u in raw_urls:
            safe = _safe_http_url(u)
            if safe and safe not in urls:
                urls.append(safe)

    for nested_key in ("quoted", "retweetOf"):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            ntext = str(nested.get("text") or "").strip()
            if ntext:
                text_parts.append(ntext)
            for u in nested.get("urls") or []:
                safe = _safe_http_url(u)
                if safe and safe not in urls:
                    urls.append(safe)

    combined_text = "\n".join(text_parts).strip()

    structured_ca = ev.get("ca") if isinstance(ev.get("ca"), dict) else None
    post_kind = str(data.get("kind") or data.get("postKind") or "").lower()
    is_reply = event_type == "new_reply" or post_kind == "reply"
    is_repost = event_type == "new_repost" or post_kind == "repost"
    is_test = event_type == "test" or script == "relay-test"
    is_suspected_fake = event_type in FAKE_CA_EVENT_TYPES

    return NormalizedXActionsEvent(
        event_id=event_id,
        script=script,
        event_type=event_type,
        severity=severity,
        event_ts=event_ts,
        post_id=post_id,
        post_ts=post_ts,
        post_url=post_url,
        author_id=author_id,
        author_handle=author_handle,
        author_name=author_name,
        title=str(ev.get("title") or event_type)[:300],
        text=combined_text[:4000],
        urls=urls,
        structured_ca=structured_ca,
        is_reply=is_reply,
        is_repost=is_repost,
        is_test=is_test,
        is_suspected_fake=is_suspected_fake,
        raw_payload=payload,
    )


def parse_raw_json_body(raw_body: bytes) -> dict[str, Any]:
    """Parse JSON regardless of Content-Type (XActions relay retries as text/plain on CORS failure)."""
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("JSON body must be an object")
    return parsed
