from app.ca_extractor import base58_decode, extract_solana_cas, validate_solana_address

# Real well-known Solana mints / addresses for validation tests
BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
WIF_MINT = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
PUMP_STYLE = "7E3Z4LP9vCchVxkGdTyW5MAF2Kqs81qSdYzLmbRRpump"
WSOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SYSTEM_PROGRAM = "11111111111111111111111111111111"


def test_base58_decode_valid_32_bytes():
    decoded = base58_decode(BONK_MINT)
    assert decoded is not None
    assert len(decoded) == 32

    sys_decoded = base58_decode(SYSTEM_PROGRAM)
    assert sys_decoded == b"\x00" * 32


def test_base58_decode_rejects_invalid_chars():
    assert base58_decode("0OIl" + "a" * 32) is None
    assert base58_decode("") is None


def test_validate_solana_address():
    ok, reason = validate_solana_address(BONK_MINT)
    assert ok is True
    assert reason == "valid"

    ok, reason = validate_solana_address(PUMP_STYLE)
    assert ok is True

    # Ignored stablecoins / programs
    ok, reason = validate_solana_address(WSOL_MINT)
    assert ok is False
    assert reason == "ignored_address"

    ok, reason = validate_solana_address(USDC_MINT)
    assert ok is False
    assert reason == "ignored_address"

    # Bad length
    ok, reason = validate_solana_address("abc123")
    assert ok is False
    assert reason == "invalid_length"

    # All letters (not ending with pump)
    ok, reason = validate_solana_address("A" * 44)
    assert ok is False
    assert reason == "all_letters"

    # EVM address rejected
    ok, reason = validate_solana_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
    assert ok is False
    assert reason == "evm_address"


def test_extract_multiple_cas_and_urls():
    text = (
        f"Watching two launches today:\n"
        f"1) {BONK_MINT}\n"
        f"2) https://pump.fun/coin/{PUMP_STYLE}\n"
        f"Also ignore {WSOL_MINT} and ETH 0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    )
    res = extract_solana_cas(text=text, urls=[f"https://dexscreener.com/solana/{WIF_MINT}"])
    addrs = [c.address for c in res.valid_solana]
    assert addrs == [WIF_MINT, PUMP_STYLE, BONK_MINT]

    by_addr = {c.address: c for c in res.valid_solana}
    assert by_addr[PUMP_STYLE].pumpfun is True
    assert by_addr[PUMP_STYLE].via == "pump.fun"
    assert by_addr[WIF_MINT].maybe_pair is True
    assert by_addr[WIF_MINT].via == "dexscreener"
    assert by_addr[BONK_MINT].maybe_pair is False

    rejected_reasons = {r["address"]: r["reason"] for r in res.rejected}
    assert rejected_reasons[WSOL_MINT] == "ignored_address"
    assert rejected_reasons["0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"] == "non_solana_evm"


def test_dexscreener_pair_flag_cleared_when_seen_in_plain_text():
    res = extract_solana_cas(
        text=f"Mint: {WIF_MINT}",
        urls=[f"https://dexscreener.com/solana/{WIF_MINT}"],
    )
    assert len(res.valid_solana) == 1
    assert res.valid_solana[0].maybe_pair is False


def test_structured_ca_invalid_base58_rejected():
    res = extract_solana_cas(
        structured_ca={"address": "INVALID0OIlADDRESS" * 2, "chain": "solana", "source": "post"}
    )
    assert res.valid_solana == []
    assert len(res.rejected) == 1
