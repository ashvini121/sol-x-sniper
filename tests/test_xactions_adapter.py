import hashlib
import hmac
import time

import pytest

from app.xactions_adapter import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    parse_raw_json_body,
    parse_xactions_envelope,
    verify_xactions_signature,
)


def test_parse_real_cawatch_envelope():
    payload = {
        "source": "xactions",
        "v": 1,
        "kind": "alert",
        "script": "caWatch",
        "event": {
            "id": "caWatch-m4x2k1-8f3a1c",
            "ts": "2026-12-24T12:00:00.000Z",
            "script": "caWatch",
            "type": "ca_detected",
            "severity": "urgent",
            "account": {"id": "1234567890", "handle": "solana", "name": "Solana"},
            "title": "New Solana address (pump.fun) from @solana",
            "text": "7E3Z4LP9vCchVxkGdTyW5MAF2Kqs81qSdYzLmbRRpump",
            "url": "https://x.com/solana/status/1867000000000000001",
            "data": {
                "author": {"handle": "solana", "followers": 2000000, "verified": True},
                "postId": "1867000000000000001",
                "postUrl": "https://x.com/solana/status/1867000000000000001",
                "postText": "Check out 7E3Z4LP9vCchVxkGdTyW5MAF2Kqs81qSdYzLmbRRpump",
                "postedAt": "2026-12-24T11:59:58.000Z",
                "postKind": "post",
            },
            "ca": {
                "address": "7E3Z4LP9vCchVxkGdTyW5MAF2Kqs81qSdYzLmbRRpump",
                "chain": "solana",
                "source": "post",
                "pumpfun": True,
                "maybePair": False,
            },
        },
    }
    ev = parse_xactions_envelope(payload)
    assert ev.event_id == "caWatch-m4x2k1-8f3a1c"
    assert ev.script == "caWatch"
    assert ev.event_type == "ca_detected"
    assert ev.author_handle == "solana"
    assert ev.post_id == "1867000000000000001"
    assert ev.is_suspected_fake is False
    assert ev.structured_ca["pumpfun"] is True


def test_parse_fake_ca_event_flagged():
    payload = {
        "source": "xactions",
        "v": 1,
        "kind": "alert",
        "script": "fakeCaReplyWatch",
        "event": {
            "id": "fake-1",
            "ts": "2026-12-24T12:00:00Z",
            "type": "fake_ca_reply",
            "severity": "urgent",
            "account": {"handle": "scammer"},
            "url": "https://x.com/scammer/status/999999",
            "ca": {"address": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "chain": "solana"},
        },
    }
    ev = parse_xactions_envelope(payload)
    assert ev.is_suspected_fake is True


def test_parse_rejects_non_xactions_envelope():
    with pytest.raises(ValueError, match="Unsupported webhook source"):
        parse_xactions_envelope({"source": "other", "v": 1, "kind": "alert", "event": {}})


def test_verify_hmac_signature_matches_xactions_spec():
    secret = "test-secret"
    body = b'{"source":"xactions","v":1}'
    ts = str(int(time.time()))
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {HEADER_TIMESTAMP: ts, HEADER_SIGNATURE: f"sha256={digest}"}

    ok, reason = verify_xactions_signature(body, headers, secret, tolerance_seconds=300)
    assert ok is True
    assert reason == "valid"

    bad_headers = {HEADER_TIMESTAMP: ts, HEADER_SIGNATURE: "sha256=" + "0" * 64}
    ok, reason = verify_xactions_signature(body, bad_headers, secret)
    assert ok is False
    assert reason == "signature_mismatch"

    stale_ts = str(int(time.time()) - 999)
    stale_digest = hmac.new(secret.encode(), f"{stale_ts}.".encode() + body, hashlib.sha256).hexdigest()
    ok, reason = verify_xactions_signature(
        body, {HEADER_TIMESTAMP: stale_ts, HEADER_SIGNATURE: f"sha256={stale_digest}"}, secret, tolerance_seconds=300
    )
    assert ok is False
    assert "tolerance" in reason


def test_parse_raw_json_body_allows_text_plain_retry():
    parsed = parse_raw_json_body(b'{"source": "xactions", "v": 1}')
    assert parsed["source"] == "xactions"
