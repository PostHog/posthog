from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.hashers import make_password
from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.models import Organization, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.user import UserType
from posthog.session.account_switching import (
    MAX_SIGNED_IN_ACCOUNTS,
    ParkedSessionProblem,
    accounts_cookie_name,
    parked_session_problem,
)
from posthog.session.backend import SessionStore
from posthog.session.models import Session

MODEL_BACKEND = "django.contrib.auth.backends.ModelBackend"
SESSION_AGE_SECONDS = 3600
NOW = 1_000_000.0


def _user(**overrides: Any) -> User:
    return User(pk=1, email="owner@example.com", password=make_password("first password"), **overrides)


def _session_data(user: User, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        SESSION_KEY: str(user.pk),
        BACKEND_SESSION_KEY: MODEL_BACKEND,
        HASH_SESSION_KEY: user.get_session_auth_hash(),
        settings.SESSION_COOKIE_CREATED_AT_KEY: NOW - 60,
    }
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


class TestParkedSessionProblem(SimpleTestCase):
    def test_a_live_session_has_no_problem(self) -> None:
        user = _user()

        problem = parked_session_problem(
            data=_session_data(user), user=user, session_age_seconds=SESSION_AGE_SECONDS, now=NOW
        )

        self.assertIsNone(problem)

    @parameterized.expand(
        [
            ("signed_out", {SESSION_KEY: None}, ParkedSessionProblem.NOT_SIGNED_IN),
            ("impersonation", {"loginas_from_user": 7}, ParkedSessionProblem.IMPERSONATION),
            ("unknown_backend", {BACKEND_SESSION_KEY: "example.RemovedBackend"}, ParkedSessionProblem.UNKNOWN_BACKEND),
            ("no_hash", {HASH_SESSION_KEY: None}, ParkedSessionProblem.PASSWORD_CHANGED),
            ("no_creation_time", {settings.SESSION_COOKIE_CREATED_AT_KEY: None}, ParkedSessionProblem.EXPIRED),
            (
                "older_than_the_session_age",
                {settings.SESSION_COOKIE_CREATED_AT_KEY: NOW - SESSION_AGE_SECONDS - 1},
                ParkedSessionProblem.EXPIRED,
            ),
        ]
    )
    def test_session_data_problems(self, _name: str, overrides: dict[str, Any], expected: ParkedSessionProblem) -> None:
        user = _user()

        problem = parked_session_problem(
            data=_session_data(user, **overrides), user=user, session_age_seconds=SESSION_AGE_SECONDS, now=NOW
        )

        self.assertEqual(problem, expected)

    @parameterized.expand(
        [
            ("deactivated", {"is_active": False}),
            ("service_account", {"type": UserType.SERVICE_ACCOUNT}),
        ]
    )
    def test_user_problems(self, _name: str, user_fields: dict[str, Any]) -> None:
        user = _user(**user_fields)

        problem = parked_session_problem(
            data=_session_data(user), user=user, session_age_seconds=SESSION_AGE_SECONDS, now=NOW
        )

        self.assertEqual(problem, ParkedSessionProblem.USER_UNAVAILABLE)

    def test_a_deleted_user_is_unavailable(self) -> None:
        problem = parked_session_problem(
            data=_session_data(_user()), user=None, session_age_seconds=SESSION_AGE_SECONDS, now=NOW
        )

        self.assertEqual(problem, ParkedSessionProblem.USER_UNAVAILABLE)

    def test_a_password_change_ends_the_parked_session(self) -> None:
        user = _user()
        data = _session_data(user)

        user.password = make_password("second password")
        problem = parked_session_problem(data=data, user=user, session_age_seconds=SESSION_AGE_SECONDS, now=NOW)

        self.assertEqual(problem, ParkedSessionProblem.PASSWORD_CHANGED)


@patch("posthog.api.login_accounts.feature_enabled_or_false", return_value=True)
class TestLoginAccountsAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.second_user = User.objects.create_and_join(self.organization, "second@example.com", "password")
        self.third_user = User.objects.create_and_join(self.organization, "third@example.com", "password")

    def _accounts(self, client: APIClient | None = None) -> list[dict[str, Any]]:
        response = (client or self.client).get("/api/login/accounts/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["accounts"]

    def _add_account(self, user: User) -> None:
        response = self.client.post("/api/login/accounts/add/")
        self.assertEqual(response.status_code, 204, response.content)
        self.client.force_login(user)

    def _sign_in_with_password(self, user: User) -> None:
        response = self.client.post("/api/login", {"email": user.email, "password": "password"})
        self.assertEqual(response.status_code, 200, response.content)

    def _switch(self, account_id: str) -> Any:
        return self.client.post("/api/login/accounts/switch/", {"account_id": account_id})

    def _current_email(self) -> str | None:
        response = self.client.get("/api/users/@me/")
        return response.json()["email"] if response.status_code == 200 else None

    def test_add_then_switch_moves_between_accounts(self, _flag) -> None:
        self.client.get("/api/users/@me/")
        first_session_key = self.client.session.session_key

        response = self.client.post("/api/login/accounts/add/")

        self.assertEqual(response.status_code, 204, response.content)
        self.assertIsNone(self._current_email())
        self.assertFalse(Session.objects.filter(session_key=first_session_key).exists())
        self.assertEqual(
            [(account["email"], account["is_current"]) for account in self._accounts()], [(self.user.email, False)]
        )

        self.client.force_login(self.second_user)

        accounts = self._accounts()
        self.assertEqual(
            [(account["email"], account["is_current"]) for account in accounts],
            [(self.second_user.email, True), (self.user.email, False)],
        )

        response = self.client.post("/api/login/accounts/switch/", {"account_id": accounts[1]["id"]})

        self.assertEqual(response.status_code, 204, response.content)
        self.assertEqual(self._current_email(), self.user.email)
        self.assertEqual(
            [(account["email"], account["is_current"]) for account in self._accounts()],
            [(self.user.email, True), (self.second_user.email, False)],
        )

    def test_switch_keeps_the_session_creation_and_reauth_times(self, _flag) -> None:
        self._add_account(self.second_user)
        parked = self._accounts()[1]
        parked_store = SessionStore(
            Session.objects.exclude(session_key=self.client.session.session_key).get(user_id=self.user.pk).session_key
        )
        created_at = parked_store[settings.SESSION_COOKIE_CREATED_AT_KEY]
        reauth_at = parked_store[settings.SESSION_LAST_REAUTH_AT_KEY]

        response = self.client.post("/api/login/accounts/switch/", {"account_id": parked["id"]})

        self.assertEqual(response.status_code, 204, response.content)
        session = self.client.session
        self.assertEqual(session[settings.SESSION_COOKIE_CREATED_AT_KEY], created_at)
        self.assertEqual(session[settings.SESSION_LAST_REAUTH_AT_KEY], reauth_at)

    def test_switch_writes_an_audit_entry_for_the_account_switched_to(self, _flag) -> None:
        self._add_account(self.second_user)

        self.client.post("/api/login/accounts/switch/", {"account_id": self._accounts()[1]["id"]})

        entry = ActivityLog.objects.get(scope="User", activity="switched_account")
        self.assertEqual(entry.item_id, str(self.user.id))

    def test_add_refuses_a_fourth_account(self, _flag) -> None:
        self._add_account(self.second_user)
        self._add_account(self.third_user)
        self.assertEqual(len(self._accounts()), MAX_SIGNED_IN_ACCOUNTS)

        response = self.client.post("/api/login/accounts/add/")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "account_limit")
        self.assertEqual(self._current_email(), self.third_user.email)

    def test_signing_in_again_to_a_parked_account_lists_it_once(self, _flag) -> None:
        self._add_account(self.user)

        self.assertEqual([account["email"] for account in self._accounts()], [self.user.email])

    def test_add_requires_the_flag(self, flag) -> None:
        flag.return_value = False

        response = self.client.post("/api/login/accounts/add/")

        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(self._current_email(), self.user.email)

    def test_a_parked_session_ended_by_a_password_change_is_dropped(self, _flag) -> None:
        self._add_account(self.second_user)
        parked = self._accounts()[1]
        self.user.set_password("a new password")
        self.user.save()

        response = self.client.post("/api/login/accounts/switch/", {"account_id": parked["id"]})

        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(self._current_email(), self.second_user.email)
        self.assertEqual([account["email"] for account in self._accounts()], [self.second_user.email])

    def test_switch_checks_csrf_when_every_account_is_parked(self, _flag) -> None:
        self.client.post("/api/login/accounts/add/")
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.cookies = self.client.cookies
        parked = self._accounts(csrf_client)[0]

        response = csrf_client.post("/api/login/accounts/switch/", {"account_id": parked["id"]})

        self.assertEqual(response.status_code, 403, response.content)
        self.assertIsNone(self._current_email())

    def test_logout_of_all_accounts_ends_the_parked_sessions(self, _flag) -> None:
        self._add_account(self.second_user)

        self.client.post("/logout", {"all_accounts": "true"}, format="multipart")

        self.assertFalse(Session.objects.filter(user_id__in=[self.user.pk, self.second_user.pk]).exists())

    def test_logout_keeps_the_other_accounts_listed_but_locked(self, _flag) -> None:
        self.client.post("/api/login/accounts/add/")
        self._sign_in_with_password(self.second_user)

        self.client.post("/logout")

        accounts = self._accounts()
        self.assertEqual(
            [(account["email"], account["requires_sign_in"]) for account in accounts], [(self.user.email, True)]
        )
        response = self._switch(accounts[0]["id"])
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["code"], "sign_in_required")
        self.assertIsNone(self._current_email())

    def test_signing_in_to_one_of_the_accounts_unlocks_the_others(self, _flag) -> None:
        self.client.post("/api/login/accounts/add/")
        self._sign_in_with_password(self.second_user)
        self.client.post("/logout")

        self._sign_in_with_password(self.second_user)

        accounts = self._accounts()
        self.assertEqual(
            [(account["email"], account["requires_sign_in"]) for account in accounts],
            [(self.second_user.email, False), (self.user.email, False)],
        )
        self.assertEqual(self._switch(accounts[1]["id"]).status_code, 204)
        self.assertEqual(self._current_email(), self.user.email)

    def test_signing_in_to_another_account_ends_the_parked_sessions(self, _flag) -> None:
        self.client.post("/api/login/accounts/add/")
        self._sign_in_with_password(self.second_user)
        self.client.post("/logout")

        self._sign_in_with_password(self.third_user)

        self.assertEqual([account["email"] for account in self._accounts()], [self.third_user.email])
        self.assertFalse(Session.objects.filter(user_id=self.user.pk).exists())

    def test_the_accounts_cookie_holds_no_session_that_signs_in(self, _flag) -> None:
        self._add_account(self.second_user)
        accounts_cookie = self.client.cookies[accounts_cookie_name()].value

        thief = APIClient()
        thief.cookies[settings.SESSION_COOKIE_NAME] = accounts_cookie

        self.assertEqual(thief.get("/api/users/@me/").status_code, 401)
        self.assertNotIn(
            accounts_cookie, Session.objects.filter(user_id=self.user.pk).values_list("session_key", flat=True)
        )

    def test_remove_logs_out_one_parked_account(self, _flag) -> None:
        self._add_account(self.second_user)
        self._add_account(self.third_user)
        user_account = next(account for account in self._accounts() if account["email"] == self.user.email)

        response = self.client.post("/api/login/accounts/remove/", {"account_id": user_account["id"]})

        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(Session.objects.filter(user_id=self.user.pk).exists())
        self.assertEqual(
            [account["email"] for account in self._accounts()], [self.third_user.email, self.second_user.email]
        )
        self.assertEqual(self._current_email(), self.third_user.email)

    def test_an_ip_restricted_account_is_hidden_and_cannot_be_switched_to(self, _flag) -> None:
        restricted_organization = Organization.objects.create(name="Restricted")
        restricted_user = User.objects.create_and_join(restricted_organization, "restricted@example.com", "password")
        self._add_account(restricted_user)
        self._add_account(self.second_user)
        restricted_account = next(account for account in self._accounts() if account["email"] == restricted_user.email)
        OrganizationIPRestrictions.objects.create(
            organization=restricted_organization, enabled=True, ip_restrictions=["192.0.2.0/24"]
        )

        self.assertNotIn(restricted_user.email, [account["email"] for account in self._accounts()])
        self.assertEqual(self._switch(restricted_account["id"]).status_code, 403)
        self.assertEqual(self._current_email(), self.second_user.email)

    def test_logout_ignores_a_personal_api_key_in_place_of_the_csrf_token(self, _flag) -> None:
        self._add_account(self.second_user)
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.cookies = self.client.cookies

        response = csrf_client.post(
            "/logout?personal_api_key=phx_invented", {"all_accounts": "true"}, format="multipart"
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Session.objects.filter(user_id=self.user.pk).exists())

    @parameterized.expand(
        [
            ("same_account", True, False, 200),
            ("another_account", False, False, 409),
            ("signed_out_with_parked_accounts", True, True, 409),
        ]
    )
    def test_expected_user_header(
        self, _flag, _name: str, expect_current_user: bool, park_first: bool, expected_status: int
    ) -> None:
        expected_uuid = str(self.user.uuid if expect_current_user else self.second_user.uuid)
        if park_first:
            self.client.post("/api/login/accounts/add/")

        response = self.client.get("/api/users/@me/", headers={"X-PostHog-Expected-User": expected_uuid})

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_a_logout_form_from_another_account_keeps_the_session(self, _flag) -> None:
        response = self.client.post("/logout", {"expected_user": str(self.second_user.uuid)}, format="multipart")

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(self._current_email(), self.user.email)

    def test_signed_out_without_parked_accounts_keeps_the_401(self, _flag) -> None:
        self.client.logout()

        response = self.client.get("/api/users/@me/", headers={"X-PostHog-Expected-User": str(self.user.uuid)})

        self.assertEqual(response.status_code, 401, response.content)
