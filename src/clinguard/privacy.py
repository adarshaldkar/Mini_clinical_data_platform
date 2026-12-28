"""
Privacy utilities: domain-separated HMAC-SHA256 pseudonymization, collision checking,
redaction, and optional deterministic date shifting.

Guarantees:
- Never HMACs blank/missing identifiers (returns None so missing IDs never falsely join).
- Uses length-prefixed domain separation so identical values in different entity namespaces
  (e.g., patient vs encounter vs payer) always produce distinct tokens.
- Secret is loaded from env or local private key file and never written into DB, API, or logs.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from clinguard.config import DATE_SHIFT_MAX_DAYS


class PseudonymCollisionError(RuntimeError):
    """Raised if two distinct raw identifiers map to the same pseudonym token."""


def load_or_create_secret(secret_path: Path) -> bytes:
    """Load local HMAC secret from CLINGUARD_HMAC_SECRET env or private key file."""
    env_secret = os.getenv("CLINGUARD_HMAC_SECRET")
    if env_secret:
        if len(env_secret) < 16:
            raise ValueError("CLINGUARD_HMAC_SECRET must be at least 16 characters.")
        return env_secret.encode("utf-8")

    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if secret_path.exists():
        raw = secret_path.read_text(encoding="utf-8").strip()
        if raw:
            return bytes.fromhex(raw)

    new_secret = secrets.token_bytes(32)
    secret_path.write_text(new_secret.hex(), encoding="utf-8")
    return new_secret


def _domain_msg(namespace: str, value: str) -> bytes:
    return f"{len(namespace)}:{namespace}|{len(value)}:{value}".encode("utf-8")


def pseudonymize_id(
    secret: bytes,
    namespace: str,
    raw_id: str | None,
    prefix: str = "P_",
    length: int = 32,
) -> str | None:
    """
    Stable, deterministic, domain-separated HMAC-SHA256 token.
    Returns None for blank/empty values (never hashes empty strings).
    """
    if raw_id is None:
        return None
    cleaned = raw_id.strip()
    if not cleaned:
        return None
    digest = hmac.new(secret, _domain_msg(namespace, cleaned), hashlib.sha256).hexdigest()
    return f"{prefix}{digest[:length]}"


def pseudonymize_batch_checked(
    secret: bytes,
    namespace: str,
    raw_ids: list[str],
    prefix: str = "P_",
    length: int = 32,
) -> dict[str, str]:
    """
    Pseudonymize a collection of distinct non-blank IDs with explicit collision detection (P07).
    """
    raw_to_token: dict[str, str] = {}
    token_to_raw: dict[str, str] = {}
    for raw in raw_ids:
        cleaned = raw.strip()
        if not cleaned or cleaned in raw_to_token:
            continue
        tok = pseudonymize_id(secret, namespace, cleaned, prefix=prefix, length=length)
        assert tok is not None
        prev = token_to_raw.get(tok)
        if prev is not None and prev != cleaned:
            raise PseudonymCollisionError(f"Detected pseudonym collision in namespace '{namespace}'.")
        token_to_raw[tok] = cleaned
        raw_to_token[cleaned] = tok
    return raw_to_token


def deterministic_date_shift_days(
    secret: bytes,
    raw_patient_id: str,
    max_days: int = DATE_SHIFT_MAX_DAYS,
) -> int:
    """Deterministic per-patient non-zero integer shift in [-max_days, +max_days]."""
    digest = hmac.new(secret, _domain_msg("date_shift", raw_patient_id.strip()), hashlib.sha256).digest()
    val = int.from_bytes(digest[:4], "big")
    span = 2 * max_days
    offset = (val % span) - max_days
    return offset if offset != 0 else 1


def sanitize_row_token(secret: bytes, file_sha256: str, logical_ordinal: int) -> str:
    """Opaque HMAC row token bound to file digest + logical ordinal (zero PII, no raw ordinal leak)."""
    payload = f"{file_sha256}:{logical_ordinal}"
    return "R_" + hmac.new(secret, _domain_msg("row_disposition", payload), hashlib.sha256).hexdigest()[:16]
