"""The scoped service token that authorizes one connector gateway call.

Django mints the token with `ScopedServiceJwtPurpose` (see `minting.py`). The router and the worker verify
it. The worker's Flight process does not run `django.setup()`, so this module verifies with PyJWT directly,
with the same algorithm and audience as `posthog.jwt.decode_jwt`, and takes the keys as an argument instead
of reading Django settings. `tests/test_token.py` checks that a token from `ScopedServiceJwtPurpose.mint`
verifies here.

This module must not import Django, directly or through `posthog`, for the same reason as `contract.py`.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import jwt

from products.warehouse_sources.backend.connector_gateway.contract import ActionRequest

# Equal to `PosthogJwtAudience.CONNECTOR_GATEWAY.value`. A test keeps the two the same.
JWT_AUDIENCE = "posthog:connector_gateway"
JWT_ALGORITHM = "HS256"
# The Django setting and the worker's environment variable that hold the signing keys: comma-separated,
# newest first. The first key signs and every key verifies, so a key rotates without a coordinated deploy.
JWT_SECRETS_NAME = "CONNECTOR_GATEWAY_JWT_SECRETS"
TOKEN_TTL_SECONDS = 60

_REQUIRED_CLAIMS = ["exp", "aud", "team_id", "action", "request_id", "body_sha256"]


class InvalidToken(Exception):
    pass


class ClaimMismatch(Exception):
    pass


@dataclass(frozen=True, kw_only=True, slots=True)
class RequestClaims:
    team_id: int
    action: str
    request_id: str
    body_sha256: str


def parse_signing_keys(value: str) -> list[str]:
    return [key.strip() for key in value.split(",") if key.strip()]


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def request_claims(request: ActionRequest, body: bytes) -> dict[str, str | int]:
    return {
        "team_id": request.team.team_id,
        "action": str(request.action),
        "request_id": request.request_id,
        "body_sha256": body_sha256(body),
    }


def verify_request_token(token: str, keys: Sequence[str]) -> RequestClaims:
    if not keys:
        raise InvalidToken("no verification keys are configured")
    payload: dict[str, Any] | None = None
    for key in keys:
        try:
            payload = jwt.decode(
                token,
                key,
                audience=JWT_AUDIENCE,
                algorithms=[JWT_ALGORITHM],
                options={"require": _REQUIRED_CLAIMS},
            )
            break
        except jwt.InvalidSignatureError:
            continue
        except jwt.PyJWTError as error:
            raise InvalidToken(f"{type(error).__name__}: {error}") from error
    if payload is None:
        raise InvalidToken("signature verification failed")
    return _claims(payload)


def check_body_hash(claims: RequestClaims, body: bytes) -> None:
    # The receiver checks the hash before it decodes the body, so a body the token does not cover is never parsed.
    if claims.body_sha256 != body_sha256(body):
        raise ClaimMismatch("the token was minted for another body")


def check_request_claims(claims: RequestClaims, request: ActionRequest) -> None:
    if claims.team_id != request.team.team_id:
        raise ClaimMismatch("the token was minted for another team")
    if claims.action != request.action:
        raise ClaimMismatch("the token was minted for another action")
    if claims.request_id != request.request_id:
        raise ClaimMismatch("the token was minted for another request id")


def _claims(payload: dict[str, Any]) -> RequestClaims:
    team_id = payload["team_id"]
    if isinstance(team_id, bool) or not isinstance(team_id, int):
        raise InvalidToken("claim 'team_id' must be an integer")
    values = {name: payload[name] for name in ("action", "request_id", "body_sha256")}
    for name, value in values.items():
        if not isinstance(value, str):
            raise InvalidToken(f"claim {name!r} must be a string")
    return RequestClaims(team_id=team_id, **values)
