from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends.base import CreateError, UpdateError
from django.contrib.sessions.backends.db import SessionStore as DBStore
from django.db import DatabaseError, IntegrityError, router, transaction
from django.utils import timezone

from asgiref.sync import sync_to_async
from loginas.settings import USER_SESSION_FLAG

from posthog.session.keys import hashed_session_key, is_hashed_stored_key, row_key_forms, stored_key_candidates

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from posthog.session.models import Session

# Columns the session machinery owns and may write on save. The remaining columns (ip,
# short_user_agent, location, last_activity beyond creation) are written by the activity middleware
# and must not be reset to NULL by a routine session save.
_SESSION_OWNED_FIELDS = ["session_data", "expire_date", "user_id"]


def _auth_user_id(data: dict[str, Any]) -> int | None:
    if USER_SESSION_FLAG in data:
        # Impersonation (loginas): never attribute the session to the impersonated user.
        return None
    try:
        return int(data[SESSION_KEY])
    except (KeyError, TypeError, ValueError):
        return None


class SessionStore(DBStore):
    """Database session store that keeps `user_id` on the session row in sync with `_auth_user_id`.

    It differs from Django's `db` store in two ways. `user_id` is stamped on every save, and updates
    touch only the session-owned columns, leaving middleware-written display metadata intact. The
    `session_key` column holds a hash of the cookie key (`posthog.session.keys`), while
    `self.session_key` stays the cookie key, as Django and the cookie expect.

    The store reads a row under the hash or under the cookie key itself, and saves a loaded row
    under the column value it has. A new session gets a hashed row only when
    `SESSION_STORE_HASHED_KEYS` is on. Until then every pod, also one on older code, finds every row.
    `manage.py hash_session_keys` converts the rows that still hold the cookie key.
    """

    @classmethod
    def get_model_class(cls):
        from posthog.session.models import Session

        return Session

    # Row this store loaded for the current request, or None when it never loaded one. Risk scoring
    # reads the baseline columns off it instead of issuing a second SELECT for a row already fetched.
    loaded_row: "Session | None" = None
    # Cookie key that `loaded_row` was loaded for. `cycle_key` gives the store a new cookie key and
    # leaves `loaded_row` in place, so the row is only this session's row while the two keys agree.
    _loaded_cookie_key: str | None = None

    def _stored_key(self, cookie_key: str) -> str:
        if self.loaded_row is not None and self._loaded_cookie_key == cookie_key:
            return self.loaded_row.session_key
        return hashed_session_key(cookie_key) if settings.SESSION_STORE_HASHED_KEYS else cookie_key

    def _pick_row(self, rows: list["Session"]) -> "Session | None":
        if not rows:
            self._session_key = None
            return None
        hashed_key = hashed_session_key(cast(str, self.session_key))
        row = next((row for row in rows if row.session_key == hashed_key), rows[0])
        self.loaded_row = row
        self._loaded_cookie_key = self.session_key
        return row

    @property
    def stored_key(self) -> str | None:
        """The `session_key` column value of this session's row."""
        if self.session_key is None:
            return None
        if self.loaded_row is not None and self._loaded_cookie_key == self.session_key:
            return self.loaded_row.session_key
        existing = self._rows(self.session_key).values_list("session_key", flat=True).first()
        return existing or self._stored_key(self.session_key)

    def _rows(self, cookie_key: str) -> "QuerySet[Session]":
        return cast("QuerySet[Session]", self.model.objects.filter(session_key__in=stored_key_candidates(cookie_key)))

    def _live_rows(self) -> "QuerySet[Session]":
        if self.session_key is None:
            return cast("QuerySet[Session]", self.model.objects.none())
        return self._rows(self.session_key).filter(expire_date__gt=timezone.now())

    def _get_session_from_db(self) -> "Session | None":
        return self._pick_row(list(self._live_rows()))

    async def _aget_session_from_db(self) -> "Session | None":
        return self._pick_row([row async for row in self._live_rows()])

    def exists(self, session_key: str) -> bool:
        return self._rows(session_key).exists()

    async def aexists(self, session_key: str) -> bool:
        return await self._rows(session_key).aexists()

    def delete(self, session_key: str | None = None) -> None:
        session_key = session_key or self.session_key
        if session_key is None:
            return
        self._rows(session_key).delete()

    async def adelete(self, session_key: str | None = None) -> None:
        session_key = session_key or self.session_key
        if session_key is None:
            return
        await self._rows(session_key).adelete()

    def create_model_instance(self, data: dict[str, Any]) -> "Session":
        obj = cast("Session", super().create_model_instance(data))
        obj.session_key = self._stored_key(obj.session_key)
        obj.user_id = _auth_user_id(data)
        # Only persisted on INSERT (see `save`); for existing rows the middleware owns last_activity.
        obj.last_activity = timezone.now()
        return obj

    def save(self, must_create: bool = False) -> None:
        if self.session_key is None:
            return self.create()
        data = self._get_session(no_load=must_create)  # type: ignore[attr-defined]  # private SessionBase method, not in django-stubs
        obj = self.create_model_instance(data)
        using = router.db_for_write(self.model, instance=obj)
        try:
            with transaction.atomic(using=using):
                self._persist(obj, must_create, using)
        except IntegrityError:
            if must_create:
                raise CreateError
            raise
        except DatabaseError:
            if not must_create:
                raise UpdateError
            raise

    async def acreate_model_instance(self, data: dict[str, Any]) -> "Session":
        obj = cast("Session", await super().acreate_model_instance(data))
        obj.session_key = self._stored_key(obj.session_key)
        obj.user_id = _auth_user_id(data)
        obj.last_activity = timezone.now()
        return obj

    async def asave(self, must_create: bool = False) -> None:
        if self.session_key is None:
            return await self.acreate()
        data = await self._aget_session(no_load=must_create)  # type: ignore[attr-defined]  # private SessionBase method, not in django-stubs
        obj = await self.acreate_model_instance(data)
        using = router.db_for_write(self.model, instance=obj)

        @sync_to_async
        def run() -> None:
            with transaction.atomic(using=using):
                self._persist(obj, must_create, using)

        try:
            await run()
        except IntegrityError:
            if must_create:
                raise CreateError
            raise
        except DatabaseError:
            if not must_create:
                raise UpdateError
            raise

    def _persist(self, obj: "Session", must_create: bool, using: str) -> None:
        # On UPDATE, touch only the session-owned columns so middleware-written metadata survives.
        if must_create:
            obj.save(force_insert=True, using=using)
            return
        if is_hashed_stored_key(obj.session_key):
            obj.save(force_update=True, using=using, update_fields=_SESSION_OWNED_FIELDS)
            return
        # `hash_session_keys` can convert a row between the load and the save of one request, so the
        # update names both forms of the key. An update cannot bring back a deleted session.
        updated = (
            self.model.objects.using(using)
            .filter(session_key__in=row_key_forms(obj.session_key))
            .update(**{field: getattr(obj, field) for field in _SESSION_OWNED_FIELDS})
        )
        if not updated:
            raise DatabaseError("Forced update did not affect any rows.")
