from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import parse_qs, urlparse

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_MAP = {ch: idx for idx, ch in enumerate(B58_ALPHABET)}

# Candidates in free text (32-44 base58-like chars bounded cleanly)
# Uses lookarounds instead of \b so punctuation/slashes/underscores don't break matching unexpectedly.
SOL_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9])")
EVM_RE = re.compile(r"(?<![A-Za-z0-9])0x[a-fA-F0-9]{40}(?![A-Za-z0-9])")

# Matches URLs even if written without scheme in free text (same hosts as XActions accountWatch/caWatch)
TEXT_URL_RE = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?"
    r"(?:pump\.fun|dexscreener\.com|birdeye\.so|solscan\.io|gmgn\.ai|photon-sol\.tinyastro\.io|jup\.ag)"
    r"/[^\s\"'<>)\]]+",
    re.IGNORECASE,
)

# Token URL rules verified against XActions browser/accountWatch.js and browser/caWatch.js
URL_RULES: list[dict[str, object]] = [
    {
        "host": "pump.fun",
        "path": re.compile(r"^/(?:coin/|advanced/coin/)?([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain": "solana",
        "via": "pump.fun",
        "pumpfun": True,
        "pair": False,
    },
    {
        "host": "dexscreener.com",
        "path": re.compile(r"^/([a-z0-9-]+)/(0x[a-fA-F0-9]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain_group": 1,
        "addr_group": 2,
        "via": "dexscreener",
        "pumpfun": False,
        "pair": True,
    },
    {
        "host": "birdeye.so",
        "path": re.compile(r"^/token/(0x[a-fA-F0-9]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain": "solana",
        "chain_param": "chain",
        "via": "birdeye",
        "pumpfun": False,
        "pair": False,
    },
    {
        "host": "solscan.io",
        "path": re.compile(r"^/token/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain": "solana",
        "via": "solscan",
        "pumpfun": False,
        "pair": False,
    },
    {
        "host": "gmgn.ai",
        "path": re.compile(r"^/([a-z]+)/token/(?:[A-Za-z0-9]+_)?(0x[a-fA-F0-9]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain_group": 1,
        "addr_group": 2,
        "via": "gmgn",
        "pumpfun": False,
        "pair": False,
    },
    {
        "host": "photon-sol.tinyastro.io",
        "path": re.compile(r"^/[^/]+/lp/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain": "solana",
        "via": "photon",
        "pumpfun": False,
        "pair": True,
    },
    {
        "host": "jup.ag",
        "path": re.compile(r"^/swap/[^/?#]*-([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#]|$)"),
        "chain": "solana",
        "via": "jupiter",
        "pumpfun": False,
        "pair": False,
    },
]

CHAIN_ALIASES = {
    "sol": "solana",
    "solana": "solana",
    "eth": "ethereum",
    "ethereum": "ethereum",
    "base": "base",
    "bsc": "bsc",
    "bnb": "bsc",
}

DEFAULT_IGNORE_ADDRESSES = {
    "So11111111111111111111111111111111111111112",  # Wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KjNBVyT3T5MNgSmh7KA",  # USDT
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",  # SPL Token Program
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",  # Token-2022 Program
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # Pump.fun Program
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",  # Jupiter v6
    "11111111111111111111111111111111",  # System Program
}


def base58_decode(value: str) -> bytes | None:
    """Decode Bitcoin/Solana Base58 string into raw bytes, or None on invalid characters."""
    if not value or not isinstance(value, str):
        return None
    acc = 0
    for ch in value:
        digit = B58_MAP.get(ch)
        if digit is None:
            return None
        acc = acc * 58 + digit

    raw = acc.to_bytes((acc.bit_length() + 7) // 8, "big") if acc > 0 else b""
    leading_ones = len(value) - len(value.lstrip("1"))
    return (b"\x00" * leading_ones) + raw


def validate_solana_address(candidate: str, ignore_addresses: set[str] | None = None) -> tuple[bool, str]:
    """Validate a Solana address via Base58 alphabet, heuristics, and exact 32-byte decoding.

    Returns (is_valid, reason).
    """
    s = candidate.strip()
    if not s:
        return False, "empty"
    if s.startswith("0x"):
        return False, "evm_address"
    if len(s) < 32 or len(s) > 44:
        return False, "invalid_length"
    if s.isdigit():
        return False, "all_digits"
    if s.isalpha() and not s.endswith("pump"):
        return False, "all_letters"

    decoded = base58_decode(s)
    if decoded is None:
        return False, "invalid_base58_char"
    if len(decoded) != 32:
        return False, f"invalid_decoded_length_{len(decoded)}"

    ignores = ignore_addresses if ignore_addresses is not None else DEFAULT_IGNORE_ADDRESSES
    if s in ignores:
        return False, "ignored_address"

    return True, "valid"


@dataclass
class ExtractedCA:
    address: str
    chain: str = "solana"
    source: str = "post"
    via: str = ""
    pumpfun: bool = False
    maybe_pair: bool = False
    decoded_len: int = 32


@dataclass
class ExtractionResult:
    valid_solana: list[ExtractedCA] = field(default_factory=list)
    rejected: list[dict[str, str]] = field(default_factory=list)


def _normalize_chain(raw: str | None) -> str:
    if not raw:
        return "solana"
    key = raw.strip().lower()
    return CHAIN_ALIASES.get(key, key)


def extract_solana_cas(
    text: str = "",
    urls: Iterable[str] | None = None,
    structured_ca: dict | None = None,
    ignore_addresses: Iterable[str] | None = None,
    max_cas: int = 5,
    source_label: str = "post",
) -> ExtractionResult:
    """Extract and validate one or more Solana CAs from post text, URLs, and optional XActions `ca` object."""
    ignores = set(ignore_addresses) if ignore_addresses is not None else set(DEFAULT_IGNORE_ADDRESSES)
    found: dict[str, ExtractedCA] = {}
    rejected: list[dict[str, str]] = []
    rejected_seen: set[tuple[str, str]] = set()

    def reject(addr: str, reason: str) -> None:
        key = (addr, reason)
        if key not in rejected_seen:
            rejected_seen.add(key)
            rejected.append({"address": addr, "reason": reason})

    def add_candidate(
        addr: str,
        chain: str,
        source: str,
        via: str = "",
        pumpfun_hint: bool = False,
        pair_hint: bool = False,
    ) -> None:
        addr = addr.strip()
        if not addr:
            return
        if addr.startswith("0x") or EVM_RE.fullmatch(addr):
            reject(addr, "non_solana_evm")
            return
        if chain and chain != "solana":
            reject(addr, f"non_solana_chain_{chain}")
            return

        ok, reason = validate_solana_address(addr, ignores)
        if not ok:
            reject(addr, reason)
            return

        is_pump = addr.endswith("pump") or bool(pumpfun_hint)
        existing = found.get(addr)
        if existing:
            if is_pump:
                existing.pumpfun = True
            if not existing.via and via:
                existing.via = via
            # If seen outside a pair/pool link too, treat as token mint rather than pair
            if not pair_hint:
                existing.maybe_pair = False
            return

        if len(found) >= max_cas:
            reject(addr, "max_cas_exceeded")
            return

        found[addr] = ExtractedCA(
            address=addr,
            chain="solana",
            source=source,
            via=via,
            pumpfun=is_pump,
            maybe_pair=bool(pair_hint) and not is_pump,
            decoded_len=32,
        )

    def apply_url_rules(raw_url: str, source: str) -> bool:
        matched = False
        candidate_url = raw_url.strip().rstrip(".,;:!?")
        if not candidate_url:
            return False
        if not re.match(r"^https?://", candidate_url, re.IGNORECASE):
            candidate_url = "https://" + candidate_url
        try:
            parsed = urlparse(candidate_url)
        except ValueError:
            return False

        host = (parsed.hostname or "").lower().removeprefix("www.")
        for rule in URL_RULES:
            if host != rule["host"]:
                continue
            path_re = rule["path"]
            assert isinstance(path_re, re.Pattern)
            m = path_re.match(parsed.path)
            if not m:
                continue
            addr_group = int(rule.get("addr_group", 1))
            addr = m.group(addr_group)
            chain = str(rule.get("chain", "solana"))
            if "chain_group" in rule:
                chain = _normalize_chain(m.group(int(rule["chain_group"])))
            chain_param = rule.get("chain_param")
            if isinstance(chain_param, str):
                qs = parse_qs(parsed.query)
                if qs.get(chain_param):
                    chain = _normalize_chain(qs[chain_param][0])
            add_candidate(
                addr=addr,
                chain=chain,
                source=source,
                via=str(rule.get("via", "")),
                pumpfun_hint=bool(rule.get("pumpfun", False)),
                pair_hint=bool(rule.get("pair", False)),
            )
            matched = True
        return matched

    # 1. Structured `ca` object from XActions event (highest fidelity metadata)
    if structured_ca and isinstance(structured_ca, dict):
        ca_addr = str(structured_ca.get("address") or "").strip()
        ca_chain = _normalize_chain(str(structured_ca.get("chain") or "solana"))
        ca_source = str(structured_ca.get("source") or source_label)
        add_candidate(
            addr=ca_addr,
            chain=ca_chain,
            source=ca_source,
            via="xactions_event",
            pumpfun_hint=structured_ca.get("pumpfun") is True,
            pair_hint=structured_ca.get("maybePair") is True,
        )

    # 2. Expanded URLs from post entities / cards
    for u in urls or []:
        if not u or not isinstance(u, str):
            continue
        if not apply_url_rules(u, "post_link"):
            # Even unknown URLs can contain a raw Solana address in path/query
            for m in SOL_CANDIDATE_RE.finditer(u):
                add_candidate(m.group(0), "solana", "post_link")

    # 3. Free text (apply URL rules first so link metadata wins, then raw text scan)
    if text:
        remainder = text
        for m in TEXT_URL_RE.finditer(text):
            if apply_url_rules(m.group(0), source_label):
                remainder = remainder.replace(m.group(0), " ")
        for m in EVM_RE.finditer(remainder):
            reject(m.group(0), "non_solana_evm")
        for m in SOL_CANDIDATE_RE.finditer(remainder):
            add_candidate(m.group(0), "solana", source_label)

    return ExtractionResult(valid_solana=list(found.values()), rejected=rejected)
