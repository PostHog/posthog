import datetime

from posthog.test.base import BaseTest

from django.core.management import call_command
from django.core.management.base import CommandError

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.user import UserType

from products.access_control.backend.models.access_control import AccessControl


class TestUser(BaseTest):
    def test_create_user_with_distinct_id(self):
        with self.settings(TEST=False):
            user = User.objects.create_user(first_name="Tim", email="tim@gmail.com", password=None)
        self.assertNotEqual(user.distinct_id, "")
        self.assertNotEqual(user.distinct_id, None)

    def test_create_superuser_raises_with_guidance(self):
        with self.assertRaises(CommandError) as ctx:
            User.objects.create_superuser(email="admin@posthog.com", password="12345678")
        self.assertIn("doesn't support `createsuperuser`", str(ctx.exception))
        self.assertIn("generate_demo_data", str(ctx.exception))
        self.assertIn("is_staff", str(ctx.exception))

    def test_createsuperuser_command_fails_with_guidance(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("createsuperuser", "--noinput", "--email", "admin@posthog.com")
        self.assertIn("doesn't support `createsuperuser`", str(ctx.exception))

    def test_analytics_metadata(self):
        self.maxDiff = None
        # One org, one team, anonymized
        organization, team, user = User.objects.bootstrap(
            organization_name="Test Org",
            email="test_org@posthog.com",
            password="12345678",
            anonymize_data=True,
        )

        with self.is_cloud(True):
            self.assertEqual(
                user.get_analytics_metadata(),
                {
                    "realm": "cloud",
                    "anonymize_data": True,
                    "email": None,
                    "is_signed_up": True,
                    "organization_count": 1,
                    "project_count": 1,
                    "team_member_count_all": 1,
                    "completed_onboarding_once": False,
                    "organization_id": str(organization.id),
                    "current_organization_membership_level": 15,
                    "current_organization_membership_level_name": "owner",
                    "project_id": str(team.uuid),
                    "project_setup_complete": False,
                    "has_password_set": True,
                    "joined_at": user.date_joined,
                    "has_social_auth": False,
                    "social_providers": [],
                    "strapi_id": None,
                    "instance_url": "http://localhost:8010",
                    "instance_tag": "none",
                    "is_email_verified": None,
                    "has_seen_product_intro_for": None,
                },
            )

        # Multiple teams, multiple members, completed onboarding
        self.team.completed_snippet_onboarding = True
        self.team.ingested_event = True
        self.team.save()
        Team.objects.create(organization=self.organization)
        user_2: User = User.objects.create(email="test_org_2@posthog.com")
        user_2.join(organization=self.organization)

        with self.is_cloud(False):
            self.assertEqual(
                user_2.get_analytics_metadata(),
                {
                    "realm": "hosted-clickhouse",
                    "anonymize_data": False,
                    "email": "test_org_2@posthog.com",
                    "is_signed_up": True,
                    "organization_count": 1,
                    "project_count": 2,
                    "team_member_count_all": 2,
                    "completed_onboarding_once": True,
                    "organization_id": str(self.organization.id),
                    "current_organization_membership_level": 1,
                    "current_organization_membership_level_name": "member",
                    "project_id": str(self.team.uuid),
                    "project_setup_complete": True,
                    "has_password_set": True,
                    "joined_at": user_2.date_joined,
                    "has_social_auth": False,
                    "social_providers": [],
                    "strapi_id": None,
                    "instance_url": "http://localhost:8010",
                    "instance_tag": "none",
                    "is_email_verified": None,
                    "has_seen_product_intro_for": None,
                },
            )

    def test_join_with_new_access_control_sets_allowed_team(self):
        # Org WITH ACCESS_CONTROL
        org = Organization.objects.create(name="RBAC Org")
        org.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL, "name": "Access control"}]
        org.save()

        t1 = Team.objects.create(organization=org, name="T1")
        t2 = Team.objects.create(organization=org, name="T2")

        # Block T1 by default using AccessControl
        AccessControl.objects.create(team=t1, resource="project", resource_id=str(t1.id), access_level="none")

        user = User.objects.create(email="rbac@example.com")
        user.join(organization=org, level=OrganizationMembership.Level.MEMBER)

        user.refresh_from_db()
        # RBAC should pick t2
        self.assertEqual(user.current_team, t2)

    def test_join_refuses_a_level_above_member_for_a_service_account(self):
        service_account = User.objects.create(email="deploys@example.com", type=UserType.SERVICE_ACCOUNT)

        with self.assertRaises(ValidationError) as raised:
            service_account.join(organization=self.organization, level=OrganizationMembership.Level.ADMIN)

        self.assertEqual(raised.exception.get_codes(), {"level": "service_account_level"})
        self.assertFalse(OrganizationMembership.objects.filter(user=service_account).exists())

    def test_join_admin_prefers_first_project_even_with_rbac(self):
        # Admins bypass RBAC filtering
        org = Organization.objects.create(name="Admin Org")
        org.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL, "name": "Access control"}]
        org.save()

        t1 = Team.objects.create(organization=org, name="T1")
        Team.objects.create(organization=org, name="T2")

        # RBAC: explicitly block T1
        AccessControl.objects.create(team=t1, resource="project", resource_id=str(t1.id), access_level="none")

        user = User.objects.create(email="admin@example.com")
        user.join(organization=org, level=OrganizationMembership.Level.ADMIN)

        # Admin should be set to the first team
        user.refresh_from_db()
        self.assertEqual(user.current_team, t1)

    def test_humans_excludes_service_accounts_and_the_default_manager_does_not(self):
        service_account = User.objects.create(email="automation@example.com", type=UserType.SERVICE_ACCOUNT)

        self.assertNotIn(service_account, User.objects.humans())
        self.assertIn(self.user, User.objects.humans())
        self.assertIn(service_account, User.objects.all())

    def test_from_db_sets_original_is_active(self):
        user = User.objects.create(email="from_db@example.com", is_active=True)

        loaded = User.objects.get(pk=user.pk)

        self.assertTrue(loaded._original_is_active)
        self.assertEqual(loaded._original_is_active, loaded.is_active)

    def test_from_db_sets_original_is_active_for_inactive_user(self):
        user = User.objects.create(email="inactive@example.com", is_active=False)

        loaded = User.objects.get(pk=user.pk)

        self.assertFalse(loaded._original_is_active)
        self.assertEqual(loaded._original_is_active, loaded.is_active)

    @parameterized.expand(
        [
            ("withheld_by_caller", False, False),
            ("withheld_by_requirements_and_by_caller", True, False),
            ("withheld_by_caller_then_revoked_elsewhere", False, True),
            ("withheld_by_requirements_then_revoked_elsewhere", True, True),
        ]
    )
    def test_saving_a_user_with_withheld_staff_rights_keeps_the_stored_value(
        self, _name: str, enforced: bool, revoked_after_load: bool
    ) -> None:
        user = User.objects.create(email="withheld@example.com", is_staff=True)
        with self.settings(STAFF_REQUIREMENTS_ENFORCED=enforced, POSTHOG_INTERNAL_ORG_IDS=[]):
            loaded = User.objects.get(pk=user.pk)
            loaded.apply_staff_requirements()
            loaded.withhold_staff_rights()
            if revoked_after_load:
                revoking = User.objects.get(pk=user.pk)
                revoking.is_staff = False
                revoking.save()

            loaded.first_name = "Changed"
            loaded.save()

        assert loaded.is_staff is False
        assert User.objects.filter(pk=user.pk).values_list("is_staff", "first_name").get() == (
            not revoked_after_load,
            "Changed",
        )

    @parameterized.expand([("full_refresh", None), ("staff_field_refresh", ["is_staff"])])
    def test_refreshing_a_user_keeps_staff_rights_withheld(self, _name: str, fields: list[str] | None) -> None:
        user = User.objects.create(email="withheld@example.com", is_staff=True)
        loaded = User.objects.get(pk=user.pk)
        loaded.withhold_staff_rights()

        loaded.refresh_from_db(fields=fields)

        assert loaded.is_staff is False

    @parameterized.expand(
        [
            ("meets_all", {}, True, ["internal"], True),
            ("inactive", {"is_active": False}, True, ["internal"], False),
            ("unverified", {"is_email_verified": False}, True, ["internal"], False),
            ("verification_unknown", {"is_email_verified": None}, True, ["internal"], False),
            ("member_of_another_org_only", {}, False, ["internal"], False),
            ("no_internal_org_ids", {}, True, [], False),
            ("malformed_internal_org_id", {}, True, ["internal", ""], False),
        ]
    )
    def test_staff_requirements_keep_staff_only_when_they_hold(
        self, _name: str, fields: dict, member_of_internal_org: bool, listed_org_ids: list[str], keeps_staff: bool
    ) -> None:
        internal_org = Organization.objects.create(name="Internal")
        user = User.objects.create(email="staff@posthog.com", is_staff=True, **{"is_email_verified": True, **fields})
        OrganizationMembership.objects.create(
            user=user, organization=internal_org if member_of_internal_org else self.organization
        )
        internal_org_ids = [str(internal_org.id) if org_id == "internal" else org_id for org_id in listed_org_ids]

        for enforced, expected in ((False, True), (True, keeps_staff)):
            with self.settings(STAFF_REQUIREMENTS_ENFORCED=enforced, POSTHOG_INTERNAL_ORG_IDS=internal_org_ids):
                loaded = User.objects.get(pk=user.pk)
                loaded.apply_staff_requirements()
                assert loaded.is_staff is expected

    @parameterized.expand(
        [
            ("create_inactive_staff", {"is_active": False, "is_staff": True}, [], False, (False, True)),
            (
                "reactivate_then_make_staff",
                {"is_active": False},
                [{"is_active": True}, {"is_staff": True}],
                False,
                (True, True),
            ),
            ("deactivate_staff", {"is_staff": True}, [{"is_active": False}], False, (False, True)),
            ("reactivate_staff", {"is_active": False, "is_staff": True}, [{"is_active": True}], False, (True, True)),
            (
                "reactivate_and_make_staff_at_once",
                {"is_active": False},
                [{"is_active": True, "is_staff": True}],
                True,
                (False, False),
            ),
            (
                "remove_then_restore_staff_while_inactive",
                {"is_active": False, "is_staff": True},
                [{"is_staff": False}, {"is_staff": True}],
                True,
                (False, False),
            ),
            (
                "save_inactive_staff_loaded_without_is_staff",
                {"is_active": False, "is_staff": True},
                [{"first_name": "Changed"}],
                False,
                (False, True),
                ("is_staff",),
            ),
            (
                "reactivate_and_make_staff_at_once_not_enforced",
                {"is_active": False},
                [{"is_active": True, "is_staff": True}],
                False,
                (True, True),
                (),
                False,
            ),
        ]
    )
    def test_saving_staff_and_active_changes(
        self,
        _name: str,
        created: dict,
        saves: list[dict],
        refused: bool,
        expected: tuple[bool, bool],
        deferred: tuple[str, ...] = (),
        enforced: bool = True,
    ) -> None:
        user = User.objects.create(email="staff@posthog.com", **created)
        loaded = User.objects.defer(*deferred).get(pk=user.pk)
        was_refused = False
        with self.settings(STAFF_REQUIREMENTS_ENFORCED=enforced):
            for changes in saves:
                for field, value in changes.items():
                    setattr(loaded, field, value)
                try:
                    loaded.save()
                except ValidationError:
                    was_refused = True
                    break

        assert was_refused is refused
        assert User.objects.filter(pk=user.pk).values_list("is_active", "is_staff").get() == expected

    @parameterized.expand(
        [
            ("posthog_email_on_cloud", "staff@posthog.com", "US", True),
            ("mixed_case_posthog_email_on_cloud", "Staff@PostHog.com", "EU", True),
            ("other_domain_on_cloud", "staff@example.com", "US", False),
            ("lookalike_domain_on_cloud", "staff@notposthog.com", "US", False),
            ("other_domain_in_local_dev", "staff@example.com", "LOCAL", False),
            ("other_domain_on_self_hosted", "staff@example.com", None, True),
        ]
    )
    def test_saving_a_staff_user_requires_a_posthog_email(
        self, _name: str, email: str, cloud_deployment: str | None, allowed: bool
    ) -> None:
        user = User.objects.create(email=email)
        user.is_staff = True

        with self.settings(CLOUD_DEPLOYMENT=cloud_deployment):
            if allowed:
                user.save()
            else:
                with self.assertRaises(ValidationError):
                    user.save()

        assert User.objects.get(pk=user.pk).is_staff is allowed

    def test_get_by_natural_key_exact_match(self):
        user = User.objects.create(email="alice@example.com")
        self.assertEqual(User.objects.get_by_natural_key("alice@example.com"), user)

    def test_get_by_natural_key_is_case_insensitive(self):
        user = User.objects.create(email="Alastair.Pharo@example.com")

        self.assertEqual(User.objects.get_by_natural_key("alastair.pharo@example.com"), user)
        self.assertEqual(User.objects.get_by_natural_key("ALASTAIR.PHARO@example.com"), user)
        self.assertEqual(User.objects.get_by_natural_key("Alastair.Pharo@example.com"), user)

    def test_get_by_natural_key_raises_does_not_exist_when_missing(self):
        with self.assertRaises(User.DoesNotExist):
            User.objects.get_by_natural_key("nobody@example.com")

    def test_get_by_natural_key_finds_inactive_user(self):
        # Active-state filtering is the responsibility of ModelBackend.user_can_authenticate, not
        # this lookup. Mirror Django's default get_by_natural_key, which doesn't filter by is_active.
        user = User.objects.create(email="inactive@example.com", is_active=False)
        self.assertEqual(User.objects.get_by_natural_key("inactive@example.com"), user)

    def test_get_by_natural_key_with_multiple_case_variants_picks_most_recent_login(self):
        older = User.objects.create(email="dup@example.com")
        older.last_login = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        older.save(update_fields=["last_login"])

        newer = User.objects.create(email="Dup@example.com")
        newer.last_login = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)
        newer.save(update_fields=["last_login"])

        # Every typed casing resolves to the account in active use, so a login, a password reset,
        # and the login precheck cannot disagree about who is signing in.
        for typed_email in ("dup@example.com", "Dup@example.com", "DUP@example.com"):
            with self.subTest(email=typed_email):
                self.assertEqual(User.objects.get_by_natural_key(typed_email), newer)

    def test_get_by_natural_key_prefers_the_active_case_variant(self):
        active = User.objects.create(email="Shadow@example.com")
        active.last_login = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        active.save(update_fields=["last_login"])

        deactivated = User.objects.create(email="shadow@example.com", is_active=False)
        deactivated.last_login = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)
        deactivated.save(update_fields=["last_login"])

        for typed_email in ("shadow@example.com", "Shadow@example.com"):
            with self.subTest(email=typed_email):
                self.assertEqual(User.objects.get_by_natural_key(typed_email), active)
