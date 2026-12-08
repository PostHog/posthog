import uuid
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from posthog.test.base import BaseTest, NonAtomicBaseTest

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.base import UpdateError
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from asgiref.sync import async_to_sync
from loginas import settings as la_settings
from parameterized import parameterized

from posthog.models import User
from posthog.session.activity import SESSION_PUBLIC_ID_NAMESPACE, session_public_id, session_stored_key
from posthog.session.keys import hashed_session_key
from posthog.session.models import Session


@override_settings(SESSION_STORE_HASHED_KEYS=True)
class TestSessionStore(BaseTest):
    def setUp(self):
        super().setUp()
        self.engine = import_module(settings.SESSION_ENGINE)

    def _make_user(self) -> User:
        return User.objects.create(email=f"test-{uuid.uuid4()}@example.com", distinct_id=str(uuid.uuid4()))

    def _store(self):
        return self.engine.SessionStore()

    def test_stamps_user_id_from_auth_user_id_on_create(self):
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        store[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        store.create()

        row = Session.objects.for_cookie_key(store.session_key).get()
        self.assertEqual(row.user_id, user.pk)
        self.assertIsNotNone(row.last_activity)

    def test_anonymous_session_has_no_user_id(self):
        store = self._store()
        store["unrelated"] = "value"
        store.create()

        self.assertIsNone(Session.objects.for_cookie_key(store.session_key).get().user_id)

    def test_impersonation_session_is_not_attributed_to_the_user(self):
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        store[la_settings.USER_SESSION_FLAG] = "signed-original-user-pk"
        store.create()

        self.assertIsNone(Session.objects.for_cookie_key(store.session_key).get().user_id)

    def test_stamps_user_id_on_subsequent_save(self):
        # A session created anonymously then logged in (no cycle) must gain its user_id on save.
        user = self._make_user()
        store = self._store()
        store.create()
        store[SESSION_KEY] = str(user.pk)
        store.save()

        self.assertEqual(Session.objects.for_cookie_key(store.session_key).get().user_id, user.pk)

    def test_save_does_not_clobber_middleware_written_metadata(self):
        # The store must update only session-owned columns, leaving display metadata intact.
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        store.create()
        Session.objects.for_cookie_key(store.session_key).update(
            short_user_agent="Chrome 135 on macOS", location="San Francisco, United States"
        )

        store["something"] = "changed"
        store.save()

        row = Session.objects.for_cookie_key(store.session_key).get()
        self.assertEqual(row.short_user_agent, "Chrome 135 on macOS")
        self.assertEqual(row.location, "San Francisco, United States")
        self.assertEqual(row.user_id, user.pk)

    def test_save_raises_update_error_when_row_is_gone(self):
        # signup.py relies on this: a save that updates zero rows must raise UpdateError, not pass.
        store = self._store()
        store["x"] = 1
        store.create()
        Session.objects.for_cookie_key(store.session_key).delete()

        store["y"] = 2
        with self.assertRaises(UpdateError):
            store.save(must_create=False)

    def _legacy_row(self, cookie_key: str = "a" * 32) -> str:
        # A row as the store wrote it before keys were hashed: the column holds the cookie key.
        store = self._store()
        Session.objects.create(
            session_key=cookie_key,
            session_data=store.encode({"marker": "legacy"}),
            expire_date=timezone.now() + timedelta(days=1),
        )
        return cookie_key

    def test_column_holds_a_hash_and_the_cookie_key_still_loads_the_session(self):
        store = self._store()
        store["marker"] = "new"
        store.create()

        self.assertFalse(Session.objects.filter(session_key=store.session_key).exists())
        self.assertTrue(Session.objects.filter(session_key=hashed_session_key(store.session_key)).exists())
        self.assertEqual(self.engine.SessionStore(session_key=store.session_key)["marker"], "new")

    @override_settings(SESSION_STORE_HASHED_KEYS=False)
    def test_flag_off_writes_the_cookie_key_and_still_reads_a_hashed_row(self):
        with override_settings(SESSION_STORE_HASHED_KEYS=True):
            hashed = self._store()
            hashed["marker"] = "hashed"
            hashed.create()
        plain = self._store()
        plain.create()

        self.assertTrue(Session.objects.filter(session_key=plain.session_key).exists())
        reloaded = self.engine.SessionStore(session_key=hashed.session_key)
        reloaded["marker"] = "changed"
        reloaded.save()
        self.assertEqual(
            Session.objects.get(session_key=hashed_session_key(hashed.session_key)).get_decoded()["marker"], "changed"
        )

    def test_column_value_is_not_accepted_as_a_cookie_key(self):
        store = self._store()
        store["marker"] = "new"
        store.create()
        column_value = Session.objects.for_cookie_key(store.session_key).get().session_key

        other = self.engine.SessionStore(session_key=column_value)

        self.assertNotIn("marker", other)
        self.assertIsNone(other.session_key)

    def test_legacy_row_loads_and_saves_under_its_own_key(self):
        cookie_key = self._legacy_row()
        store = self.engine.SessionStore(session_key=cookie_key)
        self.assertEqual(store["marker"], "legacy")

        store["marker"] = "changed"
        store.save()

        self.assertEqual(Session.objects.get(session_key=cookie_key).get_decoded()["marker"], "changed")
        self.assertEqual(Session.objects.count(), 1)

    def test_save_follows_a_row_that_was_converted_after_the_load(self):
        cookie_key = self._legacy_row()
        store = self.engine.SessionStore(session_key=cookie_key)
        store["marker"] = "changed"
        call_command("hash_session_keys")

        store.save()

        self.assertEqual(Session.objects.get().get_decoded()["marker"], "changed")

    def test_load_of_a_store_without_a_key_is_empty(self):
        self.assertEqual(self._store().load(), {})

    def test_cycle_key_replaces_a_legacy_row_with_a_hashed_row(self):
        cookie_key = self._legacy_row()
        store = self.engine.SessionStore(session_key=cookie_key)
        store.load()

        store.cycle_key()

        self.assertEqual(
            list(Session.objects.values_list("session_key", flat=True)), [hashed_session_key(store.session_key)]
        )

    @parameterized.expand([("one_batch", 1000), ("many_batches", 1)])
    def test_hash_session_keys_command_keeps_the_sessions(self, _name, batch_size):
        cookie_keys = [self._legacy_row("a" * 32), self._legacy_row("b" * 32)]

        call_command("hash_session_keys", batch_size=batch_size)

        self.assertEqual(
            set(Session.objects.values_list("session_key", flat=True)), {hashed_session_key(k) for k in cookie_keys}
        )
        self.assertEqual(self.engine.SessionStore(session_key=cookie_keys[0])["marker"], "legacy")

    def test_hash_session_keys_command_writes_the_public_id_of_each_row_before_and_after(self):
        cookie_key = self._legacy_row()
        old_id = session_public_id(cookie_key)

        with TemporaryDirectory() as directory:
            id_map = Path(directory) / "ids.csv"
            call_command("hash_session_keys", id_map=id_map)
            rows = id_map.read_text().splitlines()
            mode = id_map.stat().st_mode & 0o777
            with self.assertRaises(FileExistsError):
                call_command("hash_session_keys", id_map=id_map)

        self.assertEqual(mode, 0o600)
        new_id = session_public_id(Session.objects.get().session_key)
        self.assertEqual(rows, ["user_id,old_public_id,new_public_id", f",{old_id},{new_id}"])

    def test_public_id_of_a_row_from_before_the_digest_is_unchanged(self):
        cookie_key = self._legacy_row()
        store = self.engine.SessionStore(session_key=cookie_key)
        store.load()
        new = self._store()
        new.create()

        self.assertEqual(
            session_public_id(cast(str, session_stored_key(store))), uuid.uuid5(SESSION_PUBLIC_ID_NAMESPACE, cookie_key)
        )
        self.assertEqual(session_stored_key(new), hashed_session_key(new.session_key))


@override_settings(SESSION_STORE_HASHED_KEYS=True)
class TestSessionStoreAsync(NonAtomicBaseTest):
    """The async store path (asave/acreate_model_instance) must match the sync path: stamp user_id,
    skip impersonation, and leave middleware-written metadata intact. NonAtomicBaseTest so the async
    DB writes (run via sync_to_async) are committed and visible to the assertions.
    """

    def setUp(self):
        super().setUp()
        self.engine = import_module(settings.SESSION_ENGINE)

    def _make_user(self) -> User:
        return User.objects.create(email=f"test-{uuid.uuid4()}@example.com", distinct_id=str(uuid.uuid4()))

    def _store(self):
        return self.engine.SessionStore()

    def test_asave_stamps_user_id(self):
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        store[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        async_to_sync(store.acreate)()  # async INSERT path → asave(must_create=True)

        self.assertEqual(Session.objects.for_cookie_key(store.session_key).get().user_id, user.pk)

    def test_asave_does_not_attribute_impersonation(self):
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        store[la_settings.USER_SESSION_FLAG] = "signed-original-user-pk"
        async_to_sync(store.acreate)()

        self.assertIsNone(Session.objects.for_cookie_key(store.session_key).get().user_id)

    def test_asave_does_not_clobber_metadata(self):
        user = self._make_user()
        store = self._store()
        store[SESSION_KEY] = str(user.pk)
        async_to_sync(store.acreate)()
        Session.objects.for_cookie_key(store.session_key).update(
            short_user_agent="Chrome 135 on macOS", location="San Francisco, United States"
        )

        store["something"] = "changed"
        async_to_sync(store.asave)()

        row = Session.objects.for_cookie_key(store.session_key).get()
        self.assertEqual(row.short_user_agent, "Chrome 135 on macOS")
        self.assertEqual(row.location, "San Francisco, United States")
        self.assertEqual(row.user_id, user.pk)

    def test_asave_raises_update_error_when_row_is_gone(self):
        store = self._store()
        store["x"] = 1
        async_to_sync(store.acreate)()
        Session.objects.for_cookie_key(store.session_key).delete()

        store["y"] = 2
        with self.assertRaises(UpdateError):
            async_to_sync(store.asave)()

    def test_aload_reads_a_legacy_row_and_asave_keeps_its_key(self):
        store = self._store()
        cookie_key = "b" * 32
        Session.objects.create(
            session_key=cookie_key,
            session_data=store.encode({"marker": "legacy"}),
            expire_date=timezone.now() + timedelta(days=1),
        )
        loaded = self.engine.SessionStore(session_key=cookie_key)
        self.assertEqual(async_to_sync(loaded.aget)("marker"), "legacy")

        async_to_sync(loaded.aset)("marker", "changed")
        async_to_sync(loaded.asave)()

        self.assertEqual(Session.objects.get(session_key=cookie_key).get_decoded()["marker"], "changed")
