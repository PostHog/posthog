from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, load_backend
from django.core.signing import BadSignature, TimestampSigner
from django.db import router
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from loginas import settings as loginas_settings

from posthog.dataclasses import frozen
from posthog.models.oauth import OAuthAccessToken
from posthog.scopes.checks import scopes_not_covered
from posthog.session.activity import session_public_id
from posthog.session.keys import row_key_forms
from posthog.session.models import Session
from posthog.utils import get_safe_cache, safe_cache_set


@frozen
class LivestreamImpersonation:
    impersonated_by_id: int
    source_type: Literal["session", "oauth"]
    source_id: str
    expires_at: datetime

    @property
    def cache_key(self) -> str:
        return f"{self.impersonated_by_id}:{self.source_type}:{self.source_id}"

    def claims(self) -> dict[str, str | int]:
        return {
            "impersonated_by_id": self.impersonated_by_id,
            "impersonation_source_type": self.source_type,
            "impersonation_source_id": self.source_id,
        }

    @classmethod
    def from_session(cls, session_key: str, user_id: int, impersonated_by_id: int) -> "LivestreamImpersonation | None":
        return cls._from_row(cls._live_rows().for_cookie_key(session_key).first(), user_id, impersonated_by_id)

    @staticmethod
    def _live_rows():
        return Session.objects.using(router.db_for_write(Session)).filter(expire_date__gt=timezone.now())

    @classmethod
    def _from_row(
        cls, session: Session | None, user_id: int, impersonated_by_id: int
    ) -> "LivestreamImpersonation | None":
        if session is None:
            return None
        data = session.get_decoded()
        backend_path = data.get(BACKEND_SESSION_KEY)
        session_hash = data.get(HASH_SESSION_KEY)
        if (
            backend_path not in settings.AUTHENTICATION_BACKENDS
            or not isinstance(session_hash, str)
            or not session_hash
        ):
            return None
        get_user = getattr(load_backend(backend_path), "get_user", None)
        user = get_user(user_id) if get_user is not None else None
        if user is None or not (
            constant_time_compare(session_hash, user.get_session_auth_hash())
            or any(constant_time_compare(session_hash, fallback) for fallback in user.get_session_auth_fallback_hash())
        ):
            return None
        try:
            original_user_id = TimestampSigner().unsign(
                data[loginas_settings.USER_SESSION_FLAG], max_age=settings.IMPERSONATION_TIMEOUT_SECONDS
            )
            if int(original_user_id) != impersonated_by_id or int(data[SESSION_KEY]) != user_id:
                return None
            created_at = float(data[settings.SESSION_COOKIE_CREATED_AT_KEY])
            last_activity = float(data.get(settings.IMPERSONATION_COOKIE_LAST_ACTIVITY_KEY, created_at))
            expires_at = min(
                session.expire_date,
                datetime.fromtimestamp(created_at + settings.IMPERSONATION_TIMEOUT_SECONDS, tz=UTC),
                datetime.fromtimestamp(last_activity + settings.IMPERSONATION_IDLE_TIMEOUT_SECONDS, tz=UTC),
            )
        except (BadSignature, KeyError, TypeError, ValueError, OverflowError):
            return None
        if expires_at <= timezone.now():
            return None
        return cls(
            impersonated_by_id=impersonated_by_id,
            source_type="session",
            source_id=str(session_public_id(session.session_key)),
            expires_at=expires_at,
        )

    @classmethod
    def from_oauth(cls, token_id: str, user_id: int, impersonated_by_id: int) -> "LivestreamImpersonation | None":
        try:
            source_id = UUID(token_id)
        except ValueError:
            return None
        token = (
            OAuthAccessToken.objects.using(router.db_for_write(OAuthAccessToken))
            .filter(id=source_id, user_id=user_id, impersonated_by_id=impersonated_by_id, expires__gt=timezone.now())
            .first()
        )
        if token is None or (
            "*" not in token.scope.split() and scopes_not_covered(token.scope.split(), ["query:read"])
        ):
            return None
        expires_at = min(
            token.expires,
            token.created
            + timedelta(
                seconds=min(settings.IMPERSONATION_IDLE_TIMEOUT_SECONDS, settings.IMPERSONATION_TIMEOUT_SECONDS)
            ),
        )
        if expires_at <= timezone.now():
            return None
        return cls(
            impersonated_by_id=impersonated_by_id,
            source_type="oauth",
            source_id=str(token.pk),
            expires_at=expires_at,
        )

    def bind_session(self, session_key: str) -> bool:
        # Keep the login credential server-side; viewer claims carry only its opaque public reference.
        # The cache holds the column value of the row, and `verify` reads the row back by it.
        stored_key = self._live_rows().for_cookie_key(session_key).values_list("session_key", flat=True).first()
        if stored_key is None:
            return False
        cache_key = f"livestream_impersonation_session:{self.source_id}"
        safe_cache_set(cache_key, stored_key, timeout=int((self.expires_at - timezone.now()).total_seconds()))
        return get_safe_cache(cache_key) == stored_key

    @classmethod
    def verify(cls, claims: Mapping[str, object], user_id: int, impersonated_by_id: int) -> bool:
        source_id = claims.get("impersonation_source_id")
        if not isinstance(source_id, str) or not source_id:
            return False
        if claims.get("impersonation_source_type") == "oauth":
            return cls.from_oauth(source_id, user_id, impersonated_by_id) is not None
        if claims.get("impersonation_source_type") == "session":
            stored_key = get_safe_cache(f"livestream_impersonation_session:{source_id}")
            if not isinstance(stored_key, str):
                return False
            # The binding names the row by the column value it had when the claim was issued.
            # `hash_session_keys` can convert the row after that, so the row is read under both forms.
            if str(session_public_id(stored_key)) != source_id:
                return False
            row = cls._live_rows().filter(session_key__in=row_key_forms(stored_key)).first()
            return cls._from_row(row, user_id, impersonated_by_id) is not None
        return False
