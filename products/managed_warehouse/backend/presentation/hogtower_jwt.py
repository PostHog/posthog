"""Mint short-lived EdDSA (Ed25519) Bearer JWTs for PostHog -> Hogtower S2S calls."""

from __future__ import annotations

import time
import base64
import hashlib
import secrets
import functools
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from django.conf import settings

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

HOGTOWER_JWT_AUDIENCE = "posthog:hogtower"
HOGTOWER_JWT_TYP = "hogtower-s2s+jwt"
MAX_HOGTOWER_JWT_TTL_SECONDS = 60

Scope = Literal["global", "org", "team"]

_user_uuid_var: ContextVar[str | None] = ContextVar("hogtower_s2s_user_uuid", default=None)
_caller_var: ContextVar[str | None] = ContextVar("hogtower_s2s_caller", default=None)


@contextmanager
def hogtower_request_context(*, user_uuid: str | None = None, caller: str | None = None) -> Iterator[None]:
    """Attach optional user/caller audit metadata to outbound Hogtower JWTs in the current context."""
    user_token = _user_uuid_var.set(user_uuid) if user_uuid is not None else None
    caller_token = _caller_var.set(caller) if caller is not None else None
    try:
        yield
    finally:
        if caller_token is not None:
            _caller_var.reset(caller_token)
        if user_token is not None:
            _user_uuid_var.reset(user_token)


def _decode_single_signing_key(entry: str) -> tuple[str, Ed25519PrivateKey]:
    if entry.startswith("ed25519:"):
        b64 = entry.removeprefix("ed25519:").strip()
        seed = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
        if len(seed) != 32:
            raise ValueError(f"ed25519 signing seed must be 32 bytes, got {len(seed)}")
        priv = Ed25519PrivateKey.from_private_bytes(seed)
    elif "BEGIN PRIVATE KEY" in entry:
        normalized = entry.replace("\\n", "\n")
        loaded = load_pem_private_key(normalized.encode("utf-8"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("PEM private key is not an Ed25519 key")
        priv = loaded
    else:
        raise ValueError("Unsupported HOGTOWER_JWT_SIGNING_KEYS entry format")

    raw_pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    kid = hashlib.sha256(raw_pub).hexdigest()[:16]
    return kid, priv


@functools.lru_cache(maxsize=8)
def _parse_signing_keys(raw: str) -> tuple[tuple[str, Ed25519PrivateKey], ...]:
    parsed: list[tuple[str, Ed25519PrivateKey]] = []
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        parsed.append(_decode_single_signing_key(entry))
    if not parsed:
        raise ValueError("HOGTOWER_JWT_SIGNING_KEYS contains no signing keys")
    return tuple(parsed)


def _normalize_team_ids(team_ids: Sequence[int] | None) -> list[int]:
    if not team_ids:
        return []
    seen: set[int] = set()
    out: list[int] = []
    for raw_id in team_ids:
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            raise ValueError(f"team_ids entries must be positive integers, got {raw_id!r}")
        if raw_id not in seen:
            seen.add(raw_id)
            out.append(raw_id)
    return out


def mint_hogtower_jwt(
    *,
    scope: Scope,
    org_id: str | None = None,
    team_ids: Sequence[int] | None = None,
    user_uuid: str | None = None,
    caller: str | None = None,
    ttl_seconds: int = MAX_HOGTOWER_JWT_TTL_SECONDS,
    now: int | None = None,
    jti: str | None = None,
) -> str | None:
    """Mint a signed EdDSA S2S JWT for Hogtower, or return None if signing keys are unset."""
    raw_keys = str(getattr(settings, "HOGTOWER_JWT_SIGNING_KEYS", "") or "").strip()
    if not raw_keys:
        return None

    kid, priv_key = _parse_signing_keys(raw_keys)[0]
    normalized_org = (org_id or "").strip()
    normalized_teams = _normalize_team_ids(team_ids)

    if scope == "global":
        if normalized_org or normalized_teams:
            raise ValueError("global scope must omit org_id and team_ids")
    elif scope == "org":
        if not normalized_org or normalized_teams:
            raise ValueError("org scope requires org_id and must omit team_ids")
    elif scope == "team":
        if not normalized_org or not normalized_teams:
            raise ValueError("team scope requires both org_id and non-empty team_ids")
    else:
        raise ValueError(f"Unsupported Hogtower S2S JWT scope: {scope!r}")

    ttl = max(1, min(int(ttl_seconds), MAX_HOGTOWER_JWT_TTL_SECONDS))
    iat = int(time.time()) if now is None else int(now)
    claims: dict[str, object] = {
        "aud": HOGTOWER_JWT_AUDIENCE,
        "iat": iat,
        "exp": iat + ttl,
        "jti": secrets.token_hex(16) if jti is None else jti,
        "scope": scope,
    }
    if scope in ("org", "team"):
        claims["org_id"] = normalized_org
    if scope == "team":
        claims["team_ids"] = normalized_teams

    effective_user_uuid = user_uuid if user_uuid is not None else _user_uuid_var.get()
    if effective_user_uuid:
        claims["user_uuid"] = effective_user_uuid

    effective_caller = (
        caller
        if caller is not None
        else (_caller_var.get() or str(getattr(settings, "HOGTOWER_CALLER_NAME", "") or "").strip() or None)
    )
    if effective_caller:
        claims["caller"] = effective_caller

    return jwt.encode(
        claims,
        priv_key,
        algorithm="EdDSA",
        headers={"alg": "EdDSA", "typ": HOGTOWER_JWT_TYP, "kid": kid},
    )
