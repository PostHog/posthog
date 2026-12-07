import threading
from contextlib import suppress
from datetime import datetime, timedelta

from posthog.test.base import BaseTest, NonAtomicBaseTest, count_organization_access_cache_round_trips
from unittest import mock
from unittest.mock import patch

from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationInvite
from posthog.models.organization import (
    BillingPeriod,
    ExclusiveMembershipError,
    ExclusiveMembershipReason,
    OrganizationMembership,
)
from posthog.models.user import User
from posthog.organization_caching import (
    get_cached_organization,
    get_cached_organization_membership,
    get_cached_organization_memberships,
)
from posthog.plugins.test.mock import mocked_plugin_github_request, mocked_plugin_requests_get
from posthog.plugins.test.plugin_archives import HELLO_WORLD_PLUGIN_GITHUB_ZIP
from posthog.test.waiting import wait_until

from products.cdp.backend.models.plugin import Plugin

from ee.billing.quota_limiting import QuotaResource


class TestOrganization(BaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_new_organizations_start_on_most_specific_access_resolution(self):
        organization = Organization.objects.create(name="Fresh org")
        self.assertTrue(organization.uses_most_specific_access_resolution)

        opted_out = Organization.objects.create(name="Opted out org", uses_most_specific_access_resolution=False)
        self.assertFalse(opted_out.uses_most_specific_access_resolution)

    @parameterized.expand(
        [
            ("new_name", "Bar Baz Corp", "bar-baz-corp"),
            ("name_with_same_slug", "Foo Inc!", "foo-inc"),
        ]
    )
    def test_rename_updates_slug(self, _name, new_name, expected_slug):
        organization = Organization.objects.create(name="Foo Inc")
        organization.name = new_name
        organization.save()
        organization.refresh_from_db()
        self.assertEqual(organization.slug, expected_slug)

    def test_rename_to_taken_slug_appends_suffix(self):
        Organization.objects.create(name="Bar Baz")
        organization = Organization.objects.create(name="Foo Inc")
        organization.name = "Bar Baz"
        organization.save()
        in_memory_slug = organization.slug
        organization.refresh_from_db()
        self.assertRegex(organization.slug, r"^bar-baz-[a-z]{4}$")
        self.assertEqual(in_memory_slug, organization.slug)

    def test_save_without_rename_keeps_diverged_slug(self):
        Organization.objects.create(name="Foo Inc")
        organization = Organization.objects.create(name="Foo Inc")
        organization.refresh_from_db()
        suffixed_slug = organization.slug
        self.assertRegex(suffixed_slug, r"^foo-inc-[a-z]{4}$")
        organization.is_member_join_email_enabled = False
        organization.save()
        organization.refresh_from_db()
        self.assertEqual(organization.slug, suffixed_slug)

    def test_stale_instance_save_does_not_regenerate_slug(self):
        Organization.objects.create(name="Foo Inc")
        organization = Organization.objects.create(name="Foo Inc")
        organization.refresh_from_db()
        suffixed_slug = organization.slug
        stale_copy = Organization.objects.get(pk=organization.pk)
        organization.name = "Bar Baz"
        organization.save()
        stale_copy.is_member_join_email_enabled = False
        stale_copy.save()
        organization.refresh_from_db()
        self.assertEqual(organization.slug, suffixed_slug)

    @parameterized.expand(
        [
            ("name_included", ["name"], "new-name", "New Name"),
            ("name_excluded", ["is_member_join_email_enabled"], "foo-inc", "Foo Inc"),
        ]
    )
    def test_rename_with_update_fields(self, _name, update_fields, expected_slug, expected_name):
        organization = Organization.objects.create(name="Foo Inc")
        organization.name = "New Name"
        organization.save(update_fields=update_fields)
        organization.refresh_from_db()
        self.assertEqual(organization.slug, expected_slug)
        self.assertEqual(organization.name, expected_name)

    def test_organization_active_invites(self):
        self.assertEqual(self.organization.invites.count(), 0)
        self.assertEqual(self.organization.active_invites.count(), 0)

        OrganizationInvite.objects.create(organization=self.organization)
        self.assertEqual(self.organization.invites.count(), 1)
        self.assertEqual(self.organization.active_invites.count(), 1)

        expired_invite = OrganizationInvite.objects.create(organization=self.organization)
        OrganizationInvite.objects.filter(id=expired_invite.id).update(created_at=timezone.now() - timedelta(hours=73))
        self.assertEqual(self.organization.invites.count(), 2)
        self.assertEqual(self.organization.active_invites.count(), 1)

    @mock.patch("posthog.plugins.utils.github_request", side_effect=mocked_plugin_github_request)
    @mock.patch("posthog.plugins.utils.requests.get", side_effect=mocked_plugin_requests_get)
    def test_plugins_are_preinstalled_on_self_hosted(self, mock_get, mock_github_request):
        with self.is_cloud(False):
            with self.settings(PLUGINS_PREINSTALLED_URLS=["https://github.com/PostHog/helloworldplugin/"]):
                new_org, _, _ = Organization.objects.bootstrap(
                    self.user,
                    plugins_access_level=Organization.PluginsAccessLevel.INSTALL,
                )

        self.assertEqual(Plugin.objects.filter(organization=new_org, is_preinstalled=True).count(), 1)
        self.assertEqual(
            Plugin.objects.filter(organization=new_org, is_preinstalled=True).get().name,
            "helloworldplugin",
        )
        self.assertEqual(mock_github_request.call_count, 1)
        self.assertEqual(mock_get.call_count, 1)
        mock_get.assert_any_call(
            f"https://github.com/PostHog/helloworldplugin/archive/{HELLO_WORLD_PLUGIN_GITHUB_ZIP[0]}.zip",
            headers={},
        )

    @mock.patch("posthog.plugins.utils.github_request", side_effect=mocked_plugin_github_request)
    @mock.patch("posthog.plugins.utils.requests.get", side_effect=mocked_plugin_requests_get)
    def test_plugins_are_not_preinstalled_on_cloud(self, mock_get, mock_github_request):
        with self.is_cloud(True):
            with self.settings(PLUGINS_PREINSTALLED_URLS=["https://github.com/PostHog/helloworldplugin/"]):
                new_org, _, _ = Organization.objects.bootstrap(
                    self.user,
                    plugins_access_level=Organization.PluginsAccessLevel.INSTALL,
                )

        self.assertEqual(Plugin.objects.filter(organization=new_org, is_preinstalled=True).count(), 0)
        self.assertEqual(mock_github_request.call_count, 0)
        self.assertEqual(mock_get.call_count, 0)

    def test_plugins_access_level_is_determined_based_on_realm(self):
        with self.is_cloud(True):
            new_org, _, _ = Organization.objects.bootstrap(self.user)
            assert new_org.plugins_access_level == Organization.PluginsAccessLevel.CONFIG

        with self.is_cloud(False):
            new_org, _, _ = Organization.objects.bootstrap(self.user)
            assert new_org.plugins_access_level == Organization.PluginsAccessLevel.ROOT

    def test_default_anonymize_ips_based_on_deployment(self):
        # EU deployment should default to True
        with self.settings(CLOUD_DEPLOYMENT="EU"):
            eu_org, _, _ = Organization.objects.bootstrap(self.user, name="EU Org")
            self.assertTrue(eu_org.default_anonymize_ips)

        # US deployment should default to False
        with self.settings(CLOUD_DEPLOYMENT="US"):
            us_org, _, _ = Organization.objects.bootstrap(self.user, name="US Org")
            self.assertFalse(us_org.default_anonymize_ips)

        # No deployment setting should default to False
        with self.settings(CLOUD_DEPLOYMENT=None):
            no_deployment_org, _, _ = Organization.objects.bootstrap(self.user, name="No Deployment Org")
            self.assertFalse(no_deployment_org.default_anonymize_ips)

        # Explicit value should override deployment setting
        with self.settings(CLOUD_DEPLOYMENT="EU"):
            explicit_org, _, _ = Organization.objects.bootstrap(
                self.user, name="Explicit Org", default_anonymize_ips=False
            )
            self.assertFalse(explicit_org.default_anonymize_ips)

    @parameterized.expand(
        [
            ("eu_defaults_to_opted_out", "EU", None, False),
            ("us_defaults_to_opted_in", "US", None, True),
            ("unset_deployment_defaults_to_opted_in", None, None, True),
            ("explicit_value_overrides_eu_default", "EU", True, True),
        ]
    )
    def test_default_is_ai_training_opted_in_based_on_deployment(
        self, _name, cloud_deployment, explicit_value, expected
    ):
        with self.settings(CLOUD_DEPLOYMENT=cloud_deployment):
            extra_kwargs = {} if explicit_value is None else {"is_ai_training_opted_in": explicit_value}
            org, _, _ = Organization.objects.bootstrap(self.user, name=_name, **extra_kwargs)
            self.assertEqual(org.is_ai_training_opted_in, expected)

    def test_update_available_product_features_ignored_if_usage_info_exists(self):
        with self.is_cloud(False):
            new_org, _, _ = Organization.objects.bootstrap(self.user)

            new_org.available_product_features = [{"key": "test1", "name": "test1"}, {"key": "test2", "name": "test2"}]
            new_org.update_available_product_features()
            assert new_org.available_product_features == []

            new_org.available_product_features = [{"key": "test1", "name": "test1"}, {"key": "test2", "name": "test2"}]
            new_org.usage = {"events": {"usage": 1000, "limit": None}}
            new_org.update_available_product_features()
            assert new_org.available_product_features == [
                {"key": "test1", "name": "test1"},
                {"key": "test2", "name": "test2"},
            ]

    @parameterized.expand(
        [
            ("no_features", None, "free"),
            ("empty_features", [], "free"),
            ("unknown_feature_treated_as_paid", [{"key": "made_up_feature"}], "paid"),
            ("scale_feature_present", [{"key": "recordings_file_export"}], "paid"),
            ("multiple_scale_features", [{"key": "zapier"}, {"key": "group_analytics"}], "paid"),
            (
                "enterprise_only_feature_present",
                [{"key": "recordings_file_export"}, {"key": "role_based_access"}],
                "enterprise",
            ),
            ("access_control_flags_enterprise", [{"key": "access_control"}], "enterprise"),
            ("saml_flags_enterprise", [{"key": "saml"}], "enterprise"),
            ("scim_flags_enterprise", [{"key": "scim"}], "enterprise"),
            ("sso_enforcement_flags_enterprise", [{"key": "sso_enforcement"}], "enterprise"),
            ("role_based_access_flags_enterprise", [{"key": "role_based_access"}], "enterprise"),
            ("malformed_entries_ignored", [None, {}, {"key": None}], "free"),
        ]
    )
    def test_get_plan_tier(self, _name, available_product_features, expected_tier):
        self.organization.available_product_features = available_product_features
        self.organization.save()
        self.assertEqual(self.organization.get_plan_tier(), expected_tier)

    def test_session_age_caching(self):
        # Test caching when session_cookie_age is set
        self.organization.session_cookie_age = 3600
        self.organization.save()
        self.assertEqual(cache.get(f"org_session_age:{self.organization.id}"), 3600)

        # Test cache deletion when session_cookie_age is set to None
        self.organization.session_cookie_age = None
        self.organization.save()
        self.assertIsNone(cache.get(f"org_session_age:{self.organization.id}"))

        # Test cache update when session_cookie_age changes
        self.organization.session_cookie_age = 7200
        self.organization.save()
        self.assertEqual(cache.get(f"org_session_age:{self.organization.id}"), 7200)

    def test_access_cache_reuses_organization_and_membership_details(self):
        with self.settings(ORGANIZATION_ACCESS_CACHE_ENABLED=True):
            with self.assertNumQueries(1):
                membership = get_cached_organization_membership(self.organization.id, self.user)
            assert membership is not None
            assert membership.organization == self.organization
            assert membership.user == self.user

            with self.assertNumQueries(1):
                assert get_cached_organization_memberships(self.user)[0].organization == self.organization

            with self.assertNumQueries(0):
                assert get_cached_organization(self.organization.id) == self.organization
                assert get_cached_organization_membership(self.organization.id, self.user) == membership
                assert get_cached_organization_memberships(self.user)[0] == membership

    @parameterized.expand(
        [
            ("memberships_one_organization_cold", 1, False, False, 4),
            ("memberships_many_organizations_cold", 5, False, False, 4),
            ("memberships_one_organization_warm", 1, True, False, 4),
            ("memberships_many_organizations_warm", 5, True, False, 4),
            ("membership_cold", 1, False, True, 1),
            ("membership_warm", 1, True, True, 1),
        ]
    )
    def test_access_cache_reads_in_constant_round_trips(self, _name, organization_count, warm, single, round_trips):
        organizations = [self.organization]
        for index in range(organization_count - 1):
            organization = Organization.objects.create(name=f"Extra organization {index}")
            OrganizationMembership.objects.create(organization=organization, user=self.user)
            organizations.append(organization)

        def lookup() -> list[OrganizationMembership]:
            if not single:
                return get_cached_organization_memberships(self.user)
            membership = get_cached_organization_membership(self.organization.id, self.user)
            return [] if membership is None else [membership]

        with self.settings(ORGANIZATION_ACCESS_CACHE_ENABLED=True):
            if warm:
                lookup()

            with count_organization_access_cache_round_trips() as cache_round_trips:
                memberships = lookup()

            assert cache_round_trips() == round_trips
            expected = {self.organization} if single else set(organizations)
            assert {membership.organization for membership in memberships} == expected

    def test_access_cache_invalidation_reaches_values_cached_by_another_django_release(self):
        with self.settings(ORGANIZATION_ACCESS_CACHE_ENABLED=True):
            with patch("posthog.organization_caching._PICKLE_NAMESPACE", "django5.2"):
                assert get_cached_organization_membership(self.organization.id, self.user) is not None

            with patch("posthog.organization_caching._PICKLE_NAMESPACE", "django6.1"):
                with self.assertNumQueries(1):
                    membership = get_cached_organization_membership(self.organization.id, self.user)
                assert membership is not None
                membership.level = OrganizationMembership.Level.ADMIN
                with self.captureOnCommitCallbacks(execute=True):
                    membership.save()

            with patch("posthog.organization_caching._PICKLE_NAMESPACE", "django5.2"):
                cached = get_cached_organization_membership(self.organization.id, self.user)
            assert cached is not None
            assert cached.level == OrganizationMembership.Level.ADMIN

    def test_access_cache_is_invalidated_when_organization_or_membership_changes(self):
        with self.settings(ORGANIZATION_ACCESS_CACHE_ENABLED=True):
            membership = get_cached_organization_membership(self.organization.id, self.user)
            assert membership is not None
            get_cached_organization_memberships(self.user)

            membership.level = OrganizationMembership.Level.ADMIN
            with self.captureOnCommitCallbacks(execute=True):
                membership.save()
            updated_membership = get_cached_organization_membership(self.organization.id, self.user)
            assert updated_membership is not None
            assert updated_membership.level == OrganizationMembership.Level.ADMIN
            assert get_cached_organization_memberships(self.user)[0].level == OrganizationMembership.Level.ADMIN

            self.organization.name = "Updated organization"
            self.organization.save()
            updated_organization = get_cached_organization(self.organization.id)
            assert updated_organization is not None
            assert updated_organization.name == "Updated organization"

            with self.captureOnCommitCallbacks(execute=True):
                membership.delete()
            assert get_cached_organization_membership(self.organization.id, self.user) is None
            assert get_cached_organization_memberships(self.user) == []

    def test_access_cache_is_invalidated_when_membership_is_created(self):
        with self.settings(ORGANIZATION_ACCESS_CACHE_ENABLED=True):
            new_user = User.objects.create_user(
                email="cache-membership@example.com", password="password", first_name="Cache"
            )

            # Cache both the missing individual membership and the user's empty membership list.
            assert get_cached_organization_membership(self.organization.id, new_user) is None
            assert get_cached_organization_memberships(new_user) == []

            with self.captureOnCommitCallbacks(execute=True):
                OrganizationMembership.objects.create(organization=self.organization, user=new_user)

            membership = get_cached_organization_membership(self.organization.id, new_user)
            assert membership is not None
            assert membership.user_id == new_user.id
            assert [item.id for item in get_cached_organization_memberships(new_user)] == [membership.id]

    @parameterized.expand(
        [
            ("valid_period", {"period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"]}, True),
            (
                "valid_period_with_other_data",
                {"period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"], "events": {"usage": 1000}},
                True,
            ),
            ("no_usage", None, False),
            ("empty_usage", {}, False),
            ("no_period_key", {"events": {"usage": 1000}}, False),
            ("period_none", {"period": None}, False),
            ("period_empty_list", {"period": []}, False),
            ("period_one_element", {"period": ["2024-01-01T00:00:00Z"]}, False),
            ("period_invalid_date_format", {"period": ["invalid", "2024-02-01T00:00:00Z"]}, False),
            ("period_non_iso_format", {"period": ["01/01/2024", "02/01/2024"]}, False),
        ]
    )
    def test_current_billing_period(self, name, usage_data, should_return_period):
        self.organization.usage = usage_data
        self.organization.save()

        result = self.organization.current_billing_period

        if should_return_period:
            self.assertIsNotNone(result)
            assert result is not None  # Type narrowing for mypy
            self.assertIsInstance(result, BillingPeriod)
            self.assertIsInstance(result.start, datetime)
            self.assertIsInstance(result.end, datetime)
            self.assertLess(result.start, result.end)
        else:
            self.assertIsNone(result)

    @patch("ee.billing.quota_limiting.add_limited_team_tokens")
    def test_limit_product_until_end_of_billing_cycle_success(self, mock_add_limited):
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000},
        }
        self.organization.save()

        expected_timestamp = int(datetime(2024, 2, 1, 0, 0, 0).timestamp())

        self.organization.limit_product_until_end_of_billing_cycle(QuotaResource.EVENTS)

        # Verify add_limited_team_tokens was called correctly
        mock_add_limited.assert_called_once()
        call_args = mock_add_limited.call_args
        self.assertEqual(call_args[0][0], QuotaResource.EVENTS)
        team_tokens = call_args[0][1]
        self.assertIsInstance(team_tokens, dict)
        self.assertEqual(team_tokens[self.team.api_token], expected_timestamp)

        # Verify usage field was updated with quota_limited_until
        self.organization.refresh_from_db()
        self.assertIsNotNone(self.organization.usage["events"]["quota_limited_until"])
        self.assertEqual(self.organization.usage["events"]["quota_limited_until"], expected_timestamp)
        # quota_limiting_suspended_until is set to None, which deletes the key
        self.assertNotIn("quota_limiting_suspended_until", self.organization.usage["events"])

    @patch("ee.billing.quota_limiting.add_limited_team_tokens")
    def test_limit_product_until_end_of_billing_cycle_multiple_teams(self, mock_add_limited):
        second_team = self.organization.teams.create(name="Second Team", api_token="second_token")

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "recordings": {"usage": 500, "limit": 1000},
        }
        self.organization.save()

        expected_timestamp = int(datetime(2024, 2, 1, 0, 0, 0).timestamp())

        self.organization.limit_product_until_end_of_billing_cycle(QuotaResource.RECORDINGS)

        mock_add_limited.assert_called_once()
        team_tokens = mock_add_limited.call_args[0][1]
        self.assertEqual(len(team_tokens), 2)
        self.assertIn(self.team.api_token, team_tokens)
        self.assertIn(second_team.api_token, team_tokens)

        # Verify usage field was updated
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.usage["recordings"]["quota_limited_until"], expected_timestamp)
        # quota_limiting_suspended_until is set to None, which deletes the key
        self.assertNotIn("quota_limiting_suspended_until", self.organization.usage["recordings"])

    @patch("ee.billing.quota_limiting.add_limited_team_tokens")
    def test_limit_product_until_end_of_billing_cycle_creates_resource_usage_if_missing(self, mock_add_limited):
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 100, "limit": 200},
        }
        self.organization.save()

        self.organization.limit_product_until_end_of_billing_cycle(QuotaResource.RECORDINGS)

        mock_add_limited.assert_called_once()

        # Note: update_organization_usage_fields requires the resource to exist in usage
        # If it doesn't exist, it logs an error but doesn't fail
        # This test documents this behavior
        self.organization.refresh_from_db()

    @parameterized.expand(
        [
            ("no_usage", None),
            ("empty_usage", {}),
            ("no_period", {"events": {"usage": 1000}}),
            ("invalid_period", {"period": ["invalid"]}),
        ]
    )
    def test_limit_product_until_end_of_billing_cycle_no_billing_period(self, name, usage_data):
        self.organization.usage = usage_data
        self.organization.save()

        with self.assertRaises(RuntimeError) as context:
            self.organization.limit_product_until_end_of_billing_cycle(QuotaResource.EVENTS)

        self.assertIn("Cannot limit without having a billing period", str(context.exception))

    @patch("ee.billing.quota_limiting.remove_limited_team_tokens")
    def test_unlimit_product_success(self, mock_remove_limited):
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000, "quota_limited_until": 1234567890},
        }
        self.organization.save()

        self.organization.unlimit_product(QuotaResource.EVENTS)

        # Verify remove_limited_team_tokens was called correctly
        mock_remove_limited.assert_called_once()
        call_args = mock_remove_limited.call_args
        self.assertEqual(call_args[0][0], QuotaResource.EVENTS)
        team_tokens = call_args[0][1]
        self.assertIsInstance(team_tokens, list)
        self.assertIn(self.team.api_token, team_tokens)

        # Verify usage field was updated - quota_limited_until should be removed
        self.organization.refresh_from_db()
        self.assertNotIn("quota_limited_until", self.organization.usage["events"])
        self.assertNotIn("quota_limiting_suspended_until", self.organization.usage["events"])

    @patch("ee.billing.quota_limiting.remove_limited_team_tokens")
    def test_unlimit_product_multiple_teams(self, mock_remove_limited):
        second_team = self.organization.teams.create(name="Second Team", api_token="second_token")

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "recordings": {
                "usage": 500,
                "limit": 1000,
                "quota_limited_until": 1234567890,
                "quota_limiting_suspended_until": 1234567900,
            },
        }
        self.organization.save()

        self.organization.unlimit_product(QuotaResource.RECORDINGS)

        mock_remove_limited.assert_called_once()
        team_tokens = mock_remove_limited.call_args[0][1]
        self.assertEqual(len(team_tokens), 2)
        self.assertIn(self.team.api_token, team_tokens)
        self.assertIn(second_team.api_token, team_tokens)

        # Verify both limiting fields were removed
        self.organization.refresh_from_db()
        self.assertNotIn("quota_limited_until", self.organization.usage["recordings"])
        self.assertNotIn("quota_limiting_suspended_until", self.organization.usage["recordings"])

    @patch("ee.billing.quota_limiting.remove_limited_team_tokens")
    def test_unlimit_product_no_usage_data(self, mock_remove_limited):
        self.organization.usage = None
        self.organization.save()

        self.organization.unlimit_product(QuotaResource.EVENTS)

        # Should still remove from cache even if no usage data
        mock_remove_limited.assert_called_once()
        team_tokens = mock_remove_limited.call_args[0][1]
        self.assertIn(self.team.api_token, team_tokens)

    @patch("ee.billing.quota_limiting.remove_limited_team_tokens")
    def test_unlimit_product_resource_not_in_usage(self, mock_remove_limited):
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000},
        }
        self.organization.save()

        self.organization.unlimit_product(QuotaResource.RECORDINGS)

        mock_remove_limited.assert_called_once()
        team_tokens = mock_remove_limited.call_args[0][1]
        self.assertIn(self.team.api_token, team_tokens)

    @parameterized.expand(
        [
            ("limit_recordings_dispatches", "limit", QuotaResource.RECORDINGS, True),
            ("limit_events_no_dispatch", "limit", QuotaResource.EVENTS, False),
            ("unlimit_recordings_dispatches", "unlimit", QuotaResource.RECORDINGS, True),
            ("unlimit_events_no_dispatch", "unlimit", QuotaResource.EVENTS, False),
        ]
    )
    @patch("posthog.tasks.remote_config.update_team_remote_config")
    @patch("ee.billing.quota_limiting.remove_limited_team_tokens")
    @patch("ee.billing.quota_limiting.add_limited_team_tokens")
    def test_admin_hook_dispatches_recordings_remote_config_sync(
        self,
        _name,
        action,
        resource,
        expect_dispatch,
        mock_add_limited,
        mock_remove_limited,
        mock_update_remote_config,
    ):
        second_team = self.organization.teams.create(name="Second Team", api_token="second_token")
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            # Carries `quota_limited_until` so `unlimit_product` exercises its usage-field write path.
            # Harmless for `limit_product_until_end_of_billing_cycle`, which overwrites it.
            resource.value: {"usage": 500, "limit": 1000, "quota_limited_until": 1234567890},
        }
        self.organization.save()

        if action == "limit":
            self.organization.limit_product_until_end_of_billing_cycle(resource)
        else:
            self.organization.unlimit_product(resource)

        if expect_dispatch:
            dispatched_team_ids = {
                call.kwargs["args"][0] for call in mock_update_remote_config.apply_async.call_args_list
            }
            self.assertEqual(dispatched_team_ids, {self.team.id, second_team.id})
            for call in mock_update_remote_config.apply_async.call_args_list:
                self.assertEqual(call.kwargs.get("countdown"), 35)
                self.assertEqual(call.kwargs.get("kwargs"), {"bypass_recordings_quota_cache": True})
        else:
            mock_update_remote_config.apply_async.assert_not_called()

    @patch("ee.billing.quota_limiting.get_client")
    def test_get_limited_products_no_teams(self, mock_get_client):
        self.organization.teams.all().delete()
        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000, "quota_limited_until": 1234567890},
        }
        self.organization.save()

        result = self.organization.get_limited_products()

        mock_get_client.assert_not_called()
        for _, data in result.items():
            self.assertFalse(data["is_limited_in_redis"])
            self.assertEqual(data["limited_teams"], [])
            self.assertIsNone(data["redis_quota_limited_until"])

    def test_is_active_change_projects_gateway_quota_when_flags_sync_fails(self):
        with (
            self.settings(AI_GATEWAY_REDIS_URL="redis://ai-gateway-org-active-test/"),
            patch("ee.billing.quota_limiting.sync_deactivated_org_flags_limit", side_effect=Exception("boom")),
            patch("posthog.tasks.team_llm_gateway_quota.project_org_llm_gateway_quota_task.delay") as project,
        ):
            with suppress(Exception), self.captureOnCommitCallbacks(execute=True):
                self.organization.is_active = False
                self.organization.save()

        project.assert_called_once_with(str(self.organization.pk))

    @patch("ee.billing.quota_limiting.get_client")
    def test_get_limited_products_no_limits(self, mock_get_client):
        mock_redis = mock_get_client.return_value
        mock_pipe = mock_redis.pipeline.return_value
        mock_pipe.execute.return_value = [None] * 10

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000},
        }
        self.organization.save()

        result = self.organization.get_limited_products()

        self.assertIn("events", result)
        self.assertFalse(result["events"]["is_limited_in_redis"])
        self.assertEqual(result["events"]["limited_teams"], [])
        self.assertIsNone(result["events"]["redis_quota_limited_until"])
        self.assertIsNone(result["events"]["usage_quota_limited_until"])

    @patch("ee.billing.quota_limiting.get_client")
    def test_get_limited_products_with_redis_limits(self, mock_get_client):
        from ee.billing.quota_limiting import QuotaResource

        future_timestamp = (timezone.now() + timedelta(days=1)).timestamp()

        mock_redis = mock_get_client.return_value
        mock_pipe = mock_redis.pipeline.return_value

        scores: list[float | None] = []
        for resource in QuotaResource:
            if resource == QuotaResource.EVENTS:
                scores.append(future_timestamp)
            else:
                scores.append(None)

        mock_pipe.execute.return_value = scores

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000, "quota_limited_until": 1234567890},
        }
        self.organization.save()

        result = self.organization.get_limited_products()

        self.assertTrue(result["events"]["is_limited_in_redis"])
        self.assertEqual(result["events"]["limited_teams"], [self.team.api_token])
        self.assertEqual(result["events"]["redis_quota_limited_until"], int(future_timestamp))
        self.assertEqual(result["events"]["usage_quota_limited_until"], 1234567890)

    @patch("ee.billing.quota_limiting.get_client")
    def test_get_limited_products_redis_vs_usage_mismatch(self, mock_get_client):
        from ee.billing.quota_limiting import QuotaResource

        future_timestamp = (timezone.now() + timedelta(days=1)).timestamp()

        mock_redis = mock_get_client.return_value
        mock_pipe = mock_redis.pipeline.return_value

        scores: list[float | None] = []
        for resource in QuotaResource:
            if resource == QuotaResource.EVENTS:
                scores.append(future_timestamp)
            else:
                scores.append(None)

        mock_pipe.execute.return_value = scores

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000},
        }
        self.organization.save()

        result = self.organization.get_limited_products()

        self.assertTrue(result["events"]["is_limited_in_redis"])
        self.assertIsNone(result["events"]["usage_quota_limited_until"])

    @patch("ee.billing.quota_limiting.get_client")
    def test_get_limited_products_multiple_teams(self, mock_get_client):
        from ee.billing.quota_limiting import QuotaResource

        second_team = self.organization.teams.create(name="Second Team", api_token="second_token")

        future_timestamp_1 = (timezone.now() + timedelta(days=1)).timestamp()
        future_timestamp_2 = (timezone.now() + timedelta(days=2)).timestamp()

        mock_redis = mock_get_client.return_value
        mock_pipe = mock_redis.pipeline.return_value

        scores: list[float | None] = []
        for resource in QuotaResource:
            if resource == QuotaResource.EVENTS:
                scores.append(future_timestamp_1)
                scores.append(future_timestamp_2)
            else:
                scores.append(None)
                scores.append(None)

        mock_pipe.execute.return_value = scores

        self.organization.usage = {
            "period": ["2024-01-01T00:00:00Z", "2024-02-01T00:00:00Z"],
            "events": {"usage": 1000, "limit": 2000, "quota_limited_until": 1234567890},
        }
        self.organization.save()

        result = self.organization.get_limited_products()

        self.assertTrue(result["events"]["is_limited_in_redis"])
        self.assertEqual(len(result["events"]["limited_teams"]), 2)
        self.assertIn(self.team.api_token, result["events"]["limited_teams"])
        self.assertIn(second_team.api_token, result["events"]["limited_teams"])
        self.assertEqual(
            result["events"]["redis_quota_limited_until"], int(max(future_timestamp_1, future_timestamp_2))
        )


class TestOrganizationMembership(BaseTest):
    @patch("posthoganalytics.capture")
    def test_event_sent_when_membership_level_changed(
        self,
        mock_capture,
    ):
        user = self._create_user("user1")
        organization = Organization.objects.create(name="Test Org")
        membership = OrganizationMembership.objects.create(user=user, organization=organization, level=1)
        mock_capture.assert_not_called()
        # change the level
        membership.level = 15
        membership.save()
        # check that the event was sent
        mock_capture.assert_called_once_with(
            event="membership level changed",
            distinct_id=user.distinct_id,
            properties={
                "new_level": 15,
                "previous_level": 1,
                "$set": mock.ANY,
                "$update_person_last_seen_at": False,
            },
            groups=mock.ANY,
        )


class TestExclusiveMembership(BaseTest):
    def setUp(self):
        super().setUp()
        self.other_organization = Organization.objects.create(name="Other org")

    def _restrict(self, organization: Organization, *, entitled: bool = True) -> None:
        # Writes through the queryset, so the in-memory instance stays stale like one loaded before the change.
        Organization.objects.filter(pk=organization.pk).update(
            enforce_exclusive_membership=True,
            available_product_features=(
                [{"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}] if entitled else []
            ),
        )

    @parameterized.expand(
        [
            ("neither_restricted", False, False, True, True, None),
            ("target_restricted", True, False, True, True, ExclusiveMembershipReason.TARGET_RESTRICTED),
            ("current_restricted", False, True, True, True, ExclusiveMembershipReason.MEMBER_OF_RESTRICTED),
            ("current_restricted_but_deactivated", False, True, True, False, None),
            ("restricted_without_entitlement", True, True, False, True, None),
        ]
    )
    def test_join_rule(self, _name, restrict_target, restrict_current, entitled, current_active, expected_reason):
        if restrict_target:
            self._restrict(self.other_organization, entitled=entitled)
        if restrict_current:
            self._restrict(self.organization, entitled=entitled)
        Organization.objects.filter(pk=self.organization.pk).update(is_active=current_active)

        if expected_reason is None:
            self.user.join(organization=self.other_organization)
            self.assertTrue(self.user.organizations.filter(pk=self.other_organization.pk).exists())
            return

        with self.assertRaises(ExclusiveMembershipError) as context:
            self.user.join(organization=self.other_organization)
        restricted = self.other_organization if restrict_target else self.organization
        self.assertEqual(context.exception.reason, expected_reason)
        self.assertEqual(context.exception.organization_name, restricted.name)
        self.assertFalse(self.user.organizations.filter(pk=self.other_organization.pk).exists())

    def test_saving_a_deleted_membership_does_not_recreate_it(self):
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        OrganizationMembership.objects.filter(pk=membership.pk).delete()
        membership.level = OrganizationMembership.Level.ADMIN

        with self.assertRaises(DatabaseError), transaction.atomic():
            membership.save()

        self.assertFalse(OrganizationMembership.objects.filter(pk=membership.pk).exists())

    def test_first_membership_in_restricted_organization_is_allowed(self):
        self._restrict(self.other_organization)
        newcomer = User.objects.create(email="newcomer@example.com")

        newcomer.join(organization=self.other_organization)

        self.assertTrue(newcomer.organizations.filter(pk=self.other_organization.pk).exists())

    def test_member_of_restricted_organization_cannot_create_organization(self):
        self._restrict(self.organization)
        organization_count = Organization.objects.count()

        with self.assertRaises(ExclusiveMembershipError):
            Organization.objects.bootstrap(self.user, name="Escape hatch")

        self.assertEqual(Organization.objects.count(), organization_count)

    def test_existing_memberships_keep_working_after_enabling(self):
        membership = OrganizationMembership.objects.create(user=self.user, organization=self.other_organization)
        self._restrict(self.organization)

        membership.level = OrganizationMembership.Level.ADMIN
        membership.save()

        membership.refresh_from_db()
        self.assertEqual(membership.level, OrganizationMembership.Level.ADMIN)


def another_connection_waits_on_this_one() -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        )
        return cursor.fetchone()[0]


class TestExclusiveMembershipConcurrentJoins(NonAtomicBaseTest):
    def test_join_that_overlaps_another_join_sees_it_once_committed(self):
        restricted = Organization.objects.create(name="Restricted org")
        Organization.objects.filter(pk=restricted.pk).update(
            enforce_exclusive_membership=True,
            available_product_features=[{"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}],
        )
        unrestricted = Organization.objects.create(name="Open org")
        newcomer = User.objects.create(email="newcomer@example.com")
        errors: list[BaseException] = []

        def join_restricted() -> None:
            try:
                User.objects.get(pk=newcomer.pk).join(organization=Organization.objects.get(pk=restricted.pk))
            except BaseException as error:
                errors.append(error)
            finally:
                connection.close()

        concurrent_join = threading.Thread(target=join_restricted)
        with transaction.atomic():
            newcomer.join(organization=unrestricted)
            concurrent_join.start()
            wait_until(
                lambda: not concurrent_join.is_alive() or another_connection_waits_on_this_one(),
                timeout=10,
                message="the concurrent join neither finished nor waited on this one",
            )
        concurrent_join.join(timeout=10)

        assert not concurrent_join.is_alive()
        assert [type(error) for error in errors] == [ExclusiveMembershipError]
        assert list(newcomer.organizations.values_list("name", flat=True)) == ["Open org"]
