"""Kubernetes OIDC token reader and tenancy headers for PostHog -> Hogtower S2S calls."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from django.conf import settings

INTERNAL_SECRET_HEADER = "X-Hogtower-Internal-Secret"
HEADER_ORG_ID = "X-PostHog-Org-Id"
HEADER_TEAM_IDS = "X-PostHog-Team-Id"
HEADER_USER_UUID = "X-PostHog-User-UUID"

_user_uuid_var: ContextVar[str | None] = ContextVar("hogtower_s2s_user_uuid", default=None)


@contextmanager
def hogtower_request_context(*, user_uuid: str | None = None) -> Iterator[None]:
    """Attach optional end-user UUID metadata for Hogtower audit attribution."""
    token = _user_uuid_var.set(user_uuid) if user_uuid is not None else None
    try:
        yield
    finally:
        if token is not None:
            _user_uuid_var.reset(token)


def read_oidc_token(token_file: str) -> str:
    """Read the projected Kubernetes ServiceAccount OIDC token from disk.

    Reads fresh from disk so kubelet symlink rotations take effect immediately.
    Raises RuntimeError when the configured file is unreadable or empty.
    """
    try:
        raw = Path(token_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Failed to read HOGTOWER_API_TOKEN_FILE {token_file!r}: {exc}") from exc
    if not raw:
        raise RuntimeError(f"HOGTOWER_API_TOKEN_FILE {token_file!r} is empty")
    return raw


def build_headers(
    *,
    org_id: str | None = None,
    team_ids: Sequence[int] | None = None,
    user_uuid: str | None = None,
) -> dict[str, str]:
    """Build authentication and tenancy headers for an outbound Hogtower call.

    Uses the projected Kubernetes OIDC token when ``HOGTOWER_API_TOKEN_FILE`` is
    configured (fail-closed, never falls back to the legacy secret). Falls back
    to ``HOGTOWER_INTERNAL_SECRET`` only when ``HOGTOWER_API_TOKEN_FILE`` is unset.
    """
    headers: dict[str, str] = {}
    token_file = (getattr(settings, "HOGTOWER_API_TOKEN_FILE", None) or "").strip()
    if token_file:
        headers["Authorization"] = f"Bearer {read_oidc_token(token_file)}"
    else:
        secret = getattr(settings, "HOGTOWER_INTERNAL_SECRET", None)
        if secret:
            headers[INTERNAL_SECRET_HEADER] = secret

    clean_org = str(org_id).strip() if org_id else ""
    if clean_org:
        headers[HEADER_ORG_ID] = clean_org

    if team_ids:
        unique_teams = sorted({int(tid) for tid in team_ids if int(tid) > 0})
        if unique_teams:
            if not clean_org:
                raise ValueError("team_ids requires org_id")
            headers[HEADER_TEAM_IDS] = ",".join(str(tid) for tid in unique_teams)

    resolved_user = (user_uuid if user_uuid is not None else _user_uuid_var.get()) or ""
    resolved_user = str(resolved_user).strip()
    if resolved_user:
        headers[HEADER_USER_UUID] = resolved_user

    return headers
