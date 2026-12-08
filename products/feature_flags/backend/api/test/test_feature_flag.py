import copy
import json
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, cast

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    FuzzyInt,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
    snapshot_postgres_queries_context,
)
from unittest.mock import ANY, MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.db.models import JSONField, Value
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now

import grpc
import requests
import posthoganalytics
from celery.exceptions import SoftTimeLimitExceeded
from parameterized import parameterized
from prometheus_client import REGISTRY
from psycopg.errors import DeadlockDetected
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from posthog.hogql.database.database import Database

from posthog import redis
from posthog.api.cohort import (
    BATCH_FLAG_EVALUATION_PAGE_ATTEMPTS,
    PersonFlagEvaluationError,
    get_cohort_actors_for_feature_flag,
)
from posthog.api.services.flags_service import FlagVersionConflictError, PropertyMatchingVersionConflictError
from posthog.api.tagged_item import replace_tags_on_object
from posthog.api.utils import ServiceRequest
from posthog.constants import AvailableFeature
from posthog.models import TaggedItem, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.group.util import create_group, raw_create_group_ch
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.signals import mute_selected_signals
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.test.db_context_capturing import capture_db_queries
from posthog.test.persons import (
    create_group as create_test_group,
    create_group_type_mapping,
    create_person,
)
from posthog.test.project_access import enable_access_control
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.facade.testing import (
    add_role_member,
    create_access_control,
    create_property_access_control,
    create_role,
)
from products.access_control.backend.models.access_control import AccessControl
from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.cohorts.backend.models.util import CohortErrorCode, get_friendly_error_message
from products.dashboards.backend.models.dashboard import Dashboard
from products.early_access_features.backend.models import EarlyAccessFeature
from products.event_definitions.backend.models import PropertyDefinition
from products.experiments.backend.facade.api import experiment_flag_ids
from products.experiments.backend.facade.testing import create_experiment, update_experiment
from products.feature_flags.backend.api.feature_flag import (
    APPROVED_FLAG_CHANGE_REPLAY,
    FLAG_FILTERS_VIOLATION_COUNTER,
    FLAG_FILTERS_WRITE_COUNTER,
    V2_CONDITIONS_UNAVAILABLE_REASON,
    FeatureFlagSerializer,
    FeatureFlagStatusResponseSerializer,
    FeatureFlagViewSet,
    _flag_write_source,
    flag_edit_conflict_message,
    parse_created_by_ids,
)
from products.feature_flags.backend.api.test.feature_flag_write_test_helpers import (
    SALARY,
    SALARY_CONDITION,
    TURN_ON_MODES,
    restrict_properties,
    turn_flag_on,
)
from products.feature_flags.backend.blast_radius_flag_deps import MAX_DEPENDENCY_DEPTH
from products.feature_flags.backend.encrypted_flag_payloads import (
    REDACTED_PAYLOAD_VALUE,
    flag_payload_codec,
    get_decrypted_flag_payload,
)
from products.feature_flags.backend.facade.api import create_flag, update_flag
from products.feature_flags.backend.flag_description import describe_flag
from products.feature_flags.backend.flag_status import FeatureFlagStatus
from products.feature_flags.backend.models.feature_flag import FeatureFlag, FeatureFlagDashboards
from products.feature_flags.backend.models.team_feature_flags_config import TeamFeatureFlagsConfig
from products.feature_flags.backend.person_sampling import SPILL_GROUP_BY_AFTER_BYTES
from products.feature_flags.backend.realtime_targeting import REALTIME_COHORT_FLAG_TARGETING_FLAG
from products.feature_flags.backend.test.replay_gate_fixtures import set_linked_flag, set_trigger_groups, trigger_groups
from products.feature_flags.backend.test.usage_dashboard_fixtures import create_usage_dashboard
from products.feature_flags.backend.user_blast_radius import get_user_blast_radius, get_user_blast_radius_persons
from products.product_analytics.backend.facade.models import Insight
from products.product_tours.backend.models import ProductTour
from products.surveys.backend.models import Survey


def _make_feature_flag_psak(
    team: Team, label: str = "psak", scopes: list[str] | None = None
) -> tuple[str, ProjectSecretAPIKey]:
    # Token must match _SECRET_API_KEY_RE = r"^phs_[a-zA-Z0-9]+$", so only alphanumerics after phs_.
    suffix = "".join(c for c in label if c.isalnum())
    token = "phs_" + ("b" * 35) + suffix
    psak = ProjectSecretAPIKey.objects.create(
        team=team,
        label=label,
        mask_value=f"phs_...{suffix[:4]}",
        secure_value=hash_key_value(token),
        scopes=["feature_flag:read"] if scopes is None else scopes,
    )
    return token, psak


class TestFeatureFlag(APIBaseTest, ClickhouseTestMixin):
    feature_flag: FeatureFlag = None  # type: ignore

    maxDiff = None

    def setUp(self):
        cache.clear()

        # delete all keys in redis
        r = redis.get_client()
        for key in r.scan_iter("*"):
            r.delete(key)

        # Temporary: keep the remote_config Rust shadow (phase 2) inert so endpoint tests never make
        # a real outbound call. Delete with remote_config_shadow.py at the phase-3 cutover.
        shadow_patcher = patch("products.feature_flags.backend.api.feature_flag.shadow_compare_remote_config")
        shadow_patcher.start()
        self.addCleanup(shadow_patcher.stop)

        return super().setUp()

    @staticmethod
    def _insight_query_value(insight: Any) -> Any:
        query = cast(dict[str, Any], insight.query)
        return query["source"]["properties"]["values"][0]["values"][0]["value"]

    def _generate_usage_dashboard(self, flag_id: int) -> None:
        create_usage_dashboard(FeatureFlag.objects.get(id=flag_id), self.user)

    def test_cant_create_flag_with_duplicate_key(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        count = FeatureFlag.objects.count()
        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {"name": "Beta feature", "key": "red_button"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "unique",
                "detail": "There is already a feature flag with this key.",
                "attr": "key",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    def test_create_flag_translates_concurrent_duplicate_key_integrity_error(self):
        # Simulates a concurrent create racing past the unlocked validate_key pre-check:
        # the "unique key for team" DB constraint is the last line of defense, and must
        # surface as the same clean 400 the pre-check gives a sequential duplicate, not a
        # raw 500.
        with patch(
            "products.feature_flags.backend.api.feature_flag.FeatureFlag.objects.create",
            side_effect=IntegrityError('duplicate key value violates unique constraint "unique key for team"'),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {"name": "Beta feature", "key": "red_button"},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "unique",
                "detail": "There is already a feature flag with this key.",
                "attr": "key",
            },
        )

    @parameterized.expand(
        [
            ("foo?bar=baz",),
            ("foo/bar",),
            ("foo\\bar",),
            ("foo.bar",),
            ("foo bar",),
        ]
    )
    def test_cant_create_flag_with_key_with_invalid_characters(self, key):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        count = FeatureFlag.objects.count()
        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {"name": "Beta feature", "key": key},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_key",
                "detail": "Only letters, numbers, hyphens (-) & underscores (_) are allowed.",
                "attr": "key",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    def test_cant_create_flag_with_key_too_long(self):
        key = "a" * 400 + "b"
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        count = FeatureFlag.objects.count()
        # Make sure the endpoint works with and without the trailing slash
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {"name": "Beta feature", "key": key},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "max_length",
                "detail": "Ensure this field has no more than 400 characters.",
                "attr": "key",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    def test_cant_create_flag_with_invalid_filters(self):
        count = FeatureFlag.objects.count()

        string_only_operators = ["icontains", "regex", "not_icontains", "not_regex"]
        numeric_operators = ["lt", "gt", "lte", "gte"]

        for operator in string_only_operators + numeric_operators:
            expected_kinds = "a string or number" if operator in numeric_operators else "a string"
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "name": "Beta feature",
                    "key": "beta-x",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": ["@posthog.com"],
                                        "operator": operator,
                                    }
                                ],
                            }
                        ]
                    },
                },
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "cross_field.operator_requires_string_value",
                    "detail": f"groups[0].properties[0].value: Operator {operator} requires {expected_kinds} value.",
                    "attr": "filters",
                },
            )

        self.assertEqual(FeatureFlag.objects.count(), count)

        # Test that a string value is still acceptable
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-x",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": '["@posthog.com"]',  # fine as long as a string
                                    "operator": "not_regex",
                                }
                            ],
                        }
                    ]
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand(
        [
            ("in",),
            ("not_in",),
        ]
    )
    def test_cant_create_flag_with_in_operator_for_person_properties(self, operator: str) -> None:
        count = FeatureFlag.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": f"beta-person-{operator}",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": ["user1@example.com", "user2@example.com"],
                                    "operator": operator,
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "cross_field.in_not_in_requires_cohort",
                "detail": f"groups[0].properties[0].operator: Operator {operator} is only supported on cohort properties.",
                "attr": "filters",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    @parameterized.expand(
        [
            ("contains",),
            ("not_contains",),
            ("ICONTAINS",),
            ("foo",),
        ]
    )
    def test_cant_create_flag_with_unknown_operator(self, operator: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-unknown-op",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "@posthog.com",
                                    "operator": operator,
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "structural.groups[].properties[].operator.invalid_choice",
                "detail": f'groups[0].properties[0].operator: "{operator}" is not a valid choice.',
                "attr": "filters",
            },
        )

    @parameterized.expand(
        [
            ("exact",),
            ("icontains",),
            ("regex",),
            ("is_set",),
            ("is_date_before",),
            ("is_date_exact",),
            ("semver_gt",),
        ]
    )
    def test_can_create_flag_with_valid_operator(self, operator: str) -> None:
        value = (
            ""
            if operator == "is_set"
            else "2025-01-01"
            if "date" in operator
            else "1.2.3"
            if "semver" in operator
            else "test"
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": f"Flag with {operator}",
                "key": f"flag-valid-op-{operator}",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": value,
                                    "operator": operator,
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_can_create_flag_with_flag_evaluates_to_operator(self) -> None:
        base_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="base-flag",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Dependent flag",
                "key": "dependent-flag",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": str(base_flag.id),
                                    "type": "flag",
                                    "value": "true",
                                    "operator": "flag_evaluates_to",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_flag_dependency_numeric_key_is_coerced_to_string(self) -> None:
        # A numeric dependency key persisted as a raw JSON number fails deserialization
        # in the Rust flags service (key is typed as String), taking down flag evaluation
        # for the whole project. Ensure it's stored as a string regardless of input type.
        base_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="base-flag",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Dependent flag",
                "key": "dependent-flag",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": base_flag.id,  # numeric, as stored by some migrations
                                    "type": "flag",
                                    "value": "true",
                                    "operator": "flag_evaluates_to",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        stored_key = response.json()["filters"]["groups"][0]["properties"][0]["key"]
        self.assertEqual(stored_key, str(base_flag.id))

    @parameterized.expand(
        [
            ("in",),
            ("not_in",),
        ]
    )
    def test_can_create_flag_with_in_operator_for_cohort_properties(self, operator: str) -> None:
        cohort = Cohort.objects.create(team=self.team, name="test cohort", created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": f"Cohort feature {operator}",
                "key": f"cohort-feature-{operator}",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "id",
                                    "type": "cohort",
                                    "value": cohort.pk,
                                    "operator": operator,
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["key"], f"cohort-feature-{operator}")

    def test_cant_create_flag_with_unsupported_operator_for_cohort_properties(self) -> None:
        cohort = Cohort.objects.create(team=self.team, name="test cohort", created_by=self.user)
        count = FeatureFlag.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Cohort feature exact",
                "key": "cohort-feature-exact",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "id",
                                    "type": "cohort",
                                    "value": cohort.pk,
                                    "operator": "exact",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "cross_field.cohort_requires_in_or_not_in",
                "detail": "groups[0].properties[0].operator: Cohort properties must use the 'in' or 'not_in' operator, not 'exact'.",
                "attr": "filters",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    def test_saving_flag_strips_legacy_holdout_groups(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="holdout-cleanup-test",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "holdout_groups": [{"properties": [], "rollout_percentage": 10, "variant": "holdout-1"}],
                "holdout": {"id": 1, "exclusion_percentage": 10},
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.pk}",
            {"name": "Updated"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        flag.refresh_from_db()
        self.assertNotIn("holdout_groups", flag.filters)
        self.assertEqual(flag.filters["holdout"], {"id": 1, "exclusion_percentage": 10})

    def test_saving_flag_strips_legacy_super_groups(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="sg-cleanup",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "super_groups": [{"properties": [], "rollout_percentage": 100}],
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.pk}",
            {"name": "Updated"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        flag.refresh_from_db()
        self.assertNotIn("super_groups", flag.filters)

    def test_saving_flag_strips_legacy_holdout_groups_without_holdout_key(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="holdout-cleanup-test-legacy",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "holdout_groups": [{"properties": [], "rollout_percentage": 10, "variant": "holdout-1"}],
            },
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.pk}",
            {"name": "Updated"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        flag.refresh_from_db()
        self.assertNotIn("holdout_groups", flag.filters)

    def test_cant_update_flag_with_duplicate_key(self):
        existing_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        another_feature_flag = FeatureFlag.objects.create(
            team=self.team,
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{another_feature_flag.pk}",
            {"name": "Beta feature", "key": "red_button"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "unique",
                "detail": "There is already a feature flag with this key.",
                "attr": "key",
            },
        )
        another_feature_flag.refresh_from_db()
        self.assertEqual(another_feature_flag.key, "some-feature")

        # Try updating the existing one
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{existing_flag.id}/",
            {"name": "Beta feature 3", "key": "red_button"},
        )
        self.assertEqual(response.status_code, 200)
        existing_flag.refresh_from_db()
        self.assertEqual(existing_flag.name, "Beta feature 3")

    def test_can_update_flag_when_sibling_team_shares_key(self):
        # A project can have another team where the same flag key legitimately exists.
        # Editing a flag without touching its key must not be blocked by that other team's flag.
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        FeatureFlag.objects.create(team=sibling_team, created_by=self.user, key="shared-key")
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="shared-key", name="Original")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"name": "Renamed", "key": "shared-key"},
        )

        self.assertEqual(response.status_code, 200, response.json())
        flag.refresh_from_db()
        self.assertEqual(flag.name, "Renamed")

    def test_update_flag_translates_concurrent_duplicate_key_integrity_error(self):
        # Mirrors test_create_flag_translates_concurrent_duplicate_key_integrity_error, but for
        # the locked update() write: a concurrent rename racing past the unlocked validate_key
        # pre-check must also surface as a clean 400, not a raw 500.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        with patch(
            "products.feature_flags.backend.api.feature_flag.FeatureFlag.save",
            side_effect=IntegrityError('duplicate key value violates unique constraint "unique key for team"'),
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
                {"name": "Beta feature", "key": "green_button"},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "unique",
                "detail": "There is already a feature flag with this key.",
                "attr": "key",
            },
        )

    def test_filters_less_patch_does_not_restore_targeting_changed_since_the_read(self):
        # The legacy-key cleanup seeds `filters` from what the flag stores, on a request that
        # sent none, and the save writes every field. Reading the copy loaded before the row
        # lock therefore puts that copy's targeting back, and neither side of the race bumps a
        # version this request could be checked against.
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="legacy-targeting",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 10}],
                "super_groups": [{"properties": [], "rollout_percentage": 15}],
            },
        )
        landed = {"groups": [{"properties": [], "rollout_percentage": 90}]}
        original = FeatureFlagSerializer._update_filters

        def land_a_targeting_write(serializer, validated_data):
            original(serializer, validated_data)
            FeatureFlag.objects.filter(pk=flag.pk).update(filters={**flag.filters, **landed})

        with patch.object(FeatureFlagSerializer, "_update_filters", land_a_targeting_write):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"name": "renamed"}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.name == "renamed"
        assert flag.filters["groups"] == landed["groups"]

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_group_type_index_feature_flag(self, mock_report_user_action):
        feature_flag = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Beta feature",
                "key": "beta-feature",
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [{"rollout_percentage": 65}],
                },
            },
            format="json",
        ).json()
        # Assert analytics are sent
        instance = FeatureFlag.objects.get(id=feature_flag["id"])
        mock_report_user_action.assert_called_once_with(
            self.user,
            "feature flag created",
            {
                "feature_flag_id": instance.id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": True,
                "condition_rollout_percentages": [65],
                "has_filters": False,
                "filter_count": 0,
                "created_at": instance.created_at,
                "aggregating_by_groups": True,
                "payload_count": 0,
                "creation_context": "feature_flags",
            },
            team=ANY,
            request=ANY,
        )

    @parameterized.expand(
        [
            ("false", False),
            ("true", True),
            ("string", "not_an_int"),
            ("float", 1.5),
        ]
    )
    def test_non_integer_aggregation_group_type_index_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Bad index flag",
                "key": f"bad-index-{_name}",
                "filters": {
                    "aggregation_group_type_index": bad_value,
                    "groups": [{"rollout_percentage": 100}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "aggregation_group_type_index: A valid integer is required.")

    @parameterized.expand(
        [
            ("false", False),
            ("true", True),
            ("int", 42),
        ]
    )
    def test_non_string_group_variant_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Bad variant flag",
                "key": f"bad-variant-{_name}",
                "filters": {
                    "groups": [{"variant": bad_value, "rollout_percentage": 100}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "groups[0].variant: Not a valid string.")

    def test_string_group_variant_preserved(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "String variant flag",
                "key": "string-variant-preserved",
                "filters": {
                    "groups": [{"variant": "control", "rollout_percentage": 100}],
                    "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag = FeatureFlag.objects.get(key="string-variant-preserved", team=self.team)
        self.assertEqual(flag.filters["groups"][0]["variant"], "control")

    @parameterized.expand(
        [
            ("true", True),
            ("false", False),
        ]
    )
    def test_boolean_early_exit_accepted(self, _name, value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": f"Early exit {_name}",
                "key": f"early-exit-{_name}",
                "filters": {
                    "early_exit": value,
                    "groups": [{"rollout_percentage": 100}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag = FeatureFlag.objects.get(key=f"early-exit-{_name}", team=self.team)
        self.assertEqual(flag.filters["early_exit"], value)

    def test_null_early_exit_accepted(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Early exit null",
                "key": "early-exit-null",
                "filters": {
                    "early_exit": None,
                    "groups": [{"rollout_percentage": 100}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand(
        [
            ("int", 1),
            ("string_true", "true"),
            ("string_false", "false"),
            ("float", 1.5),
        ]
    )
    def test_non_boolean_early_exit_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": f"Bad early_exit {_name}",
                "key": f"bad-early-exit-{_name}",
                "filters": {
                    "early_exit": bad_value,
                    "groups": [{"rollout_percentage": 100}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("early_exit: Must be a valid boolean", response.json()["detail"])

    @parameterized.expand(
        [
            ("string_int", "100"),
            ("bool_false", False),
            ("string_nan", "NaN"),
            ("string_inf", "Infinity"),
            ("float_nan", float("nan")),
            ("float_inf", float("inf")),
        ]
    )
    def test_non_numeric_group_rollout_percentage_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Bad rollout flag",
                "key": f"bad-rollout-{_name}",
                "filters": {
                    "groups": [{"rollout_percentage": bad_value}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rollout_percentage", response.json()["detail"])

    @parameterized.expand(
        [
            ("negative_one", -1),
            ("negative_fraction", -0.1),
            ("over_hundred", 101),
            ("two_hundred", 200),
            ("just_over", 100.1),
        ]
    )
    def test_out_of_range_group_rollout_percentage_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Out of range rollout flag",
                "key": f"oor-rollout-{_name}",
                "filters": {
                    "groups": [{"rollout_percentage": bad_value}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("groups[0].rollout_percentage: Ensure this value is", response.json()["detail"])

    @parameterized.expand(
        [
            ("zero", 0, 0),
            ("hundred", 100, 100),
            ("seventy_five", 75, 75),
            ("fifty_point_five", 50.5, 50.5),
        ]
    )
    def test_valid_group_rollout_percentage_preserved(self, _name, value, expected):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Valid rollout",
                "key": f"valid-rollout-{_name}",
                "filters": {
                    "groups": [{"rollout_percentage": value}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag = FeatureFlag.objects.get(key=f"valid-rollout-{_name}", team=self.team)
        self.assertEqual(flag.filters["groups"][0]["rollout_percentage"], expected)

    # Same _validate_rollout_percentage function as group tests; smoke-testing the call site
    @parameterized.expand(
        [
            ("string_int", "50"),
            ("bool_true", True),
            ("null", None),
        ]
    )
    def test_non_numeric_variant_rollout_percentage_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Bad variant rollout",
                "key": f"bad-variant-rollout-{_name}",
                "filters": {
                    "groups": [{"rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": bad_value},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rollout_percentage", response.json()["detail"])

    @parameterized.expand(
        [
            ("false", False),
            ("true", True),
            ("string", "not_an_int"),
            ("float", 1.5),
        ]
    )
    def test_non_integer_property_group_type_index_rejected(self, _name, bad_value):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": "Bad gti flag",
                "key": f"bad-prop-gti-{_name}",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {"key": "email", "type": "person", "value": "test", "group_type_index": bad_value}
                            ],
                        }
                    ],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["detail"], "groups[0].properties[0].group_type_index: A valid integer is required."
        )

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_feature_flag(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Alpha feature",
                "key": "alpha-feature",
                "filters": {"groups": [{"rollout_percentage": 50}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]
        instance = FeatureFlag.objects.get(id=flag_id)
        self.assertEqual(instance.key, "alpha-feature")

        # Assert analytics are sent
        mock_report_user_action.assert_called_once_with(
            self.user,
            "feature flag created",
            {
                "feature_flag_id": instance.id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": True,
                "condition_rollout_percentages": [50],
                "has_filters": False,
                "filter_count": 0,
                "created_at": instance.created_at,
                "aggregating_by_groups": False,
                "payload_count": 0,
                "creation_context": "feature_flags",
            },
            team=ANY,
            request=ANY,
        )

        self.assert_feature_flag_activity(
            flag_id,
            [
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "created",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "alpha-feature",
                        "short_id": None,
                    },
                }
            ],
        )

        self.assertEqual(instance.created_by, self.user)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_minimal_feature_flag(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "omega-feature",
                "filters": {"groups": [{"properties": [], "rollout_percentage": None}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["key"], "omega-feature")
        self.assertEqual(response.json()["name"], "")
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.key, "omega-feature")
        self.assertEqual(instance.name, "")

        # Assert analytics are sent
        mock_report_user_action.assert_called_once_with(
            self.user,
            "feature flag created",
            {
                "feature_flag_id": instance.id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": False,
                "condition_rollout_percentages": [None],
                "has_filters": False,
                "filter_count": 0,
                "created_at": instance.created_at,
                "aggregating_by_groups": False,
                "payload_count": 0,
                "creation_context": "feature_flags",
            },
            team=ANY,
            request=ANY,
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_remote_config_flag_defaults_to_100_percent_rollout(self, mock_report_user_action):
        """Test that remote config flags default to 100% rollout in various scenarios."""
        test_cases = [
            (
                "no filters",
                {"key": "rc-no-filters", "name": "RC No Filters", "is_remote_configuration": True},
            ),
            (
                "explicit 0% rollout",
                {
                    "key": "rc-zero-rollout",
                    "name": "RC Zero Rollout",
                    "is_remote_configuration": True,
                    "filters": {
                        "groups": [{"properties": [], "rollout_percentage": 0, "variant": None}],
                        "payloads": {"true": '{"key": "value"}'},
                    },
                },
            ),
            (
                "None rollout_percentage",
                {
                    "key": "rc-null-rollout",
                    "name": "RC Null Rollout",
                    "is_remote_configuration": True,
                    "filters": {
                        "groups": [{"properties": [], "rollout_percentage": None, "variant": None}],
                        "payloads": {"true": '{"key": "value"}'},
                    },
                },
            ),
            (
                "missing rollout_percentage",
                {
                    "key": "rc-missing-rollout",
                    "name": "RC Missing Rollout",
                    "is_remote_configuration": True,
                    "filters": {
                        "groups": [{"properties": [], "variant": None}],
                        "payloads": {"true": '{"key": "value"}'},
                    },
                },
            ),
        ]
        for description, payload in test_cases:
            with self.subTest(description):
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/",
                    payload,
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                response_data = response.json()
                self.assertTrue(response_data["is_remote_configuration"])
                self.assertEqual(response_data["filters"]["groups"][0]["rollout_percentage"], 100)

                instance = FeatureFlag.objects.get(id=response_data["id"])
                self.assertEqual(instance.filters["groups"][0]["rollout_percentage"], 100)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_encrypted_payloads_requires_remote_configuration(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "encrypted-without-remote",
                "name": "Encrypted Without Remote",
                "has_encrypted_payloads": True,
                "is_remote_configuration": False,
                "filters": {"groups": [{"rollout_percentage": 100}], "payloads": {"true": '"secret"'}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("remote configuration", response.json()["detail"])

    @parameterized.expand([("session", False), ("personal_api_key", True)])
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_encrypted_payloads_with_remote_configuration_succeeds(
        self, _name: str, should_decrypt: bool, mock_report_user_action
    ):
        if should_decrypt:
            auth_token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="flag writes", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token)
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {auth_token}")
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "encrypted-with-remote",
                "name": "Encrypted With Remote",
                "has_encrypted_payloads": True,
                "is_remote_configuration": True,
                "filters": {"groups": [{"rollout_percentage": 100}], "payloads": {"true": '"secret"'}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        expected_payload = '"secret"' if should_decrypt else REDACTED_PAYLOAD_VALUE
        assert response.json()["filters"]["payloads"]["true"] == expected_payload
        flag = FeatureFlag.objects.get(pk=response.json()["id"])
        ciphertext = flag.filters["payloads"]["true"]
        assert ciphertext != expected_payload
        assert get_decrypted_flag_payload(ciphertext, should_decrypt=True) == '"secret"'
        mock_report_user_action.assert_called_once()

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_remote_config_flag_to_non_remote_with_encrypted_payloads_fails(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "rc-encrypted",
                "name": "RC Encrypted",
                "has_encrypted_payloads": True,
                "is_remote_configuration": True,
                "filters": {"groups": [{"rollout_percentage": 100}], "payloads": {"true": '"secret"'}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}/",
            {"is_remote_configuration": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("remote configuration", response.json()["detail"])

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_non_remote_flag_to_encrypted_payloads_fails(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "non-remote-flag",
                "name": "Non Remote",
                "is_remote_configuration": False,
                "filters": {"groups": [{"rollout_percentage": 100}], "payloads": {"true": '"data"'}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}/",
            {"has_encrypted_payloads": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("remote configuration", response.json()["detail"])

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_flag_to_remote_config_persists(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "toggle-to-remote-config",
                "name": "Toggle To Remote Config",
                "filters": {"groups": [{"rollout_percentage": 100}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]
        self.assertFalse(response.json()["is_remote_configuration"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}/",
            {"is_remote_configuration": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["is_remote_configuration"])
        self.assertTrue(FeatureFlag.objects.get(id=flag_id).is_remote_configuration)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_remote_config_flag_to_non_remote_without_encryption_succeeds(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "rc-unencrypted",
                "name": "RC Unencrypted",
                "is_remote_configuration": True,
                "filters": {"groups": [{"rollout_percentage": 100}], "payloads": {"true": '"data"'}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}/",
            {"is_remote_configuration": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["is_remote_configuration"])
        self.assertFalse(FeatureFlag.objects.get(id=flag_id).is_remote_configuration)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_feature_flag_with_analytics_dashboards(self, mock_report_user_action):
        dashboard = Dashboard.objects.create(team=self.team, name="private dashboard", created_by=self.user)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "feature-with-analytics-dashboards",
                "analytics_dashboards": [dashboard.pk],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["key"], "feature-with-analytics-dashboards")
        self.assertEqual(len(response.json()["analytics_dashboards"]), 1)
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.key, "feature-with-analytics-dashboards")
        self.assertEqual(instance.analytics_dashboards.all()[0].id, dashboard.pk)

    @parameterized.expand([("another_teams_dashboard",), ("soft_deleted_dashboard",), ("unknown_id",)])
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_feature_flag_rejects_dashboard_the_team_cannot_link(self, case: str, mock_report_user_action):
        if case == "unknown_id":
            dashboard_id = 9_999_999
        else:
            other_team = Team.objects.create(organization=self.organization, api_token="token_other", name="Other Team")
            dashboard_id = Dashboard.objects.create(
                team=other_team if case == "another_teams_dashboard" else self.team,
                name="unusable dashboard",
                created_by=self.user,
                deleted=case == "soft_deleted_dashboard",
            ).pk

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "flag-with-unusable-dashboard",
                "analytics_dashboards": [dashboard_id],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            {key: response.json()[key] for key in ("attr", "code", "detail")},
            {
                "attr": "analytics_dashboards",
                "code": "does_not_exist",
                "detail": f'Invalid pk "{dashboard_id}" - object does not exist.',
            },
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_feature_flag_rejects_dashboard_from_other_team(self, mock_report_user_action):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="flag-to-update",
            name="Flag to Update",
            created_by=self.user,
        )

        other_team = Team.objects.create(
            organization=self.organization,
            api_token="token_other_update",
            name="Other Team",
        )
        other_dashboard = Dashboard.objects.create(team=other_team, name="other team dashboard", created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.pk}/",
            {"analytics_dashboards": [other_dashboard.pk]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "analytics_dashboards")
        self.assertIn("does not exist", response.json()["detail"])

    def test_serializer_without_team_context_rejects_every_dashboard(self):
        dashboard = Dashboard.objects.create(team=self.team, name="test dashboard", created_by=self.user)
        analytics_field = FeatureFlagSerializer(context={}).fields["analytics_dashboards"]

        with self.assertRaises(ValidationError) as error:
            analytics_field.run_validation([dashboard.pk])

        self.assertEqual(error.exception.get_codes(), ["does_not_exist"])

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_feature_flag_with_evaluation_runtime(self, mock_report_user_action):
        # Test creating a feature flag with different evaluation_runtime values

        # Test with "server"
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "server-side-flag", "evaluation_runtime": "server"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["key"], "server-side-flag")
        self.assertEqual(response.json()["evaluation_runtime"], "server")
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.evaluation_runtime, "server")

        # Test with "client"
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "client-side-flag", "evaluation_runtime": "client"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["evaluation_runtime"], "client")

        # Test with "all"
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "all-flag", "evaluation_runtime": "all"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["evaluation_runtime"], "all")

        # Test default value (should be "all")
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "default-flag"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["evaluation_runtime"], "all")

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_feature_flag_evaluation_runtime(self, mock_report_user_action):
        # Create a flag with default evaluation_runtime
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "flag-to-update"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]
        self.assertEqual(response.json()["evaluation_runtime"], "all")

        # Update to "server"
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {"evaluation_runtime": "server"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["evaluation_runtime"], "server")

        # Verify in database
        instance = FeatureFlag.objects.get(id=flag_id)
        self.assertEqual(instance.evaluation_runtime, "server")

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_multivariate_feature_flag(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.key, "multivariate-feature")

        # Assert analytics are sent
        mock_report_user_action.assert_called_once_with(
            self.user,
            "feature flag created",
            {
                "feature_flag_id": instance.id,
                "groups_count": 1,
                "has_variants": True,
                "variants_count": 3,
                "has_filters": False,
                "has_rollout_percentage": False,
                "condition_rollout_percentages": [None],
                "filter_count": 0,
                "created_at": instance.created_at,
                "aggregating_by_groups": False,
                "payload_count": 0,
                "creation_context": "feature_flags",
            },
            team=ANY,
            request=ANY,
        )

    @parameterized.expand(
        [
            ("lt_100", 0),  # 50 + 25 + 0 = 75
            ("gt_100", 50),  # 50 + 25 + 50 = 125
        ]
    )
    def test_cant_create_multivariate_feature_flag_with_variant_rollout_not_100(self, _name, third_variant_rollout):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": third_variant_rollout,
                            },
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json().get("type"), "validation_error")
        self.assertEqual(
            response.json().get("detail"),
            f"multivariate.variants: Variant rollout percentages must sum to 100, got {75 + third_variant_rollout}.",
        )

    def test_cant_update_multivariate_feature_flag_with_variant_rollout_not_100(self):
        # Create initial flag
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        feature_flag_id = response.json()["id"]

        # Try to update with invalid percentages
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{feature_flag_id}",
            {
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 40},
                        ]
                    },
                }
            },
            format="json",
        )

        # Verify error response
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json().get("type"), "validation_error")
        self.assertEqual(
            response.json().get("detail"),
            "multivariate.variants: Variant rollout percentages must sum to 100, got 90.",
        )

        # Verify flag wasn't updated
        feature_flag = FeatureFlag.objects.get(id=feature_flag_id)
        self.assertEqual(
            feature_flag.filters["multivariate"]["variants"][0]["rollout_percentage"],
            50,
        )
        self.assertEqual(
            feature_flag.filters["multivariate"]["variants"][1]["rollout_percentage"],
            50,
        )

    def test_cant_create_feature_flag_without_key(self):
        count = FeatureFlag.objects.count()
        response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/", format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "key",
            },
        )
        self.assertEqual(FeatureFlag.objects.count(), count)

    def test_cant_create_multivariate_feature_flag_with_invalid_variant_overrides(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": None,
                            "variant": "unknown-variant",
                        }
                    ],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json().get("type"), "validation_error")
        self.assertEqual(
            response.json().get("detail"),
            "groups[0].variant: Variant override 'unknown-variant' does not match any variant key.",
        )

    def test_cant_update_multivariate_feature_flag_with_invalid_variant_overrides(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": None,
                            "variant": "second-variant",
                        }
                    ],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        feature_flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{feature_flag_id}",
            {
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": None,
                            "variant": "unknown-variant",
                        }
                    ],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json().get("type"), "validation_error")
        self.assertEqual(
            response.json().get("detail"),
            "groups[0].variant: Variant override 'unknown-variant' does not match any variant key.",
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "name": "Updated name",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@posthog.com",
                                        "operator": "icontains",
                                    }
                                ],
                            }
                        ]
                    },
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.json()["name"], "Updated name")
        self.assertEqual(response.json()["filters"]["groups"][0]["rollout_percentage"], 65)

        # Assert analytics are sent
        mock_report_user_action.assert_called_with(
            self.user,
            "feature flag updated",
            {
                "feature_flag_id": flag_id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": True,
                "condition_rollout_percentages": [65],
                "has_filters": True,
                "filter_count": 1,
                "created_at": datetime.fromisoformat("2021-08-25T22:09:14.252000+00:00"),
                "aggregating_by_groups": False,
                "payload_count": 0,
            },
            team=ANY,
            request=ANY,
        )

        self.assert_feature_flag_activity(
            flag_id,
            [
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "updated",
                    "created_at": "2021-08-25T22:19:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "name",
                                "before": "original name",
                                "after": "Updated name",
                            },
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "filters",
                                "before": {"groups": []},
                                "after": {
                                    "groups": [
                                        {
                                            "properties": [
                                                {
                                                    "key": "email",
                                                    "type": "person",
                                                    "value": "@posthog.com",
                                                    "operator": "icontains",
                                                }
                                            ],
                                            "rollout_percentage": 65,
                                            "aggregation_group_type_index": None,
                                        }
                                    ],
                                    "aggregation_group_type_index": None,
                                },
                            },
                            {
                                "action": "changed",
                                "after": 2,
                                "before": 1,
                                "field": "version",
                                "type": "FeatureFlag",
                            },
                        ],
                        "trigger": None,
                        "type": None,
                        "name": "a-feature-flag-that-is-updated",
                        "short_id": None,
                    },
                },
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "created",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "a-feature-flag-that-is-updated",
                        "short_id": None,
                    },
                },
            ],
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_partial(self, mock_report_user_action):
        # Test that we can update a feature flag with only some of the fields
        # And the unchanged fields are not updated
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {
                    "name": "original name",
                    "key": "a-feature-flag-that-is-updated",
                    "filters": {
                        "groups": [
                            {
                                "variant": None,
                                "properties": [
                                    {
                                        "key": "plan",
                                        "type": "person",
                                        "value": ["pro"],
                                        "operator": "exact",
                                    }
                                ],
                                "rollout_percentage": 100,
                            }
                        ],
                        "payloads": {},
                        "multivariate": None,
                    },
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "name": "Updated name",
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.json()["name"], "Updated name")
        self.assertEqual(response.json()["filters"]["groups"][0]["rollout_percentage"], 100)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_with_different_user(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            # Create flag with original user
            original_user = self.user
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            # Create and login as different user
            different_user = User.objects.create_and_join(self.organization, "different_user@posthog.com", None)
            self.client.force_login(different_user)
            self.assertNotEqual(original_user, different_user)

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {"name": "Updated name"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            # Grab the feature flag and assert created_by is original user and updated_by is different user
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.created_by, original_user)
            self.assertEqual(feature_flag.last_modified_by, different_user)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_fails_concurrency_check_when_version_outdated(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            # Create flag with original user: version 0
            original_user = self.user
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            original_version = response.json()["version"]
            self.assertEqual(original_version, 1)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.version, 1)
            self.assertEqual(feature_flag.last_modified_by, original_user)

            frozen_datetime.shift(timedelta(minutes=10))

            # Create and login as different user
            different_user = User.objects.create_and_join(self.organization, "different_user@posthog.com", None)
            self.client.force_login(different_user)
            self.assertNotEqual(original_user, different_user)

            # Successfully update the feature flag with the different user. This will increment the version
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {"name": "Updated name", "active": False, "version": original_version},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            updated_version = response.json()["version"]
            self.assertEqual(updated_version, 2)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.version, 2)
            self.assertEqual(feature_flag.last_modified_by, different_user)

            self.client.force_login(original_user)

            # Original user tries to update the feature flag with the original version
            # This should fail because the version has been incremented and the user is
            # trying to update the name
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={
                    "name": "Another Updated name",
                    "version": original_version,
                    "original_flag": {
                        # Name has since been changed, leading to a conflict
                        "name": "original name",
                        "key": "a-feature-flag-that-is-updated",
                    },
                },
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
            self.assertEqual(response.json().get("type"), "server_error")
            self.assertEqual(
                response.json().get("detail"),
                "different_user@posthog.com changed this feature flag since you started editing it. Load the latest version and save again.",
            )

            # Grab the feature flag and assert created_by is original user and last_modified_by is different user
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.name, "Updated name")
            self.assertEqual(feature_flag.last_modified_by, different_user)

            # The different user refreshes and tries to update again
            self.client.force_login(different_user)
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={"name": "Another Updated name", "version": updated_version},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.name, "Another Updated name")
            self.assertEqual(feature_flag.last_modified_by, different_user)

    def test_stale_update_after_own_change_names_the_account_not_its_email(self):
        flag_id = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "own-change"},
            format="json",
        ).json()["id"]
        url = f"/api/projects/{self.team.id}/feature_flags/{flag_id}"
        assert self.client.patch(url, {"name": "Updated name", "version": 1}, format="json").status_code == 200

        response = self.client.patch(
            url,
            {"name": "Stale name", "version": 1, "original_flag": {"name": "original name", "key": "own-change"}},
            format="json",
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["detail"].startswith("Your account changed this feature flag")
        assert self.user.email not in response.json()["detail"]

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_does_not_fail_concurrency_check_when_changing_different_fields(
        self, mock_report_user_action
    ):
        # If another users saves changes, but my changes don't conflict with those changes,
        # then we should not fail the concurrency check
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            # Create flag with original user: version 0
            original_user = self.user
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {
                    "name": "original name",
                    "key": "a-feature-flag-that-is-updated",
                    "filters": {
                        "groups": [
                            {
                                "variant": None,
                                "properties": [
                                    {
                                        "key": "plan",
                                        "type": "person",
                                        "value": ["pro"],
                                        "operator": "exact",
                                    }
                                ],
                                "rollout_percentage": 100,
                            }
                        ],
                        "payloads": {},
                        "multivariate": None,
                    },
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            original_version = response.json()["version"]

            frozen_datetime.shift(timedelta(minutes=10))

            # Create and login as different user
            different_user = User.objects.create_and_join(self.organization, "different_user@posthog.com", None)
            self.client.force_login(different_user)

            # Successfully update the feature flag with the different user. This will increment the version
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {"name": "Updated name", "active": False, "version": original_version},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.client.force_login(original_user)

            # Original user tries to update the feature flag with the original version
            # However, the user is changing a field that wasn't changed by the other user
            # This should succeed
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={
                    "name": "Updated name",
                    "active": True,
                    "filters": {
                        "groups": [
                            {
                                "variant": None,
                                "properties": [
                                    {
                                        "key": "plan",
                                        "type": "person",
                                        "value": ["pro"],
                                        "operator": "exact",
                                    }
                                ],
                                "rollout_percentage": 45,
                            }
                        ],
                        "payloads": {},
                        "multivariate": None,
                    },
                    "original_flag": {
                        "name": "original name",  # This is the same as the name (though not the current name)
                        "active": True,
                        "filters": {
                            "groups": [
                                {
                                    "variant": None,
                                    "properties": [
                                        {
                                            "key": "plan",
                                            "type": "person",
                                            "value": ["pro"],
                                            "operator": "exact",
                                        }
                                    ],
                                    "rollout_percentage": 100,
                                    "aggregation_group_type_index": None,
                                }
                            ],
                            "payloads": {},
                            "multivariate": None,
                            "aggregation_group_type_index": None,
                        },
                    },
                    "version": original_version,
                },
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.name, "Updated name")
            self.assertFalse(feature_flag.active)
            self.assertEqual(feature_flag.last_modified_by, original_user)
            self.assertEqual(response.json()["filters"]["groups"][0]["rollout_percentage"], 45)

    @parameterized.expand(
        [
            (
                "server_renamed_user_tagged",
                {"name": "Updated name"},
                {"tags": ["alpha", "beta"]},
                ["alpha"],
                200,
                "Updated name",
                {"alpha", "beta"},
            ),
            (
                "both_changed_tags_differently",
                {"tags": ["alpha", "gamma"]},
                {"tags": ["alpha", "beta"]},
                ["alpha"],
                409,
                "original name",
                {"alpha", "gamma"},
            ),
            (
                "both_changed_tags_alike",
                {"tags": ["alpha", "beta"]},
                {"tags": ["Beta", "alpha"]},
                ["alpha"],
                200,
                "original name",
                {"alpha", "beta"},
            ),
            (
                "server_tagged_user_renamed",
                {"tags": ["alpha", "gamma"]},
                {"name": "User name", "tags": ["alpha"]},
                ["alpha"],
                200,
                "User name",
                {"alpha", "gamma"},
            ),
            (
                "original_flag_tags_hold_non_strings",
                {"name": "Updated name"},
                {"tags": ["alpha", "beta"]},
                ["alpha", None, 1],
                200,
                "Updated name",
                {"alpha", "beta"},
            ),
            (
                "user_sent_field_without_stored_value",
                {"name": "Updated name"},
                {"creation_context": "experiments"},
                ["alpha"],
                200,
                "Updated name",
                {"alpha"},
            ),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_compares_tags_with_the_stored_tags(
        self,
        _name,
        server_change,
        user_change,
        original_tags,
        expected_status,
        expected_name,
        expected_tags,
        mock_report_user_action,
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-tag", "tags": ["alpha"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**server_change, "version": 1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                **user_change,
                "version": 1,
                "original_flag": {
                    "name": "original name",
                    "key": "stale-tag",
                    "tags": original_tags,
                    "creation_context": "feature_flags",
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 200:
            self.assertEqual(set(response.json()["tags"]), expected_tags)
        flag = FeatureFlag.objects.get(id=flag_id)
        self.assertEqual(flag.name, expected_name)
        self.assertEqual(set(flag.tagged_items.values_list("tag__name", flat=True)), expected_tags)

    @parameterized.expand(
        [
            (
                "server_changed_contexts_user_renamed",
                {"evaluation_contexts": ["production", "staging"]},
                {"name": "User name", "evaluation_contexts": ["production"]},
                ["production"],
                200,
                "User name",
                {"production", "staging"},
            ),
            (
                "both_changed_contexts_differently",
                {"evaluation_contexts": ["production", "staging"]},
                {"evaluation_contexts": ["production", "docs"]},
                ["production"],
                409,
                "original name",
                {"production", "staging"},
            ),
            (
                "both_changed_contexts_alike",
                {"evaluation_contexts": ["production", "staging"]},
                {"evaluation_contexts": ["Staging", "production"]},
                ["production"],
                200,
                "original name",
                {"production", "staging"},
            ),
            (
                "server_renamed_user_changed_contexts",
                {"name": "Updated name"},
                {"evaluation_contexts": ["production", "docs"]},
                ["production"],
                200,
                "Updated name",
                {"production", "docs"},
            ),
            (
                "original_flag_contexts_hold_non_strings",
                {"name": "Updated name"},
                {"evaluation_contexts": ["production", "docs"]},
                ["production", None, 1],
                200,
                "Updated name",
                {"production", "docs"},
            ),
        ]
    )
    @patch("posthoganalytics.feature_enabled", side_effect=lambda key, *args, **kwargs: key == "flag-evaluation-tags")
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_compares_evaluation_contexts_with_the_stored_contexts(
        self,
        _name,
        server_change,
        user_change,
        original_contexts,
        expected_status,
        expected_name,
        expected_contexts,
        mock_report_user_action,
        _mock_feature_enabled,
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-contexts", "evaluation_contexts": ["production"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**server_change, "version": 1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                **user_change,
                "version": 1,
                "original_flag": {
                    "name": "original name",
                    "key": "stale-contexts",
                    "evaluation_contexts": original_contexts,
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 200:
            self.assertEqual(set(response.json()["evaluation_contexts"]), expected_contexts)
        flag = FeatureFlag.objects.get(id=flag_id)
        self.assertEqual(flag.name, expected_name)
        self.assertEqual(
            set(flag.flag_evaluation_contexts.values_list("evaluation_context__name", flat=True)), expected_contexts
        )

    @parameterized.expand(
        [
            ("server_renamed_user_linked", "rename", 200),
            ("both_linked_different_dashboards", "link", 409),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_compares_analytics_dashboards_with_the_stored_links(
        self, _name, server_change, expected_status, mock_report_user_action
    ):
        first, second, third = (
            Dashboard.objects.create(team=self.team, name=f"dashboard {i}", created_by=self.user) for i in range(3)
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-dashboards", "analytics_dashboards": [first.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        server_body = (
            {"name": "Updated name"} if server_change == "rename" else {"analytics_dashboards": [first.id, second.id]}
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**server_body, "version": 1},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        stored_before = set(
            FeatureFlagDashboards.objects.filter(feature_flag_id=flag_id).values_list("dashboard_id", flat=True)
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                "analytics_dashboards": [first.id, third.id],
                "version": 1,
                "original_flag": {"name": "original name", "analytics_dashboards": [first.id]},
            },
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        expected_links = stored_before | {third.id} if expected_status == 200 else stored_before
        self.assertEqual(
            set(FeatureFlagDashboards.objects.filter(feature_flag_id=flag_id).values_list("dashboard_id", flat=True)),
            expected_links,
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_returns_tags_another_writer_saved_after_the_flag_was_read(self, mock_report_user_action):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-race", "tags": ["alpha"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        read_flag = FeatureFlagViewSet.get_object

        def read_flag_then_another_writer_saves(viewset):
            flag = read_flag(viewset)
            stored = FeatureFlag.objects.get(pk=flag_id)
            replace_tags_on_object(["alpha", "gamma"], stored)
            FeatureFlag.objects.filter(pk=flag_id).update(version=2)
            return flag

        with patch.object(FeatureFlagViewSet, "get_object", read_flag_then_another_writer_saves):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "name": "User name",
                    "tags": ["alpha"],
                    "version": 1,
                    "original_flag": {"name": "original name", "tags": ["alpha"]},
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(set(response.json()["tags"]), {"alpha", "gamma"})

    @parameterized.expand(
        [
            ("user_renamed", {"name": "User name", "tags": ["alpha"]}, 200, "User name"),
            ("user_retagged", {"tags": ["alpha", "beta"]}, 409, "original name"),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_after_a_bulk_tag_edit_keeps_the_bulk_tags(
        self, _name, user_change, expected_status, expected_name, mock_report_user_action
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "bulk-then-stale", "tags": ["alpha"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
            {"ids": [flag_id], "action": "add", "tags": ["gamma"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**user_change, "version": 1, "original_flag": {"name": "original name", "tags": ["alpha"]}},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        flag = FeatureFlag.objects.get(id=flag_id)
        self.assertEqual(flag.name, expected_name)
        self.assertEqual(set(flag.tagged_items.values_list("tag__name", flat=True)), {"alpha", "gamma"})

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache.delay")
    @patch("products.feature_flags.backend.flags_cache.enqueue_evaluation_cache_invalidation")
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_bulk_tag_edit_bumps_the_version_of_each_flag_it_changes(
        self, mock_report_user_action, mock_enqueue_invalidation, mock_update_flags_cache
    ):
        flag_ids = {}
        for key, tags in [("changed", ["alpha"]), ("unchanged", ["alpha", "gamma"])]:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": f"{key} name", "key": key, "tags": tags},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_ids[key] = response.json()["id"]

        previous_editor = User.objects.create_and_join(self.organization, "previous_editor@posthog.com", None)
        FeatureFlag.objects.filter(pk__in=flag_ids.values()).update(last_modified_by=previous_editor)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
                {"ids": list(flag_ids.values()), "action": "add", "tags": ["gamma"]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        changed = FeatureFlag.objects.get(id=flag_ids["changed"])
        self.assertEqual(changed.version, 2)
        self.assertEqual(changed.last_modified_by, self.user)
        self.assertEqual(FeatureFlag.objects.get(id=flag_ids["unchanged"]).version, 1)
        mock_enqueue_invalidation.assert_called_once_with(self.team.id)
        mock_update_flags_cache.assert_called_once_with(self.team.id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{changed.id}",
            {"name": "later name", "version": 2},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{changed.id}/versions/2/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["name"], "changed name")

    @override_settings(ACTIVITY_LOG_TRANSACTION_MANAGEMENT=True)
    def test_bulk_tag_edit_rolls_back_when_the_version_history_write_fails(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="history-write", version=1)

        def fail_activity_log_insert(execute, sql, params, many, context):
            if sql.startswith('INSERT INTO "posthog_activitylog"'):
                raise DatabaseError("activity log write failed")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_activity_log_insert):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
                {"ids": [flag.id], "action": "add", "tags": ["gamma"]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")
        self.assertEqual(response.json()["version"], 1)
        self.assertEqual(response.json()["tags"], [])

    def test_bulk_tag_edit_locks_the_flag_rows_before_the_tag_advisory_lock(self):
        # A flag save takes the row lock and then the advisory lock. The reverse order deadlocks with it.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="lock-order")

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
                {"ids": [flag.id], "action": "add", "tags": ["gamma"]},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        sql = [query["sql"] for query in queries.captured_queries]
        row_lock = next(i for i, q in enumerate(sql) if "FOR UPDATE" in q and '"posthog_featureflag"' in q)
        advisory_lock = next(i for i, q in enumerate(sql) if "pg_advisory_xact_lock" in q)
        self.assertLess(row_lock, advisory_lock)

    @parameterized.expand(
        [
            ("one_deadlock_is_retried", DeadlockDetected, 1, True),
            ("a_second_deadlock_fails", DeadlockDetected, 2, False),
            ("other_lock_errors_are_not_retried", None, 1, False),
        ]
    )
    def test_bulk_tag_edit_retries_once_when_its_row_lock_deadlocks(self, _name, cause, failures, succeeds):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="deadlock", version=1)
        attempts = 0

        def deadlock_row_lock(execute, sql, params, many, context):
            nonlocal attempts
            if "FOR UPDATE" in sql and '"posthog_featureflag"' in sql:
                attempts += 1
                if attempts <= failures:
                    raise OperationalError("deadlock detected") from (cause("deadlock detected") if cause else None)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(deadlock_row_lock):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
                {"ids": [flag.id], "action": "add", "tags": ["gamma"]},
                format="json",
            )
        self.assertEqual(
            response.status_code, status.HTTP_200_OK if succeeds else status.HTTP_500_INTERNAL_SERVER_ERROR
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")
        self.assertEqual(response.json()["version"], 2 if succeeds else 1)
        self.assertEqual(response.json()["tags"], ["gamma"] if succeeds else [])

    @parameterized.expand(
        [
            (
                "rename_then_disable",
                {"name": "Renamed by another user"},
                {"active": False},
                {"name": "Renamed by another user", "active": False, "deleted": False},
                "stale-whole-flag",
            ),
            (
                "key_change_then_delete",
                {"key": "renamed-by-another-user"},
                {"deleted": True},
                {"name": "original name", "active": True, "deleted": True},
                "renamed-by-another-user:deleted:{flag_id}",
            ),
            (
                "delete_then_disable",
                {"deleted": True},
                {"active": False, "deleted": False},
                {"name": "original name", "active": False, "deleted": True},
                "stale-whole-flag:deleted:{flag_id}",
            ),
            (
                "delete_then_delete",
                {"deleted": True},
                {"deleted": True},
                {"name": "original name", "active": True, "deleted": True},
                "stale-whole-flag:deleted:{flag_id}",
            ),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_update_with_the_whole_flag_as_original_merges_after_another_user_edits(
        self, _name, other_user_change, user_change, expected_fields, expected_key, mock_report_user_action
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-whole-flag"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]
        create_experiment(
            team_id=self.team.id, feature_flag_id=flag_id, created_by_id=self.user.id, name="Draft experiment"
        )
        original_flag = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}").json()

        other_user = User.objects.create_and_join(self.organization, "other_editor@posthog.com", None)
        self.client.force_login(other_user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**other_user_change, "version": original_flag["version"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.client.force_login(self.user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {**user_change, "version": original_flag["version"], "original_flag": original_flag},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        flag = FeatureFlag.objects_including_soft_deleted.get(id=flag_id)
        self.assertEqual({field: getattr(flag, field) for field in expected_fields}, expected_fields)
        self.assertEqual(flag.key, expected_key.format(flag_id=flag_id))
        self.assertEqual(flag.last_modified_by, self.user)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_stale_delete_tombstones_the_key_another_writer_saved_after_the_flag_was_read(
        self, mock_report_user_action
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "original name", "key": "stale-delete-race"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]
        create_experiment(
            team_id=self.team.id, feature_flag_id=flag_id, created_by_id=self.user.id, name="Draft experiment"
        )
        original_flag = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}").json()

        read_flag = FeatureFlagViewSet.get_object

        def read_flag_then_another_writer_renames(viewset):
            flag = read_flag(viewset)
            FeatureFlag.objects.filter(pk=flag_id).update(key="renamed-after-read", version=2)
            return flag

        with patch.object(FeatureFlagViewSet, "get_object", read_flag_then_another_writer_renames):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {"deleted": True, "version": original_flag["version"], "original_flag": original_flag},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        flag = FeatureFlag.objects_including_soft_deleted.get(id=flag_id)
        self.assertTrue(flag.deleted)
        self.assertEqual(flag.key, f"renamed-after-read:deleted:{flag_id}")

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_does_not_fail_when_version_not_in_request(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                data={"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={"name": "Updated name"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["version"], 2)

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={"name": "Yet another updated name"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["version"], 3)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.version, 3)
            self.assertEqual(feature_flag.name, "Yet another updated name")

    def test_remote_config_with_personal_api_key(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="my-remote-config-flag",
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [],
                        "rollout_percentage": 100,
                    }
                ],
                "payloads": {"true": '{"test": true}'},
            },
            is_remote_configuration=True,
        )
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(personal_api_key)
        )

        self.client.logout()

        client = redis.get_client()
        client.delete(f"posthog:remote_config_requests:{self.team.pk}")

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {personal_api_key}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), '{"test": true}')
        # Personal-key requests are the app's preview feature, not SDK usage, so they aren't counted.
        self.assertEqual(client.hgetall(f"posthog:remote_config_requests:{self.team.pk}"), {})

    def test_get_remote_config_with_secret_api_key_of_second_environment(self):
        environment = Team.objects.create(organization=self.organization, project=self.team.project)
        env_token, _ = _make_feature_flag_psak(environment, label="env2")
        self._create_remote_config_flag()
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config?token={environment.api_token}",
            headers={"authorization": f"Bearer {env_token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def _create_remote_config_flag(self, key: str = "my-remote-config-flag") -> None:
        FeatureFlag.objects.create(
            team=self.team,
            key=key,
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"test": true}'},
            },
            is_remote_configuration=True,
        )

    def test_remote_config_with_psak(self):
        self._create_remote_config_flag()
        token, _ = _make_feature_flag_psak(self.team, label="remote-config")
        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), '{"test": true}')

    def test_remote_config_psak_wrong_scope_returns_403(self):
        self._create_remote_config_flag()
        token, _ = _make_feature_flag_psak(self.team, label="wrong-scope", scopes=["endpoint:read"])
        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_remote_config_psak_cross_team_returns_403(self):
        self._create_remote_config_flag()
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        token, _ = _make_feature_flag_psak(other_team, label="other-team")
        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_remote_config_psak_increments_remote_config_bucket(self):
        self._create_remote_config_flag()
        token, _ = _make_feature_flag_psak(self.team, label="telemetry")
        self.client.logout()

        client = redis.get_client()
        client.delete(f"posthog:remote_config_requests:{self.team.pk}")

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        buckets = client.hgetall(f"posthog:remote_config_requests:{self.team.pk}")
        self.assertEqual(sum(int(count) for count in buckets.values()), 1)

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch("products.feature_flags.backend.api.feature_flag.RemoteConfigThrottle.rate", new="2/minute")
    def test_remote_config_throttles_project_secret_api_key_requests(self, *_args):
        # PSAK requests carry no personal API key, so a plain PersonalApiKeyRateThrottle would let
        # them through unthrottled. RemoteConfigThrottle's PSAK-aware base must throttle them per key.
        self._create_remote_config_flag()
        token, _ = _make_feature_flag_psak(self.team, label="throttle")
        self.client.logout()
        cache.clear()

        url = f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config"
        headers = {"authorization": f"Bearer {token}"}
        for _ in range(2):
            self.assertEqual(self.client.get(url, headers=headers).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(url, headers=headers).status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch(
        "products.feature_flags.backend.api.feature_flag.RemoteConfigProjectSecretApiKeyTeamThrottle.rate",
        new="2/minute",
    )
    def test_remote_config_team_throttle_caps_across_multiple_psaks(self, *_args):
        # The per-team throttle exists to stop a project from multiplying its budget by minting keys.
        # The per-key throttle stays at its default, so the only way the third request trips is the
        # shared per-team bucket — two distinct keys, one team.
        self._create_remote_config_flag()
        token_a, _ = _make_feature_flag_psak(self.team, label="teamcapa")
        token_b, _ = _make_feature_flag_psak(self.team, label="teamcapb")
        self.client.logout()
        cache.clear()

        url = f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config"
        for _ in range(2):
            self.assertEqual(
                self.client.get(url, headers={"authorization": f"Bearer {token_a}"}).status_code, status.HTTP_200_OK
            )
        self.assertEqual(
            self.client.get(url, headers={"authorization": f"Bearer {token_b}"}).status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    def test_remote_config_returns_response_even_if_shadow_raises(self):
        # The throwaway Rust shadow (phase 2) must never break the live endpoint, even if it raises.
        secret_token, _ = _make_feature_flag_psak(self.team, label="shadow")
        FeatureFlag.objects.create(
            team=self.team,
            key="my-remote-config-flag",
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"test": true}'},
            },
            is_remote_configuration=True,
        )
        self.client.logout()
        with patch(
            "products.feature_flags.backend.api.feature_flag.shadow_compare_remote_config",
            side_effect=RuntimeError("boom"),
        ) as shadow:
            response = self.client.get(
                f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
                headers={"authorization": f"Bearer {secret_token}"},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), '{"test": true}')
        shadow.assert_called_once()
        self.assertEqual(shadow.call_args.kwargs["key"], "my-remote-config-flag")
        self.assertIn("project_id", shadow.call_args.kwargs)

    def test_remote_config_returns_typed_error_when_payload_cannot_be_decrypted(self):
        # A payload that predates a FLAGS_SECRET_KEYS rotation (or is otherwise corrupt) fails to
        # decrypt with any configured key. Without explicit handling this becomes an unhandled 500
        # with an HTML body that SDKs can't parse as JSON, so assert it returns a typed JSON error.
        # Decryption only runs on the personal-API-key path; a secret token gets the redacted
        # marker and never reaches the decrypt call, so authenticate with a personal API key here.
        FeatureFlag.objects.create(
            team=self.team,
            key="my-remote-config-flag",
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": "not-a-valid-fernet-token"},
            },
            is_remote_configuration=True,
            has_encrypted_payloads=True,
        )
        auth_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token))
        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {auth_token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        # Mirrors the envelope the Rust feature-flags service returns for this failure so the
        # phase-2 shadow-compare treats both paths as a match.
        self.assertEqual(
            response.json(),
            {
                "type": "server_error",
                "code": "remote_config_decrypt_failed",
                "detail": "Failed to decrypt the remote config payload. Please contact support if the problem persists.",
                "attr": None,
            },
        )

    # Encrypted remote config payloads are decrypted only for personal API keys; project
    # secret keys get the redacted marker. This is the parity oracle for the Rust port,
    # which must replicate both.
    @parameterized.expand(
        [
            ("personal_api_key", True),
            ("psak", False),
        ]
    )
    def test_remote_config_encrypted_payload_auth_dependent(self, _name: str, should_decrypt: bool):
        plaintext = '{"secret": "value"}'
        token = flag_payload_codec().encrypt(plaintext.encode("utf-8")).decode("utf-8")
        self._create_encrypted_flag(stored_payload=token)

        if should_decrypt:
            auth_token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token)
            )
        else:
            auth_token, _ = _make_feature_flag_psak(self.team, label="encrypted")

        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-encrypted-flag/remote_config",
            headers={"authorization": f"Bearer {auth_token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), plaintext if should_decrypt else REDACTED_PAYLOAD_VALUE)

    @parameterized.expand([("plaintext", False), ("encrypted", True)])
    def test_remote_config_returns_no_payload_for_disabled_flag(self, _name: str, encrypted: bool):
        plaintext = '{"cap": 200}'
        FeatureFlag.objects.create(
            team=self.team,
            key="disabled-remote-config-flag",
            active=False,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {
                    "true": flag_payload_codec().encrypt(plaintext.encode("utf-8")).decode("utf-8")
                    if encrypted
                    else plaintext
                },
            },
            is_remote_configuration=True,
            has_encrypted_payloads=encrypted,
        )
        auth_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token))
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/disabled-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {auth_token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response.content, b"null")

    @parameterized.expand(
        [
            ("personal_api_key", True, "198.51.100.7", status.HTTP_403_FORBIDDEN),
            ("personal_api_key_allowed", True, "203.0.113.7", status.HTTP_200_OK),
            ("psak", False, "198.51.100.7", status.HTTP_200_OK),
            ("session", False, "198.51.100.7", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_remote_config_ip_restrictions(self, _name: str, should_decrypt: bool, ip: str, expected_status: int):
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        cache.clear()
        plaintext = '{"secret": "value"}'
        token = flag_payload_codec().encrypt(plaintext.encode("utf-8")).decode("utf-8")
        self._create_encrypted_flag(stored_payload=token)

        if should_decrypt:
            auth_token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token)
            )
        elif _name == "session":
            auth_token = None
        else:
            auth_token, _ = _make_feature_flag_psak(self.team, label="encrypted")

        self.client.force_login(self.user)
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/my-encrypted-flag/remote_config",
            headers={"authorization": f"Bearer {auth_token}"} if auth_token else {},
            REMOTE_ADDR=ip,
        )
        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_403_FORBIDDEN:
            self.assertEqual(response.json()["code"], "ip_not_allowed")
        if expected_status == status.HTTP_200_OK:
            self.assertEqual(response.json(), plaintext if should_decrypt else REDACTED_PAYLOAD_VALUE)

    @parameterized.expand([("plaintext_payloads", False), ("encrypted_payloads", True)])
    def test_remote_config_increments_remote_config_bucket_by_one_per_request(
        self, _name: str, has_encrypted_payloads: bool
    ):
        secret_token, _ = _make_feature_flag_psak(self.team, label="bucket")
        FeatureFlag.objects.create(
            team=self.team,
            key="my-remote-config-flag",
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"test": true}'},
            },
            is_remote_configuration=True,
            has_encrypted_payloads=has_encrypted_payloads,
        )
        self.client.logout()

        client = redis.get_client()
        client.delete(f"posthog:remote_config_requests:{self.team.pk}")
        client.delete(f"posthog:decide_requests:{self.team.pk}")

        with time_machine.travel("2022-05-07 12:23:07", tick=False):
            for _ in range(3):
                response = self.client.get(
                    f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config",
                    headers={"authorization": f"Bearer {secret_token}"},
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Remote config usage is telemetry-only: it accumulates in its own bucket and must
        # never reach the decide bucket that billing consumes.
        buckets = client.hgetall(f"posthog:remote_config_requests:{self.team.pk}")
        self.assertEqual(sum(int(count) for count in buckets.values()), 3)
        self.assertEqual(client.hgetall(f"posthog:decide_requests:{self.team.pk}"), {})

    def test_remote_config_does_not_count_when_flag_is_not_remote_config(self):
        secret_token, _ = _make_feature_flag_psak(self.team, label="notrc")
        FeatureFlag.objects.create(
            team=self.team,
            key="not-a-remote-config-flag",
            name="Regular Flag",
            active=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            is_remote_configuration=False,
        )
        self.client.logout()

        client = redis.get_client()
        client.delete(f"posthog:remote_config_requests:{self.team.pk}")

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/not-a-remote-config-flag/remote_config",
            headers={"authorization": f"Bearer {secret_token}"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(client.hgetall(f"posthog:remote_config_requests:{self.team.pk}"), {})

    def test_remote_config_does_not_count_session_authenticated_requests(self):
        # Only team-secret-token fetches are counted. A session-authenticated GET must not increment
        # usage, otherwise a logged-in member could be driven to the URL cross-site to inflate the
        # team's usage telemetry.
        FeatureFlag.objects.create(
            team=self.team,
            key="my-remote-config-flag",
            name="Remote Config Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"test": true}'},
            },
            is_remote_configuration=True,
        )

        client = redis.get_client()
        client.delete(f"posthog:remote_config_requests:{self.team.pk}")

        # self.client is still logged in as self.user (session auth), no secret key supplied.
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/my-remote-config-flag/remote_config")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(client.hgetall(f"posthog:remote_config_requests:{self.team.pk}"), {})

    def test_remote_config_with_secret_api_key_prevents_cross_team_access(self):
        # Create two teams with different secret keys
        secret_token, _ = _make_feature_flag_psak(self.team, label="thisteam")
        other_team = Team.objects.create(
            organization=self.organization,
            api_token="phc_other_team_token",
            name="Other Team",
        )
        _make_feature_flag_psak(other_team, label="otherteam")

        # Create a flag in the other team
        FeatureFlag.objects.create(
            team=other_team,
            key="other-team-flag",
            name="Other Team Flag",
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [],
                        "rollout_percentage": 100,
                    }
                ],
                "payloads": {"true": '{"other_team": true}'},
            },
            is_remote_configuration=True,
        )

        self.client.logout()

        # Try to access other team's flag using this team's secret key + other team's project_api_key in body
        response = self.client.get(
            f"/api/projects/{other_team.id}/feature_flags/other-team-flag/remote_config?token={other_team.api_token}",
            headers={"authorization": f"Bearer {secret_token}"},
        )

        # Should be forbidden due to team mismatch
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_remote_config_with_numeric_id_scopes_to_project(self):
        other_team = Team.objects.create(
            organization=self.organization,
            api_token="phc_numeric_id_test",
            name="Numeric ID Team",
        )

        other_flag = FeatureFlag.objects.create(
            team=other_team,
            key="other-flag-numeric",
            name="Other Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"leaked": true}'},
            },
            is_remote_configuration=True,
        )

        # Try to access the other team's flag using its numeric ID from our project endpoint
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{other_flag.pk}/remote_config")

        # Should return 404 because the flag doesn't belong to this project
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_remote_config_with_string_key_scopes_to_project(self):
        other_team = Team.objects.create(
            organization=self.organization,
            api_token="phc_string_key_test",
            name="String Key Team",
        )

        FeatureFlag.objects.create(
            team=other_team,
            key="unique-other-flag-key",
            name="Other Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"leaked": true}'},
            },
            is_remote_configuration=True,
        )

        # Try to access the other team's flag using its key from our project endpoint
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/unique-other-flag-key/remote_config")

        # Should return 404 because the flag doesn't belong to this project
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_remote_config_returns_not_found_for_unknown_flag(self):
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/nonexistent_key/remote_config")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def _create_encrypted_flag(self, stored_payload: str = "original-encrypted-value") -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="my-encrypted-flag",
            name="Encrypted Flag",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": stored_payload},
            },
            is_remote_configuration=True,
            has_encrypted_payloads=True,
        )

    @parameterized.expand(
        [
            (
                "filters_omitted",
                {"name": "Updated Name"},
            ),
            (
                "empty_filters",
                {"name": "Updated Name", "filters": {}},
            ),
            (
                "payloads_omitted",
                {
                    "has_encrypted_payloads": True,
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]},
                },
            ),
            (
                "true_key_missing",
                {
                    "has_encrypted_payloads": True,
                    "filters": {
                        "groups": [{"properties": [], "rollout_percentage": 100}],
                        "payloads": {},
                    },
                },
            ),
            (
                "redacted_placeholder_echoed",
                {
                    "has_encrypted_payloads": True,
                    "filters": {
                        "groups": [{"properties": [], "rollout_percentage": 100}],
                        "payloads": {"true": REDACTED_PAYLOAD_VALUE},
                    },
                },
            ),
        ]
    )
    def test_update_encrypted_flag_preserves_payload(self, _name: str, patch_body: dict) -> None:
        flag = self._create_encrypted_flag()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            patch_body,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        self.assertEqual(flag.filters["payloads"]["true"], "original-encrypted-value")
        self.assertTrue(flag.has_encrypted_payloads)

    # A stale non-"true" payload key is only reachable while its cross-field rule is
    # unenforced; once enforced, a request supplying filters is rejected before update().
    @parameterized.expand(
        [
            ("empty_filters", {}, {"*"}),
            ("payloads_omitted", {"groups": [{"properties": [], "rollout_percentage": 50}]}, set()),
        ]
    )
    def test_update_encrypted_flag_preserves_every_payload_key(
        self, _name: str, filters: dict, enforced_rules: set[str]
    ) -> None:
        flag = self._create_encrypted_flag()
        flag.filters["payloads"]["false"] = "other-encrypted-value"
        flag.save()

        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": filters}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.json()

        flag.refresh_from_db()
        assert flag.filters["payloads"] == {"true": "original-encrypted-value", "false": "other-encrypted-value"}

    @parameterized.expand([("session", False), ("personal_api_key", True)])
    def test_update_encrypted_flag_response_payload_is_auth_dependent(self, _name: str, should_decrypt: bool) -> None:
        plaintext = '"secret"'
        ciphertext = flag_payload_codec().encrypt(plaintext.encode("utf-8")).decode("utf-8")
        flag = self._create_encrypted_flag(stored_payload=ciphertext)
        if should_decrypt:
            auth_token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="flag writes", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token)
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {auth_token}")

        for data in [{"name": "Renamed"}, {"filters": {}}]:
            response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", data, format="json")
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert response.json()["filters"]["payloads"]["true"] == (
                plaintext if should_decrypt else REDACTED_PAYLOAD_VALUE
            )
            flag.refresh_from_db()
            assert flag.filters["payloads"]["true"] == ciphertext

    # A stale non-"true" payload key is only reachable while its cross-field rule is
    # unenforced; once enforced, a request supplying filters is rejected before update().
    @parameterized.expand(
        [
            ("empty_filters", {}, {"*"}),
            ("payloads_omitted", {"groups": [{"properties": [], "rollout_percentage": 50}]}, set()),
        ]
    )
    def test_downgrade_from_encrypted_drops_every_stale_payload(
        self, _name: str, filters: dict, enforced_rules: set[str]
    ) -> None:
        flag = self._create_encrypted_flag()
        flag.filters["payloads"]["false"] = "other-encrypted-value"
        flag.save()

        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
                {"has_encrypted_payloads": False, "filters": filters},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.json()

        flag.refresh_from_db()
        assert flag.has_encrypted_payloads is False
        assert flag.filters["payloads"] == {}

    def test_update_encrypted_flag_encrypts_fresh_plaintext_payload(self):
        flag = self._create_encrypted_flag()

        plaintext = '"new-secret-value"'
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "has_encrypted_payloads": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": plaintext},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        stored = flag.filters["payloads"]["true"]
        self.assertNotEqual(stored, plaintext)
        self.assertNotEqual(stored, "original-encrypted-value")
        # Verify the stored ciphertext actually round-trips back to the plaintext.
        decrypted = get_decrypted_flag_payload(stored, should_decrypt=True)
        self.assertEqual(decrypted, plaintext)

    @parameterized.expand(
        [
            ("number", 42),
            ("boolean", True),
            ("null", None),
            ("array", [1, 2, 3]),
            ("object", {"key": "value"}),
        ]
    )
    def test_update_encrypted_flag_encrypts_non_string_payload(self, _name, raw_value):
        # A non-str JSON payload is normalized to a JSON string before encryption,
        # so it encrypts cleanly instead of raising on `.encode()`.
        flag = self._create_encrypted_flag()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "has_encrypted_payloads": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": raw_value},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        stored = flag.filters["payloads"]["true"]
        self.assertNotEqual(stored, json.dumps(raw_value))
        decrypted = get_decrypted_flag_payload(stored, should_decrypt=True)
        self.assertEqual(json.loads(decrypted), raw_value)

    def test_update_encrypted_flag_downgrade_clears_payload(self):
        flag = self._create_encrypted_flag()

        # Mirrors what the frontend sends after `resetEncryptedPayload`: the
        # form's prepare step (`indexToVariantKeyFeatureFlagPayloads`) strips
        # the falsy `true` key, so the wire body has an empty `payloads` dict.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "has_encrypted_payloads": False,
                "is_remote_configuration": False,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        self.assertFalse(flag.has_encrypted_payloads)
        self.assertFalse(flag.is_remote_configuration)
        # The prior ciphertext must not survive a downgrade.
        self.assertNotIn("true", flag.filters["payloads"])

    def test_update_encrypted_flag_partial_downgrade_clears_ciphertext(self):
        # Even when the client sends only the boolean flip and no filters,
        # the server must strip the leftover ciphertext so it is not served
        # unredacted on subsequent reads (redaction is gated on
        # has_encrypted_payloads).
        flag = self._create_encrypted_flag()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"has_encrypted_payloads": False, "is_remote_configuration": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        self.assertFalse(flag.has_encrypted_payloads)
        self.assertNotIn("true", (flag.filters or {}).get("payloads", {}))

    def test_update_encrypted_flag_encrypts_when_boolean_omitted(self):
        # A partial PATCH that supplies a fresh `payloads.true` plaintext but
        # omits `has_encrypted_payloads` must still encrypt; the instance is
        # already encrypted, and falling through to the un-encrypted branch
        # would write plaintext on a row marked as encrypted.
        flag = self._create_encrypted_flag()

        plaintext = '"another-secret"'
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": plaintext},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

        flag.refresh_from_db()
        stored = flag.filters["payloads"]["true"]
        self.assertNotEqual(stored, plaintext)
        decrypted = get_decrypted_flag_payload(stored, should_decrypt=True)
        self.assertEqual(decrypted, plaintext)

    def test_update_encrypted_flag_rejects_enabling_without_payload(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="my-flag",
            name="Flag",
            active=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "has_encrypted_payloads": True,
                "is_remote_configuration": True,
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": REDACTED_PAYLOAD_VALUE},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())

    def test_get_conflicting_changes(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team,
            key="my-flag",
            name="Beta feature",
            active=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

        serializer = FeatureFlagSerializer(instance=feature_flag, context={"team_id": self.team.id})

        original_flag = {
            "key": "my-flag",
            "name": "Alpha feature",  # This has since been changed by another user
            "active": True,
            "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]},
        }

        # Test 1: No conflicts when changing fields that haven't been changed by another user
        # The name is different from the current value, but the user is not trying to change it
        validated_data = {"active": False, "key": "my-flag-2", "name": "Alpha feature"}
        conflicts = serializer._get_conflicting_changes(feature_flag, validated_data, original_flag)
        self.assertEqual(conflicts, [])

        # Test 2: Detect conflict when changing a field that has been changed by another user
        feature_flag.active = False
        feature_flag.save()
        validated_data = {"name": "Gamma feature"}
        conflicts = serializer._get_conflicting_changes(feature_flag, validated_data, original_flag)
        self.assertEqual(conflicts, ["name"])

    def test_get_conflicting_changes_returns_empty_when_original_flag_is_none(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team,
            key="my-flag",
            name="Beta feature",
            active=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

        serializer = FeatureFlagSerializer(instance=feature_flag, context={"team_id": self.team.id})

        original_flag = None

        # Should be conflict, but since original_flag is None, it will be ignored
        feature_flag.active = False
        feature_flag.save()
        validated_data = {"name": "Gamma feature"}
        conflicts = serializer._get_conflicting_changes(feature_flag, validated_data, original_flag)
        self.assertEqual(conflicts, [])

    def test_get_conflicting_changes_with_filter_changes(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team,
            key="my-flag",
            name="Beta feature",
            active=True,
            filters={
                # This has since been changed by another user
                "groups": [{"properties": [], "rollout_percentage": 45}]
            },
        )

        serializer = FeatureFlagSerializer(instance=feature_flag, context={"team_id": self.team.id})

        original_flag = {
            "key": "my-flag",
            # This has since been changed by another user
            "name": "Alpha feature",
            "active": True,
            "filters": {
                # This has since been changed by another user
                "groups": [{"properties": [], "rollout_percentage": 50}]
            },
        }

        # Test 1: No conflicts when changing fields that haven't been changed by another user
        # The name and fliters are different from the current value, but the user is not trying to change them
        validated_data = {
            "active": False,
            "key": "my-flag-2",
            "name": "Alpha feature",
            "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]},
        }
        conflicts = serializer._get_conflicting_changes(feature_flag, validated_data, original_flag)
        self.assertEqual(conflicts, [])

        # Test 2: Detect conflict when changing a field that has been changed by another user
        feature_flag.active = False
        feature_flag.save()
        validated_data = {
            "name": "Gamma feature",
            "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
            "active": False,
            "key": "my-flag-2",
        }
        conflicts = serializer._get_conflicting_changes(feature_flag, validated_data, original_flag)
        self.assertEqual(conflicts, ["name", "filters"])

    @parameterized.expand(
        [
            ("list", ["active"]),
            ("string", "active"),
            ("number", 1),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_with_non_dict_original_flag(
        self, _name, original_flag, mock_report_user_action
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={"name": "original name", "key": "a-flag-with-a-bad-original-flag"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag_id = response.json()["id"]

        # A stale version enters the conflict branch, where original_flag is indexed by field name.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            data={"active": False, "version": 999, "original_flag": original_flag},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(FeatureFlag.objects.get(id=flag_id).active)

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_treats_null_version_as_zero(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                data={"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            feature_flag.version = None
            feature_flag.save()
            frozen_datetime.shift(timedelta(minutes=10))

            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                data={"name": "Updated name", "version": 0},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["version"], 1)
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            self.assertEqual(feature_flag.version, 1)
            self.assertEqual(feature_flag.name, "Updated name")

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_key(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            self._generate_usage_dashboard(flag_id)

            frozen_datetime.shift(timedelta(minutes=10))

            # Assert that the insights were created properly.
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
            insights = feature_flag.usage_dashboard.insights
            total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
            self.assertEqual(
                total_volume_insight.description,
                "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(total_volume_insight),
                "a-feature-flag-that-is-updated",
            )
            unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
            self.assertEqual(
                unique_users_insight.description,
                "Shows the number of unique user calls made on feature flag per variant with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(unique_users_insight),
                "a-feature-flag-that-is-updated",
            )

            # Update the feature flag key
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "key": "a-new-feature-flag-key",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@posthog.com",
                                        "operator": "icontains",
                                    }
                                ],
                            }
                        ]
                    },
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertEqual(response.json()["key"], "a-new-feature-flag-key")
        self.assertEqual(response.json()["filters"]["groups"][0]["rollout_percentage"], 65)

        # Assert analytics are sent
        mock_report_user_action.assert_called_with(
            self.user,
            "feature flag updated",
            {
                "feature_flag_id": flag_id,
                "groups_count": 1,
                "has_variants": False,
                "variants_count": 0,
                "has_rollout_percentage": True,
                "condition_rollout_percentages": [65],
                "has_filters": True,
                "filter_count": 1,
                "created_at": datetime.fromisoformat("2021-08-25T22:09:14.252000+00:00"),
                "aggregating_by_groups": False,
                "payload_count": 0,
            },
            team=ANY,
            request=ANY,
        )

        self.assert_feature_flag_activity(
            flag_id,
            [
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "updated",
                    "created_at": "2021-08-25T22:19:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "key",
                                "before": "a-feature-flag-that-is-updated",
                                "after": "a-new-feature-flag-key",
                            },
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "filters",
                                "before": {"groups": []},
                                "after": {
                                    "groups": [
                                        {
                                            "properties": [
                                                {
                                                    "key": "email",
                                                    "type": "person",
                                                    "value": "@posthog.com",
                                                    "operator": "icontains",
                                                }
                                            ],
                                            "rollout_percentage": 65,
                                            "aggregation_group_type_index": None,
                                        }
                                    ],
                                    "aggregation_group_type_index": None,
                                },
                            },
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "version",
                                "before": 1,
                                "after": 2,
                            },
                        ],
                        "trigger": None,
                        "type": None,
                        "name": "a-new-feature-flag-key",
                        "short_id": None,
                    },
                },
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "created",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "a-feature-flag-that-is-updated",
                        "short_id": None,
                    },
                },
            ],
        )

        feature_flag = FeatureFlag.objects.get(id=flag_id)
        assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
        insights = feature_flag.usage_dashboard.insights
        total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
        self.assertEqual(
            total_volume_insight.description,
            "Shows the number of total calls made on feature flag with key: a-new-feature-flag-key",
        )
        self.assertEqual(
            self._insight_query_value(total_volume_insight),
            "a-new-feature-flag-key",
        )
        unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
        self.assertEqual(
            unique_users_insight.description,
            "Shows the number of unique user calls made on feature flag per variant with key: a-new-feature-flag-key",
        )
        self.assertEqual(
            self._insight_query_value(unique_users_insight),
            "a-new-feature-flag-key",
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_key_does_not_update_insight_with_changed_description(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            self._generate_usage_dashboard(flag_id)

            frozen_datetime.shift(timedelta(minutes=10))

            # Assert that the insights were created properly.
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
            insights = feature_flag.usage_dashboard.insights
            total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
            self.assertEqual(
                total_volume_insight.description,
                "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(total_volume_insight),
                "a-feature-flag-that-is-updated",
            )
            unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
            self.assertEqual(
                unique_users_insight.description,
                "Shows the number of unique user calls made on feature flag per variant with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(unique_users_insight),
                "a-feature-flag-that-is-updated",
            )
            total_volume_insight.name = "This is a changed description"
            total_volume_insight.save()

            # Update the feature flag key
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "key": "a-new-feature-flag-key",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@posthog.com",
                                        "operator": "icontains",
                                    }
                                ],
                            }
                        ]
                    },
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Total volume insight should not be updated because we changed its description
        # unique users insight should still be updated
        feature_flag = FeatureFlag.objects.get(id=flag_id)
        assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
        insights = feature_flag.usage_dashboard.insights
        self.assertIsNone(insights.filter(name="Feature Flag Called Total Volume").first())
        total_volume_insight = insights.get(name="This is a changed description")
        self.assertEqual(
            total_volume_insight.description,
            "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
        )
        self.assertEqual(
            self._insight_query_value(total_volume_insight),
            "a-feature-flag-that-is-updated",
        )
        unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
        self.assertEqual(
            unique_users_insight.description,
            "Shows the number of unique user calls made on feature flag per variant with key: a-new-feature-flag-key",
        )
        self.assertEqual(
            self._insight_query_value(unique_users_insight),
            "a-new-feature-flag-key",
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_key_does_not_update_insight_with_changed_filter(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            self._generate_usage_dashboard(flag_id)

            frozen_datetime.shift(timedelta(minutes=10))

            # Assert that the insights were created properly.
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
            insights = feature_flag.usage_dashboard.insights
            total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
            self.assertEqual(
                total_volume_insight.description,
                "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(total_volume_insight),
                "a-feature-flag-that-is-updated",
            )
            unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
            self.assertEqual(
                unique_users_insight.description,
                "Shows the number of unique user calls made on feature flag per variant with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(unique_users_insight),
                "a-feature-flag-that-is-updated",
            )
            total_volume_query = cast(dict[str, Any], total_volume_insight.query)
            total_volume_query["source"]["properties"]["values"][0]["values"][0]["value"] = "something_unexpected"
            total_volume_insight.save()

            # Update the feature flag key
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "key": "a-new-feature-flag-key",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@posthog.com",
                                        "operator": "icontains",
                                    }
                                ],
                            }
                        ]
                    },
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Total volume insight should not be updated because we changed its description
        # unique users insight should still be updated
        feature_flag = FeatureFlag.objects.get(id=flag_id)
        assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
        insights = feature_flag.usage_dashboard.insights
        total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
        self.assertEqual(
            total_volume_insight.description,
            "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
        )
        self.assertEqual(
            self._insight_query_value(total_volume_insight),
            "something_unexpected",
        )
        unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
        self.assertEqual(
            unique_users_insight.description,
            "Shows the number of unique user calls made on feature flag per variant with key: a-new-feature-flag-key",
        )
        self.assertEqual(
            self._insight_query_value(unique_users_insight),
            "a-new-feature-flag-key",
        )

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_updating_feature_flag_key_does_not_update_insight_with_removed_filter(self, mock_report_user_action):
        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "original name", "key": "a-feature-flag-that-is-updated"},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            flag_id = response.json()["id"]
            self._generate_usage_dashboard(flag_id)

            frozen_datetime.shift(timedelta(minutes=10))

            # Assert that the insights were created properly.
            feature_flag = FeatureFlag.objects.get(id=flag_id)
            assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
            insights = feature_flag.usage_dashboard.insights
            total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
            self.assertEqual(
                total_volume_insight.description,
                "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(total_volume_insight),
                "a-feature-flag-that-is-updated",
            )
            unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
            self.assertEqual(
                unique_users_insight.description,
                "Shows the number of unique user calls made on feature flag per variant with key: a-feature-flag-that-is-updated",
            )
            self.assertEqual(
                self._insight_query_value(unique_users_insight),
                "a-feature-flag-that-is-updated",
            )
            # clear the values from total_volume_insight.query["source"]["properties"]["values"]
            total_volume_query = cast(dict[str, Any], total_volume_insight.query)
            total_volume_query["source"]["properties"]["values"] = []
            total_volume_insight.save()

            # Update the feature flag key
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "key": "a-new-feature-flag-key",
                    "filters": {
                        "groups": [
                            {
                                "rollout_percentage": 65,
                                "properties": [
                                    {
                                        "key": "email",
                                        "type": "person",
                                        "value": "@posthog.com",
                                        "operator": "icontains",
                                    }
                                ],
                            }
                        ]
                    },
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Total volume insight should not be updated because we changed its description
        # unique users insight should still be updated
        feature_flag = FeatureFlag.objects.get(id=flag_id)
        assert feature_flag.usage_dashboard is not None, "Usage dashboard was not created"
        insights = feature_flag.usage_dashboard.insights
        total_volume_insight = insights.get(name="Feature Flag Called Total Volume")
        self.assertEqual(
            total_volume_insight.description,
            "Shows the number of total calls made on feature flag with key: a-feature-flag-that-is-updated",
        )
        self.assertEqual(
            cast(dict[str, Any], total_volume_insight.query)["source"]["properties"]["values"],
            [],
        )
        unique_users_insight = insights.get(name="Feature Flag calls made by unique users per variant")
        self.assertEqual(
            unique_users_insight.description,
            "Shows the number of unique user calls made on feature flag per variant with key: a-new-feature-flag-key",
        )
        self.assertEqual(
            self._insight_query_value(unique_users_insight),
            "a-new-feature-flag-key",
        )

    def test_hard_deleting_feature_flag_is_forbidden(self):
        new_user = User.objects.create_and_join(self.organization, "new_annotations@posthog.com", None)

        instance = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="potato")
        self.client.force_login(new_user)

        response = self.client.delete(f"/api/projects/{self.team.id}/feature_flags/{instance.pk}/")

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertTrue(FeatureFlag.objects.filter(pk=instance.pk).exists())

    def test_get_feature_flag_activity(self):
        new_user = User.objects.create_and_join(
            organization=self.organization,
            email="person_acting_and_then_viewing_activity@posthog.com",
            password=None,
            first_name="Potato",
        )
        self.client.force_login(new_user)

        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            create_response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "feature flag with activity", "key": "feature_with_activity"},
            )

            self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
            flag_id = create_response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            update_response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "name": "feature flag with activity",
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 74}]},
                },
                format="json",
            )

        self.assertEqual(update_response.status_code, status.HTTP_200_OK)

        self.assert_feature_flag_activity(
            flag_id,
            [
                {
                    "user": {
                        "first_name": new_user.first_name,
                        "email": new_user.email,
                    },
                    "activity": "updated",
                    "created_at": "2021-08-25T22:19:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "filters",
                                "before": {"groups": []},
                                "after": {
                                    "groups": [
                                        {
                                            "properties": [],
                                            "rollout_percentage": 74,
                                            "aggregation_group_type_index": None,
                                        }
                                    ],
                                    "aggregation_group_type_index": None,
                                },
                            },
                            {
                                "action": "changed",
                                "after": 2,
                                "before": 1,
                                "field": "version",
                                "type": "FeatureFlag",
                            },
                        ],
                        "trigger": None,
                        "type": None,
                        "name": "feature_with_activity",
                        "short_id": None,
                    },
                },
                {
                    "user": {
                        "first_name": new_user.first_name,
                        "email": new_user.email,
                    },
                    "activity": "created",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "feature_with_activity",
                        "short_id": None,
                    },
                },
            ],
        )

    def test_get_feature_flag_activity_for_all_flags(self):
        new_user = User.objects.create_and_join(
            organization=self.organization,
            email="person_acting_and_then_viewing_activity@posthog.com",
            password=None,
            first_name="Potato",
        )
        self.client.force_login(new_user)

        with time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as frozen_datetime:
            create_response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "feature flag with activity", "key": "feature_with_activity"},
            )

            self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
            flag_id = create_response.json()["id"]

            frozen_datetime.shift(timedelta(minutes=10))

            update_response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {
                    "name": "feature flag with activity",
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 74}]},
                },
                format="json",
            )
            self.assertEqual(update_response.status_code, status.HTTP_200_OK)

            frozen_datetime.shift(timedelta(minutes=10))

            second_create_response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "a second feature flag", "key": "flag-two"},
            )

            self.assertEqual(second_create_response.status_code, status.HTTP_201_CREATED)
            second_flag_id = second_create_response.json()["id"]

        self.assert_feature_flag_activity(
            flag_id=None,
            expected=[
                {
                    "user": {
                        "first_name": new_user.first_name,
                        "email": new_user.email,
                    },
                    "activity": "created",
                    "created_at": "2021-08-25T22:29:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(second_flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "flag-two",
                        "short_id": None,
                    },
                },
                {
                    "user": {
                        "first_name": new_user.first_name,
                        "email": new_user.email,
                    },
                    "activity": "updated",
                    "created_at": "2021-08-25T22:19:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [
                            {
                                "type": "FeatureFlag",
                                "action": "changed",
                                "field": "filters",
                                "before": {"groups": []},
                                "after": {
                                    "groups": [
                                        {
                                            "properties": [],
                                            "rollout_percentage": 74,
                                            "aggregation_group_type_index": None,
                                        }
                                    ],
                                    "aggregation_group_type_index": None,
                                },
                            },
                            {
                                "action": "changed",
                                "after": 2,
                                "before": 1,
                                "field": "version",
                                "type": "FeatureFlag",
                            },
                        ],
                        "trigger": None,
                        "type": None,
                        "name": "feature_with_activity",
                        "short_id": None,
                    },
                },
                {
                    "user": {
                        "first_name": new_user.first_name,
                        "email": new_user.email,
                    },
                    "activity": "created",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "FeatureFlag",
                    "item_id": str(flag_id),
                    "detail": {
                        "changes": [],
                        "trigger": None,
                        "type": None,
                        "name": "feature_with_activity",
                        "short_id": None,
                    },
                },
            ],
        )

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, True, "denied", {"open", "soft-deleted"}),
            ("creator", OrganizationMembership.Level.MEMBER, True, True, "denied", {"open", "soft-deleted", "denied"}),
            (
                "org_admin",
                OrganizationMembership.Level.ADMIN,
                False,
                True,
                "denied",
                {"open", "soft-deleted", "denied", "hard-deleted"},
            ),
            (
                "member_without_access_control",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                "denied",
                {"open", "soft-deleted", "denied", "hard-deleted"},
            ),
            (
                "member_denied_only_a_hard_deleted_flag",
                OrganizationMembership.Level.MEMBER,
                False,
                True,
                "hard-deleted",
                {"open", "soft-deleted", "denied"},
            ),
            (
                "member_denied_a_soft_deleted_flag",
                OrganizationMembership.Level.MEMBER,
                False,
                True,
                "soft-deleted",
                {"open", "denied"},
            ),
        ]
    )
    def test_all_activity_returns_only_entries_for_flags_the_list_shows(
        self, _name, level, is_creator, access_control, denied_key, expected_keys
    ):
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Audit logs"}]
        self.organization.save()
        if access_control:
            enable_access_control(self.organization, role_based=True)

        caller = self._create_user("caller@posthog.com", level=level)
        creator = caller if is_creator else self.user
        flags = {
            key: FeatureFlag.objects.create(team=self.team, created_by=creator, key=key, deleted=key == "soft-deleted")
            for key in ("open", "denied", "soft-deleted", "hard-deleted")
        }
        AccessControl.objects.create(
            resource="feature_flag", resource_id=flags[denied_key].id, team=self.team, access_level="none"
        )
        keys_by_item_id = {str(flag.id): key for key, flag in flags.items()}
        flags["hard-deleted"].delete()
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            user=self.user,
            scope="Dashboard",
            activity="updated",
            item_id="example-dashboard",
            detail={"name": "example"},
        )

        self.client.force_login(caller)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/activity", {"limit": 100})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({keys_by_item_id[entry["item_id"]] for entry in response.json()["results"]}, expected_keys)
        for audit_log in ("activity_log", "advanced_activity_logs"):
            audit_response = self.client.get(f"/api/projects/{self.team.id}/{audit_log}/")
            self.assertEqual(audit_response.status_code, status.HTTP_200_OK)
            entries = audit_response.json()["results"]
            self.assertEqual(
                {keys_by_item_id[entry["item_id"]] for entry in entries if entry["scope"] == "FeatureFlag"},
                expected_keys,
            )
            self.assertIn(("Dashboard", "example-dashboard"), {(entry["scope"], entry["item_id"]) for entry in entries})
            self.assertEqual(
                {
                    keys_by_item_id[str(entry["detail"]["context"]["resource_id"])]
                    for entry in entries
                    if entry["scope"] == "AccessControl" and entry["detail"]["context"]["resource"] == "feature_flag"
                },
                {denied_key} & expected_keys,
            )
        flag_list = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
        self.assertEqual(
            {flag["key"] for flag in flag_list.json()["results"]}, expected_keys - {"soft-deleted", "hard-deleted"}
        )
        denied_detail = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flags['denied'].id}/activity")
        self.assertEqual(
            denied_detail.status_code,
            status.HTTP_200_OK if "denied" in expected_keys else status.HTTP_403_FORBIDDEN,
        )

    @parameterized.expand(
        [
            ("no_flag_grants", False, status.HTTP_403_FORBIDDEN, set()),
            ("a_flag_grant", True, status.HTTP_200_OK, {"own", "shared"}),
        ]
    )
    def test_activity_of_a_member_without_flag_access(self, _name, grant_shared, list_status, expected_keys):
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Audit logs"}]
        self.organization.save()
        enable_access_control(self.organization, role_based=True)
        caller = self._create_user("caller@posthog.com", level=OrganizationMembership.Level.MEMBER)
        membership_id = OrganizationMembership.objects.get(user=caller).id
        flags = {
            key: FeatureFlag.objects.create(team=self.team, created_by=creator, key=key)
            for key, creator in (("own", caller), ("shared", self.user), ("other", self.user))
        }
        keys_by_item_id = {str(flag.id): key for key, flag in flags.items()}
        create_access_control(
            team_id=self.team.id, resource="feature_flag", access_level="none", organization_member_id=membership_id
        )
        if grant_shared:
            create_access_control(
                team_id=self.team.id,
                resource="feature_flag",
                resource_id=str(flags["shared"].id),
                access_level="viewer",
                organization_member_id=membership_id,
            )

        self.client.force_login(caller)

        flag_list = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
        self.assertEqual(flag_list.status_code, list_status)
        if list_status == status.HTTP_200_OK:
            self.assertEqual({flag["key"] for flag in flag_list.json()["results"]}, expected_keys)
        for audit_log in ("activity_log", "advanced_activity_logs"):
            response = self.client.get(f"/api/projects/{self.team.id}/{audit_log}/", {"scopes": "FeatureFlag"})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual({keys_by_item_id[entry["item_id"]] for entry in response.json()["results"]}, expected_keys)
            rules = self.client.get(f"/api/projects/{self.team.id}/{audit_log}/", {"scopes": "AccessControl"})
            # A project-wide rule names no flag, so it stays visible.
            self.assertEqual(
                {
                    keys_by_item_id.get(entry["detail"]["context"]["resource_id"])
                    for entry in rules.json()["results"]
                    if entry["detail"]["context"]["resource"] == "feature_flag"
                },
                {None, *(expected_keys & {"shared"})},
            )

    def test_activity_matches_the_list_when_a_member_denial_overrides_a_role_grant(self):
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Audit logs"}]
        self.organization.save()
        enable_access_control(self.organization, role_based=True)
        caller = self._create_user("caller@posthog.com", level=OrganizationMembership.Level.MEMBER)
        membership_id = OrganizationMembership.objects.get(user=caller).id
        own = FeatureFlag.objects.create(team=self.team, created_by=caller, key="own")
        shared = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="shared")
        role_id = create_role(organization_id=self.organization.id, name="Flag viewers")
        add_role_member(role_id=role_id, user_id=caller.id)
        create_access_control(
            team_id=self.team.id, resource="feature_flag", access_level="none", organization_member_id=membership_id
        )
        create_access_control(
            team_id=self.team.id,
            resource="feature_flag",
            resource_id=str(shared.id),
            access_level="viewer",
            role_id=role_id,
        )
        create_access_control(
            team_id=self.team.id,
            resource="feature_flag",
            resource_id=str(shared.id),
            access_level="none",
            organization_member_id=membership_id,
        )

        self.client.force_login(caller)
        flag_list = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
        activity = self.client.get(f"/api/projects/{self.team.id}/feature_flags/activity")

        self.assertEqual({f["key"] for f in flag_list.json()["results"]}, {"own"})
        self.assertEqual({e["item_id"] for e in activity.json()["results"]}, {str(own.id)})

    def test_length_of_feature_flag_activity_does_not_change_number_of_db_queries(self):
        new_user = User.objects.create_and_join(
            organization=self.organization,
            email="person_acting_and_then_viewing_activity@posthog.com",
            password=None,
            first_name="Potato",
        )
        self.client.force_login(new_user)

        # create the flag
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "feature flag with activity", "key": "feature_with_activity"},
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        flag_id = create_response.json()["id"]

        # get the activity and capture number of queries made
        with capture_db_queries() as first_read_context:
            self._get_feature_flag_activity(flag_id)

        if isinstance(first_read_context.final_queries, int) and isinstance(first_read_context.initial_queries, int):
            first_activity_read_query_count = first_read_context.final_queries - first_read_context.initial_queries
        else:
            raise AssertionError("must be able to read query numbers from first activity log query")

        # update the flag
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                "name": "feature flag with activity",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 74}]},
            },
            format="json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)

        # get the activity and capture number of queries made
        with capture_db_queries() as second_read_context:
            self._get_feature_flag_activity(flag_id)

        if isinstance(second_read_context.final_queries, int) and isinstance(second_read_context.initial_queries, int):
            second_activity_read_query_count = second_read_context.final_queries - second_read_context.initial_queries
        else:
            raise AssertionError("must be able to read query numbers from second activity log query")

        self.assertEqual(first_activity_read_query_count, second_activity_read_query_count)

    def test_get_feature_flag_activity_only_from_own_team(self):
        # two users in two teams
        _, org_one_team, org_one_user = User.objects.bootstrap(
            organization_name="Org 1", email="org1@posthog.com", password=None
        )

        _, org_two_team, org_two_user = User.objects.bootstrap(
            organization_name="Org 2", email="org2@posthog.com", password=None
        )

        # two flags in team 1
        self.client.force_login(org_one_user)
        team_one_flag_one = self._create_flag_with_properties(
            name="team-1-flag-1", team_id=org_one_team.id, properties=[]
        ).json()["id"]
        team_one_flag_two = self._create_flag_with_properties(
            name="team-1-flag-2", team_id=org_one_team.id, properties=[]
        ).json()["id"]

        # two flags in team 2
        self.client.force_login(org_two_user)
        team_two_flag_one = self._create_flag_with_properties(
            name="team-2-flag-1", team_id=org_two_team.id, properties=[]
        ).json()["id"]
        team_two_flag_two = self._create_flag_with_properties(
            name="team-2-flag-2", team_id=org_two_team.id, properties=[]
        ).json()["id"]

        # user in org 1 gets activity
        self.client.force_login(org_one_user)
        self._get_feature_flag_activity(
            flag_id=team_one_flag_one,
            team_id=org_one_team.id,
            expected_status=status.HTTP_200_OK,
        )
        self._get_feature_flag_activity(
            flag_id=team_one_flag_two,
            team_id=org_one_team.id,
            expected_status=status.HTTP_200_OK,
        )
        self._get_feature_flag_activity(
            flag_id=team_two_flag_one,
            team_id=org_one_team.id,
            expected_status=status.HTTP_404_NOT_FOUND,
        )
        self._get_feature_flag_activity(
            flag_id=team_two_flag_two,
            team_id=org_one_team.id,
            expected_status=status.HTTP_404_NOT_FOUND,
        )

        # user in org 2 gets activity
        self.client.force_login(org_two_user)
        self._get_feature_flag_activity(
            flag_id=team_one_flag_two,
            team_id=org_two_team.id,
            expected_status=status.HTTP_404_NOT_FOUND,
        )
        self._get_feature_flag_activity(
            flag_id=team_one_flag_two,
            team_id=org_two_team.id,
            expected_status=status.HTTP_404_NOT_FOUND,
        )
        self._get_feature_flag_activity(
            flag_id=team_two_flag_one,
            team_id=org_two_team.id,
            expected_status=status.HTTP_200_OK,
        )
        self._get_feature_flag_activity(
            flag_id=team_two_flag_two,
            team_id=org_two_team.id,
            expected_status=status.HTTP_200_OK,
        )

    def test_paging_all_feature_flag_activity(self):
        for x in range(15):
            create_response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": f"feature flag {x}", "key": f"{x}"},
            )
            self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)

        # check the first page of data
        url = f"/api/projects/{self.team.id}/feature_flags/activity"
        first_page_response = self.client.get(url)
        self.assertEqual(first_page_response.status_code, status.HTTP_200_OK)
        first_page_json = first_page_response.json()

        self.assertEqual(
            [log_item["detail"]["name"] for log_item in first_page_json["results"]],
            ["14", "13", "12", "11", "10", "9", "8", "7", "6", "5"],
        )
        self.assertEqual(
            first_page_json["next"],
            f"http://testserver/api/projects/{self.team.id}/feature_flags/activity?page=2&limit=10",
        )
        self.assertEqual(first_page_json["previous"], None)

        # check the second page of data
        second_page_response = self.client.get(first_page_json["next"])
        self.assertEqual(second_page_response.status_code, status.HTTP_200_OK)
        second_page_json = second_page_response.json()

        self.assertEqual(
            [log_item["detail"]["name"] for log_item in second_page_json["results"]],
            ["4", "3", "2", "1", "0"],
        )
        self.assertEqual(second_page_json["next"], None)
        self.assertEqual(
            second_page_json["previous"],
            f"http://testserver/api/projects/{self.team.id}/feature_flags/activity?page=1&limit=10",
        )

    def test_paging_specific_feature_flag_activity(self):
        create_response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/", {"name": "ff", "key": "0"})
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        flag_id = create_response.json()["id"]

        for x in range(1, 15):
            update_response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
                {"key": str(x)},
                format="json",
            )
            self.assertEqual(update_response.status_code, status.HTTP_200_OK)

        # check the first page of data
        url = f"/api/projects/{self.team.id}/feature_flags/{flag_id}/activity"
        first_page_response = self.client.get(url)
        self.assertEqual(first_page_response.status_code, status.HTTP_200_OK)
        first_page_json = first_page_response.json()

        self.assertEqual(
            # feature flag activity writes the flag key to the detail name
            [log_item["detail"]["name"] for log_item in first_page_json["results"]],
            ["14", "13", "12", "11", "10", "9", "8", "7", "6", "5"],
        )
        self.assertEqual(
            first_page_json["next"],
            f"http://testserver/api/projects/{self.team.id}/feature_flags/{flag_id}/activity?page=2&limit=10",
        )
        self.assertEqual(first_page_json["previous"], None)

        # check the second page of data
        second_page_response = self.client.get(first_page_json["next"])
        self.assertEqual(second_page_response.status_code, status.HTTP_200_OK)
        second_page_json = second_page_response.json()

        self.assertEqual(
            # feature flag activity writes the flag key to the detail name
            [log_item["detail"]["name"] for log_item in second_page_json["results"]],
            ["4", "3", "2", "1", "0"],
        )
        self.assertEqual(second_page_json["next"], None)
        self.assertEqual(
            second_page_json["previous"],
            f"http://testserver/api/projects/{self.team.id}/feature_flags/{flag_id}/activity?page=1&limit=10",
        )

    def test_get_flags_with_specified_token(self):
        _, _, user = User.objects.bootstrap("Test", "team2@posthog.com", None)
        self.client.force_login(user)
        assert user.team is not None
        assert self.team is not None
        self.assertNotEqual(user.team.id, self.team.id)

        response_team_1 = self.client.get(f"/api/projects/@current/feature_flags")
        response_team_1_token = self.client.get(f"/api/projects/@current/feature_flags?token={user.team.api_token}")
        response_team_2 = self.client.get(f"/api/projects/@current/feature_flags?token={self.team.api_token}")

        self.assertEqual(response_team_1.json(), response_team_1_token.json())
        self.assertNotEqual(response_team_1.json(), response_team_2.json())

        response_invalid_token = self.client.get(f"/api/projects/@current/feature_flags?token=invalid")
        self.assertEqual(response_invalid_token.status_code, 401)

    def test_soft_delete_flag_renames_key_and_allows_reuse(self):
        # Create a flag with a soft-deleted experiment
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="flag1")
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)
        # Soft-delete flag: should rename key
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is True
        assert flag.key == f"flag1:deleted:{flag.id}"
        # Should now be able to create a new flag with the original key
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "Flag1", "key": "flag1"},
        )
        assert response.status_code == 201
        assert response.json()["key"] == "flag1"

    def test_soft_delete_can_be_reversed_by_patch(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="undo-flag")
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is True

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": False})
        assert response.status_code == 200
        flag = FeatureFlag.objects_including_soft_deleted.get(pk=flag.pk)
        assert flag.deleted is False
        assert flag.key == "undo-flag"

    def test_soft_delete_undo_restores_renamed_key(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="renamed-flag")
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.key == f"renamed-flag:deleted:{flag.id}"

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": False})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is False
        assert flag.key == "renamed-flag"

    def test_soft_delete_undo_suffixes_key_when_original_is_taken(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="taken-flag")
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)

        # Soft-delete renames the key to free it up
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.key == f"taken-flag:deleted:{flag.id}"

        # Another flag claims the original key
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="taken-flag")

        # Restoring falls back to a suffixed key instead of crashing
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": False})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is False
        assert flag.key == "taken-flag-2"

    def test_soft_delete_undo_suffixes_key_when_original_held_by_soft_deleted_flag(self):
        """The unique constraint covers all rows including soft-deleted ones,
        so restoring a flag must check against soft-deleted flags too."""
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="held-flag")
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)

        # Soft-delete renames the key
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.key == f"held-flag:deleted:{flag.id}"

        # Another flag claims the original key and is then soft-deleted itself
        blocker = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="held-flag")
        blocker.deleted = True
        blocker.save()

        # Restoring must still suffix because the DB constraint spans all rows
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": False})
        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is False
        assert flag.key == "held-flag-2"

    def test_rename_flag_to_key_held_by_soft_deleted_flag(self):
        # Create a flag, soft-delete it, then create another flag and rename it
        # to the key held by the soft-deleted flag.
        first = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="56397-delete-flag")
        other = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="56397-delete-flag-v2")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{first.id}/",
            {"deleted": True},
        )
        assert response.status_code == 200

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{other.id}/",
            {"key": "56397-delete-flag"},
        )
        assert response.status_code == 200, response.content
        other.refresh_from_db()
        assert other.key == "56397-delete-flag"
        # The soft-deleted flag should have been hard-deleted to free up the key.
        assert not FeatureFlag.objects_including_soft_deleted.filter(
            team=self.team, key="56397-delete-flag", deleted=True
        ).exists()

    def test_soft_delete_flag_blocked_with_running_experiment(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="flag2")
        experiment_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="My experiment",
            start_date=now(),
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 400
        assert (
            response.json()["detail"]
            == f'Cannot delete a feature flag that is linked to running experiment(s): "My experiment" (ID: {experiment_id}). Please stop the experiment(s) before deleting the flag.'
        )

    @parameterized.expand(
        [
            ("draft", None, None),
            ("stopped", now(), now()),
        ]
    )
    def test_soft_delete_flag_allowed_with_non_running_experiment(self, _name, start_date, end_date):
        # Draft and stopped experiments may keep the flag so their history is preserved;
        # deletion is allowed and the original key is freed up via the tombstone suffix.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key=f"{_name}-exp-flag")
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            start_date=start_date,
            end_date=end_date,
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.deleted is True
        assert flag.key == f"{_name}-exp-flag:deleted:{flag.id}"

    EXPERIMENT_FLAG_FILTERS = {
        "groups": [{"properties": [], "rollout_percentage": 100}],
        "multivariate": {
            "variants": [
                {"key": "control", "rollout_percentage": 50},
                {"key": "test", "rollout_percentage": 50},
            ]
        },
    }

    def test_remove_variants_blocked_with_running_experiment(self):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="exp-variants-flag", filters=self.EXPERIMENT_FLAG_FILTERS
        )
        experiment_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="My experiment",
            start_date=now(),
        )
        # The flag editor serializes a boolean flag as "multivariate": null.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {**self.EXPERIMENT_FLAG_FILTERS, "multivariate": None}},
        )
        assert response.status_code == 400
        assert (
            response.json()["detail"]
            == f"Cannot remove variant(s) 'control', 'test' from a feature flag that is linked to running experiment(s): \"My experiment\" (ID: {experiment_id}). Please stop the experiment(s) before removing variants."
        )
        flag.refresh_from_db()
        assert flag.filters["multivariate"] == self.EXPERIMENT_FLAG_FILTERS["multivariate"]

    def test_rename_variant_blocked_with_running_experiment(self):
        # A rename is a drop plus an add of a variant key, so it must be blocked too.
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="exp-rename-flag", filters=self.EXPERIMENT_FLAG_FILTERS
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="My experiment",
            start_date=now(),
        )
        renamed = {
            **self.EXPERIMENT_FLAG_FILTERS,
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 50},
                    {"key": "treatment", "rollout_percentage": 50},
                ]
            },
        }
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": renamed})
        assert response.status_code == 400
        assert "Cannot remove variant(s) 'test'" in response.json()["detail"]

    def test_add_variant_and_change_rollout_allowed_with_running_experiment(self):
        # Shipping a winner rewrites rollouts to 100/0 and keeps every key — additions
        # and rollout changes must pass.
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="exp-rollout-flag", filters=self.EXPERIMENT_FLAG_FILTERS
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="My experiment",
            start_date=now(),
        )
        reshaped = {
            **self.EXPERIMENT_FLAG_FILTERS,
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 0},
                    {"key": "test", "rollout_percentage": 100},
                    {"key": "extra", "rollout_percentage": 0},
                ]
            },
        }
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": reshaped})
        assert response.status_code == 200, response.content

    @parameterized.expand(
        [
            ("draft", None, None),
            ("stopped", now(), now()),
        ]
    )
    def test_remove_variants_allowed_with_non_running_experiment(self, _name, start_date, end_date):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=f"{_name}-variants-flag",
            filters=self.EXPERIMENT_FLAG_FILTERS,
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            start_date=start_date,
            end_date=end_date,
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {**self.EXPERIMENT_FLAG_FILTERS, "multivariate": None}},
        )
        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.filters.get("multivariate") is None

    def test_partial_update_keeps_variants_with_running_experiment(self):
        # Updates that don't touch multivariate merge the stored variants back in and
        # must pass — the experiments service flips flags through this serializer.
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="exp-partial-flag", filters=self.EXPERIMENT_FLAG_FILTERS
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="My experiment",
            start_date=now(),
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": [{"properties": [], "rollout_percentage": 50}]}, "active": True},
        )
        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.filters["multivariate"] == self.EXPERIMENT_FLAG_FILTERS["multivariate"]

    def test_soft_delete_flag_blocked_when_used_in_replay_settings(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-flag")
        # Set the flag as the session recording linked flag
        self.team.session_recording_linked_flag = {"id": flag.id, "key": flag.key}
        self.team.save()

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})
        assert response.status_code == 400
        assert (
            response.json()["detail"]
            == "This feature flag is used in session replay settings. Please remove it from replay settings before deleting."
        )

    @parameterized.expand(["string_form", "object_form", "object_form_with_a_stale_key"])
    def test_soft_delete_blocked_when_a_replay_trigger_group_gates_on_the_flag(self, stored_shape: str) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-flag")
        stored_by_shape: dict[str, Any] = {
            "string_form": flag.key,
            "object_form": {"id": flag.id, "key": flag.key, "variant": "test"},
            "object_form_with_a_stale_key": {"id": flag.id, "key": "what-it-used-to-be"},
        }
        stored_flag: Any = stored_by_shape[stored_shape]
        set_trigger_groups(self.team, {"flag": stored_flag})

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})

        assert response.status_code == 400
        assert (
            response.json()["detail"]
            == "This feature flag is used in session replay settings. Please remove it from replay settings before deleting."
        )

    @parameterized.expand(
        [
            ("key_only_appears_in_events", {"events": ["replay-flag"]}),
            ("another_flag_whose_key_starts_the_same", {"flag": "replay-flag-v2"}),
            ("group_gates_on_no_flag_at_all", {"urls": [{"url": "/checkout", "matching": "regex"}]}),
        ]
    )
    def test_soft_delete_allowed_when_no_replay_trigger_group_gates_on_the_flag(
        self, _name: str, conditions: dict[str, Any]
    ) -> None:
        # The probes have to reach `conditions.flag` exactly. A looser match would make flags that
        # merely share a prefix, or appear elsewhere in the group, permanently undeletable.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-flag")
        set_trigger_groups(self.team, conditions)

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": True})

        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.deleted is True

    @parameterized.expand(["linked_flag", "trigger_group"])
    def test_is_used_in_replay_settings_serializer_field(self, gated_by: str):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-flag")
        unrelated = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrelated-flag")

        def field_for(flag_id: int, listed: bool) -> bool:
            if listed:
                response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
                assert response.status_code == 200
                return next(f for f in response.json()["results"] if f["id"] == flag_id)["is_used_in_replay_settings"]
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/")
            assert response.status_code == 200
            return response.json()["is_used_in_replay_settings"]

        assert field_for(flag.id, listed=False) is False
        assert field_for(flag.id, listed=True) is False

        if gated_by == "linked_flag":
            set_linked_flag(self.team, {"id": flag.id, "key": flag.key})
        else:
            set_trigger_groups(self.team, {"flag": flag.key})

        assert field_for(flag.id, listed=False) is True
        assert field_for(flag.id, listed=True) is True
        assert field_for(unrelated.id, listed=True) is False

    def test_archive_flag_requires_disabled(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="enabled-flag", active=True)
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"archived": True})
        assert response.status_code == 400
        assert "Cannot archive an enabled feature flag" in response.json()["detail"]
        flag.refresh_from_db()
        assert flag.archived is False

    def test_archive_disabled_flag(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="disabled-flag", active=False)
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"archived": True})
        assert response.status_code == 200, response.content
        assert response.json()["archived"] is True
        assert response.json()["status"] == "ARCHIVED"
        flag.refresh_from_db()
        assert flag.archived is True

    def test_archive_and_disable_flag_in_one_request(self):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="enabled-flag", active=True)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"archived": True, "active": False}
        )
        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.archived is True
        assert flag.active is False

    def test_cannot_enable_archived_flag(self):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="archived-flag", active=False, archived=True
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"active": True})
        assert response.status_code == 400
        assert response.json()["detail"] == "Cannot enable an archived feature flag. Unarchive it first."

    def test_unarchive_flag_stays_disabled(self):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="archived-flag", active=False, archived=True
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"archived": False})
        assert response.status_code == 200, response.content
        flag.refresh_from_db()
        assert flag.archived is False
        assert flag.active is False

    @parameterized.expand(
        [
            ("default", "", True, False),
            ("archived_true", "?archived=true", False, True),
            ("archived_false", "?archived=false", True, False),
        ]
    )
    def test_list_archived_filtering(self, _name, query, expect_visible, expect_archived):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="visible-flag")
        FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="archived-flag", active=False, archived=True
        )
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{query}")
        assert response.status_code == 200
        keys = {flag["key"] for flag in response.json()["results"]}
        assert ("visible-flag" in keys) is expect_visible
        assert ("archived-flag" in keys) is expect_archived

    @parameterized.expand(
        [
            ("default", "", {"visible-flag"}),
            ("deleted_false", "?deleted=false", {"visible-flag"}),
            # A flag archived before its delete is listed too, without asking for archived flags.
            ("deleted_true", "?deleted=true", {"deleted-flag", "archived-deleted-flag"}),
            ("deleted_and_search", "?deleted=true&search=archived", {"archived-deleted-flag"}),
            # An explicit archived value still narrows the deleted list.
            ("deleted_and_archived_false", "?deleted=true&archived=false", {"deleted-flag"}),
            ("deleted_and_archived_true", "?deleted=true&archived=true", {"archived-deleted-flag"}),
            ("archived_true_hides_deleted", "?archived=true", set()),
        ]
    )
    def test_list_deleted_filtering(self, _name, query, expected_keys):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="visible-flag")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="deleted-flag", deleted=True)
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="archived-deleted-flag",
            active=False,
            archived=True,
            deleted=True,
        )
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{query}")
        assert response.status_code == 200
        assert {flag["key"] for flag in response.json()["results"]} == expected_keys
        assert response.json()["count"] == len(expected_keys)

    def test_list_ids_returns_exactly_the_requested_flags(self):
        listed = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="listed-flag")
        archived = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="archived-flag", active=False, archived=True
        )
        deleted = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="deleted-flag", deleted=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrequested-flag")

        ids = ",".join(str(flag.id) for flag in (listed, archived, deleted))
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?ids={ids}&search=nothing")

        assert response.status_code == 200, response.json()
        assert {flag["key"] for flag in response.json()["results"]} == {"listed-flag", "archived-flag"}

    def test_list_ids_rejects_more_than_the_limit(self):
        ids = ",".join(str(flag_id) for flag_id in range(1, 202))
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?ids={ids}")

        assert response.status_code == 400

    def test_list_excluded_tags_filtering(self):
        for key, tags in [
            ("deprecated-flag", ["deprecated"]),
            ("multi-tag-flag", ["deprecated", "app"]),
            ("app-flag", ["app"]),
            ("untagged-flag", []),
        ]:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {
                    "key": key,
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                    "tags": tags,
                },
                format="json",
            )
            assert response.status_code == 201, response.content

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/?excluded_tags={json.dumps(['deprecated'])}"
        )
        assert response.status_code == 200
        keys = {flag["key"] for flag in response.json()["results"]}
        assert "deprecated-flag" not in keys
        assert "multi-tag-flag" not in keys
        assert {"app-flag", "untagged-flag"} <= keys

    @parameterized.expand(
        [
            ("tags_mixed_case", "tags", ["Finance"], {"finance-flag"}),
            ("tags_upper_case_with_whitespace", "tags", [" FINANCE "], {"finance-flag"}),
            ("excluded_tags_mixed_case", "excluded_tags", ["Finance"], {"untagged-flag"}),
        ]
    )
    def test_list_tag_filters_match_stored_tag_names(self, _name, param, tags, expected_keys):
        for key, flag_tags in [("finance-flag", ["finance"]), ("untagged-flag", [])]:
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {
                    "key": key,
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                    "tags": flag_tags,
                },
                format="json",
            )
            assert response.status_code == 201, response.content

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/", {param: json.dumps(tags)})
        assert response.status_code == 200
        keys = {flag["key"] for flag in response.json()["results"]}
        assert keys & {"finance-flag", "untagged-flag"} == expected_keys

    @parameterized.expand(
        [
            ("filtered", "?eligible_for_experiment=true", {"eligible-flag", "control-second-flag"}),
            ("unfiltered", "", {"eligible-flag", "control-second-flag", "single-variant-flag"}),
        ]
    )
    def test_list_eligible_for_experiment_filtering(self, _name, query, expected_keys):
        for key, variants in [
            (
                "eligible-flag",
                [
                    {"key": "control", "name": "Control", "rollout_percentage": 50},
                    {"key": "test", "name": "Test", "rollout_percentage": 50},
                ],
            ),
            (
                # Eligibility is variant count only; control need not be first.
                "control-second-flag",
                [
                    {"key": "test", "name": "Test", "rollout_percentage": 50},
                    {"key": "control", "name": "Control", "rollout_percentage": 50},
                ],
            ),
            ("single-variant-flag", [{"key": "control", "name": "Control", "rollout_percentage": 100}]),
        ]:
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=key,
                filters={
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {"variants": variants},
                },
            )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{query}")

        assert response.status_code == 200
        keys = {flag["key"] for flag in response.json()["results"]}
        assert keys & {"eligible-flag", "control-second-flag", "single-variant-flag"} == expected_keys

    @parameterized.expand(
        [
            ("with_contexts", "true", {"flag-with-contexts"}),
            ("without_contexts", "false", {"flag-without-contexts"}),
        ]
    )
    def test_list_has_evaluation_contexts_filtering(self, _name, param_value, expected_keys):
        from products.feature_flags.backend.models.evaluation_context import (
            EvaluationContext,
            FeatureFlagEvaluationContext,
        )

        flag_with_contexts = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="flag-with-contexts")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="flag-without-contexts")
        evaluation_context = EvaluationContext.objects.create(name="app", team=self.team)
        FeatureFlagEvaluationContext.objects.create(
            feature_flag=flag_with_contexts, evaluation_context=evaluation_context
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?has_evaluation_contexts={param_value}")

        assert response.status_code == 200
        keys = {flag["key"] for flag in response.json()["results"]}
        assert keys & {"flag-with-contexts", "flag-without-contexts"} == expected_keys

    def test_getting_flags_is_not_nplus1(self) -> None:
        def create_flag_targeting_a_new_cohort(i: int) -> None:
            cohort = Cohort.objects.create(
                team=self.team,
                name=f"cohort_{i}",
                groups=[{"properties": [{"key": "email", "value": "@posthog.com", "type": "person"}]}],
            )
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                data={
                    "name": f"flag",
                    "key": f"flag_{i}",
                    "filters": {
                        "groups": [
                            {
                                "properties": [{"key": "id", "type": "cohort", "value": cohort.pk}],
                                "rollout_percentage": 5,
                            }
                        ]
                    },
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        create_flag_targeting_a_new_cohort(0)

        with self.assertNumQueries(FuzzyInt(15, 16)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        for i in range(1, 5):
            create_flag_targeting_a_new_cohort(i)

        # Query count should stay constant regardless of flag and cohort count (no N+1)
        with self.assertNumQueries(FuzzyInt(15, 16)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_getting_flags_with_no_creator(self) -> None:
        FeatureFlag.objects.all().delete()

        self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "name": f"flag",
                "key": f"flag_0",
                "filters": {"groups": [{"rollout_percentage": 5}]},
            },
            format="json",
        ).json()

        FeatureFlag.objects.create(
            created_by=None,
            team=self.team,
            key="flag_role_access",
            name="Flag role access",
        )

        with self.assertNumQueries(FuzzyInt(14, 15)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(len(response.json()["results"]), 2)
            sorted_results = sorted(response.json()["results"], key=lambda x: x["key"])
            self.assertEqual(sorted_results[1]["created_by"], None)
            self.assertEqual(sorted_results[1]["key"], "flag_role_access")

    def test_getting_flags_with_surveys_is_not_nplus1(self) -> None:
        """
        Test that loading feature flags with linked surveys doesn't cause N+1 queries.

        Reproduces the conditions from Zendesk #40875 where a customer
        had 59 feature flags, all with linked surveys, causing 10+ second page loads.

        The issue was that SurveyAPISerializer accesses related objects
        (linked_flag.key, targeting_flag.key, internal_targeting_flag.key,
        and survey.actions.all()) which caused N+1 query problems without
        proper prefetching.
        """
        # Create 5 flags with linked surveys
        for i in range(5):
            flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                name=f"Flag {i}",
                filters={"groups": [{"rollout_percentage": 100}]},
            )
            Survey.objects.create(
                team=self.team,
                created_by=self.user,
                name=f"Survey {i}",
                type="popover",
                linked_flag=flag,
                questions=[{"type": "open", "question": f"What do you think about flag {i}?"}],
            )

        # Capture query count with 5 flags
        with self.assertNumQueries(FuzzyInt(15, 19)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(len(response.json()["results"]), 5)

        # Add 25 more flags with surveys (total 30)
        for i in range(5, 30):
            flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                name=f"Flag {i}",
                filters={"groups": [{"rollout_percentage": 100}]},
            )
            Survey.objects.create(
                team=self.team,
                created_by=self.user,
                name=f"Survey {i}",
                type="popover",
                linked_flag=flag,
                questions=[{"type": "open", "question": f"What do you think about flag {i}?"}],
            )

        # Query count should remain similar (not scale linearly with flag count)
        with self.assertNumQueries(FuzzyInt(15, 18)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(len(response.json()["results"]), 30)

    def test_getting_flags_with_surveys_and_targeting(self) -> None:
        """
        Test edge case: surveys with targeting flags and internal targeting flags.

        This tests the case where surveys have additional flag relationships
        that also need to be prefetched.
        """
        # Create a main flag
        main_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="main_flag",
            name="Main Flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        # Create targeting flags
        targeting_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="targeting_flag",
            name="Targeting Flag",
            filters={"groups": [{"rollout_percentage": 50}]},
        )

        internal_targeting_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="internal_targeting_flag",
            name="Internal Targeting Flag",
            filters={"groups": [{"rollout_percentage": 25}]},
        )

        # Create survey with all flag relationships
        Survey.objects.create(
            team=self.team,
            created_by=self.user,
            name="Complex Survey",
            type="popover",
            linked_flag=main_flag,
            targeting_flag=targeting_flag,
            internal_targeting_flag=internal_targeting_flag,
            questions=[{"type": "open", "question": "Complex survey question?"}],
        )

        # Should not cause extra queries for the targeting flags
        with self.assertNumQueries(FuzzyInt(15, 21)):
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            # Should include main_flag but not targeting flags (they're filtered out)
            results = response.json()["results"]
            result_keys = [r["key"] for r in results]
            self.assertIn("main_flag", result_keys)
            # targeting_flag and internal_targeting_flag should be excluded
            # (they're survey-specific and filtered out from the main list)

    @parameterized.expand(
        [
            ("no_group_type_mapping", None, "group", "groups"),
            ("named_group_type", "organization", "Company", "Companies"),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_update_group_feature_flag_key_updates_usage_dashboard(
        self, _name, group_type, expected_singular, expected_plural, mock_report_user_action
    ):
        if group_type is not None:
            create_group_type_mapping(
                team=self.team,
                project_id=self.team.project_id,
                group_type=group_type,
                group_type_index=0,
                name_singular=expected_singular,
                name_plural=expected_plural,
            )
        create = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Group feature",
                "key": "group-feature",
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [{"rollout_percentage": 50}],
                },
            },
            format="json",
        )
        self.assertEqual(create.status_code, status.HTTP_201_CREATED)
        flag_id = create.json()["id"]
        self._generate_usage_dashboard(flag_id)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                "key": "renamed-group-feature",
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [{"rollout_percentage": 50}],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        dashboard = FeatureFlag.objects.get(id=flag_id).usage_dashboard
        assert dashboard is not None
        assert dashboard.tiles is not None
        tiles = sorted(
            dashboard.tiles.all(),
            key=lambda x: str(x.insight.name if x.insight is not None else ""),
        )

        expected_properties = [
            {"key": "$feature_flag", "type": "event", "value": "renamed-group-feature", "operator": "exact"},
            {"key": "$group_0", "type": "event", "value": "is_set", "operator": "is_set"},
        ]

        assert tiles[0].insight is not None
        total_volume_query = cast(dict[str, Any], tiles[0].insight.query)
        self.assertEqual(total_volume_query["source"]["properties"]["values"][0]["values"], expected_properties)

        assert tiles[1].insight is not None
        unique_calls_query = cast(dict[str, Any], tiles[1].insight.query)
        self.assertEqual(unique_calls_query["source"]["properties"]["values"][0]["values"], expected_properties)
        self.assertEqual(tiles[1].insight.name, f"Feature Flag calls made by unique {expected_plural} per variant")
        self.assertEqual(
            tiles[1].insight.description,
            f"Shows the number of unique {expected_singular} calls made on feature flag per variant with key: renamed-group-feature",
        )

    @patch("products.feature_flags.backend.flag_analytics.CACHE_BUCKET_SIZE", 10)
    def test_local_evaluation_billing_analytics_for_regular_feature_flag_list(self):
        FeatureFlag.objects.all().delete()

        # old style feature flags
        FeatureFlag.objects.create(
            name="Beta feature",
            key="beta-feature",
            team=self.team,
            filters={"properties": [{"key": "beta-property", "value": "beta-value"}]},
            created_by=self.user,
        )
        # and inactive flag
        FeatureFlag.objects.create(
            name="Inactive feature",
            key="inactive-flag",
            team=self.team,
            active=False,
            filters={"properties": []},
            created_by=self.user,
        )

        client = redis.get_client()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X", user=self.user, scopes=["*"], secure_value=hash_key_value(personal_api_key)
        )

        # request made while logged in, via client cookie auth
        response = self.client.get(f"/api/feature_flag?token={self.team.api_token}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["count"], 2)

        # shouldn't add to local eval requests
        self.assertEqual(client.hgetall(f"posthog:local_evaluation_requests:{self.team.pk}"), {})
        self.assertIsNone(client.hget("posthog:django_local_evaluation_usage", str(self.team.pk)))

        self.client.logout()
        # `local_evaluation` is called by logged out clients!

        with time_machine.travel("2022-05-07 12:23:07", tick=False):
            # missing API key
            response = self.client.get(f"/api/feature_flag?token={self.team.api_token}")
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertEqual(client.hgetall(f"posthog:local_evaluation_requests:{self.team.pk}"), {})

            response = self.client.get(f"/api/feature_flag/")
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertEqual(client.hgetall(f"posthog:local_evaluation_requests:{self.team.pk}"), {})
            self.assertIsNone(client.hget("posthog:django_local_evaluation_usage", str(self.team.pk)))

            response = self.client.get(
                f"/api/feature_flag/?token={self.team.api_token}",
                headers={"authorization": f"Bearer {personal_api_key}"},
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                client.hgetall(f"posthog:local_evaluation_requests:{self.team.pk}"),
                {b"165192618": b"1"},
            )
            self.assertEqual(client.hget("posthog:django_local_evaluation_usage", str(self.team.pk)), b"1")

            for _ in range(4):
                response = self.client.get(
                    f"/api/feature_flag/?token={self.team.api_token}",
                    headers={"authorization": f"Bearer {personal_api_key}"},
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)

            self.assertEqual(
                client.hgetall(f"posthog:local_evaluation_requests:{self.team.pk}"),
                {b"165192618": b"5"},
            )
            self.assertEqual(client.hget("posthog:django_local_evaluation_usage", str(self.team.pk)), b"5")

    @parameterized.expand(
        [
            ("malformed_relative", "6hed", "is_date_before"),
            ("malformed_absolute", "1234-02-993284", "is_date_after"),
            ("malformed_exact", "not-a-date", "is_date_exact"),
        ]
    )
    def test_create_flag_with_invalid_date(self, _name, invalid_date, operator):
        resp = self._create_flag_with_properties(
            "date-flag",
            [
                {
                    "key": "created_for",
                    "type": "person",
                    "value": invalid_date,
                    "operator": operator,
                }
            ],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "cross_field.date_value_not_parseable",
                "detail": f"groups[0].properties[0].value: Invalid date value: {invalid_date}.",
                "attr": "filters",
            }.items(),
            resp.json().items(),
        )

    @parameterized.expand(
        [
            ("between", "between"),
            ("not_between", "not_between"),
            ("is_cleaned_path_exact", "is_cleaned_path_exact"),
        ]
    )
    def test_cant_create_flag_with_unsupported_operator(self, _name, operator):
        resp = self._create_flag_with_properties(
            "unsupported-op-flag",
            [{"key": "age", "type": "person", "value": "test", "operator": operator}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(resp.json()["code"], "structural.groups[].properties[].operator.invalid_choice")
        self.assertIn(operator, resp.json()["detail"])

    @parameterized.expand(
        [
            ("between", "between"),
            ("not_between", "not_between"),
            ("is_cleaned_path_exact", "is_cleaned_path_exact"),
        ]
    )
    def test_cant_update_flag_with_unsupported_operator(self, _name, operator):
        flag = self._create_flag_with_properties(
            f"flag-to-update-{_name}",
            [{"key": "age", "type": "person", "value": "test", "operator": "exact"}],
        )
        resp = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.json()['id']}/",
            {
                "filters": {
                    "groups": [
                        {"properties": [{"key": "age", "type": "person", "value": "test", "operator": operator}]}
                    ]
                }
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.json()["code"], "structural.groups[].properties[].operator.invalid_choice")
        self.assertIn(operator, resp.json()["detail"])

    @parameterized.expand(
        [
            ("min_to_gte", "min", "gte"),
            ("max_to_lte", "max", "lte"),
        ]
    )
    def test_create_flag_aliases_operator(self, _name, input_op, saved_op):
        resp = self._create_flag_with_properties(
            f"alias-flag-{_name}",
            [{"key": "age", "type": "person", "value": "10", "operator": input_op}],
        )
        saved_operator = resp.json()["filters"]["groups"][0]["properties"][0]["operator"]
        self.assertEqual(saved_operator, saved_op)

    @parameterized.expand(
        [
            ("min_to_gte", "min", "gte"),
            ("max_to_lte", "max", "lte"),
        ]
    )
    def test_update_flag_aliases_operator(self, _name, input_op, saved_op):
        flag = self._create_flag_with_properties(
            f"flag-alias-update-{_name}",
            [{"key": "age", "type": "person", "value": "5", "operator": "exact"}],
        )
        resp = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.json()['id']}/",
            {
                "filters": {
                    "groups": [{"properties": [{"key": "age", "type": "person", "value": "10", "operator": input_op}]}]
                }
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        saved_operator = resp.json()["filters"]["groups"][0]["properties"][0]["operator"]
        self.assertEqual(saved_operator, saved_op)

    @parameterized.expand(
        [
            ("not_a_string", "semver_gt", 123),
            ("list_value", "semver_eq", ["1.2.3"]),
            ("invalid_format", "semver_lt", "not-semver"),
            ("empty_string", "semver_gte", ""),
            ("tilde_invalid", "semver_tilde", "abc"),
            ("caret_invalid", "semver_caret", "x.y.z"),
            ("wildcard_invalid", "semver_wildcard", ""),
        ]
    )
    def test_create_flag_with_invalid_semver_value(self, _name, operator, value):
        resp = self._create_flag_with_properties(
            "semver-flag",
            [{"key": "app_version", "type": "person", "value": value, "operator": operator}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(resp.json()["code"], "cross_field.semver_value_invalid")

    @parameterized.expand(
        [
            ("eq", "semver_eq", "1.2.3"),
            ("neq", "semver_neq", "2.0.0"),
            ("gt", "semver_gt", "1.0"),
            ("gte", "semver_gte", "0.1.0"),
            ("lt", "semver_lt", "10.20.30"),
            ("lte", "semver_lte", "1.0.0"),
            ("tilde", "semver_tilde", "1.2.3"),
            ("tilde_bare_major", "semver_tilde", "1"),
            ("caret", "semver_caret", "0.2.3"),
            ("wildcard", "semver_wildcard", "1.2.*"),
        ]
    )
    def test_create_flag_with_valid_semver_value(self, _name, operator, value):
        self._create_flag_with_properties(
            f"semver-flag-{_name}",
            [{"key": "app_version", "type": "person", "value": value, "operator": operator}],
            expected_status=status.HTTP_201_CREATED,
        )

    @parameterized.expand(
        [
            ("scalar_string", "icontains_multi", "just-a-string"),
            ("integer", "not_icontains_multi", 42),
        ]
    )
    def test_create_flag_with_invalid_multi_contains_value(self, _name, operator, value):
        resp = self._create_flag_with_properties(
            "multi-flag",
            [{"key": "url", "type": "person", "value": value, "operator": operator}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(resp.json()["code"], "cross_field.operator_requires_list_value")
        self.assertIn("requires a list", resp.json()["detail"])

    @parameterized.expand(
        [
            ("icontains_multi_list", "icontains_multi", ["foo", "bar"]),
            ("not_icontains_multi_list", "not_icontains_multi", ["baz"]),
        ]
    )
    def test_create_flag_with_valid_multi_contains_value(self, _name, operator, value):
        self._create_flag_with_properties(
            f"multi-flag-{_name}",
            [{"key": "url", "type": "person", "value": value, "operator": operator}],
            expected_status=status.HTTP_201_CREATED,
        )

    def _unusable_cohort_id(self, cohort_state: str) -> int | float | str:
        if cohort_state == "missing":
            return (Cohort.objects.order_by("-id").values_list("id", flat=True).first() or 0) + 1
        if cohort_state == "malformed":
            return "not-an-id"
        if cohort_state == "boolean":
            # A live cohort with id 1 is what a boolean value would wrongly resolve to.
            Cohort.objects.update_or_create(pk=1, defaults={"team": self.team, "name": "First cohort"})
            return True
        if cohort_state == "fractional":
            # int() would truncate the value to this live cohort's id.
            return Cohort.objects.create(team=self.team, name="Live cohort").id + 0.5
        return Cohort.objects.create(
            team=self.team,
            name=None if cohort_state == "deleted_unnamed" else "Retired cohort",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"key": "email", "type": "person", "value": "@example.com", "operator": "icontains"}],
                }
            },
            deleted=True,
        ).id

    @staticmethod
    def _cohort_condition_filters(cohort_id: int | float | str) -> dict[str, Any]:
        return {"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort_id}]}]}

    @staticmethod
    def _unusable_cohort_detail(cohort_state: str, cohort_id: int | float | str) -> str:
        if cohort_state in ("missing", "malformed", "boolean", "fractional"):
            return f"Cohort with id {cohort_id} does not exist"
        label = (
            f"Cohort with id {cohort_id}"
            if cohort_state == "deleted_unnamed"
            else f"Cohort 'Retired cohort' (ID {cohort_id})"
        )
        return f"{label} has been deleted. Restore the cohort, choose another cohort, or remove this condition."

    @parameterized.expand(
        [
            ("missing_post", "missing", "post"),
            ("fractional_post", "fractional", "post"),
            ("deleted_post", "deleted", "post"),
            ("deleted_patch", "deleted", "patch"),
            ("deleted_unnamed_post", "deleted_unnamed", "post"),
        ]
    )
    def test_writing_filters_with_missing_or_deleted_cohort_is_rejected(
        self, _name: str, cohort_state: str, method: str
    ) -> None:
        cohort_id = self._unusable_cohort_id(cohort_state)
        filters = self._cohort_condition_filters(cohort_id)
        url = f"/api/projects/{self.team.id}/feature_flags/"
        if method == "patch":
            flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="cohort-flag", filters=filters)
            response = self.client.patch(f"{url}{flag.id}/", {"filters": filters}, format="json")
        else:
            response = self.client.post(url, {"key": "cohort-flag", "filters": filters}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "cohort_does_not_exist",
                "detail": self._unusable_cohort_detail(cohort_state, cohort_id),
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    @parameterized.expand(
        [(mode, mode, "deleted") for mode in (*TURN_ON_MODES, "restore_disabled", "unarchive", "form_encoded_enable")]
        + [
            ("patch_missing_cohort", "patch", "missing"),
            ("patch_malformed_cohort", "patch", "malformed"),
            ("patch_boolean_cohort", "patch", "boolean"),
        ]
    )
    def test_enabling_restoring_or_unarchiving_checks_stored_cohorts(
        self, _name: str, mode: str, cohort_state: str
    ) -> None:
        cohort_id = self._unusable_cohort_id(cohort_state)
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="cohort-flag",
            filters=self._cohort_condition_filters(cohort_id),
            active=mode == "restore",
            deleted=mode in ("restore", "restore_disabled"),
            archived=mode == "unarchive",
            version=7,
        )
        url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"

        if mode == "restore_disabled":
            response = self.client.patch(url, {"deleted": False}, format="json")
        elif mode == "unarchive":
            response = self.client.post(f"{url}unarchive/", {}, format="json")
        elif mode == "form_encoded_enable":
            # A form-encoded `filters` value parses as empty, so the request's filters carry no cohort check.
            response = self.client.patch(
                url, data="active=true&filters=ignored", content_type="application/x-www-form-urlencoded"
            )
        else:
            response = turn_flag_on(self.client, url, mode)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertLessEqual(
            {
                "code": "cohort_does_not_exist",
                "detail": self._unusable_cohort_detail(cohort_state, cohort_id),
                "attr": "filters",
            }.items(),
            response.json().items(),
        )
        flag.refresh_from_db()
        self.assertEqual(flag.version, 7)

    @parameterized.expand([("disable",), ("archive",), ("delete",), ("delete_archived",), ("rename_archived",)])
    def test_restrictive_writes_succeed_with_stored_deleted_cohort(self, action: str) -> None:
        archived = action.endswith("_archived")
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="cohort-flag",
            filters=self._cohort_condition_filters(self._unusable_cohort_id("deleted")),
            active=not archived,
            archived=archived,
        )
        url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"
        if action.startswith("delete"):
            response = self.client.patch(url, {"deleted": True}, format="json")
        elif action == "rename_archived":
            response = self.client.patch(url, {"name": "Renamed"}, format="json")
        else:
            response = self.client.post(f"{url}{action}/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def test_deleted_flag_restores_after_its_missing_cohort_condition_is_removed(self) -> None:
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="cohort-flag",
            filters=self._cohort_condition_filters(self._unusable_cohort_id("missing")),
            active=True,
            deleted=True,
        )
        url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"

        edit = self.client.patch(
            url, {"filters": {"groups": [{"properties": [], "rollout_percentage": 100}]}}, format="json"
        )
        self.assertEqual(edit.status_code, status.HTTP_200_OK, edit.content)
        restore = self.client.patch(url, {"deleted": False}, format="json")
        self.assertEqual(restore.status_code, status.HTTP_200_OK, restore.content)

        flag.refresh_from_db()
        self.assertFalse(flag.deleted)

    def _cohort_of_another_member(self, *, deleted: bool = False, hidden: bool = True) -> Cohort:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        # A cohort's creator keeps access, so another member creates the targeted cohort.
        owner_email = "cohort-owner@example.com"
        cohort = Cohort.objects.create(
            team=self.team,
            name="Private cohort",
            deleted=deleted,
            groups=[{"properties": [{"key": "email", "value": "x@example.com", "type": "person"}]}],
            created_by=User.objects.filter(email=owner_email).first() or self._create_user(owner_email),
        )
        if hidden:
            create_access_control(
                team_id=self.team.id,
                resource="cohort",
                resource_id=str(cohort.pk),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        return cohort

    @parameterized.expand(
        [
            ("create", "create", True, 400),
            ("add_group", "add_group", True, 400),
            ("negate", "negate", True, 400),
            ("retarget_to_hidden", "retarget_to_hidden", True, 400),
            ("rename", "rename", True, 200),
            ("resend_filters_from_get", "resend_filters_from_get", True, 200),
            ("resend_legacy_filters_from_get", "resend_legacy_filters_from_get", True, 200),
            ("resend_legacy_filters_from_get_unenforced", "resend_legacy_filters_from_get", True, 200, False),
            (
                "resend_legacy_filters_with_encrypted_payloads",
                "resend_legacy_filters_with_encrypted_payloads",
                True,
                200,
            ),
            ("resend_without_display_keys", "resend_without_display_keys", True, 200),
            ("resend_with_explicit_in_operator", "resend_with_explicit_in_operator", True, 200),
            ("add_condition_to_every_group", "add_condition_to_every_group", True, 200),
            ("edit_cohort_group", "edit_cohort_group", True, 200),
            ("edit_cohort_group_rollout", "edit_cohort_group_rollout", True, 200),
            ("edit_other_group", "edit_other_group", True, 200),
            ("remove_other_group", "remove_other_group", True, 200),
            ("reorder_groups", "reorder_groups", True, 200),
            ("add_variants", "add_variants", True, 200),
            ("retarget_to_viewable", "retarget_to_viewable", True, 200),
            ("enable", "enable", True, 200),
            ("restore", "restore", True, 200),
            ("change_key", "change_key", True, 200),
            # The evaluator matches only an absent, `in`, or `not_in` operator, so the stored condition matches nobody.
            ("fix_empty_operator", "fix_empty_operator", True, 400),
            ("clear_conditions_with_list_operator", "clear_conditions_with_list_operator", True, 200),
            ("clear_conditions_with_list_aggregation", "clear_conditions_with_list_aggregation", True, 200),
            ("resend_alias_operator", "resend_alias_operator", True, 200, False),
            # The evaluator rejects a boolean index, so `false` and 0 differ even though Python hashes them alike.
            ("fix_boolean_aggregation", "fix_boolean_aggregation", True, 400, False),
            ("fix_boolean_group_type_index", "fix_boolean_group_type_index", True, 400, False),
            # The evaluator reads group_type_index as an i32.
            ("fix_out_of_range_group_type_index", "fix_out_of_range_group_type_index", True, 400, False),
            ("resend_with_explicit_false_negation", "resend_with_explicit_false_negation", True, 200),
            ("viewable_create", "create", False, 201),
            ("viewable_add_group", "add_group", False, 200),
        ]
    )
    def test_adding_a_reference_to_a_cohort_requires_view_access(
        self, _name: str, save: str, hidden: bool, expected_status: int, filters_rules_enforced: bool = True
    ) -> None:
        cohort = self._cohort_of_another_member(hidden=hidden)
        viewable = Cohort.objects.create(
            team=self.team,
            name="Viewable cohort",
            groups=[{"properties": [{"key": "email", "value": "y@example.com", "type": "person"}]}],
            created_by=self.user,
        )
        cohort_condition: dict[str, Any] = {"key": "id", "type": "cohort", "value": cohort.pk}
        stored_operator = {
            "fix_empty_operator": "",
            "clear_conditions_with_list_operator": ["in"],
            "resend_alias_operator": "min",
        }.get(save)
        stored_cohort_condition = (
            cohort_condition if stored_operator is None else {**cohort_condition, "operator": stored_operator}
        )
        stored_group_type_index = {
            "fix_boolean_group_type_index": True,
            "fix_out_of_range_group_type_index": 2**31,
        }.get(save)
        if stored_group_type_index is not None:
            stored_cohort_condition = {**stored_cohort_condition, "group_type_index": stored_group_type_index}
        email_condition = {"key": "email", "type": "person", "value": "@example.com", "operator": "icontains"}
        cohort_group: dict[str, Any] = {
            "properties": [stored_cohort_condition, email_condition],
            "rollout_percentage": 100,
        }
        if save == "clear_conditions_with_list_aggregation":
            cohort_group["aggregation_group_type_index"] = [0]
        if save == "fix_boolean_aggregation":
            cohort_group["aggregation_group_type_index"] = False
        if save.startswith("resend_legacy"):
            # Validation turns the "min" alias into "gte" and can drop the unknown key, so the resent group
            # differs from the stored one.
            age_condition = {"key": "age", "type": "person", "value": 18, "operator": "min"}
            cohort_group = {**cohort_group, "properties": [cohort_condition, age_condition], "legacy_key": "x"}
        if save == "resend_without_display_keys":
            cohort_group = {
                **cohort_group,
                "properties": [{**cohort_condition, "label": "Customers"}, email_condition],
                "sort_key": "group-a",
            }
        other_group: dict[str, Any] = {"properties": [email_condition], "rollout_percentage": 50}
        stored_filters: dict[str, Any] = {"groups": [cohort_group, other_group]}
        encrypted = save == "resend_legacy_filters_with_encrypted_payloads"
        if encrypted:
            stored_filters["payloads"] = {"true": "not-a-valid-fernet-token"}
        url = f"/api/projects/{self.team.id}/feature_flags/"
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="cohort-flag",
            filters=stored_filters,
            has_encrypted_payloads=encrypted,
            is_remote_configuration=encrypted,
            deleted=save == "restore",
            active=save != "enable",
        )
        flag_url = f"{url}{flag.id}/"

        def with_cohort_condition(condition: dict[str, Any]) -> dict[str, Any]:
            return {"groups": [{**cohort_group, "properties": [condition, email_condition]}, other_group]}

        if save == "create":
            response = self.client.post(url, {"key": "new-flag", "filters": {"groups": [cohort_group]}}, format="json")
        elif save == "add_group":
            whole_cohort = {"properties": [cohort_condition], "rollout_percentage": 100}
            filters = {"groups": [cohort_group, other_group, whole_cohort]}
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "negate":
            filters = with_cohort_condition({**cohort_condition, "operator": "not_in"})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "retarget_to_hidden":
            other_hidden = self._cohort_of_another_member()
            filters = with_cohort_condition({**cohort_condition, "value": other_hidden.pk})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
            # The error names the cohort that the save adds.
            cohort = other_hidden
        elif save == "fix_boolean_aggregation":
            filters = {"groups": [{**cohort_group, "aggregation_group_type_index": 0}, other_group]}
            with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set()):
                response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save in ("fix_boolean_group_type_index", "fix_out_of_range_group_type_index"):
            with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set()):
                response = self.client.patch(
                    flag_url, {"filters": with_cohort_condition(cohort_condition)}, format="json"
                )
        elif save == "resend_with_explicit_false_negation":
            filters = with_cohort_condition({**cohort_condition, "negation": False})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "fix_empty_operator":
            filters = with_cohort_condition({**cohort_condition, "operator": "in"})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save in ("clear_conditions_with_list_operator", "clear_conditions_with_list_aggregation"):
            response = self.client.patch(flag_url, {"filters": {"groups": []}}, format="json")
        elif save == "resend_with_explicit_in_operator":
            filters = with_cohort_condition({**cohort_condition, "operator": "in"})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "retarget_to_viewable":
            filters = with_cohort_condition({**cohort_condition, "value": viewable.pk})
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "add_condition_to_every_group":
            # An experiment freeze adds a condition on its snapshot cohort to every group.
            snapshot_condition = {"key": "id", "type": "cohort", "value": viewable.pk}
            filters = {
                "groups": [
                    {**group, "properties": [*group["properties"], snapshot_condition]}
                    for group in (cohort_group, other_group)
                ]
            }
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "edit_cohort_group":
            filters = {"groups": [{**cohort_group, "properties": [cohort_condition]}, other_group]}
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "edit_cohort_group_rollout":
            filters = {"groups": [{**cohort_group, "rollout_percentage": 10}, other_group]}
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "edit_other_group":
            filters = {"groups": [cohort_group, {**other_group, "rollout_percentage": 75}]}
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "remove_other_group":
            response = self.client.patch(flag_url, {"filters": {"groups": [cohort_group]}}, format="json")
        elif save == "reorder_groups":
            filters = {"groups": [other_group, cohort_group]}
            response = self.client.patch(flag_url, {"filters": filters}, format="json")
        elif save == "add_variants":
            variant_filters = {
                "groups": [cohort_group, other_group],
                "multivariate": {"variants": [{"key": "test", "rollout_percentage": 100}]},
            }
            response = self.client.patch(flag_url, {"filters": variant_filters}, format="json")
        elif save == "enable":
            response = self.client.patch(flag_url, {"active": True}, format="json")
        elif save == "restore":
            response = self.client.patch(flag_url, {"deleted": False}, format="json")
        elif save == "change_key":
            response = self.client.patch(flag_url, {"key": "renamed-cohort-flag"}, format="json")
        elif save == "rename":
            response = self.client.patch(flag_url, {"name": "Renamed"}, format="json")
        else:
            filters = self.client.get(flag_url).json()["filters"]
            if save == "resend_without_display_keys":
                for group in filters["groups"]:
                    group.pop("sort_key", None)
                    for prop in group["properties"]:
                        prop.pop("label", None)
            with override_settings(
                FEATURE_FLAG_FILTERS_ENFORCED_RULES=settings.FEATURE_FLAG_FILTERS_ENFORCED_RULES
                if filters_rules_enforced
                else set()
            ):
                response = self.client.patch(flag_url, {"name": "Renamed", "filters": filters}, format="json")

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 400:
            self.assertLessEqual(
                {
                    "code": "cohort_access_denied",
                    "detail": f"You don't have access to cohort with id {cohort.pk}. Choose another cohort or remove this condition.",
                    "attr": "filters",
                }.items(),
                response.json().items(),
            )
            self.assertNotIn("Private cohort", response.content.decode())

    @parameterized.expand(
        [
            ("reference_removed_concurrently", True, {"groups": []}, 400),
            ("reference_removed_concurrently_under_empty_filters", True, {"groups": []}, 400, True),
            ("unrelated_concurrent_edit", True, None, 200),
            ("viewable_reference_removed_concurrently", False, {"groups": []}, 200),
        ]
    )
    def test_cohort_reference_check_decides_on_the_locked_flag(
        self,
        _name: str,
        hidden: bool,
        concurrent_filters: dict[str, Any] | None,
        expected_status: int,
        send_empty_filters: bool = False,
    ) -> None:
        cohort = self._cohort_of_another_member(hidden=hidden)
        cohort_group = {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}], "rollout_percentage": 100}
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="raced-flag", filters={"groups": [cohort_group]}
        )
        flag_url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"
        # Empty filters keep the stored targeting, so the write carries the filters loaded before the lock.
        resent_filters = {} if send_empty_filters else self.client.get(flag_url).json()["filters"]
        concurrent_change = {"filters": concurrent_filters} if concurrent_filters is not None else {"name": "Other"}
        validate = FeatureFlagSerializer.validate

        # The resend keeps the stored reference when it validates. A concurrent writer then changes the
        # flag before the update takes the row lock.
        def validate_then_race(serializer: FeatureFlagSerializer, attrs: dict[str, Any]) -> dict[str, Any]:
            attrs = validate(serializer, attrs)
            FeatureFlag.objects.filter(pk=flag.pk).update(**concurrent_change)
            return attrs

        with patch.object(FeatureFlagSerializer, "validate", validate_then_race):
            response = self.client.patch(flag_url, {"filters": resent_filters}, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == 400:
            assert response.json()["code"] == "cohort_access_denied"
            assert cohort.name not in response.json()["detail"]

    @parameterized.expand([("unchanged_filters", False, 200), ("changed_filters_on_a_deleted_cohort", True, 400)])
    def test_stale_save_ignores_a_removed_hidden_reference_only_when_filters_are_unchanged(
        self, _name: str, change_filters: bool, expected_status: int
    ) -> None:
        cohort = self._cohort_of_another_member()
        # The test stores the filters in the shape an API save writes, so the resent filters can equal the opened ones.
        cohort_group = {
            "properties": [{"key": "id", "type": "cohort", "value": cohort.pk}],
            "rollout_percentage": 100,
            "aggregation_group_type_index": None,
        }
        stored_filters = {"groups": [cohort_group], "aggregation_group_type_index": None}
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="stale-flag", filters=stored_filters
        )
        flag_url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"
        opened = self.client.get(flag_url).json()
        # The version merge drops filters only when they equal `original_flag`'s. Validation strips display keys.
        for group in opened["filters"]["groups"]:
            for prop in group["properties"]:
                prop.pop("cohort_name", None)
        unrelated_filters = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=unrelated_filters, version=opened["version"] + 1)
        filters = copy.deepcopy(opened["filters"])
        if change_filters:
            Cohort.objects.filter(pk=cohort.pk).update(deleted=True)
            filters["groups"][0]["rollout_percentage"] = 50

        response = self.client.patch(
            flag_url,
            {"name": "Renamed", "filters": filters, "version": opened["version"], "original_flag": opened},
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        flag.refresh_from_db()
        if change_filters:
            assert response.json()["code"] == "cohort_access_denied"
        else:
            assert (flag.name, flag.filters) == ("Renamed", unrelated_filters)

    @parameterized.expand([("no_version", {}, 1), ("version_zero_on_a_null_version", {"version": 0}, None)])
    def test_current_save_cannot_borrow_a_reference_from_its_original_flag(
        self, _name: str, sent_version: dict[str, Any], stored_version: int | None
    ) -> None:
        hidden = self._cohort_of_another_member()
        # An event-based cohort fails a later validation step, so that step's error would answer first.
        hidden.filters = {
            "properties": {
                "type": "AND",
                "values": [
                    {
                        "key": "$pageview",
                        "event_type": "events",
                        "time_value": 2,
                        "time_interval": "week",
                        "value": "performed_event_first_time",
                        "type": "behavioral",
                    }
                ],
            }
        }
        hidden.save()
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="unversioned-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        # update() reads a null version as 0, so version 0 is current.
        FeatureFlag.objects.filter(pk=flag.pk).update(version=stored_version)
        hidden_filters = {"groups": [{"properties": [{"key": "id", "type": "cohort", "value": hidden.pk}]}]}

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": hidden_filters, "original_flag": {"filters": hidden_filters}, **sent_version},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert response.json()["code"] == "cohort_access_denied"

    @parameterized.expand([("unchanged_group",), ("dependency",)])
    def test_event_based_cohort_error_hides_name_of_cohort_the_member_cannot_view(self, reached_through: str) -> None:
        hidden = self._cohort_of_another_member()
        hidden.filters = {
            "properties": {
                "type": "AND",
                "values": [
                    {
                        "key": "$pageview",
                        "event_type": "events",
                        "time_value": 2,
                        "time_interval": "week",
                        "value": "performed_event_first_time",
                        "type": "behavioral",
                    }
                ],
            }
        }
        hidden.save()
        url = f"/api/projects/{self.team.id}/feature_flags/"
        if reached_through == "dependency":
            outer = Cohort.objects.create(
                team=self.team,
                name="Outer cohort",
                groups=[{"properties": [{"key": "id", "value": hidden.pk, "type": "cohort"}]}],
                created_by=self.user,
            )
            response = self.client.post(
                url, {"key": "new-flag", "filters": self._cohort_condition_filters(outer.pk)}, format="json"
            )
        else:
            filters = self._cohort_condition_filters(hidden.pk)
            flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="cohort-flag", filters=filters)
            response = self.client.patch(f"{url}{flag.id}/", {"name": "Renamed", "filters": filters}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(
            response.json()["detail"],
            f"Cohort with id {hidden.pk} has an event-based condition and cannot be used in feature flags.",
        )

    @parameterized.expand([("inherited_to_person", 400), ("unchanged_resend", 200)])
    def test_group_aggregation_change_requires_view_access(self, save: str, expected_status: int) -> None:
        cohort = self._cohort_of_another_member()
        group = {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}], "rollout_percentage": 100}
        stored_group = group if save == "inherited_to_person" else {**group, "aggregation_group_type_index": None}
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="cohort-flag",
            filters={"aggregation_group_type_index": 0, "groups": [stored_group]},
        )
        flag_url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"
        if save == "inherited_to_person":
            filters = {"aggregation_group_type_index": 0, "groups": [{**group, "aggregation_group_type_index": None}]}
        else:
            filters = self.client.get(flag_url).json()["filters"]

        response = self.client.patch(flag_url, {"name": "Renamed", "filters": filters}, format="json")

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "cohort_access_denied")

    def test_system_write_targets_a_cohort_without_a_view_check(self) -> None:
        cohort = self._cohort_of_another_member()

        flag = create_flag(
            {"key": "system-flag", "filters": self._cohort_condition_filters(cohort.pk)}, team=self.team, user=None
        )

        self.assertEqual(flag.filters["groups"][0]["properties"][0]["value"], cohort.pk)

    @parameterized.expand([("filters", {}), ("restore", {"deleted": True}), ("enable", {"active": False})])
    def test_deleted_cohort_error_hides_name_of_cohort_the_member_cannot_view(
        self, save: str, stored_state: dict[str, Any]
    ) -> None:
        cohort = self._cohort_of_another_member(deleted=True)
        filters = self._cohort_condition_filters(cohort.pk)
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="cohort-flag", filters=filters, **stored_state
        )
        payload: dict[str, Any] = {"filters": filters, "name": "Renamed"}
        if save == "restore":
            payload = {"deleted": False}
        elif save == "enable":
            payload = {"active": True}

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(
            response.json()["detail"],
            f"Cohort with id {cohort.pk} has been deleted. Restore the cohort, choose another cohort, or remove this condition.",
        )

    def test_validation_payloads(self):
        self._create_flag_with_properties(
            "person-flag",
            [
                {
                    "key": "email",
                    "type": "person",
                    "value": "@posthog.com",
                    "operator": "icontains",
                }
            ],
            payloads={"true": 300},
            expected_status=status.HTTP_201_CREATED,
        )
        self._create_flag_with_properties(
            "person-flag",
            [
                {
                    "key": "email",
                    "type": "person",
                    "value": "@posthog.com",
                    "operator": "icontains",
                }
            ],
            payloads={"some-fake-key": 300},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                    "payloads": {"first-variant": {"some": "payload"}},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                    "payloads": {
                        "first-variant": {"some": "payload"},
                        "fourth-variant": {"some": "payload"},
                    },
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Multivariate feature",
                "key": "multivariate-feature",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {
                        "variants": [
                            {
                                "key": "first-variant",
                                "name": "First Variant",
                                "rollout_percentage": 50,
                            },
                            {
                                "key": "second-variant",
                                "name": "Second Variant",
                                "rollout_percentage": 25,
                            },
                            {
                                "key": "third-variant",
                                "name": "Third Variant",
                                "rollout_percentage": 25,
                            },
                        ]
                    },
                    "payloads": {"first-variant": {"some": "payload"}, "true": 2500},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        valid_json_payload = self._create_flag_with_properties(
            "json-flag",
            [{"key": "key", "value": "value", "type": "person"}],
            payloads={"true": json.dumps({"key": "value"})},
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(valid_json_payload.status_code, status.HTTP_201_CREATED)

        invalid_json_payload = self._create_flag_with_properties(
            "invalid-json-flag",
            [{"key": "key", "value": "value", "type": "person"}],
            payloads={"true": "{invalid_json}"},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(invalid_json_payload.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(invalid_json_payload.json()["detail"], "payloads: Payload for key 'true' is not valid JSON.")

        non_string_payload = self._create_flag_with_properties(
            "non-string-json-flag",
            [{"key": "key", "value": "value", "type": "person"}],
            payloads={"true": {"key": "value"}},
            expected_status=status.HTTP_201_CREATED,
        )
        self.assertEqual(non_string_payload.status_code, status.HTTP_201_CREATED)
        # Object payloads should be normalized to JSON strings
        stored_payload = non_string_payload.json()["filters"]["payloads"]["true"]
        self.assertIsInstance(stored_payload, str)
        self.assertEqual(json.loads(stored_payload), {"key": "value"})

    @parameterized.expand(
        [
            ("number", 42),
            ("boolean", True),
            ("null", None),
            ("array", [1, 2, 3]),
        ]
    )
    def test_non_string_payloads_are_normalized_to_json_strings(self, name, raw_value):
        # Other valid JSON types (number, boolean, null, array) are accepted and
        # normalized to JSON strings, matching how object payloads are stored.
        response = self._create_flag_with_properties(
            f"{name}-payload-flag",
            [{"key": "key", "value": "value", "type": "person"}],
            payloads={"true": raw_value},
            expected_status=status.HTTP_201_CREATED,
        )
        stored = response.json()["filters"]["payloads"]["true"]
        self.assertIsInstance(stored, str)
        self.assertEqual(json.loads(stored), raw_value)

    @parameterized.expand(
        [
            ("empty", ""),
            ("whitespace", "   "),
        ]
    )
    def test_blank_string_payloads_are_rejected(self, name, blank_value):
        # An empty or whitespace-only string isn't valid JSON (the common "user cleared
        # the field" case), so it's rejected rather than coerced.
        response = self._create_flag_with_properties(
            f"{name}-payload-flag",
            [{"key": "key", "value": "value", "type": "person"}],
            payloads={"true": blank_value},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "payloads: Payload for key 'true' is not valid JSON.")

    def test_creating_feature_flag_with_behavioral_cohort(self):
        cohort_valid_for_ff = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "nomatchihope", "type": "person"}]}],
            name="cohort1",
        )

        cohort_not_valid_for_ff = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 2,
                            "time_interval": "week",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        },
                        {"key": "email", "value": "test@posthog.com", "type": "person"},
                    ],
                }
            },
            name="cohort2",
        )

        cohort_request = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort_not_valid_for_ff.id}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'cohort2' has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            cohort_request.json().items(),
        )

        cohort_request = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort_valid_for_ff.id}],
            expected_status=status.HTTP_201_CREATED,
        )
        flag_id = cohort_request.json()["id"]
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            {
                "name": "Updated name",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "id",
                                    "type": "cohort",
                                    "value": cohort_not_valid_for_ff.id,
                                }
                            ],
                        }
                    ]
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'cohort2' has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    @parameterized.expand(
        [
            (
                "multiple_times_suffixed_value",
                {
                    "key": "$pageview",
                    "type": "behavioral",
                    "value": "performed_event_multiple_times",
                    "negation": False,
                    "operator": "gte",
                    "event_type": "events",
                    "time_value": 3650,
                    "time_interval": "day",
                    "operator_value": 1,
                },
                "performed_event_multiple",
            ),
            (
                "bytecode_only_unbounded_condition",
                {
                    "key": "$pageview",
                    "type": "behavioral",
                    "value": "performed_event",
                    "bytecode": ["_H", 1, 32, "$pageview", 32, "event", 1, 1, 11],
                    "negation": False,
                    "event_type": "events",
                    "conditionHash": "f9c616030a87e68f",
                    "event_filters": [
                        {"key": "$current_url", "type": "event", "value": "some-path", "operator": "icontains"}
                    ],
                },
                "performed_event",
            ),
        ]
    )
    def test_creating_feature_flag_with_realtime_style_behavioral_leaf_is_rejected(
        self, _name, behavioral_leaf, expected_condition_value
    ):
        # Regression: both of these leaf shapes used to raise inside Property(**leaf) and
        # get silently dropped by _parse_properties, so cohort.properties.flat came back
        # with no behavioral property and this guard never fired — letting the flag save
        # succeed even with realtime-cohort-flag-targeting off.
        cohort = Cohort.objects.create(
            team=self.team,
            filters={"properties": {"type": "AND", "values": [behavioral_leaf]}},
            name="realtime-behavioral-cohort",
        )

        response = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": f"Cohort 'realtime-behavioral-cohort' has an event-based condition on '$pageview' ({expected_condition_value}) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    def test_creating_feature_flag_with_unrecognized_behavioral_value_cohort_is_still_rejected(self) -> None:
        # Regression: the guard used to decide whether to run at all by checking
        # `cohort.properties.flat` for a behavioral property. A leaf with a value that
        # Property.__init__ doesn't recognize fails to parse and is dropped from `.flat`
        # (see test_property.py's unknown_behavioral_value case), so `.flat` alone would
        # find nothing behavioral and skip the guard entirely -- reproducing the exact
        # silent-bypass bug this PR fixes, just for a value it doesn't special-case.
        # cohort._has_filter_type("behavioral") reads the raw filter JSON instead, so it
        # still detects the leaf and the guard still fires, with a generic message since
        # no behavioral property survived to describe.
        cohort = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "type": "behavioral",
                            "value": "not_a_real_behavior",
                            "event_type": "events",
                        }
                    ],
                }
            },
            name="unrecognized-behavioral-cohort",
        )

        response = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'unrecognized-behavioral-cohort' has an event-based condition and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    def test_creating_feature_flag_with_legacy_groups_behavioral_cohort_is_rejected(self) -> None:
        # Regression: cohort._has_filter_type("behavioral") only walks the `filters` JSON
        # tree. Cohorts still using the deprecated `groups` field (no `filters` set) build
        # their behavioral Property objects through a different path (Cohort.properties'
        # groups-to-properties fallback), which _has_filter_type never sees. Gating solely
        # on _has_filter_type would silently skip this guard for such a cohort -- reopening
        # the exact bypass this PR fixes, just for the legacy storage format instead of an
        # unparsable leaf shape.
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"event_id": "$pageview", "days": 30}],
            name="legacy-groups-behavioral-cohort",
        )

        response = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'legacy-groups-behavioral-cohort' has an event-based condition on '$pageview' (performed_event) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            response.json().items(),
        )

    def test_creating_feature_flag_with_static_snapshot_cohort_that_preserves_behavioral_filters(self) -> None:
        cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "event_type": "events",
                            "explicit_datetime": "-14d",
                            "key": "$pageview",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        }
                    ],
                }
            },
        )

        self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=status.HTTP_201_CREATED,
        )

    def test_creating_feature_flag_with_cohort_depending_on_static_snapshot_cohort(self) -> None:
        behavioral_cohort = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "event_type": "events",
                            "explicit_datetime": "-14d",
                            "key": "$pageview",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        }
                    ],
                }
            },
        )
        static_cohort = Cohort.objects.create(
            team=self.team,
            is_static=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"key": "id", "type": "cohort", "value": behavioral_cohort.id}],
                }
            },
        )
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "id", "type": "cohort", "value": static_cohort.id}]}],
        )

        self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=status.HTTP_201_CREATED,
        )

    def test_creating_feature_flag_with_nested_behavioral_cohort(self):
        cohort_not_valid_for_ff = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 2,
                            "time_interval": "week",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        },
                        {"key": "email", "value": "test@posthog.com", "type": "person"},
                    ],
                }
            },
            name="cohort-behavioural",
        )

        nested_cohort_not_valid_for_ff = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "id",
                            "value": cohort_not_valid_for_ff.pk,
                            "type": "cohort",
                        }
                    ]
                }
            ],
            name="cohort-not-behavioural",
        )

        cohort_request = self._create_flag_with_properties(
            "cohort-flag",
            [
                {
                    "key": "id",
                    "type": "cohort",
                    "value": nested_cohort_not_valid_for_ff.id,
                }
            ],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'cohort-behavioural' has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            cohort_request.json().items(),
        )

        cohort_request = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort_not_valid_for_ff.id}],
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "behavioral_cohort_found",
                "detail": "Cohort 'cohort-behavioural' has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in feature flags.",
                "attr": "filters",
            }.items(),
            cohort_request.json().items(),
        )

    @parameterized.expand(
        [
            (
                "realtime_backfilled_flag_on",
                CohortType.REALTIME,
                True,
                True,
                status.HTTP_201_CREATED,
                None,
                None,
            ),
            (
                "realtime_not_backfilled_flag_on",
                CohortType.REALTIME,
                False,
                True,
                status.HTTP_400_BAD_REQUEST,
                "realtime_cohort_not_ready",
                "isn't ready for feature flags yet. Preparing a cohort usually takes under 30 minutes.",
            ),
            (
                "non_realtime_flag_on",
                None,
                False,
                True,
                status.HTTP_400_BAD_REQUEST,
                "behavioral_cohort_found",
                "isn't a real-time cohort, so feature flags can't target it. Open the cohort's page to see why it isn't real-time.",
            ),
            (
                "realtime_backfilled_flag_off",
                CohortType.REALTIME,
                True,
                False,
                status.HTTP_400_BAD_REQUEST,
                "behavioral_cohort_found",
                "has an event-based condition on '$pageview' (performed_event_first_time) and cannot be used in feature flags.",
            ),
            (
                "realtime_off",
                CohortType.REALTIME,
                True,
                True,
                status.HTTP_400_BAD_REQUEST,
                "realtime_cohort_not_ready",
                "Real-time is off for cohort",
            ),
        ]
    )
    # The env list is the one source of access where the rollout flag still decides.
    @override_settings(REALTIME_COHORT_TEAM_ALLOWLIST="all")
    @patch("products.feature_flags.backend.realtime_targeting.feature_enabled_or_false")
    @patch("products.feature_flags.backend.api.feature_flag.feature_enabled_or_false")
    def test_behavioral_cohort_flag_validation(
        self,
        _name,
        cohort_type,
        is_backfilled,
        flag_enabled,
        expected_status,
        expected_code,
        expected_detail_fragment,
        mock_feature_enabled,
        mock_realtime_gate,
    ):
        def gate_enabled_for_request_project(key, _distinct_id, *, groups, group_properties, **_kwargs):
            if key != REALTIME_COHORT_FLAG_TARGETING_FLAG:
                return flag_enabled
            return (
                flag_enabled
                and groups["project"] == str(self.team.uuid)
                and group_properties["project"]["id"] == self.team.id
            )

        mock_feature_enabled.side_effect = gate_enabled_for_request_project
        mock_realtime_gate.side_effect = gate_enabled_for_request_project

        cohort_kwargs: dict[str, Any] = {
            "team": self.team,
            "name": "test-cohort",
            "filters": {
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 2,
                            "time_interval": "week",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        },
                    ],
                }
            },
        }
        if cohort_type is not None:
            cohort_kwargs["cohort_type"] = cohort_type
        if cohort_type == CohortType.REALTIME and _name != "realtime_off":
            cohort_kwargs["realtime_enabled_at"] = datetime.now(tz=UTC)
        if is_backfilled:
            cohort_kwargs["last_backfill_person_properties_at"] = datetime.now(tz=UTC)
            cohort_kwargs["last_backfill_events_at"] = datetime.now(tz=UTC)

        cohort = Cohort.objects.create(**cohort_kwargs)

        response = self._create_flag_with_properties(
            "cohort-flag",
            [{"key": "id", "type": "cohort", "value": cohort.id}],
            expected_status=expected_status,
        )
        self.assertEqual(response.status_code, expected_status)

        if expected_detail_fragment is not None:
            self.assertEqual(expected_code, response.json()["code"])
            self.assertIn(expected_detail_fragment, response.json()["detail"])

    def test_snapshot_cohort_referencing_behavioral_cohort_is_allowed_in_flag(self):
        # A snapshot cohort is is_static=True but retains its populating criteria,
        # which can reference another (behavioral) cohort. The dependency walk must
        # be skipped for static cohorts so the referenced behavioral cohort doesn't
        # block flag creation — matching the Rust engine, whose extract_dependencies
        # returns an empty set for static cohorts.
        behavioral_cohort = Cohort.objects.create(
            team=self.team,
            name="behavioral-dep",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "key": "$pageview",
                            "event_type": "events",
                            "time_value": 2,
                            "time_interval": "week",
                            "value": "performed_event_first_time",
                            "type": "behavioral",
                        },
                    ],
                }
            },
        )
        snapshot_cohort = Cohort.objects.create(
            team=self.team,
            name="snapshot",
            is_static=True,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {"key": "id", "type": "cohort", "value": behavioral_cohort.id},
                    ],
                }
            },
        )

        self._create_flag_with_properties(
            "snapshot-cohort-flag",
            [{"key": "id", "type": "cohort", "value": snapshot_cohort.id}],
            expected_status=status.HTTP_201_CREATED,
        )

    def test_validation_group_properties(self):
        groups_request = self._create_flag_with_properties(
            "groups-flag",
            [
                {
                    "key": "industry",
                    "value": "finance",
                    "type": "group",
                    "group_type_index": 0,
                }
            ],
            aggregation_group_type_index=0,
        )
        self.assertEqual(groups_request.status_code, status.HTTP_201_CREATED)

        illegal_groups_request = self._create_flag_with_properties(
            "illegal-groups-flag",
            [
                {
                    "key": "industry",
                    "value": "finance",
                    "type": "group",
                    "group_type_index": 0,
                }
            ],
            aggregation_group_type_index=3,
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            illegal_groups_request.json(),
            {
                "type": "validation_error",
                "code": "cross_field.group_property_type_index_mismatch",
                "detail": "groups[0].properties[0]: Group properties must match the condition set's group type.",
                "attr": "filters",
            },
            "services/mcp/src/tools/featureFlags/updateFeatureFlagHooks.ts matches this code (GROUP_TYPE_MISMATCH) "
            "and the `groups[i].properties[j]: ` prefix (PROPERTY_REJECTION) to add a recovery step to the "
            "update-feature-flag error. If either changes, update that hook and "
            "services/mcp/tests/unit/update-feature-flag-preserving-groups.test.ts, then this assertion.",
        )

        person_request = self._create_flag_with_properties(
            "person-flag",
            [
                {
                    "key": "email",
                    "type": "person",
                    "value": "@posthog.com",
                    "operator": "icontains",
                }
            ],
            aggregation_group_type_index=0,
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            person_request.json(),
            {
                "type": "validation_error",
                "code": "cross_field.group_aggregation_property_type",
                "detail": "groups[0].properties[0]: Group-aggregated conditions can only use group properties.",
                "attr": "filters",
            },
        )

    def test_mixed_aggregation_types_across_condition_sets(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Mixed aggregation flag",
                "key": "mixed-aggregation-flag",
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 50,
                            "aggregation_group_type_index": None,  # Person aggregation
                        },
                        {
                            "properties": [],
                            "rollout_percentage": 50,
                            "aggregation_group_type_index": 0,  # Group aggregation
                        },
                    ]
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Flag-level aggregation is None when condition sets have mixed aggregation types
        self.assertIsNone(response.json()["filters"]["aggregation_group_type_index"])
        # Each condition set retains its own aggregation type
        groups = response.json()["filters"]["groups"]
        self.assertIsNone(groups[0]["aggregation_group_type_index"])
        self.assertEqual(groups[1]["aggregation_group_type_index"], 0)

    def test_mixed_aggregation_round_trip(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        create_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Round-trip flag",
                "key": "round-trip-mixed",
                "filters": {
                    "groups": [
                        {"properties": [], "rollout_percentage": 50, "aggregation_group_type_index": None},
                        {"properties": [], "rollout_percentage": 75, "aggregation_group_type_index": 0},
                    ]
                },
            },
            format="json",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)

        get_response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{create_response.json()['id']}/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        filters = get_response.json()["filters"]
        self.assertIsNone(filters["aggregation_group_type_index"])
        self.assertIsNone(filters["groups"][0]["aggregation_group_type_index"])
        self.assertEqual(filters["groups"][1]["aggregation_group_type_index"], 0)

    def test_mixed_aggregation_with_properties(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Mixed flag with properties",
                "key": "mixed-with-props",
                "filters": {
                    "groups": [
                        {
                            "properties": [
                                {"key": "email", "value": ["user@example.com"], "operator": "exact", "type": "person"}
                            ],
                            "rollout_percentage": 100,
                            "aggregation_group_type_index": None,
                        },
                        {
                            "properties": [
                                {
                                    "key": "created_at",
                                    "value": "2026-03-10",
                                    "operator": "is_date_after",
                                    "type": "group",
                                    "group_type_index": 0,
                                }
                            ],
                            "rollout_percentage": 100,
                            "aggregation_group_type_index": 0,
                        },
                    ]
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        groups = response.json()["filters"]["groups"]
        self.assertIsNone(groups[0]["aggregation_group_type_index"])
        self.assertEqual(groups[1]["aggregation_group_type_index"], 0)

    def test_patch_uniform_flag_to_mixed(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        # Create a uniform person-aggregated flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="uniform-to-mixed",
            name="Uniform flag",
            filters={
                "groups": [
                    {"properties": [], "rollout_percentage": 100, "aggregation_group_type_index": None},
                ]
            },
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "filters": {
                    "groups": [
                        {"properties": [], "rollout_percentage": 50, "aggregation_group_type_index": None},
                        {"properties": [], "rollout_percentage": 75, "aggregation_group_type_index": 0},
                    ]
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Flag-level aggregation collapses to None once condition sets are mixed
        filters = response.json()["filters"]
        self.assertIsNone(filters["aggregation_group_type_index"])
        # Each condition set retains its own aggregation type
        self.assertIsNone(filters["groups"][0]["aggregation_group_type_index"])
        self.assertEqual(filters["groups"][1]["aggregation_group_type_index"], 0)

    def test_per_condition_aggregation_normalization(self):
        """Test that flag-level aggregation is distributed to condition sets without one"""
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Normalized aggregation flag",
                "key": "normalized-aggregation-flag",
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [
                        {"properties": [], "rollout_percentage": 100},
                    ],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        result = response.json()
        # Flag-level should be preserved
        self.assertEqual(result["filters"]["aggregation_group_type_index"], 0)
        # Condition set should have inherited the flag-level value
        self.assertEqual(result["filters"]["groups"][0]["aggregation_group_type_index"], 0)

    def test_per_condition_aggregation_roundtrip(self):
        """Test that per-condition aggregation values persist through create/read"""
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        # Create with explicit per-condition value
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Per-condition aggregation flag",
                "key": "per-condition-aggregation-flag",
                "filters": {
                    "groups": [
                        {
                            "properties": [],
                            "rollout_percentage": 100,
                            "aggregation_group_type_index": 0,
                        },
                    ],
                },
            },
            format="json",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        flag_id = create_response.json()["id"]

        # Read it back
        get_response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        result = get_response.json()

        # Both flag-level and condition-level should be present and consistent
        self.assertEqual(result["filters"]["aggregation_group_type_index"], 0)
        self.assertEqual(result["filters"]["groups"][0]["aggregation_group_type_index"], 0)

    def test_validation_empty_groups(self):
        """Test that creating a flag with empty groups raises validation error"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Empty groups flag",
                "key": "empty-groups-flag",
                "filters": {"groups": []},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Feature flags must have at least one condition set (group).",
                "attr": "filters",
            },
        )

    def test_create_without_filters_persists_groups_invariant(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"name": "No filters flag", "key": "no-filters-flag"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.filters, {"groups": []})

    def test_validation_groups_with_empty_properties_allowed(self):
        """Test that creating a flag with groups having empty properties but valid rollout is allowed"""
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Valid flag with empty properties",
                "key": "valid-empty-properties",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_validation_empty_groups_allowed_on_update(self):
        """Test that updating an existing flag with empty groups is allowed (for scheduled changes)"""
        # First create a valid flag
        flag = FeatureFlag.objects.create(
            name="Test flag",
            key="test-flag-update",
            team=self.team,
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Now try to update it with empty groups (this should be allowed)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": []}},
            format="json",
        )
        # Should succeed since it's an update, not creation
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            # name, bucketing_identifier, ensure_experience_continuity, expected_status
            ("device_with_persist_blocked", "device_id", True, status.HTTP_400_BAD_REQUEST),
            ("device_without_persist_allowed", "device_id", False, status.HTTP_201_CREATED),
        ]
    )
    def test_validation_device_bucketing_create(
        self, _name: str, bucketing_identifier: str, ensure_experience_continuity: bool, expected_status: int
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": f"Device bucketing {_name}",
                "key": f"device-{_name.replace('_', '-')}-flag",
                "bucketing_identifier": bucketing_identifier,
                "ensure_experience_continuity": ensure_experience_continuity,
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertIn("Cannot enable 'persist across authentication steps'", response.json()["detail"])

    @parameterized.expand(
        [
            # name, initial_persist, patch_payload, expected_status
            (
                "grandfathered_combination_can_save",
                True,
                {"name": "Updated grandfathered flag"},
                status.HTTP_200_OK,
            ),
            (
                "enabling_persist_on_device_flag_blocked",
                False,
                {"ensure_experience_continuity": True},
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_validation_device_bucketing_update(
        self, _name: str, initial_persist: bool, patch_payload: dict, expected_status: int
    ):
        flag = FeatureFlag.objects.create(
            name=f"Existing flag {_name}",
            key=f"existing-{_name.replace('_', '-')}",
            team=self.team,
            created_by=self.user,
            bucketing_identifier="device_id",
            ensure_experience_continuity=initial_persist,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            patch_payload,
            format="json",
        )
        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertIn("Cannot enable 'persist across authentication steps'", response.json()["detail"])

    def test_validation_device_bucketing_blocked_for_surveys_creation_context(self):
        # Locks in the validation reorder: device_id + persist must be rejected even for the
        # surveys creation_context, which has its own early return in validate(). Without the
        # hoist, this combination would slip through for survey-created flags.
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Survey-created device persist flag",
                "key": "survey-device-persist-flag",
                "creation_context": "surveys",
                "bucketing_identifier": "device_id",
                "ensure_experience_continuity": True,
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Cannot enable 'persist across authentication steps'", response.json()["detail"])

    def _create_flag_with_properties(
        self,
        name: str,
        properties,
        team_id: Optional[int] = None,
        expected_status: int = status.HTTP_201_CREATED,
        **kwargs,
    ):
        if team_id is None:
            team_id = self.team.id

        create_response = self.client.post(
            f"/api/projects/{team_id}/feature_flags/",
            data={
                "name": name,
                "key": name,
                "filters": {**kwargs, "groups": [{"properties": properties}]},
            },
            format="json",
        )
        self.assertEqual(create_response.status_code, expected_status)
        return create_response

    def _get_feature_flag_activity(
        self,
        flag_id: Optional[int] = None,
        team_id: Optional[int] = None,
        expected_status: int = status.HTTP_200_OK,
    ):
        if team_id is None:
            team_id = self.team.id

        if flag_id:
            url = f"/api/projects/{team_id}/feature_flags/{flag_id}/activity"
        else:
            url = f"/api/projects/{team_id}/feature_flags/activity"

        activity = self.client.get(url)
        self.assertEqual(activity.status_code, expected_status)
        if activity.status_code == status.HTTP_404_NOT_FOUND:
            return None
        return activity.json()

    def assert_feature_flag_activity(self, flag_id: Optional[int], expected: list[dict]):
        activity_response = self._get_feature_flag_activity(flag_id)

        activity: list[dict] = activity_response["results"]
        for item in activity:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)
        self.maxDiff = None
        assert activity == expected

    def test_patch_api_as_form_data(self):
        another_feature_flag = FeatureFlag.objects.create(
            team=self.team,
            name="some feature",
            key="some-feature",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": None,
            },
            active=True,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{another_feature_flag.pk}/",
            data="active=False&name=replaced",
            content_type="application/x-www-form-urlencoded",
        )

        self.assertEqual(response.status_code, 200)
        updated_flag = FeatureFlag.objects.get(pk=another_feature_flag.pk)
        self.assertEqual(updated_flag.active, False)
        self.assertEqual(updated_flag.name, "replaced")
        self.assertEqual(
            updated_flag.filters,
            {
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": None,
            },
        )

    def test_get_flags_dont_return_survey_targeting_flags(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        survey = self.client.post(
            f"/api/projects/{self.team.id}/surveys/",
            data={
                "name": "Notebooks power users survey",
                "type": "popover",
                "questions": [
                    {
                        "type": "open",
                        "question": "What would you want to improve from notebooks?",
                    }
                ],
                "targeting_flag_filters": {
                    "groups": [
                        {
                            "variant": None,
                            "rollout_percentage": None,
                            "properties": [
                                {
                                    "key": "billing_plan",
                                    "value": ["cloud"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
                "conditions": {"url": "https://app.posthog.com/notebooks"},
            },
            format="json",
        )
        assert FeatureFlag.objects.filter(id=survey.json()["targeting_flag"]["id"]).exists()

        flags_list = self.client.get(f"/api/projects/@current/feature_flags")
        response = flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["id"] is not survey.json()["targeting_flag"]["id"]

    def test_get_flags_dont_return_product_tour_internal_targeting_flags(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")

        internal_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="product-tour-targeting-test-tour-abc123",
            filters={"groups": [{"rollout_percentage": 100}]},
        )
        ProductTour.objects.create(
            team=self.team,
            name="Test Tour",
            content={"steps": []},
            internal_targeting_flag=internal_flag,
        )

        flags_list = self.client.get("/api/projects/@current/feature_flags")
        response = flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "red_button"

    def test_get_flags_with_active_and_created_by_id_filters(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        another_user = User.objects.create(email="foo@bar.com")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="blue_button")
        FeatureFlag.objects.create(team=self.team, created_by=another_user, key="orange_button", active=False)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="green_button", active=False)

        filtered_flags_list = self.client.get(
            f"/api/projects/@current/feature_flags?created_by_id={self.user.id}&active=false"
        )
        response = filtered_flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "green_button"

    @parameterized.expand(
        [
            # (name, format_filter, expected_keys)
            ("json_list", lambda ids: json.dumps([ids[0], ids[1]]), {"red_button", "blue_button"}),
            ("comma_separated", lambda ids: f"{ids[0]},{ids[2]}", {"red_button", "orange_button"}),
            ("single_id", lambda ids: str(ids[1]), {"blue_button"}),
            ("no_match", lambda ids: json.dumps([ids[3]]), set()),
        ]
    )
    def test_get_flags_with_multiple_created_by_id_filter(self, _name, format_filter, expected_keys):
        another_user = User.objects.create(email="foo@bar.com")
        third_user = User.objects.create(email="baz@bar.com")
        unrelated_user = User.objects.create(email="nobody@bar.com")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        FeatureFlag.objects.create(team=self.team, created_by=another_user, key="blue_button")
        FeatureFlag.objects.create(team=self.team, created_by=third_user, key="orange_button")

        ids = [self.user.id, another_user.id, third_user.id, unrelated_user.id]
        response = self.client.get(f"/api/projects/@current/feature_flags?created_by_id={format_filter(ids)}")
        assert {flag["key"] for flag in response.json()["results"]} == expected_keys

    @parameterized.expand(
        [
            ("none", None, []),
            ("bool_true", True, []),
            ("int", 42, [42]),
            ("single_str", "42", [42]),
            ("empty_str", "", []),
            ("comma_separated", "1,2", [1, 2]),
            ("comma_with_invalid", "1,abc,3", [1, 3]),
            ("json_list", "[1, 2]", [1, 2]),
            ("non_numeric", "abc", []),
            ("malformed_json", "[5", []),
        ]
    )
    def test_parse_created_by_ids(self, _name, value, expected):
        assert parse_created_by_ids(value) == expected

    def test_get_flags_with_type_filters(self):
        feature_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="red_button")
        create_experiment(
            team_id=self.team.id, feature_flag_id=feature_flag.id, created_by_id=self.user.id, name="Experiment 1"
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="purple_button",
            filters={"multivariate": {"variants": [{"key": "purple", "rollout_percentage": 100}]}},
        )

        filtered_flags_list_boolean = self.client.get(f"/api/projects/@current/feature_flags?type=boolean")
        response = filtered_flags_list_boolean.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == feature_flag.key

        filtered_flags_list_multivariant = self.client.get(f"/api/projects/@current/feature_flags?type=multivariant")
        response = filtered_flags_list_multivariant.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "purple_button"

        filtered_flags_list_experiment = self.client.get(f"/api/projects/@current/feature_flags?type=experiment")
        response = filtered_flags_list_experiment.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == feature_flag.key

    def test_get_flags_with_search(self):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="blue_search_term_button")
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="green_search_term_button",
            active=False,
        )

        # Test searching by flag key
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?active=true&search=search_term")
        response = filtered_flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "blue_search_term_button"

        # Test searching by experiment name
        flag_with_experiment = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="experiment_flag", active=True
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag_with_experiment.id,
            created_by_id=self.user.id,
            name="unique_experiment_name",
            deleted=False,
        )

        filtered_by_experiment = self.client.get(f"/api/projects/@current/feature_flags?search=unique_experiment_name")
        response = filtered_by_experiment.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "experiment_flag"

        # Test that deleted experiments are not included in search
        deleted_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="deleted_experiment_flag",
            active=True,
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=deleted_flag.id,
            created_by_id=self.user.id,
            name="deleted_unique_experiment",
            deleted=True,
        )

        filtered_deleted = self.client.get(f"/api/projects/@current/feature_flags?search=deleted_unique_experiment")
        response = filtered_deleted.json()
        assert len(response["results"]) == 0

    def test_get_flags_with_search_word_boundaries(self):
        """Test that search handles word boundaries correctly (spaces, hyphens, underscores)."""
        # Create flags with different word separators
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="feature-flag-test", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="feature_flag_experiment", active=True)
        FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="my_feature_button", active=True, name="Feature Button Display"
        )
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrelated-item", active=True)

        # Test searching for "feature flag" should match hyphenated and underscored versions
        response = self.client.get(f"/api/projects/@current/feature_flags?search=feature flag")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}

        # Full-text search should find flags where "feature" and "flag" appear as separate words
        # This should match hyphenated and underscored versions
        expected_matches = {"feature-flag-test", "feature_flag_experiment"}
        assert expected_matches.issubset(matched_keys), f"Expected {expected_matches} to be found in {matched_keys}"
        assert "unrelated-item" not in matched_keys

        # Test searching by name (which has spaces)
        response = self.client.get(f"/api/projects/@current/feature_flags?search=Feature Button")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}

        # Should match flag by name
        assert "my_feature_button" in matched_keys, f"Expected to find flag by name, got {matched_keys}"

        # Test searching for "feature" should match all flags containing that word
        response = self.client.get(f"/api/projects/@current/feature_flags?search=feature")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}

        # Should match all flags containing "feature"
        expected_matches = {"feature-flag-test", "feature_flag_experiment", "my_feature_button"}
        assert expected_matches.issubset(matched_keys), f"Expected {expected_matches} to be found in {matched_keys}"

    def test_get_flags_with_search_partial_word_matching(self):
        """Test that search handles partial word matching using regex patterns."""
        # Create flags to test different word separators
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="web-analytics", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="web_dashboard", active=True)
        FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="web analytics", name="Web Analytics Feature", active=True
        )
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="mobile-analytics", active=True)

        # Test searching for "web ana" should match various separators
        response = self.client.get(f"/api/projects/@current/feature_flags?search=web ana")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}

        # Should match web-analytics and "web analytics" (by name)
        assert "web-analytics" in matched_keys, f"Expected 'web-analytics' in {matched_keys}"
        assert "web analytics" in matched_keys, f"Expected 'web analytics' in {matched_keys}"
        assert "mobile-analytics" not in matched_keys, "Should not match mobile-analytics"

        # Test different word separators
        response = self.client.get(f"/api/projects/@current/feature_flags?search=web dash")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "web_dashboard" in matched_keys, f"Expected 'web_dashboard' in {matched_keys}"

        # Underscores and hyphens in the query match any separator, e.g. a pasted code constant
        response = self.client.get(f"/api/projects/@current/feature_flags?search=WEB_ANALYTICS")
        matched_keys = {result["key"] for result in response.json()["results"]}
        assert {"web-analytics", "web analytics"}.issubset(matched_keys), matched_keys
        assert "mobile-analytics" not in matched_keys

        response = self.client.get(f"/api/projects/@current/feature_flags?search=web-dash")
        matched_keys = {result["key"] for result in response.json()["results"]}
        assert "web_dashboard" in matched_keys, matched_keys

        # A separator-only query matches that separator literally instead of matching every flag
        response = self.client.get(f"/api/projects/@current/feature_flags?search=_")
        matched_keys = {result["key"] for result in response.json()["results"]}
        assert "web_dashboard" in matched_keys, matched_keys
        assert not {"web-analytics", "mobile-analytics"} & matched_keys, matched_keys

        for search, expected in (("ana_", set()), ("_lytics", set()), ("-dashboard", {"web_dashboard"})):
            response = self.client.get(f"/api/projects/@current/feature_flags?search={search}")
            assert {flag["key"] for flag in response.json()["results"]} == expected, search

        # Test single word still works
        response = self.client.get(f"/api/projects/@current/feature_flags?search=web")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}

        # Should match all web flags
        web_flags = {"web-analytics", "web_dashboard", "web analytics"}
        assert web_flags.issubset(matched_keys), f"Expected {web_flags} in {matched_keys}"
        assert "mobile-analytics" not in matched_keys

    def test_get_flags_with_search_exact_api_case(self):
        """Test the exact case from the user's API call: web%20ana should match web-analytics."""
        # Create the exact flag mentioned by the user
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="web-analytics", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="other-flag", active=True)

        # Test the exact API call pattern: search=web%20ana (which becomes "web ana")
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/?search=web ana&page=1&limit=100&offset=0"
        )
        data = response.json()

        # The search should find web-analytics
        assert response.status_code == 200
        assert "results" in data
        matched_keys = {result["key"] for result in data["results"]}
        assert "web-analytics" in matched_keys, f"Expected 'web-analytics' in {matched_keys}"

    def test_get_flags_with_search_trailing_space(self):
        """Test that search handles trailing spaces correctly by trimming them."""
        # Create flags to test with
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="web-analytics", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="mobile-app", active=True)

        # Test search with trailing space (URL encoded as "web%20")
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=web ")
        data = response.json()

        assert response.status_code == 200
        assert "results" in data
        matched_keys = {result["key"] for result in data["results"]}
        assert "web-analytics" in matched_keys, (
            f"Expected 'web-analytics' with trailing space search, got {matched_keys}"
        )
        assert "mobile-app" not in matched_keys

        # Test search with leading space
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search= web")
        data = response.json()

        assert response.status_code == 200
        matched_keys = {result["key"] for result in data["results"]}
        assert "web-analytics" in matched_keys, (
            f"Expected 'web-analytics' with leading space search, got {matched_keys}"
        )

        # Test search with both leading and trailing spaces
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search= web ")
        data = response.json()

        assert response.status_code == 200
        matched_keys = {result["key"] for result in data["results"]}
        assert "web-analytics" in matched_keys, f"Expected 'web-analytics' with surrounding spaces, got {matched_keys}"

    def test_get_flags_with_search_regex_metacharacters(self):
        """Test that search handles regex metacharacters safely by escaping them."""
        # Create flags to test regex escaping
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test.period.flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test-hyphen-flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test+plus+flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test*asterisk*flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test[bracket]flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test(paren)flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="test?question?flag", active=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrelated-flag", active=True)

        # Test that periods are treated as literal characters, not regex wildcards
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test.period")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test.period.flag" in matched_keys, "Should find exact period match"
        assert "test-hyphen-flag" not in matched_keys, "Should not match hyphen when searching for period"

        # Test that plus signs are escaped (URL encode + as %2B)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test%2Bplus")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test+plus+flag" in matched_keys, "Should find exact plus match"

        # Test that asterisks are escaped (URL encode * as %2A)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test%2Aasterisk")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test*asterisk*flag" in matched_keys, "Should find exact asterisk match"

        # Test that brackets are escaped (URL encode [ and ] as %5B and %5D)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test%5Bbracket%5D")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test[bracket]flag" in matched_keys, "Should find exact bracket match"

        # Test that parentheses are escaped (URL encode ( and ) as %28 and %29)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test%28paren%29")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test(paren)flag" in matched_keys, "Should find exact parentheses match"

        # Test that question marks are escaped (URL encode ? as %3F)
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search=test%3Fquestion")
        data = response.json()
        matched_keys = {result["key"] for result in data["results"]}
        assert "test?question?flag" in matched_keys, "Should find exact question mark match"

    def test_get_flags_with_search_length_limit(self):
        """Test that search terms longer than 200 characters are rejected."""
        # Test with exactly 200 characters (should work)
        search_200 = "a" * 200
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search={search_200}")
        assert response.status_code == 200, "200-character search should be allowed"

        # Test with 201 characters (should fail)
        search_201 = "a" * 201
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/?search={search_201}")
        assert response.status_code == 400, "201-character search should be rejected"

        data = response.json()
        assert "Search term cannot exceed 200 characters" in str(data), "Should return appropriate error message"

    def test_get_flags_with_stale_filter(self):
        # Create a stale flag (100% rollout with no properties and 30+ days old)
        # No last_called_at so it falls back to config-based staleness detection
        with time_machine.travel("2024-01-01", tick=False):
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="stale_flag",
                active=True,
                filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
            )

        # Create a non-stale flag (100% rollout but recent)
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="recent_flag",
            active=True,
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        # Create another non-stale flag (old but not 100% rollout)
        with time_machine.travel("2024-01-01", tick=False):
            partial_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="partial_flag",
                active=True,
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
        partial_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        partial_flag.save()

        # Create a non-stale flag (100% rollout but has properties)
        with time_machine.travel("2024-01-01", tick=False):
            filtered_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="filtered_flag",
                active=True,
                filters={
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "email",
                                    "value": "test@example.com",
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        }
                    ]
                },
            )
        filtered_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        filtered_flag.save()

        # Create a non-stale flag (100% rollout but has multiple groups, with only 1 group that has 100% rollout)
        with time_machine.travel("2024-01-01", tick=False):
            multi_group_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="filtered_flag_with_multiple_groups",
                active=True,
                filters={
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "email",
                                    "value": "test@example.com",
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                        },
                        {
                            "properties": [
                                {
                                    "key": "$browser_version",
                                    "value": ["136"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                            "rollout_percentage": 50,
                        },
                    ]
                },
            )
        multi_group_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        multi_group_flag.save()

        # Test filtering by stale status
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?active=STALE")
        response = filtered_flags_list.json()

        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "stale_flag"
        assert response["results"][0]["status"] == "STALE"

    def test_get_flags_with_stale_filter_multivariate(self):
        # Create a stale multivariate flag (no last_called_at so it falls back to config-based detection)
        with time_machine.travel("2023-01-01", tick=False):
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="stale_multivariate",
                active=True,
                filters={
                    "groups": [{"rollout_percentage": 100, "properties": []}],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 100},
                        ],
                        "release_percentage": 100,
                    },
                },
            )

        # Create a non-stale multivariate flag (no variant at 100%)
        with time_machine.travel("2024-01-01", tick=False):
            active_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="active_multivariate",
                active=True,
                filters={
                    "groups": [{"rollout_percentage": 50, "properties": []}],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 30},
                            {"key": "test2", "rollout_percentage": 70},
                        ]
                    },
                },
            )
        active_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        active_flag.save()

        # Test filtering by stale status
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?active=STALE")
        response = filtered_flags_list.json()

        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "stale_multivariate"
        assert response["results"][0]["status"] == "STALE"

    def test_get_flags_with_stale_filter_multivariate_condition_variant_override(self):
        # Create a stale multivariate flag (no last_called_at so it falls back to config-based detection)
        with time_machine.travel("2023-01-01", tick=False):
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="stale_multivariate",
                active=True,
                filters={
                    "groups": [{"rollout_percentage": 100, "properties": [], "variant": "test"}],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 50},
                            {"key": "test2", "rollout_percentage": 50},
                        ],
                        "release_percentage": 100,
                    },
                },
            )

        # Create a multivariate flag with rollout <100% should not be stale
        with time_machine.travel("2023-01-01", tick=False):
            low_rollout_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="low_rollout",
                active=True,
                filters={
                    "groups": [{"rollout_percentage": 90, "properties": [], "variant": "test"}],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 50},
                            {"key": "test2", "rollout_percentage": 50},
                        ],
                        "release_percentage": 100,
                    },
                },
            )
        low_rollout_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        low_rollout_flag.save()

        # Create a multivariate flag with rollout 100% but has properties filter, should not be stale
        with time_machine.travel("2023-01-01", tick=False):
            with_props_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="with_properties",
                active=True,
                filters={
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "$browser",
                                    "value": ["Chrome"],
                                    "operator": "exact",
                                    "type": "person",
                                }
                            ],
                            "variant": "test",
                        }
                    ],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 50},
                            {"key": "test2", "rollout_percentage": 50},
                        ],
                        "release_percentage": 100,
                    },
                },
            )
        with_props_flag.last_called_at = datetime.now(UTC) - timedelta(days=1)
        with_props_flag.save()

        # Test filtering by stale status
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?active=STALE")
        response = filtered_flags_list.json()

        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "stale_multivariate"
        assert response["results"][0]["status"] == "STALE"

    def test_get_flags_with_stale_filter_explicit_multivariate_null(self):
        # Regression test: flags created via frontend have explicit multivariate: null
        # The SQL filter should handle both missing key AND explicit null value
        # No last_called_at so it falls back to config-based detection
        with time_machine.travel("2024-01-01", tick=False):
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="stale_with_explicit_null",
                active=True,
                filters={
                    "groups": [{"rollout_percentage": 100, "properties": []}],
                    "multivariate": None,  # Frontend explicitly sets this to null
                    "payloads": {},
                },
            )

        # Create a non-stale flag with explicit multivariate: null (recent)
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="recent_with_explicit_null",
            active=True,
            filters={
                "groups": [{"rollout_percentage": 100, "properties": []}],
                "multivariate": None,
                "payloads": {},
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        filtered_flags_list = self.client.get("/api/projects/@current/feature_flags?active=STALE")
        response = filtered_flags_list.json()

        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "stale_with_explicit_null"
        assert response["results"][0]["status"] == "STALE"

    @parameterized.expand(
        [
            (
                "json_null_variant",
                {
                    "groups": [{"rollout_percentage": 100, "properties": [], "variant": None}],
                    "multivariate": {
                        "variants": [
                            {"key": "test", "rollout_percentage": 50},
                            {"key": "test2", "rollout_percentage": 50},
                        ],
                    },
                },
                False,  # JSON null variant is not a real override, should not be stale
            ),
            (
                "empty_multivariate_object",
                {
                    "groups": [{"rollout_percentage": 100, "properties": []}],
                    "multivariate": {},
                },
                True,  # empty multivariate {} should be treated like no multivariate
            ),
        ]
    )
    def test_get_flags_with_stale_filter_jsonb_edge_cases(self, flag_key, flag_filters, expect_stale):
        with time_machine.travel("2023-01-01", tick=False):
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=flag_key,
                active=True,
                filters=flag_filters,
            )

        response = self.client.get("/api/projects/@current/feature_flags?active=STALE").json()
        is_in_results = any(f["key"] == flag_key for f in response["results"])
        assert is_in_results == expect_stale

    def test_get_flags_with_evaluation_runtime_filter(self):
        # Create flags with different evaluation runtimes
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="server_flag",
            evaluation_runtime="server",
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="client_flag",
            evaluation_runtime="client",
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="all_flag",
            evaluation_runtime="all",
        )

        # Test filtering by server environment
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?evaluation_runtime=server")
        response = filtered_flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "server_flag"

        # Test filtering by client environment
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?evaluation_runtime=client")
        response = filtered_flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "client_flag"

        # Test filtering by all environment
        filtered_flags_list = self.client.get(f"/api/projects/@current/feature_flags?evaluation_runtime=all")
        response = filtered_flags_list.json()
        assert len(response["results"]) == 1
        assert response["results"][0]["key"] == "all_flag"

    def test_feature_flag_dashboard(self):
        another_feature_flag = FeatureFlag.objects.create(
            team=self.team,
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )
        dashboard = Dashboard.objects.create(team=self.team, name="private dashboard", created_by=self.user)
        relationship = FeatureFlagDashboards.objects.create(
            feature_flag=another_feature_flag, dashboard_id=dashboard.pk
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/" + str(another_feature_flag.pk))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()

        self.assertEqual(len(response_json["analytics_dashboards"]), 1)

        # check deleting the dashboard doesn't delete flag, but deletes the relationship
        dashboard.delete()
        another_feature_flag.refresh_from_db()

        with self.assertRaises(FeatureFlagDashboards.DoesNotExist):
            relationship.refresh_from_db()

    def test_feature_flag_dashboard_patch(self):
        another_feature_flag = FeatureFlag.objects.create(
            team=self.team,
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )
        dashboard = Dashboard.objects.create(team=self.team, name="private dashboard", created_by=self.user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/" + str(another_feature_flag.pk),
            {"analytics_dashboards": [dashboard.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/" + str(another_feature_flag.pk))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()

        self.assertEqual(len(response_json["analytics_dashboards"]), 1)

    def test_feature_flag_dashboard_already_exists(self):
        another_feature_flag = FeatureFlag.objects.create(
            team=self.team,
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )
        dashboard = Dashboard.objects.create(team=self.team, name="private dashboard", created_by=self.user)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/" + str(another_feature_flag.pk),
            {"analytics_dashboards": [dashboard.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/" + str(another_feature_flag.pk),
            {"analytics_dashboards": [dashboard.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()

        self.assertEqual(len(response_json["analytics_dashboards"]), 1)

    @time_machine.travel("2021-01-01", tick=False)
    @snapshot_clickhouse_queries
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_creating_static_cohort(self, mock_batch_evaluate):
        flag = FeatureFlag.objects.create(
            team=self.team,
            filters={
                "groups": [{"properties": [{"key": "key", "value": "value", "type": "person"}]}],
                "multivariate": None,
            },
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )

        person1 = _create_person(
            team=self.team,
            distinct_ids=[f"person1"],
            properties={"key": "value"},
        )
        _create_person(
            team=self.team,
            distinct_ids=[f"person2"],
            properties={"key": "value2"},
        )
        _create_person(
            team=self.team,
            distinct_ids=[f"person3"],
            properties={"key2": "value3"},
        )
        flush_persons_and_events()

        mock_batch_evaluate.return_value = {
            "matched_person_uuids": [str(person1.uuid)],
            "next_cursor": None,
            "errors_count": 0,
        }

        with (
            snapshot_postgres_queries_context(self),
            self.settings(
                CELERY_TASK_ALWAYS_EAGER=True,
                PERSON_ON_EVENTS_OVERRIDE=False,
                PERSON_ON_EVENTS_V2_OVERRIDE=False,
            ),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/create_static_cohort_for_flag",
                {},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # fires an async task for computation, but celery runs sync in tests
        cohort_id = response.json()["cohort"]["id"]
        cohort = Cohort.objects.get(id=cohort_id)
        self.assertEqual(
            cohort.name,
            "Users with feature flag some-feature enabled at 2021-01-01 00:00:00",
        )
        self.assertEqual(cohort.count, 1)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons")
        self.assertEqual(len(response.json()["results"]), 1, response)

    def test_cant_update_early_access_flag_with_group(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team,
            filters={
                "aggregation_group_type_index": None,
                "groups": [{"properties": [], "rollout_percentage": None}],
            },
            name="some feature",
            key="some-feature",
            created_by=self.user,
        )

        EarlyAccessFeature.objects.create(
            team=self.team,
            name="earlyAccessFeature",
            description="early access feature",
            stage="alpha",
            feature_flag=feature_flag,
        )

        update_data = {
            "filters": {
                "aggregation_group_type_index": 2,
                "groups": [{"properties": [], "rollout_percentage": 100}],
            }
        }
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{feature_flag.id}/",
            update_data,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Cannot use group aggregation in any condition set when the flag is linked to an Early Access Feature.",
            }.items(),
            response.json().items(),
        )

    @parameterized.expand([("retrieve",), ("list",)])
    def test_feature_flag_includes_cohort_names(self, endpoint: str):
        groups = [{"properties": [{"key": "email", "value": "@posthog.com", "type": "person"}]}]
        cohort = Cohort.objects.create(team=self.team, name="test_cohort", groups=groups)
        deleted_cohort = Cohort.objects.create(team=self.team, name="deleted_cohort", groups=groups, deleted=True)
        nameless_deleted_cohort = Cohort.objects.create(team=self.team, name=None, groups=groups, deleted=True)
        other_project_team = Team.objects.create(organization=self.organization, name="Other project")
        other_project_cohort = Cohort.objects.create(team=other_project_team, name="other_cohort", groups=groups)
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="alpha-feature",
            filters={
                "groups": [
                    {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}]},
                    {
                        "properties": [
                            {
                                "key": "id",
                                "type": "cohort",
                                "value": str(cohort.pk),
                                "cohort_deleted": True,
                                "cohort_missing": True,
                            }
                        ]
                    },
                    {"properties": [{"key": "id", "type": "cohort", "value": deleted_cohort.pk}]},
                    {"properties": [{"key": "id", "type": "cohort", "value": nameless_deleted_cohort.pk}]},
                    {"properties": [{"key": "id", "type": "cohort", "value": other_project_cohort.pk}]},
                ]
            },
        )
        malformed_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="legacy-malformed-cohort-value",
            filters={
                "groups": [
                    {"properties": [{"key": "id", "type": "cohort", "value": "not-a-cohort-id"}]},
                    {"properties": [{"key": "id", "type": "cohort", "value": True}]},
                    {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk + 0.5}]},
                    {"properties": [{"key": "id", "type": "cohort", "value": "9" * 5000}]},
                ]
            },
        )
        # A live cohort with id 1 is what a boolean value would wrongly resolve to.
        Cohort.objects.get_or_create(pk=1, defaults={"team": self.team, "name": "First cohort", "groups": groups})
        unsupported_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="unsupported-config-version",
            filters={"version": 3, "groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}]}]},
        )

        def get_filters(flag_id: int) -> dict[str, Any]:
            if endpoint == "list":
                response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                return next(result for result in response.json()["results"] if result["id"] == flag_id)["filters"]
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return response.json()["filters"]

        missing = {"cohort_name": None, "cohort_deleted": True, "cohort_missing": True}
        self.assertEqual(
            [group["properties"][0] for group in get_filters(flag.id)["groups"]],
            [
                {"key": "id", "type": "cohort", "value": cohort.pk, "cohort_name": "test_cohort"},
                {"key": "id", "type": "cohort", "value": str(cohort.pk), "cohort_name": "test_cohort"},
                {
                    "key": "id",
                    "type": "cohort",
                    "value": deleted_cohort.pk,
                    "cohort_name": "deleted_cohort",
                    "cohort_deleted": True,
                },
                {
                    "key": "id",
                    "type": "cohort",
                    "value": nameless_deleted_cohort.pk,
                    "cohort_name": None,
                    "cohort_deleted": True,
                },
                {"key": "id", "type": "cohort", "value": other_project_cohort.pk, **missing},
            ],
        )
        self.assertEqual(
            [group["properties"][0] for group in get_filters(malformed_flag.id)["groups"]],
            [
                {"key": "id", "type": "cohort", "value": "not-a-cohort-id", **missing},
                {"key": "id", "type": "cohort", "value": True, **missing},
                {"key": "id", "type": "cohort", "value": cohort.pk + 0.5, **missing},
                {"key": "id", "type": "cohort", "value": "9" * 5000, **missing},
            ],
        )
        self.assertEqual(
            get_filters(unsupported_flag.id)["groups"][0]["properties"][0],
            {"key": "id", "type": "cohort", "value": cohort.pk},
        )

    def test_feature_flag_includes_group_key_names(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_test_group(
            team=self.team,
            group_key="org-uuid-1",
            group_type_index=0,
            group_properties={"name": "Acme Corp"},
            version=0,
        )
        create_test_group(
            team=self.team,
            group_key="org-uuid-2",
            group_type_index=0,
            group_properties={"name": "Widget Inc"},
            version=0,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Group flag",
                "key": "group-flag",
                "filters": {
                    "aggregation_group_type_index": 0,
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "$group_key",
                                    "type": "group",
                                    "value": ["org-uuid-1", "org-uuid-2"],
                                    "operator": "exact",
                                    "group_type_index": 0,
                                }
                            ]
                        }
                    ],
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{response.json()['id']}/",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        prop = response.json()["filters"]["groups"][0]["properties"][0]
        self.assertEqual(prop["key"], "$group_key")
        self.assertEqual(
            prop["group_key_names"],
            {"org-uuid-1": "Acme Corp", "org-uuid-2": "Widget Inc"},
        )

    def test_create_feature_flag_in_specific_folder(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            data={
                "key": "my-test-flag-in-folder",
                "name": "Test Flag in Folder",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]},
                "_create_in_folder": "Special Folder/Flags",
            },
            format="json",
        )
        assert response.status_code == 201, response.json()
        flag_id = response.json()["id"]
        assert flag_id is not None

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(team=self.team, ref=str(flag_id), type="feature_flag").first()
        assert fs_entry, "No FileSystem entry found for this feature flag."
        assert "Special Folder/Flags" in fs_entry.path, (
            f"Expected 'Special Folder/Flags' in path, got: '{fs_entry.path}'"
        )

    def test_feature_flag_experiment_set(self):
        # Create a feature flag
        feature_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test-flag",
            name="Test Flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Initially, experiment_set should be empty
        response = self.client.get(f"/api/projects/@current/feature_flags/{feature_flag.id}")
        assert response.status_code == 200
        assert response.json()["experiment_set"] == []

        # Create an active experiment linked to the flag
        experiment_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=feature_flag.id,
            created_by_id=self.user.id,
            name="Test Experiment",
            start_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        )

        # experiment_set should now include the experiment ID
        response = self.client.get(f"/api/projects/@current/feature_flags/{feature_flag.id}")
        assert response.status_code == 200
        assert response.json()["experiment_set"] == [experiment_id]

        # Create a deleted experiment - should not be included
        experiment2_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=feature_flag.id,
            created_by_id=self.user.id,
            name="Another Experiment",
            start_date=datetime(2024, 1, 1, 12, 1, 0, tzinfo=UTC),
        )

        # experiment_set should include both experiments
        response = self.client.get(f"/api/projects/@current/feature_flags/{feature_flag.id}")
        assert response.status_code == 200
        assert sorted(response.json()["experiment_set"]) == sorted([experiment_id, experiment2_id])

        # Delete the active experiments
        update_experiment(team_id=self.team.id, experiment_id=experiment_id, deleted=True)
        update_experiment(team_id=self.team.id, experiment_id=experiment2_id, deleted=True)

        # experiment_set should now be empty again
        response = self.client.get(f"/api/projects/@current/feature_flags/{feature_flag.id}")
        assert response.status_code == 200
        assert response.json()["experiment_set"] == []

    def test_feature_flag_experiment_set_metadata_includes_running_status(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="metadata-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        running_id = create_experiment(
            team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, name="Running", start_date=now()
        )
        stopped_id = create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            created_by_id=self.user.id,
            name="Stopped",
            start_date=now() - timedelta(days=1),
            end_date=now(),
        )
        draft_id = create_experiment(
            team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, name="Draft"
        )

        response = self.client.get(f"/api/projects/@current/feature_flags/{flag.id}")
        assert response.status_code == 200
        # Only a running experiment is flagged as such; the frontend uses this to gate flag deletion
        running_by_id = {exp["id"]: exp["is_running"] for exp in response.json()["experiment_set_metadata"]}
        assert running_by_id == {running_id: True, stopped_id: False, draft_id: False}

    def test_bulk_keys_valid_ids(self):
        """Test that valid IDs return correct key mapping"""
        # Create test flags
        flag1 = FeatureFlag.objects.create(key="test-flag-1", name="Test Flag 1", team=self.team, created_by=self.user)
        flag2 = FeatureFlag.objects.create(key="test-flag-2", name="Test Flag 2", team=self.team, created_by=self.user)
        flag3 = FeatureFlag.objects.create(key="test-flag-3", name="Test Flag 3", team=self.team, created_by=self.user)

        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [flag1.id, flag2.id, flag3.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "keys" in data
        assert data["keys"] == {
            str(flag1.id): "test-flag-1",
            str(flag2.id): "test-flag-2",
            str(flag3.id): "test-flag-3",
        }

    def test_bulk_keys_empty_list(self):
        """Test that empty ID list returns empty keys object"""
        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": []},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data == {"keys": {}}

    def test_bulk_keys_invalid_ids(self):
        """Test that invalid IDs (non-integers) return error"""
        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": ["invalid", "not-a-number"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "error" in data
        assert "Invalid flag IDs provided" in data["error"]

    def test_bulk_keys_mixed_valid_invalid_ids(self):
        """Test that mixed valid/invalid IDs filter out invalid ones"""
        flag1 = FeatureFlag.objects.create(key="test-flag-1", name="Test Flag 1", team=self.team, created_by=self.user)

        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [flag1.id, "invalid", 99999]},  # valid ID, invalid string, non-existent ID
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "keys" in data
        assert data["keys"] == {str(flag1.id): "test-flag-1"}
        assert "warning" in data
        assert "Invalid flag IDs ignored: ['invalid']" in data["warning"]

    def test_bulk_keys_nonexistent_ids(self):
        """Test that non-existent flag IDs are filtered out"""
        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [99999, 88888]},  # Non-existent IDs
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data == {"keys": {}}

    def test_bulk_keys_team_isolation(self):
        """Test that flags from other teams are not returned"""
        # Create flag in current team
        flag1 = FeatureFlag.objects.create(
            key="current-team-flag",
            name="Current Team Flag",
            team=self.team,
            created_by=self.user,
        )

        # Create another team and flag
        other_user = User.objects.create_user(email="other@test.com", password="password", first_name="Other")
        other_organization, _, other_team = Organization.objects.bootstrap(other_user)
        flag2 = FeatureFlag.objects.create(
            key="other-team-flag",
            name="Other Team Flag",
            team=other_team,
            created_by=other_user,
        )

        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [flag1.id, flag2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "keys" in data
        # Should only return flag from current team
        assert data["keys"] == {str(flag1.id): "current-team-flag"}

    def test_bulk_keys_deleted_flags(self):
        """Test that deleted flags are not returned"""
        flag1 = FeatureFlag.objects.create(key="active-flag", name="Active Flag", team=self.team, created_by=self.user)
        flag2 = FeatureFlag.objects.create(
            key="deleted-flag",
            name="Deleted Flag",
            team=self.team,
            created_by=self.user,
            deleted=True,
        )

        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [flag1.id, flag2.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "keys" in data
        # Should only return non-deleted flag
        assert data["keys"] == {str(flag1.id): "active-flag"}

    def test_bulk_keys_no_ids_param(self):
        """Test that missing 'ids' parameter returns empty keys object"""
        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {},  # No 'ids' parameter
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data == {"keys": {}}

    def test_bulk_keys_string_ids(self):
        """Test that string representations of valid IDs work"""
        flag1 = FeatureFlag.objects.create(key="test-flag-1", name="Test Flag 1", team=self.team, created_by=self.user)

        response = self.client.post(
            f"/api/projects/@current/feature_flags/bulk_keys/",
            {"ids": [str(flag1.id)]},  # String ID instead of integer
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "keys" in data
        assert data["keys"] == {str(flag1.id): "test-flag-1"}

    @patch("products.feature_flags.backend.api.feature_flag.report_user_action")
    def test_create_feature_flag_does_not_create_usage_dashboard(self, mock_report_user_action: MagicMock) -> None:
        dashboard_count_before = Dashboard.objects.filter(team=self.team).count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "no-usage-dashboard"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["key"], "no-usage-dashboard")
        self.assertEqual(response.json()["name"], "")
        instance = FeatureFlag.objects.get(id=response.json()["id"])
        self.assertEqual(instance.key, "no-usage-dashboard")
        self.assertEqual(instance.name, "")
        assert instance.usage_dashboard is None, "Usage dashboard should not be created"
        self.assertEqual(
            Dashboard.objects.filter(team=self.team).count(),
            dashboard_count_before,
            "Feature flag creation should not create any dashboard",
        )

    def test_feature_flag_detail_actions_respect_access_control(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        user2 = self._create_user("test2@posthog.com", level=OrganizationMembership.Level.MEMBER)

        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="secret flag",
            key="secret-flag",
        )
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")

        self.client.force_login(user2)

        retrieve_response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/")
        self.assertEqual(retrieve_response.status_code, status.HTTP_403_FORBIDDEN)

        activity_response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/activity/")
        self.assertEqual(activity_response.status_code, status.HTTP_403_FORBIDDEN)

        status_response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/status/")
        self.assertEqual(status_response.status_code, status.HTTP_403_FORBIDDEN)

        # The lifecycle actions declare feature_flag:write, so viewer access reads the flag but
        # cannot flip its state.
        viewable_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="read-only flag",
            key="read-only-flag",
        )
        AccessControl.objects.create(
            resource="feature_flag", resource_id=viewable_flag.id, team=self.team, access_level="viewer"
        )

        assert (
            self.client.get(f"/api/projects/{self.team.pk}/feature_flags/{viewable_flag.id}/").status_code
            == status.HTTP_200_OK
        )
        for lifecycle_action in ("enable", "disable", "archive", "unarchive"):
            lifecycle_response = self.client.post(
                f"/api/projects/{self.team.pk}/feature_flags/{viewable_flag.id}/{lifecycle_action}/",
                {},
                format="json",
            )
            assert lifecycle_response.status_code == status.HTTP_403_FORBIDDEN, lifecycle_action
        viewable_flag.refresh_from_db()
        assert viewable_flag.active is True
        assert viewable_flag.archived is False

        remote_config_flag = self._create_encrypted_flag(
            stored_payload=flag_payload_codec().encrypt(b'{"secret": "value"}').decode("utf-8")
        )
        AccessControl.objects.create(
            resource="feature_flag", resource_id=remote_config_flag.id, team=self.team, access_level="none"
        )
        for flag_ref in (remote_config_flag.id, remote_config_flag.key):
            remote_config_response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/{flag_ref}/remote_config"
            )
            assert remote_config_response.status_code == status.HTTP_403_FORBIDDEN, flag_ref

        # A personal API key is the path that decrypts the payload.
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X", user=user2, scopes=["*"], secure_value=hash_key_value(personal_api_key)
        )
        self.client.logout()
        remote_config_response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/{remote_config_flag.key}/remote_config",
            headers={"authorization": f"Bearer {personal_api_key}"},
        )
        assert remote_config_response.status_code == status.HTTP_403_FORBIDDEN

    def test_org_admin_can_list_flag_with_default_none_after_grantee_removed(self) -> None:
        # Regression: a flag with a team-wide "none" default plus a single explicit
        # editor grant becomes invisible to everyone once the grantee is removed
        # from the org (their AccessControl row cascade-deletes). Org admins should
        # still be able to find such orphaned flags in the list endpoint.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        creator = self._create_user("creator@posthog.com", level=OrganizationMembership.Level.MEMBER)
        grantee = self._create_user("grantee@posthog.com", level=OrganizationMembership.Level.MEMBER)
        grantee_membership = grantee.organization_memberships.get(organization=self.organization)

        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=creator,
            name="orphaned flag",
            key="orphaned-flag",
        )
        # Team-wide "no access" default for this flag
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")
        # Single explicit editor grant for the grantee
        AccessControl.objects.create(
            resource="feature_flag",
            resource_id=flag.id,
            team=self.team,
            organization_member=grantee_membership,
            access_level="editor",
        )

        # self.user is the org admin via APIBaseTest setup
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        # Remove the grantee from the org -> cascade deletes their explicit grant
        grantee_membership.delete()

        # Org admin must still see the flag in the list (it's an orphaned flag now)
        list_response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        keys = [f["key"] for f in list_response.json()["results"]]
        self.assertIn("orphaned-flag", keys)

    def test_member_still_blocked_from_listing_default_none_flag(self) -> None:
        # Counterpart to the test above: non-admin members without an explicit
        # grant must still be filtered out by the per-object "none" default.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        other = self._create_user("other@posthog.com", level=OrganizationMembership.Level.MEMBER)

        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="blocked flag",
            key="blocked-flag",
        )
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")

        self.client.force_login(other)
        list_response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        keys = [f["key"] for f in list_response.json()["results"]]
        self.assertNotIn("blocked-flag", keys)

    @parameterized.expand(
        [
            ("create",),
            ("rename",),
        ]
    )
    def test_reuses_key_held_by_legacy_soft_deleted_flag_with_soft_deleted_experiment(self, mode: str):
        # Legacy tombstone holds the key with a soft-deleted experiment FK
        # blocking hard-delete. Reusing the key should rename the tombstone,
        # not raise the old "delete the experiment" error.
        legacy_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="ghost-key")
        create_experiment(
            team_id=self.team.id, feature_flag_id=legacy_flag.id, created_by_id=self.user.id, deleted=True
        )
        # Bypass API so soft-delete rename doesn't fire — mimics historical data.
        FeatureFlag.objects_including_soft_deleted.filter(pk=legacy_flag.pk).update(deleted=True)

        if mode == "create":
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "Ghost", "key": "ghost-key"},
            )
            assert response.status_code == 201, response.content
            assert response.json()["key"] == "ghost-key"
        else:
            other = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="ghost-key-v2")
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{other.id}/",
                {"key": "ghost-key"},
            )
            assert response.status_code == 200, response.content
            other.refresh_from_db()
            assert other.key == "ghost-key"

        # Tombstone is renamed; experiment FK still resolves.
        legacy_flag = FeatureFlag.objects_including_soft_deleted.get(pk=legacy_flag.pk)
        assert legacy_flag.deleted is True
        assert legacy_flag.key == f"ghost-key:deleted:{legacy_flag.id}"
        assert experiment_flag_ids([self.team.id], include_deleted=True) == {legacy_flag.id}

    @parameterized.expand(
        [
            ("create",),
            ("rename",),
        ]
    )
    def test_reuse_key_with_inconsistent_soft_deleted_flag_referenced_by_active_experiment(self, mode: str):
        # If a tombstone is still referenced by an active experiment (invariant
        # violation), renaming it would silently break the experiment. Error out.
        # A team gating replay on the tombstone must not change that: the replay relink
        # takes the rename path, which would otherwise skip this check.
        legacy_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="inconsistent-key")
        experiment_id = create_experiment(
            team_id=self.team.id, feature_flag_id=legacy_flag.id, created_by_id=self.user.id
        )
        FeatureFlag.objects_including_soft_deleted.filter(pk=legacy_flag.pk).update(deleted=True)
        self.team.session_recording_linked_flag = {"id": legacy_flag.id, "key": "inconsistent-key"}
        self.team.save()

        if mode == "create":
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "Inconsistent", "key": "inconsistent-key"},
            )
        else:
            other = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="inconsistent-key-v2")
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{other.id}/",
                {"key": "inconsistent-key"},
            )

        assert response.status_code == 400
        assert f"active experiment(s) with ID(s): {experiment_id}" in response.json()["detail"]
        assert "inconsistent-key" in response.json()["detail"]

        # Tombstone was not mutated.
        legacy_flag.refresh_from_db()
        assert legacy_flag.key == "inconsistent-key"

    @parameterized.expand(
        [
            ("create",),
            ("rename",),
        ]
    )
    def test_reuse_key_with_inconsistent_soft_deleted_flag_referenced_by_eaf(self, mode: str):
        # EarlyAccessFeature.feature_flag uses on_delete=PROTECT (sibling of
        # RESTRICT). A tombstone with an EAF must surface the same defensive
        # error, not a 500. A team gating replay on it must not skip that check
        # by diverting to the rename path.
        legacy_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="eaf-key")
        EarlyAccessFeature.objects.create(
            team=self.team,
            name="EAF",
            description="",
            stage="alpha",
            feature_flag=legacy_flag,
        )
        FeatureFlag.objects_including_soft_deleted.filter(pk=legacy_flag.pk).update(deleted=True)
        self.team.session_recording_linked_flag = {"id": legacy_flag.id, "key": "eaf-key"}
        self.team.save()

        if mode == "create":
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"name": "EAF Reuse", "key": "eaf-key"},
            )
        else:
            other = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="eaf-key-v2")
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{other.id}/",
                {"key": "eaf-key"},
            )

        assert response.status_code == 400
        assert "early access feature(s)" in response.json()["detail"]
        assert "eaf-key" in response.json()["detail"]

        legacy_flag.refresh_from_db()
        assert legacy_flag.key == "eaf-key"

    def test_cant_create_flag_with_invalid_regex(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-x",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "[unclosed",
                                    "operator": "regex",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "groups[0].properties[0].value: invalid regex pattern")

    def test_cant_create_flag_with_invalid_not_regex(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-x",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "aggregation_group_type_index": 0,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "group",
                                    "group_type_index": 0,
                                    "value": "(unclosed",
                                    "operator": "not_regex",
                                }
                            ],
                        }
                    ],
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "groups[0].properties[0].value: invalid regex pattern")

    def test_patch_non_filter_field_skips_regex_validation(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="flag-with-lookbehind",
            filters={
                "groups": [
                    {
                        "rollout_percentage": 100,
                        "properties": [
                            {
                                "key": "email",
                                "type": "person",
                                "value": "(?<!a{2,5})b",
                                "operator": "regex",
                            }
                        ],
                    }
                ]
            },
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}",
            {"active": False},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            (
                "unchanged_invalid_regex_accepted",
                "(?<!a{2,5})b",
                "(?<!a{2,5})b",
                status.HTTP_200_OK,
            ),
            (
                "valid_to_invalid_regex_rejected",
                "^valid$",
                "[unclosed",
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "different_invalid_regex_rejected",
                "[unclosed",
                "(unbalanced",
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_patch_flag_regex_validation(self, _name, existing_pattern, new_pattern, expected_status):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="flag-regex-test",
            filters={
                "groups": [
                    {
                        "rollout_percentage": 100,
                        "properties": [
                            {
                                "key": "email",
                                "type": "person",
                                "value": existing_pattern,
                                "operator": "regex",
                            }
                        ],
                    }
                ]
            },
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}",
            {
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 100,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": new_pattern,
                                    "operator": "regex",
                                }
                            ],
                        }
                    ]
                }
            },
        )
        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            self.assertEqual(response.json()["detail"], "groups[0].properties[0].value: invalid regex pattern")

    def test_cant_create_flag_with_non_string_regex_value(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-x",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": 123,
                                    "operator": "regex",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json()["detail"], "groups[0].properties[0].value: Operator regex requires a string value."
        )

    def test_can_create_flag_with_valid_regex(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {
                "name": "Beta feature",
                "key": "beta-x",
                "filters": {
                    "groups": [
                        {
                            "rollout_percentage": 65,
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "^[a-z]+@posthog\\.com$",
                                    "operator": "regex",
                                }
                            ],
                        }
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        saved = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{response.json()['id']}").json()
        self.assertEqual(saved["filters"]["groups"][0]["properties"][0]["value"], "^[a-z]+@posthog\\.com$")

    @parameterized.expand(
        [
            ("python_valid_pg_invalid_persons", "person", None, "2.3.9{0-9}{1}"),
            ("python_valid_pg_invalid_groups", "group", 1, "2.3.9{0-9}{1 ef}"),
        ]
    )
    def test_can_create_flag_with_postgres_incompatible_regex(self, _name, prop_type, group_type_index, pattern):
        if prop_type == "group":
            create_group_type_mapping_without_created_at(
                team=self.team,
                project_id=self.team.project_id,
                group_type="xyz",
                group_type_index=group_type_index,
            )
        prop = {"key": "email", "type": prop_type, "value": pattern, "operator": "regex"}
        if group_type_index is not None:
            prop["group_type_index"] = group_type_index
        filters: dict = {"groups": [{"rollout_percentage": 65, "properties": [prop]}]}
        if group_type_index is not None:
            filters["aggregation_group_type_index"] = group_type_index
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            {"name": "Beta feature", "key": f"beta-{prop_type}", "filters": filters},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        saved = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{response.json()['id']}").json()
        self.assertEqual(saved["filters"]["groups"][0]["properties"][0]["value"], pattern)

    def test_bulk_keys_works_with_personal_api_key(self):
        """Once enabled as MCP tool with feature_flag:read scope, PAT requests must succeed."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="pat-scope-test",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            scopes=["feature_flag:read"],
            secure_value=hash_key_value(personal_api_key),
        )
        self.client.logout()
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_keys/",
            {"ids": [flag.id]},
            format="json",
            headers={"authorization": f"Bearer {personal_api_key}"},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"keys": {str(flag.id): "pat-scope-test"}}

    def test_bulk_update_tags_works_with_personal_api_key(self):
        """Same scope-config bug on bulk_update_tags; same fix in tagged_item.py."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="pat-tag-test",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            scopes=["feature_flag:write"],
            secure_value=hash_key_value(personal_api_key),
        )
        self.client.logout()
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
            {"ids": [flag.id], "action": "add", "tags": ["foo"]},
            format="json",
            headers={"authorization": f"Bearer {personal_api_key}"},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        # Pin the body so a regression that grants the PAT scope but loses the
        # mutation (broken preload_object_access_controls, wrong scope_object,
        # etc.) can't stay green: the endpoint returns 200 with the flag in
        # `skipped` rather than a non-2xx status when ACLs drop it.
        body = response.json()
        assert body["updated"] == [{"id": flag.id, "tags": ["foo"]}]
        assert body["skipped"] == []

    def test_bulk_update_tags_with_malformed_replay_gate_columns(self):
        # Replay usage must be computed by JSONB containment, never by casting the stored id
        # to integer: a sibling team's non-integer session_recording_linked_flag id would
        # error every flags queryset in the project, including bulk_update_tags and list.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-cast-test")
        self.team.session_recording_linked_flag = {"id": flag.id, "key": flag.key}
        self.team.save()
        Team.objects.create(
            organization=self.organization,
            project=self.team.project,
            session_recording_linked_flag={"id": "not-an-int", "key": "some-key"},
        )
        Team.objects.create(
            organization=self.organization,
            project=self.team.project,
            session_recording_trigger_groups={"groups": "not-a-list"},
        )
        Team.objects.create(
            organization=self.organization,
            project=self.team.project,
            session_recording_trigger_groups={"groups": ["not-a-dict"]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_update_tags/",
            {"ids": [flag.id], "action": "add", "tags": ["foo"]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["updated"] == [{"id": flag.id, "tags": ["foo"]}]
        assert body["skipped"] == []

        # A wrong OuterRef correlation in the annotation would still return 200s, so assert
        # the linked flag actually reports replay usage through the list endpoint.
        list_response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/")
        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        listed = next(f for f in list_response.json()["results"] if f["id"] == flag.id)
        assert listed["is_used_in_replay_settings"] is True

    # Lives in the feature-flag test file (instead of test_insight.py) so the
    # full bulk-ops PAT regression story — positive feature-flag cases and the
    # negative cross-resource block — stays adjacent for reviewers of #57885.
    def test_feature_flag_write_pat_cannot_mutate_insight_tags(self):
        """A feature_flag:write PAT must not reach Insight.bulk_update_tags via the shared mixin."""
        insight = Insight.objects.create(team=self.team, name="x", created_by=self.user)
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            scopes=["feature_flag:write"],
            secure_value=hash_key_value(personal_api_key),
        )
        self.client.logout()
        response = self.client.post(
            f"/api/projects/{self.team.id}/insights/bulk_update_tags/",
            {"ids": [insight.id], "action": "add", "tags": ["foo"]},
            format="json",
            headers={"authorization": f"Bearer {personal_api_key}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_member_still_blocked_from_bulk_keys_default_none_flag(self) -> None:
        # bulk_keys must not leak keys for flags the user has been explicitly
        # denied, even when the caller submits the ID directly.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        other = self._create_user("other-bulk-keys@posthog.com", level=OrganizationMembership.Level.MEMBER)

        visible_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="visible flag",
            key="visible-flag",
        )
        blocked_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="blocked flag",
            key="blocked-flag",
        )
        AccessControl.objects.create(
            resource="feature_flag", resource_id=blocked_flag.id, team=self.team, access_level="none"
        )

        self.client.force_login(other)
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_keys/",
            {"ids": [visible_flag.id, blocked_flag.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        keys = response.json()["keys"]
        self.assertEqual(keys.get(str(visible_flag.id)), "visible-flag")
        self.assertNotIn(str(blocked_flag.id), keys)

    def test_member_with_explicit_viewer_grant_can_bulk_keys_default_none_flag(self) -> None:
        # This is the inverse of the test above. A flag with a team-wide "none"
        # default and an explicit viewer grant for this member must round-trip.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        grantee = self._create_user("grantee-bulk-keys@posthog.com", level=OrganizationMembership.Level.MEMBER)
        grantee_membership = grantee.organization_memberships.get(organization=self.organization)

        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="granted flag",
            key="granted-flag",
        )
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")
        AccessControl.objects.create(
            resource="feature_flag",
            resource_id=flag.id,
            team=self.team,
            organization_member=grantee_membership,
            access_level="viewer",
        )

        self.client.force_login(grantee)
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_keys/",
            {"ids": [flag.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["keys"].get(str(flag.id)), "granted-flag")

    def test_org_admin_can_bulk_keys_default_none_flag(self) -> None:
        # Exercises the include_all_if_admin=True short-circuit: org admins must
        # be able to resolve keys for flags with a team-wide "none" default,
        # matching the list endpoint's behavior for feature_flag.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        creator = self._create_user("creator-bulk-keys@posthog.com", level=OrganizationMembership.Level.MEMBER)
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=creator,
            name="default-none flag",
            key="default-none-flag",
        )
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")

        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_keys/",
            {"ids": [flag.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["keys"].get(str(flag.id)), "default-none-flag")

    def test_member_blocked_from_bulk_keys_via_explicit_deny_on_individual_flag(self) -> None:
        # The team-wide default is permissive, but this flag carries an explicit
        # "none" ACL for the caller's membership. bulk_keys must still drop it.
        # The other IDOR tests deny the flag team-wide, so only this case catches
        # a filter that ignores per-member denies.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        other = self._create_user("other-explicit-deny@posthog.com", level=OrganizationMembership.Level.MEMBER)
        other_membership = other.organization_memberships.get(organization=self.organization)

        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            name="explicit deny flag",
            key="explicit-deny-flag",
        )
        AccessControl.objects.create(
            resource="feature_flag",
            resource_id=flag.id,
            team=self.team,
            organization_member=other_membership,
            access_level="none",
        )

        self.client.force_login(other)
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_keys/",
            {"ids": [flag.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(str(flag.id), response.json()["keys"])

    def test_creator_still_sees_denied_flag_in_bulk_keys(self) -> None:
        # The list filter keeps a creator's own flags visible even under a deny ACL,
        # and bulk_keys uses the same filter.
        # Pinning it so a future "harden the IDOR fix" patch can't silently
        # strip the creator clause and diverge bulk_keys from list.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        creator = self._create_user("creator-self@posthog.com", level=OrganizationMembership.Level.MEMBER)
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=creator,
            name="self-created flag",
            key="self-created-flag",
        )
        AccessControl.objects.create(resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none")

        self.client.force_login(creator)
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_keys/",
            {"ids": [flag.id]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["keys"].get(str(flag.id)), "self-created-flag")


# Wiring guards for #50084 phase 3 enforcement. The validation rule matrix lives in
# test_filters_schema.py and test_filters_validation.py; these prove the endpoint is wired
# to the enforcing serializer and that merged-state PATCH semantics hold end to end.
class TestFeatureFlagFiltersEnforcement(APIBaseTest):
    def _create_flag_via_orm(self, key: str, filters: dict) -> FeatureFlag:
        return FeatureFlag.objects.create(team=self.team, created_by=self.user, key=key, name=key, filters=filters)

    def test_post_with_structurally_invalid_filters_is_rejected(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "bad-filters", "filters": {"groups": [{"rollout_percentage": "50"}]}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["attr"], "filters")
        self.assertEqual(body["code"], "structural.groups[].rollout_percentage.invalid")
        self.assertIn("groups[0].rollout_percentage", body["detail"])

    def test_patch_empty_filters_is_a_validated_noop(self):
        # Deliberately un-normalized: no aggregation_group_type_index at either level. A
        # fixture already carrying those keys cannot fail this assertion, since the only other
        # thing normalization does is coerce the rollout to a float, and 50 == 50.0 in Python.
        original: dict = {
            "groups": [{"properties": [], "rollout_percentage": 50}],
            "payloads": {"true": '"yes"'},
        }
        flag = self._create_flag_via_orm("noop-flag", original)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": {}}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flag.refresh_from_db()
        self.assertEqual(flag.filters, original)

    def test_patch_without_filters_leaves_them_untouched(self):
        # DRF hands DictField an empty dict rather than "absent" for form-encoded input, so a
        # request that never mentions filters still reaches validate_filters.
        original: dict = {"groups": [{"properties": [], "rollout_percentage": 50}]}
        flag = self._create_flag_via_orm("untouched-flag", original)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            data="name=renamed",
            content_type="application/x-www-form-urlencoded",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flag.refresh_from_db()
        self.assertEqual(flag.name, "renamed")
        self.assertEqual(flag.filters, original)

    def test_patch_partial_filters_merges_with_stored_state(self):
        flag = self._create_flag_via_orm("merge-flag", {"groups": [{"properties": [], "rollout_percentage": 50}]})

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"payloads": {"true": '"hello"'}}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flag.refresh_from_db()
        self.assertEqual(flag.filters["payloads"], {"true": '"hello"'})
        self.assertEqual(flag.filters["groups"][0]["rollout_percentage"], 50)

    def test_patch_groups_absent_preserves_but_empty_list_clears_targeting(self):
        # Pins the locked #50084 merge asymmetry: absent `groups` must merge as "keep stored
        # targeting", while an explicit [] is clear-targeting.
        flag = self._create_flag_via_orm(
            "clear-targeting-flag", {"groups": [{"properties": [], "rollout_percentage": 50}]}
        )

        absent = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"payloads": {"true": '"kept"'}}},
            format="json",
        )
        self.assertEqual(absent.status_code, status.HTTP_200_OK)
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"][0]["rollout_percentage"], 50)

        cleared = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": []}},
            format="json",
        )
        self.assertEqual(cleared.status_code, status.HTTP_200_OK)
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"], [])
        self.assertEqual(flag.filters["payloads"], {"true": '"kept"'})

    def test_stored_violating_flag_blocks_filters_edits_only(self):
        stored = {
            "groups": [
                {
                    "properties": [{"key": "email", "type": "person", "operator": "is_contained_within", "value": "x"}],
                    "rollout_percentage": None,
                }
            ]
        }
        flag = self._create_flag_via_orm("violating-flag", stored)

        read = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")
        self.assertEqual(read.status_code, status.HTTP_200_OK)
        self.assertEqual(read.json()["filters"], stored)

        rename = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"name": "renamed"}, format="json"
        )
        self.assertEqual(rename.status_code, status.HTTP_200_OK)

        filters_edit = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"payloads": {"true": '"x"'}}},
            format="json",
        )
        self.assertEqual(filters_edit.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(filters_edit.json()["attr"], "filters")

    # Two cross-field violations that reach the same decision point, so a case can enforce one
    # and leave the other rolling out. Both are structurally valid; a structural failure would
    # short-circuit before the cross-field tier runs.
    _SUM_RULE = "cross_field.variant_rollout_sum_not_100"
    _VARIANT_RULE = "cross_field.group_variant_not_a_variant"
    _VIOLATES_SUM: dict = {
        "groups": [{"properties": [], "rollout_percentage": 100}],
        "multivariate": {"variants": [{"key": "a", "rollout_percentage": 30}, {"key": "b", "rollout_percentage": 30}]},
    }
    _VIOLATES_VARIANT: dict = {
        "groups": [{"properties": [], "rollout_percentage": 100, "variant": "ghost"}],
        "multivariate": {"variants": [{"key": "a", "rollout_percentage": 50}, {"key": "b", "rollout_percentage": 50}]},
    }

    @parameterized.expand(
        [
            ("enforced rule rejects", {_SUM_RULE}, _VIOLATES_SUM, status.HTTP_400_BAD_REQUEST),
            ("rule still rolling out is accepted", {_SUM_RULE}, _VIOLATES_VARIANT, status.HTTP_201_CREATED),
            ("unset enforces nothing", set(), _VIOLATES_SUM, status.HTTP_201_CREATED),
            ("wildcard enforces every rule", {"*"}, _VIOLATES_VARIANT, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_only_the_rules_in_the_setting_reject(
        self, name: str, enforced_rules: set[str], filters: dict, expected_status: int
    ) -> None:
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"key": f"rollout-{abs(hash(name))}", "filters": filters},
                format="json",
            )

        self.assertEqual(response.status_code, expected_status, response.json())

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES={_SUM_RULE})
    def test_a_rule_still_rolling_out_does_not_reject_by_sharing_a_request(self) -> None:
        # Both rules are violated but only one is enforced. The write is rejected for that one
        # alone, so turning on a rule cannot make a second rule's message reach a customer.
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "mixed-violations",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100, "variant": "ghost"}],
                    "multivariate": {
                        "variants": [{"key": "a", "rollout_percentage": 30}, {"key": "b", "rollout_percentage": 30}]
                    },
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["code"], self._SUM_RULE)
        self.assertNotIn("ghost", body["detail"])

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES={"structural.multivariate.variants[].key.max_length"})
    def test_structural_tier_also_rejects_only_the_enforced_rule(self) -> None:
        # The structural tier decides separately from the cross-field one, so it needs its own
        # case. Both violations are on variant keys, which the serde guard only type-checks, so
        # they reach the structural tier instead of being rejected before it. Every write rejects
        # a new empty key, so the stored flag holds the blank key that the write keeps.
        flag = self._create_flag_via_orm(
            "mixed-structural-violations",
            {
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {"variants": [{"key": "", "rollout_percentage": 100}]},
            },
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [
                            {"key": "", "rollout_percentage": 50},
                            {"key": "x" * 401, "rollout_percentage": 50},
                        ]
                    },
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["code"], "structural.multivariate.variants[].key.max_length")
        self.assertNotIn("blank", body["detail"])

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_kill_switch_logs_new_rules_but_still_rejects_serde_unsafe_input(self):
        # A variant key over 400 characters is structurally invalid but still deserializes as a
        # Rust String, so log-only mode records it without widening the cache-poisoning surface.
        new_rule_only = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "bypassed-flag",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": None}],
                    "multivariate": {"variants": [{"key": "x" * 401, "rollout_percentage": 100}]},
                },
            },
            format="json",
        )
        self.assertEqual(new_rule_only.status_code, status.HTTP_201_CREATED, new_rule_only.json())
        flag = FeatureFlag.objects.get(id=new_rule_only.json()["id"])
        self.assertEqual(flag.filters["multivariate"]["variants"][0]["key"], "x" * 401)

        # But the pre-enforcement type/bounds checks stay active: cache-poisoning input is
        # rejected exactly as before enforcement shipped, switch or no switch.
        serde_unsafe = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "poison-flag", "filters": {"groups": [{"properties": [], "rollout_percentage": "50"}]}},
            format="json",
        )
        self.assertEqual(serde_unsafe.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            serde_unsafe.json()["detail"], "groups[0].rollout_percentage must be a number or null, got str"
        )

    def test_display_passthrough_fields_round_trip(self):
        filters = {
            "groups": [
                {
                    "properties": [
                        {
                            "key": "email",
                            "type": "person",
                            "operator": "icontains",
                            "value": "@x.com",
                            "label": "Email",
                        }
                    ],
                    "rollout_percentage": None,
                    "description": "First rollout cohort",
                    "sort_key": "g1",
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "passthrough-flag", "filters": filters},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        stored = FeatureFlag.objects.get(id=response.json()["id"]).filters
        group = stored["groups"][0]
        self.assertEqual(group["description"], "First rollout cohort")
        self.assertEqual(group["sort_key"], "g1")
        self.assertEqual(group["properties"][0]["label"], "Email")


class TestFeatureFlagPropertyAccessControl(APIBaseTest):
    def _create_flag(self, groups: list[dict]) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="restricted-flag", name="Restricted", filters={"groups": groups}
        )

    @staticmethod
    def _flag_condition(flag: FeatureFlag) -> dict:
        return {"key": str(flag.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}

    def _validated_patch_serializer(self, flag: FeatureFlag, data: dict) -> FeatureFlagSerializer:
        request = ServiceRequest(self.user, method="PATCH")
        request.data = data
        serializer = FeatureFlagSerializer(
            flag,
            data=data,
            partial=True,
            context={"request": request, "team_id": self.team.id, "project_id": self.team.project_id},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer

    @parameterized.expand(
        [
            ("person_property", [SALARY], False, SALARY_CONDITION, None, 400),
            ("person_property_with_read_access", [SALARY], True, SALARY_CONDITION, None, 201),
            (
                "parent_of_restricted_property",
                [("profile.tax_id", PropertyDefinition.Type.PERSON, None)],
                False,
                {"key": "profile", "type": "person", "value": "x", "operator": "icontains"},
                None,
                400,
            ),
            (
                "group_property_on_restricted_group_type",
                [("industry", PropertyDefinition.Type.GROUP, 0)],
                False,
                {"key": "industry", "type": "group", "value": "retail", "group_type_index": 0},
                0,
                400,
            ),
            (
                "group_property_on_another_group_type",
                [("industry", PropertyDefinition.Type.GROUP, 1)],
                False,
                {"key": "industry", "type": "group", "value": "retail", "group_type_index": 0},
                0,
                201,
            ),
            (
                "group_property_without_index_on_restricted_flag_aggregation",
                [("industry", PropertyDefinition.Type.GROUP, 0)],
                False,
                {"key": "industry", "type": "group", "value": "retail"},
                0,
                400,
            ),
            ("person_property_in_super_groups", [SALARY], False, SALARY_CONDITION, None, 400, "super_groups"),
            (
                "person_property_named_by_a_json_number",
                [("2024", PropertyDefinition.Type.PERSON, None)],
                False,
                {"key": 2024, "type": "person", "value": "1", "operator": "gt"},
                None,
                400,
            ),
            (
                "person_metadata_read_under_its_prefixed_name",
                [("__posthog_person_metadata__created_at", PropertyDefinition.Type.PERSON, None)],
                False,
                {"key": "created_at", "type": "person_metadata", "value": "2024-01-01", "operator": "is_date_after"},
                None,
                400,
            ),
        ]
    )
    def test_create_rejects_properties_the_member_cannot_read(
        self, _name, restrictions, readable, condition, aggregation, expected_status, conditions_key="groups"
    ):
        restrict_properties(self, restrictions, member=PropertyAccessLevel.READ if readable else None)
        filters: dict[str, Any] = {
            "aggregation_group_type_index": aggregation,
            "groups": [{"properties": [], "rollout_percentage": 100}],
            conditions_key: [{"properties": [condition], "rollout_percentage": 100}],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", {"key": "new-flag", "filters": filters}, format="json"
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")
            self.assertIn(str(condition["key"]), response.json()["detail"])

    def test_update_rejects_adding_a_property_the_member_cannot_read(self):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [], "rollout_percentage": 100}])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": [{"properties": [SALARY_CONDITION], "rollout_percentage": 100}]}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "restricted_property")
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"][0]["properties"], [])

    @parameterized.expand(
        [
            ("property", {"group_type_index": []}, {}, None),
            ("condition", {}, {"aggregation_group_type_index": []}, None),
            ("flag", {}, {}, {"bad": "index"}),
        ]
    )
    def test_malformed_group_type_index_is_a_validation_error(self, _name, prop_extra, condition_extra, aggregation):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "new-flag",
                "filters": {
                    "aggregation_group_type_index": aggregation,
                    "groups": [
                        {
                            "properties": [{"key": "industry", "type": "group", "value": "retail", **prop_extra}],
                            "rollout_percentage": 100,
                            **condition_extra,
                        }
                    ],
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())

    @parameterized.expand(
        [
            ("unchanged", "a", "a", 200),
            ("true_to_one", True, 1, 400),
            ("integer_to_float", [2], [2.0], 400),
            ("display_key_inside_value", ["first", {"name": "x"}], ["first", {"name": "y"}], 400),
        ]
    )
    def test_member_edits_a_value_next_to_a_restricted_condition(self, _name, stored_value, new_value, expected_status):
        restrict_properties(self, [SALARY])
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [{"key": "plan", "type": "person", "value": stored_value}], "rollout_percentage": 100},
            ]
        )
        groups = [
            flag.filters["groups"][0],
            {"properties": [{"key": "plan", "type": "person", "value": new_value}], "rollout_percentage": 100},
        ]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": {"groups": groups}}, format="json"
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")

    @parameterized.expand(
        [
            ("key", "renamed-flag", 400),
            ("bucketing_identifier", "device_id", 400),
            ("ensure_experience_continuity", True, 400),
            ("ensure_experience_continuity", False, 200),
        ]
    )
    def test_member_changes_bucketing_of_a_flag_using_a_restricted_property(self, field, value, expected_status):
        restrict_properties(self, [SALARY])
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [], "rollout_percentage": 50},
            ]
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {field: value}, format="json"
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")

    def test_member_cannot_switch_a_condition_from_inherited_to_person_aggregation(self):
        restrict_properties(self, [("industry", PropertyDefinition.Type.GROUP, 0)])
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="restricted-flag",
            filters={
                "aggregation_group_type_index": 0,
                "groups": [
                    {"properties": [{"key": "industry", "type": "group", "value": "retail", "group_type_index": 0}]},
                    {"properties": [], "rollout_percentage": 50},
                ],
            },
        )
        groups = [flag.filters["groups"][0], {**flag.filters["groups"][1], "aggregation_group_type_index": None}]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": {"groups": groups}}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["code"], "restricted_property")

    def test_bucketing_check_reads_the_row_locked_for_the_save(self):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [], "rollout_percentage": 50}])
        serializer = self._validated_patch_serializer(flag, {"key": "renamed-flag"})
        FeatureFlag.objects.filter(pk=flag.pk).update(
            filters={
                "groups": [
                    {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                    {"properties": [], "rollout_percentage": 50},
                ]
            }
        )

        with self.assertRaises(ValidationError) as caught:
            serializer.save()

        self.assertEqual(caught.exception.get_codes(), ["restricted_property"])
        flag.refresh_from_db()
        self.assertEqual(flag.key, "restricted-flag")

    @parameterized.expand(
        [
            ("delete_only", SALARY, SALARY_CONDITION, False),
            (
                "echoing_a_numeric_property_key",
                ("2", PropertyDefinition.Type.PERSON, None),
                {"key": 2, "type": "person", "operator": "exact", "value": "yes"},
                True,
            ),
        ]
    )
    def test_member_deletes_an_experiment_flag_using_a_restricted_property(
        self, _name, restriction, condition, echo_filters
    ):
        restrict_properties(self, [restriction])
        flag = self._create_flag([{"properties": [condition], "rollout_percentage": 100}])
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id)
        body: dict = {"deleted": True, "filters": flag.filters} if echo_filters else {"deleted": True}

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        flag.refresh_from_db()
        self.assertTrue(flag.deleted)
        self.assertEqual(flag.key, f"restricted-flag:deleted:{flag.id}")

    def test_stale_key_echo_does_not_count_as_a_bucketing_change(self):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [SALARY_CONDITION], "rollout_percentage": 100}])
        payload = {
            "name": "Renamed",
            "key": "restricted-flag",
            "version": 0,
            "original_flag": {"name": "Restricted", "key": "restricted-flag"},
        }
        serializer = self._validated_patch_serializer(flag, payload)
        FeatureFlag.objects.filter(pk=flag.pk).update(key="concurrent-key", version=1)

        serializer.save()

        flag.refresh_from_db()
        self.assertEqual((flag.name, flag.key), ("Renamed", "concurrent-key"))

    @parameterized.expand(
        [
            ("restricted_enrollment_key", "demo", "demo", 400),
            ("key_saved_without_whitespace", " demo ", "demo", 400),
            ("key_sent_as_a_number", 5, "5", 400),
            ("other_key", "other", "demo", 201),
        ]
    )
    def test_enrollment_gate_reads_a_person_property_named_after_the_key(
        self, _name, key, restricted_key, expected_status
    ):
        restrict_properties(self, [(f"$feature_enrollment/{restricted_key}", PropertyDefinition.Type.PERSON, None)])

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": key,
                "filters": {"feature_enrollment": True, "groups": [{"properties": [], "rollout_percentage": 0}]},
            },
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")

    @parameterized.expand(
        [
            ("gate_suppressed_only", {"approval_apply": True}, True),
            ("approved_change_replay", {"approval_apply": True, APPROVED_FLAG_CHANGE_REPLAY: True}, False),
        ]
    )
    def test_only_an_approved_change_replay_skips_the_check(self, _name, extra_context, expect_refusal):
        restrict_properties(self, [SALARY])
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [], "rollout_percentage": 100},
            ]
        )
        groups = [flag.filters["groups"][0], {"properties": [], "rollout_percentage": 0}]

        def write() -> None:
            update_flag(
                flag,
                {"filters": {"groups": groups}},
                team=self.team,
                user=self.user,
                request=ServiceRequest(self.user, method="PATCH"),
                serializer_context=extra_context,
            )

        if expect_refusal:
            with self.assertRaises(ValidationError) as caught:
                write()
            self.assertIn("restricted_property", str(caught.exception.get_codes()))
        else:
            write()
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"][1]["rollout_percentage"], 100 if expect_refusal else 0)

    @parameterized.expand([("original_key_taken", True, 400), ("original_key_free", False, 200)])
    def test_restoring_a_flag_under_a_new_key(self, _name, key_taken, expected_status):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [SALARY_CONDITION], "rollout_percentage": 20}])
        FeatureFlag.objects.filter(pk=flag.pk).update(
            deleted=True, active=False, key=f"restricted-flag:deleted:{flag.id}"
        )
        if key_taken:
            FeatureFlag.objects.create(team=self.team, created_by=self.user, key="restricted-flag", filters={})

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"deleted": False}, format="json"
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        flag.refresh_from_db()
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")
            self.assertTrue(flag.deleted)
        else:
            self.assertEqual((flag.deleted, flag.key), (False, "restricted-flag"))

    def test_numeric_property_key_swapped_for_its_float_spelling(self):
        restrict_properties(self, [("2.0", PropertyDefinition.Type.PERSON, None)])
        flag = self._create_flag(
            [
                {
                    "properties": [{"key": 2, "type": "person", "operator": "exact", "value": "yes"}],
                    "rollout_percentage": 100,
                }
            ]
        )
        groups = [
            {**flag.filters["groups"][0], "properties": [{**flag.filters["groups"][0]["properties"][0], "key": 2.0}]}
        ]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": {"groups": groups}}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["code"], "restricted_property")

    @parameterized.expand(
        [
            ("enrollment_sent_with_the_restore", False, {"deleted": False, "filters": {"feature_enrollment": True}}),
            ("enrollment_stored", True, {"deleted": False}),
        ]
    )
    def test_restoring_an_enrollment_flag_checks_the_restored_key(self, _name, stored_enrollment, body):
        restrict_properties(self, [("$feature_enrollment/demo", PropertyDefinition.Type.PERSON, None)])
        flag = self._create_flag([{"properties": [], "rollout_percentage": 0}])
        FeatureFlag.objects.filter(pk=flag.pk).update(
            deleted=True,
            active=True,
            key=f"demo:deleted:{flag.id}",
            filters={**flag.filters, "feature_enrollment": stored_enrollment},
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", body, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["code"], "restricted_property")

    @parameterized.expand([("string", "False"), ("float", 0.0)])
    def test_restore_sent_in_another_false_form_checks_the_restored_key(self, _name, sent_deleted):
        flag = self._create_flag([{"properties": [], "rollout_percentage": 0}])
        FeatureFlag.objects.filter(pk=flag.pk).update(deleted=True, key=f"demo:deleted:{flag.id}")
        restrict_properties(
            self, [(f"$feature_enrollment/demo:deleted:{flag.id}", PropertyDefinition.Type.PERSON, None)]
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"deleted": sent_deleted, "filters": {"feature_enrollment": True}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

    def test_enrollment_check_reads_the_key_locked_for_the_save(self):
        restrict_properties(self, [("$feature_enrollment/new", PropertyDefinition.Type.PERSON, None)])
        flag = self._create_flag([{"properties": [], "rollout_percentage": 0}])
        serializer = self._validated_patch_serializer(flag, {"filters": {"feature_enrollment": True}})
        FeatureFlag.objects.filter(pk=flag.pk).update(key="new")

        with self.assertRaises(ValidationError) as caught:
            serializer.save()

        self.assertIn("restricted_property", str(caught.exception.get_codes()))
        flag.refresh_from_db()
        self.assertNotEqual(flag.filters.get("feature_enrollment"), True)

    @parameterized.expand(
        [
            ("patch", False, False, 400),
            ("empty", False, False, 400),
            ("action", False, False, 400),
            ("restore", True, True, 400),
            ("restore_disabled", False, True, 200),
            ("turn_off", True, False, 200),
        ]
    )
    def test_turning_on_a_flag_using_a_restricted_property(self, mode, stored_active, stored_deleted, expected_status):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [SALARY_CONDITION], "rollout_percentage": 100}])
        FeatureFlag.objects_including_soft_deleted.filter(pk=flag.pk).update(
            active=stored_active, deleted=stored_deleted
        )
        url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/"

        if mode == "turn_off":
            response = self.client.patch(url, {"active": False}, format="json")
        else:
            response = turn_flag_on(self.client, url, "restore" if mode == "restore_disabled" else mode)

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")

    @parameterized.expand(
        [
            ("rollout", {"filters": {"groups": [{"properties": [], "rollout_percentage": 0}]}}, True, 0, 400),
            ("key", {"key": "renamed-dependency"}, True, 0, 400),
            ("turn_on", {"active": True}, False, 0, 400),
            (
                "rollout_two_hops_away",
                {"filters": {"groups": [{"properties": [], "rollout_percentage": 0}]}},
                True,
                1,
                400,
            ),
            ("evaluation_runtime", {"evaluation_runtime": "server"}, True, 0, 400),
            ("evaluation_contexts", {"evaluation_contexts": ["web"]}, True, 0, 400),
            ("name", {"name": "Renamed"}, True, 0, 200),
            ("unchanged_evaluation_contexts", {"evaluation_contexts": []}, True, 0, 200),
        ]
    )
    def test_member_changes_a_flag_that_a_flag_using_a_restricted_property_depends_on(
        self, _name, body, dependency_active, flags_between, expected_status
    ):
        restrict_properties(self, [SALARY])
        dependency = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="dependency",
            active=dependency_active,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        depended_on = dependency
        for index in range(flags_between):
            depended_on = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"between-{index}",
                filters={"groups": [{"properties": [self._flag_condition(depended_on)], "rollout_percentage": 100}]},
            )
        self._create_flag(
            [
                {"properties": [self._flag_condition(depended_on)], "rollout_percentage": 100},
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
            ]
        )

        # Evaluation contexts are written only while their feature flag is on.
        with patch("posthoganalytics.feature_enabled", return_value=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{dependency.id}/", body, format="json"
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")
            # The dependent flag may be hidden from the member, so the error doesn't name what it targets.
            self.assertNotIn("salary", response.json()["detail"])

    def test_member_who_can_read_every_property_skips_the_dependent_lookup(self):
        dependency = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="dependency",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        with patch("products.feature_flags.backend.api.feature_flag._transitive_dependent_flags") as walk:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{dependency.id}/",
                {"filters": {"groups": [{"properties": [], "rollout_percentage": 0}]}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        walk.assert_not_called()

    def test_flag_with_null_properties_does_not_break_the_dependent_lookup(self):
        restrict_properties(self, [SALARY])
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="null-properties",
            filters={"groups": [{"properties": None, "rollout_percentage": 100}]},
        )
        flag = self._create_flag([{"properties": [], "rollout_percentage": 50}])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": [{"properties": [], "rollout_percentage": 60}]}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())

    @parameterized.expand(
        [
            ("evaluation_runtime", {"evaluation_runtime": "server"}),
            ("evaluation_contexts", {"evaluation_contexts": ["web"]}),
        ]
    )
    def test_dependent_check_reads_the_dependents_at_save_time(self, _name, body):
        restrict_properties(self, [SALARY])
        dependency = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="dependency",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        with patch("posthoganalytics.feature_enabled", return_value=True):
            serializer = self._validated_patch_serializer(dependency, body)
            dependent = self._create_flag(
                [
                    {"properties": [self._flag_condition(dependency)], "rollout_percentage": 100},
                    {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                ]
            )
            # Created after validation, so the runtime check runs against a dependent that already evaluates on the server.
            FeatureFlag.objects.filter(pk=dependent.pk).update(evaluation_runtime="server")
            with self.assertRaises(ValidationError) as caught:
                serializer.save()

        self.assertIn("restricted_property", str(caught.exception.get_codes()))

    @parameterized.expand(
        [
            ("full_filters_echo", lambda groups: {"groups": groups}),
            ("payloads_only", lambda groups: {"payloads": {"true": '{"plan": "pro"}'}}),
        ]
    )
    def test_filters_write_cannot_restore_targeting_removed_meanwhile(self, _name, sent_filters):
        restrict_properties(self, [SALARY])
        groups = [
            {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
            {"properties": [], "rollout_percentage": 50},
        ]
        flag = self._create_flag(groups)
        serializer = self._validated_patch_serializer(flag, {"filters": sent_filters(groups)})
        FeatureFlag.objects.filter(pk=flag.pk).update(filters={"groups": groups[1:]})

        with self.assertRaises(ValidationError) as caught:
            serializer.save()

        self.assertIn("restricted_property", str(caught.exception.get_codes()))
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"], groups[1:])

    def test_unchanged_echo_after_a_concurrent_value_type_change_is_refused(self):
        restrict_properties(self, [SALARY])
        groups = [
            {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
            {"properties": [{"key": "plan", "type": "person", "value": True}], "rollout_percentage": 100},
        ]
        flag = self._create_flag(groups)
        serializer = self._validated_patch_serializer(flag, {"filters": {"groups": groups}})
        changed = [
            groups[0],
            {"properties": [{"key": "plan", "type": "person", "value": 1}], "rollout_percentage": 100},
        ]
        FeatureFlag.objects.filter(pk=flag.pk).update(filters={"groups": changed})

        with self.assertRaises(ValidationError) as caught:
            serializer.save()

        self.assertIn("restricted_property", str(caught.exception.get_codes()))

    @parameterized.expand([("restricted_property_added", [SALARY_CONDITION], 400), ("rollout_changed", [], 200)])
    def test_change_by_a_user_outside_the_organization(self, _name, properties, expected_status):
        # Only a member rule restricts salary, so the default rules alone would let the change through.
        restrict_properties(self, [SALARY], member=PropertyAccessLevel.NONE, default=None)
        flag = self._create_flag([{"properties": [], "rollout_percentage": 100}])
        outsider = User.objects.create_and_join(
            Organization.objects.create(name="Elsewhere"), "outsider@example.com", "password"
        )

        def write() -> None:
            update_flag(
                flag,
                {"filters": {"groups": [{"properties": properties, "rollout_percentage": 50}]}},
                team=self.team,
                user=outsider,
                request=ServiceRequest(outsider, method="PATCH"),
            )

        if expected_status == 400:
            with self.assertRaises(ValidationError) as caught:
                write()
            self.assertIn("restricted_property", str(caught.exception.get_codes()))
        else:
            write()
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"][0]["rollout_percentage"], 50 if expected_status == 200 else 100)

    def test_write_by_a_user_outside_the_organization_is_refused(self):
        restrict_properties(self, [SALARY])
        flag = self._create_flag([{"properties": [], "rollout_percentage": 100}])
        former_member = User.objects.create_and_join(self.organization, "former@example.com", "password123")
        self.organization.memberships.filter(user=former_member).delete()
        groups = [{"properties": [SALARY_CONDITION], "rollout_percentage": 100}]

        with self.assertRaises(ValidationError) as caught:
            update_flag(flag, {"filters": {"groups": groups}}, team=self.team, user=former_member)

        self.assertIn("no longer in the organization", str(caught.exception.detail))
        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"], [{"properties": [], "rollout_percentage": 100}])

    def test_system_write_changes_targeting_of_a_flag_using_a_restricted_property(self):
        restrict_properties(self, [SALARY])
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [], "rollout_percentage": 100},
            ]
        )
        groups = [*flag.filters["groups"][:1], {"properties": [], "rollout_percentage": 0}]

        update_flag(flag, {"filters": {"groups": groups}}, team=self.team, user=None)

        flag.refresh_from_db()
        self.assertEqual(flag.filters["groups"][1]["rollout_percentage"], 0)

    @parameterized.expand(
        [
            ("unchanged_targeting", lambda filters: filters, 200),
            (
                "editor_sort_key_added",
                lambda filters: {**filters, "groups": [{**group, "sort_key": "abc"} for group in filters["groups"]]},
                200,
            ),
            ("payload_changed", lambda filters: {**filters, "payloads": {"true": '{"plan": "pro"}'}}, 200),
            ("every_restricted_condition_removed", lambda filters: {**filters, "groups": filters["groups"][1:]}, 200),
            (
                "other_condition_rollout_changed",
                lambda filters: {
                    **filters,
                    "groups": [filters["groups"][0], {**filters["groups"][1], "rollout_percentage": 0}],
                },
                400,
            ),
            (
                "condition_added_next_to_restricted_one",
                lambda filters: {
                    **filters,
                    "groups": [
                        {
                            **filters["groups"][0],
                            "properties": [
                                *filters["groups"][0]["properties"],
                                {"key": "email", "value": "a@example.com"},
                            ],
                        },
                        filters["groups"][1],
                    ],
                },
                400,
            ),
        ]
    )
    def test_member_edits_flag_already_using_a_property_they_cannot_read(self, _name, edit_filters, expected_status):
        restrict_properties(self, [SALARY])
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [], "rollout_percentage": 100},
            ]
        )
        read = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/").json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"name": "Renamed", "filters": edit_filters(read["filters"])},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        flag.refresh_from_db()
        self.assertEqual(flag.name, "Renamed" if expected_status == 200 else "Restricted")
        if expected_status == 400:
            self.assertEqual(response.json()["code"], "restricted_property")

    def test_member_renames_flag_whose_cohort_condition_stores_stale_markers(self):
        restrict_properties(self, [SALARY])
        cohort = Cohort.objects.create(team=self.team, name="Paying")
        stale_cohort_condition = {
            "key": "id",
            "type": "cohort",
            "value": cohort.pk,
            "cohort_deleted": True,
            "cohort_missing": True,
        }
        flag = self._create_flag(
            [
                {"properties": [SALARY_CONDITION], "rollout_percentage": 100},
                {"properties": [stale_cohort_condition], "rollout_percentage": 100},
            ]
        )
        read = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/").json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"name": "Renamed", "filters": read["filters"]},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.json())


class TestCohortGenerationForFeatureFlag(APIBaseTest, ClickhouseTestMixin):
    """
    Orchestration tests for get_cohort_actors_for_feature_flag with the Rust batch
    evaluation HTTP client mocked. Evaluation correctness lives in the Rust service's
    own test suite (rust/feature-flags/tests/test_batch_flag_evaluation.rs).
    """

    def _create_flag(self, key: str = "some-feature", **kwargs) -> FeatureFlag:
        defaults: dict = {
            "team": self.team,
            "filters": {
                "groups": [{"properties": [{"key": "key", "value": "value", "type": "person"}]}],
                "multivariate": None,
            },
            "name": "some feature",
            "key": key,
            "created_by": self.user,
        }
        defaults.update(kwargs)
        return FeatureFlag.objects.create(**defaults)

    def _create_static_cohort(self) -> Cohort:
        return Cohort.objects.create(team=self.team, is_static=True, name="some cohort")

    @staticmethod
    def _page(uuids: list[str], next_cursor: int | None = None, errors_count: int = 0) -> dict:
        return {"matched_person_uuids": uuids, "next_cursor": next_cursor, "errors_count": errors_count}

    @staticmethod
    def _metric(name: str, **labels: str) -> float:
        # Metrics are process-global, so tests assert deltas against a before-value.
        return REGISTRY.get_sample_value(name, labels or None) or 0.0

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_deleted_flag_returns_empty_without_calling_service(self, mock_batch_evaluate):
        self._create_flag(deleted=True)
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        # don't even try inserting anything, because invalid flag, so None instead of 0
        self.assertEqual(cohort.count, None)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_inactive_flag_returns_empty_without_calling_service(self, mock_batch_evaluate):
        self._create_flag(active=False)
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, None)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_flag_in_another_config_format_records_an_error_without_calling_service(self, mock_batch_evaluate):
        self._create_flag(filters={"version": 2, "return_type": "boolean", "default_value": False, "rules": []})
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual((cohort.count, cohort.is_calculating, cohort.errors_calculating), (None, False, 1))

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_inactive_flag_in_another_config_format_is_a_clean_no_op(self, mock_batch_evaluate):
        self._create_flag(
            active=False, filters={"version": 2, "return_type": "boolean", "default_value": False, "rules": []}
        )
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual((cohort.count, cohort.is_calculating, cohort.errors_calculating), (None, False, 0))

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_group_flag_returns_empty_without_calling_service(self, mock_batch_evaluate):
        self._create_flag(
            filters={
                "groups": [{"properties": [{"key": "key", "value": "value", "type": "group", "group_type_index": 1}]}],
                "multivariate": None,
                "aggregation_group_type_index": 1,
            }
        )
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, None)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_non_existing_flag_returns_empty_without_calling_service(self, mock_batch_evaluate):
        cohort = self._create_static_cohort()

        get_cohort_actors_for_feature_flag(cohort.pk, "does-not-exist", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, None)

    @parameterized.expand(
        [
            ("inactive_flag", {"active": False}),
            (
                "group_aggregated_flag",
                {
                    "filters": {
                        "groups": [
                            {"properties": [{"key": "key", "value": "value", "type": "group", "group_type_index": 1}]}
                        ],
                        "multivariate": None,
                        "aggregation_group_type_index": 1,
                    }
                },
            ),
            ("missing_flag", None),
        ]
    )
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_guard_paths_clear_is_calculating(self, _name, flag_kwargs, mock_batch_evaluate):
        # The enqueue site sets is_calculating=True before dispatching, so every guard
        # exit must clear it rather than leave the cohort stuck. Each branch has its own
        # _safe_save_cohort_state call: the missing-flag exit (except FeatureFlag.DoesNotExist)
        # is separate from the combined inactive / group-aggregated branch.
        if flag_kwargs is not None:
            self._create_flag(**flag_kwargs)
        cohort = self._create_static_cohort()
        cohort.is_calculating = True
        cohort.save(update_fields=["is_calculating"])

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_not_called()
        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_matched_persons_are_added_to_cohort(self, mock_batch_evaluate):
        self._create_flag()
        p1 = _create_person(team=self.team, distinct_ids=["person1"], properties={"key": "value"}, immediate=True)
        p2 = _create_person(team=self.team, distinct_ids=["person2"], properties={"key": "value"}, immediate=True)
        _create_person(team=self.team, distinct_ids=["person3"], properties={}, immediate=True)
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.return_value = self._page([str(p1.uuid), str(p2.uuid)])

        completed_before = self._metric("cohort_flag_generation_completed_total", outcome="success")
        duration_count_before = self._metric("cohort_flag_generation_duration_seconds_count", outcome="success")

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(
            self._metric("cohort_flag_generation_completed_total", outcome="success"), completed_before + 1
        )
        self.assertEqual(
            self._metric("cohort_flag_generation_duration_seconds_count", outcome="success"),
            duration_count_before + 1,
        )
        mock_batch_evaluate.assert_called_once_with(
            team_id=self.team.pk,
            project_id=self.team.project_id,
            flag_key="some-feature",
            expected_version=1,
            expected_property_matching_version=1,
            expected_null_counts_as_not_set=False,
            cursor=0,
            limit=1_000,
        )
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 2)
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 0)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons")
        self.assertEqual(len(response.json()["results"]), 2, response)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_flag_matching_nobody_finalizes_empty_cohort(self, mock_batch_evaluate):
        self._create_flag()
        cohort = self._create_static_cohort()

        # A zero-match run inserts nobody and still records a count of 0 instead of leaving it unset.
        mock_batch_evaluate.return_value = self._page([])

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        mock_batch_evaluate.assert_called_once()
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 0)
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 0)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_cursor_loop_advances_and_terminates(self, mock_batch_evaluate):
        self._create_flag()
        TeamFeatureFlagsConfig.objects.filter(team=self.team).update(property_matching_version=2)
        persons = [
            _create_person(team=self.team, distinct_ids=[f"person{i}"], properties={"key": "value"}, immediate=True)
            for i in range(3)
        ]
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        pages = iter(
            [
                self._page([str(persons[0].uuid)], next_cursor=100),
                self._page([str(persons[1].uuid)], next_cursor=200),
                self._page([str(persons[2].uuid)], next_cursor=None),
            ]
        )
        open_history_rows_during_run = []

        def evaluate_page(*args, **kwargs):
            open_history_rows_during_run.append(
                CohortCalculationHistory.objects.filter(cohort=cohort, finished_at__isnull=True).count()
            )
            return next(pages)

        mock_batch_evaluate.side_effect = evaluate_page

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk, batchsize=2)

        self.assertEqual(mock_batch_evaluate.call_count, 3)
        cursors = [call.kwargs["cursor"] for call in mock_batch_evaluate.call_args_list]
        self.assertEqual(cursors, [0, 100, 200])
        limits = {call.kwargs["limit"] for call in mock_batch_evaluate.call_args_list}
        self.assertEqual(limits, {2})
        matching_versions = {
            call.kwargs["expected_property_matching_version"] for call in mock_batch_evaluate.call_args_list
        }
        self.assertEqual(matching_versions, {2})

        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 3)

        # Every static population path records one row per attempt, so a flag-backed cohort's
        # calculation history is not just its failures.
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertIsNone(history.error)
        self.assertEqual(history.count, 3)
        self.assertIsNotNone(history.finished_at)
        # The stuck-cohort sweep measures a live run from this open row.
        self.assertEqual(open_history_rows_during_run, [1, 1, 1])

    @parameterized.expand(
        [
            # The Rust service reads a missing row as False. A team without one must send False.
            ("no_config_row", None, False),
            ("row_false", False, False),
            ("row_true", True, True),
        ]
    )
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_every_page_pins_team_null_counts_as_not_set(
        self, _name, stored_value, expected_value, mock_batch_evaluate
    ):
        self._create_flag()
        if stored_value is None:
            TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()
        else:
            TeamFeatureFlagsConfig.objects.filter(team=self.team).update(null_counts_as_not_set=stored_value)
        cohort = self._create_static_cohort()
        pages = iter([self._page([], next_cursor=100), self._page([], next_cursor=None)])

        def evaluate_page(*args, **kwargs):
            # The mock flips the stored setting during the run. A per-page read would then send a different value.
            TeamFeatureFlagsConfig.objects.update_or_create(
                team=self.team, defaults={"null_counts_as_not_set": not expected_value}
            )
            return next(pages)

        mock_batch_evaluate.side_effect = evaluate_page

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        sent_values = [call.kwargs["expected_null_counts_as_not_set"] for call in mock_batch_evaluate.call_args_list]
        self.assertEqual(sent_values, [expected_value, expected_value])

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_history_write_failure_does_not_fail_a_populated_cohort(self, mock_batch_evaluate):
        self._create_flag()
        person = _create_person(team=self.team, distinct_ids=["person1"], properties={"key": "value"}, immediate=True)
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.return_value = self._page([str(person.uuid)])

        with patch.object(CohortCalculationHistory, "save", side_effect=IntegrityError("no row for you")):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 1)
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 0)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_non_advancing_cursor_fails_instead_of_looping(self, mock_batch_evaluate):
        self._create_flag()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.return_value = self._page([], next_cursor=0)

        with self.assertRaises(RuntimeError):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(mock_batch_evaluate.call_count, 1)

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 1)
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.UNKNOWN)
        self.assertEqual(history.error, get_friendly_error_message(CohortErrorCode.UNKNOWN))

    @parameterized.expand(
        [
            ("soft_time_limit", SoftTimeLimitExceeded()),
            # SystemExit is not an Exception, so this case fails if the orchestrator catches only Exception.
            ("worker_shutdown", SystemExit()),
        ]
    )
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_interrupted_run_is_recorded_as_failure(self, _name, interruption, mock_batch_evaluate):
        self._create_flag()
        cohort = self._create_static_cohort()
        cohort.is_calculating = True
        cohort.save(update_fields=["is_calculating"])

        mock_batch_evaluate.side_effect = interruption

        with self.assertRaises(type(interruption)):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        cohort.refresh_from_db()
        self.assertEqual((cohort.is_calculating, cohort.errors_calculating), (False, 1))
        self.assertEqual(CohortCalculationHistory.objects.get(cohort=cohort).error_code, CohortErrorCode.UNKNOWN)

    @patch("posthog.api.cohort.time.sleep")
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_transient_errors_retry_then_succeed(self, mock_batch_evaluate, mock_sleep):
        self._create_flag()
        person = _create_person(team=self.team, distinct_ids=["person1"], properties={"key": "value"}, immediate=True)
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.side_effect = [
            requests.ConnectionError("connection refused"),
            self._page([str(person.uuid)]),
        ]

        retries_before = self._metric("cohort_flag_generation_page_retries_total")

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(mock_batch_evaluate.call_count, 2)
        self.assertEqual(self._metric("cohort_flag_generation_page_retries_total"), retries_before + 1)
        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 1)
        self.assertEqual(cohort.errors_calculating, 0)

    @patch("posthog.api.cohort.time.sleep")
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_persistent_errors_exhaust_retries_and_propagate(self, mock_batch_evaluate, mock_sleep):
        self._create_flag()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.side_effect = requests.ConnectionError("connection refused")

        completed_before = self._metric("cohort_flag_generation_completed_total", outcome="unknown")

        with self.assertRaises(requests.ConnectionError):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(mock_batch_evaluate.call_count, BATCH_FLAG_EVALUATION_PAGE_ATTEMPTS)
        self.assertEqual(
            self._metric("cohort_flag_generation_completed_total", outcome="unknown"), completed_before + 1
        )

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 1)
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.UNKNOWN)
        # The user-visible error is the friendly message, never the raw exception
        # (which can contain internal service URLs).
        self.assertEqual(history.error, get_friendly_error_message(CohortErrorCode.UNKNOWN))
        assert history.error is not None
        self.assertNotIn("connection refused", history.error)

    @parameterized.expand(
        [
            ("flag_version", FlagVersionConflictError("flag changed during cohort generation")),
            (
                "property_matching_version",
                PropertyMatchingVersionConflictError("matching changed during cohort generation"),
            ),
        ]
    )
    @patch("posthog.api.cohort.time.sleep")
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_pinned_input_conflict_is_not_retried_and_surfaces_user_facing_error(
        self, _name, conflict, mock_batch_evaluate, mock_sleep
    ):
        self._create_flag()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.side_effect = conflict

        with self.assertRaises(type(conflict)):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        # Permanent error: no retries
        self.assertEqual(mock_batch_evaluate.call_count, 1)
        mock_sleep.assert_not_called()

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 1)
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.FLAG_CHANGED)
        # This path only populates static cohorts, whose banner has no Retry action, so the stored
        # copy must not ask for a re-run.
        assert history.error is not None
        self.assertNotIn("run the calculation again", history.error)
        self.assertEqual(history.error, get_friendly_error_message(history.error_code, will_retry=False))

    @patch("posthog.api.cohort.time.sleep")
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_client_errors_are_not_retried(self, mock_batch_evaluate, mock_sleep):
        self._create_flag()
        cohort = self._create_static_cohort()

        response = requests.Response()
        response.status_code = 400
        mock_batch_evaluate.side_effect = requests.HTTPError(response=response)

        with self.assertRaises(requests.HTTPError):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(mock_batch_evaluate.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("posthog.api.cohort.time.sleep")
    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_server_errors_are_retried(self, mock_batch_evaluate, mock_sleep):
        self._create_flag()
        cohort = self._create_static_cohort()

        # A request timeout or overload surfaces as a 5xx HTTPError from raise_for_status,
        # which must fall through the 4xx permanent band and retry, unlike the 400 above.
        response = requests.Response()
        response.status_code = 503
        mock_batch_evaluate.side_effect = requests.HTTPError(response=response)

        with self.assertRaises(requests.HTTPError):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(mock_batch_evaluate.call_count, BATCH_FLAG_EVALUATION_PAGE_ATTEMPTS)

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        self.assertEqual(cohort.errors_calculating, 1)
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.UNKNOWN)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_rerun_after_failure_is_idempotent(self, mock_batch_evaluate):
        # Re-running after a failure (e.g. the user triggers cohort generation again)
        # re-inserts the same UUIDs; inserts dedupe on (cohort_id, person_id) so the
        # count must not grow.
        self._create_flag()
        person = _create_person(team=self.team, distinct_ids=["person1"], properties={"key": "value"}, immediate=True)
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.return_value = self._page([str(person.uuid)])

        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)
        get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        cohort.refresh_from_db()
        self.assertEqual(cohort.count, 1)

        response = self.client.get(f"/api/cohort/{cohort.pk}/persons")
        self.assertEqual(len(response.json()["results"]), 1, response)

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_per_person_eval_errors_fail_the_run_and_keep_matched_persons(self, mock_batch_evaluate):
        self._create_flag()
        persons = [
            _create_person(team=self.team, distinct_ids=[f"person{i}"], properties={"key": "value"}, immediate=True)
            for i in range(2)
        ]
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        # The errors are on the first page, so this test fails if the run checks only the last page's count.
        mock_batch_evaluate.side_effect = [
            self._page([str(persons[0].uuid)], next_cursor=50, errors_count=5),
            self._page([str(persons[1].uuid)], next_cursor=None),
        ]

        success_before = self._metric("cohort_flag_generation_completed_total", outcome="success")
        failed_before = self._metric("cohort_flag_generation_completed_total", outcome="flag_evaluation_failed")

        with self.assertRaises(PersonFlagEvaluationError):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        self.assertEqual(self._metric("cohort_flag_generation_completed_total", outcome="success"), success_before)
        self.assertEqual(
            self._metric("cohort_flag_generation_completed_total", outcome="flag_evaluation_failed"),
            failed_before + 1,
        )

        cohort.refresh_from_db()
        self.assertEqual((cohort.count, cohort.is_calculating, cohort.errors_calculating), (2, False, 1))
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.FLAG_EVALUATION_FAILED)
        self.assertEqual(history.error, get_friendly_error_message(history.error_code, will_retry=False))

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_insert_batching_flushes_mid_run(self, mock_batch_evaluate):
        # With batchsize=2 and 2 matches on the first of two pages, the buffer flushes
        # mid-run and the final flush still completes the cohort.
        self._create_flag()
        persons = [
            _create_person(team=self.team, distinct_ids=[f"person{i}"], properties={"key": "value"}, immediate=True)
            for i in range(3)
        ]
        flush_persons_and_events()
        cohort = self._create_static_cohort()
        cohort.is_calculating = True
        cohort.save(update_fields=["is_calculating"])

        mock_batch_evaluate.side_effect = [
            self._page([str(persons[0].uuid), str(persons[1].uuid)], next_cursor=50),
            self._page([str(persons[2].uuid)], next_cursor=None),
        ]

        # A cohort that reads as finished before the run ends lets a caller act on a partial
        # member list, so no flush may clear is_calculating.
        insert = Cohort.insert_users_list_by_uuid
        is_calculating_after_each_flush: list[bool] = []

        def insert_then_read_state(self_: Cohort, *args: Any, **kwargs: Any) -> int:
            batches = insert(self_, *args, **kwargs)
            is_calculating_after_each_flush.append(Cohort.objects.get(pk=cohort.pk).is_calculating)
            return batches

        with patch.object(Cohort, "insert_users_list_by_uuid", autospec=True, side_effect=insert_then_read_state):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk, batchsize=2)

        # One mid-run flush (buffer hit batchsize) + the final flush
        self.assertEqual(is_calculating_after_each_flush, [True, True])
        cohort.refresh_from_db()
        self.assertEqual((cohort.count, cohort.is_calculating), (3, False))

    @patch("posthog.api.cohort.batch_evaluate_flag_for_team")
    def test_insert_failure_is_recorded_as_failure_not_success(self, mock_batch_evaluate):
        # A DB/ClickHouse failure while inserting matched persons must surface as a failed
        # generation (the insert runs with save_state=False, which re-raises), not be swallowed and
        # counted as success. DEBUG is forced off so the production swallow path is what
        # would run without save_state=False.
        self._create_flag()
        person = _create_person(team=self.team, distinct_ids=["person1"], properties={"key": "value"}, immediate=True)
        flush_persons_and_events()
        cohort = self._create_static_cohort()

        mock_batch_evaluate.return_value = self._page([str(person.uuid)])

        success_before = self._metric("cohort_flag_generation_completed_total", outcome="success")
        unknown_before = self._metric("cohort_flag_generation_completed_total", outcome="unknown")

        with (
            self.settings(DEBUG=False),
            patch(
                "products.cohorts.backend.models.util.insert_static_cohort",
                side_effect=Exception("clickhouse insert failed"),
            ),
            self.assertRaises(Exception),
        ):
            get_cohort_actors_for_feature_flag(cohort.pk, "some-feature", self.team.pk)

        # Recorded as a failure, never as success.
        self.assertEqual(self._metric("cohort_flag_generation_completed_total", outcome="success"), success_before)
        self.assertEqual(self._metric("cohort_flag_generation_completed_total", outcome="unknown"), unknown_before + 1)

        cohort.refresh_from_db()
        self.assertFalse(cohort.is_calculating)
        # A single error save (the orchestrator's), not double-counted by the insert helper.
        self.assertEqual(cohort.errors_calculating, 1)
        history = CohortCalculationHistory.objects.get(cohort=cohort)
        self.assertEqual(history.error_code, CohortErrorCode.UNKNOWN)


class TestBlastRadius(ClickhouseTestMixin, APIBaseTest):
    @snapshot_clickhouse_queries
    def test_user_blast_radius(self):
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "group",
                            "type": "person",
                            "value": [0, 1, 2, 3],
                            "operator": "exact",
                        }
                    ],
                    "rollout_percentage": 25,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 4, "total": 10}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_persons_seen_so_far_pins_v1_and_bounds_memory(self):
        team = Team.objects.create(organization=self.organization, modifiers={"personsArgMaxVersion": "v2"})
        for i in range(3):
            _create_person(team_id=team.pk, distinct_ids=[f"seen_person_{i}"], properties={"group": f"{i}"})

        def assert_memory_bounded(query: str) -> None:
            query_settings = query.rsplit("SETTINGS", 1)[-1]
            assert "optimize_aggregation_in_order=1" in query_settings
            assert f"max_bytes_before_external_group_by={SPILL_GROUP_BY_AFTER_BYTES}" in query_settings
            assert "timeout_overflow_mode='throw'" in query_settings

        with self.capture_select_queries() as queries:
            assert get_user_blast_radius(team, {"properties": []}).total == 3

        assert queries
        for query in queries:
            assert_memory_bounded(query)
            # A truncated start of the v2 dedup semi-join, on purpose. The expression continues
            # with a subquery, so a balanced paren would build a string that never occurs and
            # the assertion would always pass.
            assert "in(tuple(person.id, person.version)" not in query

        # The filtered path builds one database and shares it between its two counts.
        # The denominator must keep the pinned v1 shape even then.
        with patch.object(Database, "create_for", wraps=Database.create_for) as create_for_spy:
            with self.capture_select_queries() as queries:
                result = get_user_blast_radius(
                    team,
                    {"properties": [{"key": "group", "type": "person", "value": ["0"], "operator": "exact"}]},
                )

        assert (result.affected, result.total) == (1, 3)
        assert create_for_spy.call_count == 1
        person_count_queries = [query for query in queries if "argMax(person.is_deleted" in query]
        assert len(person_count_queries) == 2
        for query in person_count_queries:
            assert_memory_bounded(query)
        denominator_queries = [query for query in person_count_queries if "count(DISTINCT" not in query]
        assert denominator_queries
        for query in denominator_queries:
            assert "in(tuple(person.id, person.version)" not in query

    @parameterized.expand(
        [
            (
                "event_filter_in_person_scope",
                {"key": "$browser", "type": "event", "value": ["Chrome"], "operator": "exact"},
                "does not work in 'person' scope",
            ),
            (
                "non_numeric_cohort_id",
                {"key": "id", "type": "cohort", "value": "not-a-cohort-id"},
                "expected a number",
            ),
            (
                "missing_cohort",
                {"key": "id", "type": "cohort", "value": 999999999},
                "does not exist",
            ),
        ]
    )
    def test_user_blast_radius_rejects_unevaluable_filters(self, _name, prop, message_fragment):
        from rest_framework.exceptions import ValidationError  # noqa: PLC0415

        with self.assertRaises(ValidationError) as ctx:
            get_user_blast_radius(self.team, {"properties": [prop]})
        self.assertIn(message_fragment, str(ctx.exception))

    def test_user_blast_radius_execution_value_error_is_not_masked_as_caller_error(self):
        # A bare ValueError from query execution is a server fault, not invalid filters.
        with (
            patch(
                "products.feature_flags.backend.user_blast_radius._get_person_blast_radius",
                side_effect=ValueError("could not load timezone"),
            ),
            self.assertRaises(ValueError),
        ):
            get_user_blast_radius(
                self.team,
                {"properties": [{"key": "group", "type": "person", "value": ["1"], "operator": "exact"}]},
            )

    @parameterized.expand(
        [
            (
                "event_property",
                [{"key": "$browser", "type": "event", "value": ["Chrome"], "operator": "exact"}],
                "isn't supported in release conditions",
            ),
            ("hogql_expression", [{"key": "1 = 1", "type": "hogql"}], "isn't supported in release conditions"),
            (
                "nested_hogql_expression",
                {"type": "AND", "values": [{"key": "1 = 1", "type": "hogql"}]},
                "isn't supported in release conditions",
            ),
            (
                "unknown_type",
                [{"key": "x", "type": "bogus", "value": "y", "operator": "exact"}],
                "isn't supported in release conditions",
            ),
            (
                "hogql_expression_with_values_key",
                [{"key": "1 = 1", "type": "hogql", "values": []}],
                "isn't supported in release conditions",
            ),
            (
                "legacy_dict_shaped_like_a_person_property",
                {"key": "email", "type": "person", "value": "a"},
                "isn't supported in release conditions",
            ),
            ("missing_type", [{"key": "x", "value": "y"}], "needs a type"),
            ("list_type", [{"key": "x", "type": ["person"], "value": "y"}], "needs a type"),
            ("non_dict_item", ["not-a-property"], "needs a type"),
            (
                "nested_hogql_expression_with_values_key",
                {"type": "AND", "values": [{"key": "1 = 1", "type": "hogql", "values": []}]},
                "is not a valid PropertyOperatorType",
            ),
        ]
    )
    def test_user_blast_radius_endpoint_rejects_unsupported_property_types(self, _name, properties, detail_fragment):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {"condition": {"properties": properties}},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(detail_fragment, response.json()["detail"])

    def _restrict_for_member(
        self, name: str, type_: PropertyDefinition.Type, group_type_index: int | None = None
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        # Org admins bypass member-specific rules.
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name=name, property_type="String", type=type_, group_type_index=group_type_index
        )
        create_property_access_control(
            team_id=self.team.pk,
            property_definition_id=definition.id,
            access_level=PropertyAccessLevel.NONE.value,
            organization_member_id=self.organization_membership.id,
        )

    @parameterized.expand([("v1", False), ("v2_sampled", True)])
    def test_user_blast_radius_honors_member_property_access(self, _name, use_v2):
        _create_person(team_id=self.team.pk, distinct_ids=["a"], properties={"email": "a@example.com"})
        _create_person(team_id=self.team.pk, distinct_ids=["b"], properties={"email": "b@example.com"})
        flush_persons_and_events()
        condition = {"properties": [{"key": "email", "type": "person", "value": "a@example.com", "operator": "exact"}]}
        url = f"/api/projects/{self.team.id}/feature_flags/user_blast_radius"

        with patch("products.feature_flags.backend.api.feature_flag.use_blast_radius_query_v2", return_value=use_v2):
            self._restrict_for_member("email", PropertyDefinition.Type.PERSON)
            response = self.client.post(url, {"condition": condition})

        assert response.status_code == status.HTTP_200_OK
        assert (response.json()["affected"], response.json()["total"]) == (0, 2)

    def _create_two_group_types(self, properties_by_index: dict[int, dict], group_key: str = "acme") -> None:
        group_types: list[tuple[Literal[0, 1], str]] = [(0, "organization"), (1, "company")]
        for index, name in group_types:
            create_group_type_mapping(
                team=self.team, project_id=self.team.project_id, group_type=name, group_type_index=index
            )
            create_group(
                team_id=self.team.pk,
                group_type_index=index,
                group_key=group_key,
                properties=properties_by_index[index],
            )
        flush_persons_and_events()

    def test_user_blast_radius_honors_member_group_property_access(self):
        create_group_type_mapping(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group(team_id=self.team.pk, group_type_index=0, group_key="acme", properties={"industry": "tech"})
        create_group(team_id=self.team.pk, group_type_index=0, group_key="beta", properties={"industry": "retail"})
        flush_persons_and_events()
        body = {
            "condition": {
                "properties": [
                    {"key": "industry", "type": "group", "value": "tech", "operator": "exact", "group_type_index": 0}
                ]
            },
            "group_type_index": 0,
        }
        url = f"/api/projects/{self.team.id}/feature_flags/user_blast_radius"

        self._restrict_for_member("industry", PropertyDefinition.Type.GROUP, group_type_index=0)
        response = self.client.post(url, body)

        assert (response.json()["affected"], response.json()["total"]) == (0, 2)

    def test_user_blast_radius_ignores_another_group_types_property_restriction(self):
        self._create_two_group_types({0: {"industry": "tech"}, 1: {"industry": "tech"}})
        self._restrict_for_member("industry", PropertyDefinition.Type.GROUP, group_type_index=1)
        body = {
            "condition": {
                "properties": [
                    {"key": "industry", "type": "group", "value": "tech", "operator": "exact", "group_type_index": 0}
                ]
            },
            "group_type_index": 0,
        }

        response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/user_blast_radius", body)

        assert (response.json()["affected"], response.json()["total"]) == (1, 1)

    def test_group_send_ignores_another_group_types_default_property_restriction(self):
        self._create_two_group_types({0: {"industry": "tech"}, 1: {"industry": "tech"}})
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team,
            name="industry",
            property_type="String",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=1,
        )
        create_property_access_control(
            team_id=self.team.pk, property_definition_id=definition.id, access_level=PropertyAccessLevel.NONE.value
        )
        condition = {
            "properties": [
                {"key": "industry", "type": "group", "value": "tech", "operator": "exact", "group_type_index": 0}
            ]
        }

        assert get_user_blast_radius_persons(self.team, condition, group_type_index=0) == ["acme"]

    def test_group_count_keeps_other_group_type_restrictions_for_hogql_filters(self):
        self._create_two_group_types({0: {}, 1: {"secret": "hidden"}}, group_key="shared")
        self._restrict_for_member("secret", PropertyDefinition.Type.GROUP, group_type_index=1)
        condition = {
            "properties": [
                {
                    "type": "hogql",
                    "group_type_index": 0,
                    "key": "key IN (SELECT key FROM groups WHERE index = 1 AND properties.secret = 'hidden')",
                }
            ]
        }

        assert get_user_blast_radius(self.team, condition, 0).affected == 1
        assert get_user_blast_radius(self.team, condition, 0, user=self.user).affected == 0

    def test_access_controls_action_keeps_its_api_key_scope(self):
        flag = FeatureFlag.objects.create(team=self.team, key="scoped", created_by=self.user)
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            scopes=["feature_flag:read", "access_control:read"],
            secure_value=hash_key_value(key),
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/access_controls",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("person_needs_person_read", ["feature_flag:read"], [], None, 403),
            ("person_with_person_read", ["feature_flag:read", "person:read"], [], None, 200),
            ("group_needs_group_read", ["feature_flag:read", "person:read"], [], 0, 403),
            ("group_with_group_read", ["feature_flag:read", "group:read"], [], 0, 200),
            (
                "group_read_cannot_run_a_hogql_filter",
                ["feature_flag:read", "group:read"],
                [{"type": "hogql", "key": "1", "group_type_index": 0}],
                0,
                403,
            ),
        ]
    )
    def test_user_blast_radius_requires_person_or_group_scope(
        self, _name, scopes, properties, group_type_index, expected_status
    ):
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="X", user=self.user, scopes=scopes, secure_value=hash_key_value(key))
        body: dict = {"condition": {"properties": properties}}
        if group_type_index is not None:
            body["group_type_index"] = group_type_index

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            body,
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected_status

    def test_user_blast_radius_endpoint_ignores_test_account_filters(self):
        for i in range(3):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        self.team.test_account_filters = [{"key": "1 = 0", "type": "hogql"}]
        self.team.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {"condition": {"properties": [], "filter_test_accounts": True}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": 3, "total": 3}.items(), response.json().items())

    @parameterized.expand(
        [
            (
                "false_when_the_flag_is_on_for_everyone",
                {"groups": [{"properties": [], "rollout_percentage": 100}]},
                False,
                0,
            ),
            (
                "true_when_the_flag_is_on_for_everyone",
                {"groups": [{"properties": [], "rollout_percentage": 100}]},
                True,
                10,
            ),
            ("string_true_is_a_variant_name", {"groups": [{"properties": [], "rollout_percentage": 100}]}, "true", 0),
            ("true_scales_by_rollout", {"groups": [{"properties": [], "rollout_percentage": 10}]}, True, 1),
            ("null_rollout_means_everyone", {"groups": [{"properties": [], "rollout_percentage": None}]}, True, 10),
            (
                "true_follows_targeting",
                {
                    "groups": [
                        {
                            "properties": [
                                {"key": "group", "type": "person", "value": ["0", "1", "2", "3"], "operator": "exact"}
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
                True,
                4,
            ),
            (
                "false_is_the_complement_of_targeting",
                {
                    "groups": [
                        {
                            "properties": [
                                {"key": "group", "type": "person", "value": ["0", "1", "2", "3"], "operator": "exact"}
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
                False,
                6,
            ),
            (
                # Max over the sets gives 6; a sum would give 7 and the first set alone 4.
                "shared_rollout_hash_takes_the_widest_admitting_set",
                {
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "group",
                                    "type": "person",
                                    "value": ["0", "1", "2", "3", "4"],
                                    "operator": "exact",
                                }
                            ],
                            "rollout_percentage": 20,
                        },
                        {"properties": [], "rollout_percentage": 60},
                    ]
                },
                True,
                6,
            ),
            (
                "variant_splits_by_variant_rollout",
                {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 30},
                            {"key": "test", "rollout_percentage": 70},
                        ]
                    },
                },
                "control",
                3,
            ),
            (
                "pinned_variant_wins_for_its_set",
                {
                    "groups": [
                        {
                            "properties": [
                                {"key": "group", "type": "person", "value": ["0", "1"], "operator": "exact"}
                            ],
                            "rollout_percentage": 100,
                            "variant": "control",
                        },
                        {"properties": [], "rollout_percentage": 100},
                    ],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
                "control",
                6,
            ),
            (
                "unknown_variant_is_never_served",
                {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
                "missing-variant",
                0,
            ),
            (
                # Set 1 pins control and admits 60%; set 2 wins only the 60% to 80% slice, split 50/50.
                "variant_slices_follow_partial_rollouts",
                {
                    "groups": [
                        {"properties": [], "rollout_percentage": 60, "variant": "control"},
                        {"properties": [], "rollout_percentage": 80},
                    ],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
                "test",
                1,
            ),
            (
                "group_aggregated_dependency_stays_neutral",
                {"groups": [{"properties": [], "rollout_percentage": 100}], "aggregation_group_type_index": 0},
                False,
                10,
            ),
            (
                # Saved flags carry the index on each set and None at the flag level.
                "group_aggregated_set_stays_neutral",
                {
                    "groups": [{"properties": [], "rollout_percentage": 30, "aggregation_group_type_index": 0}],
                    "aggregation_group_type_index": None,
                },
                True,
                10,
            ),
            (
                "holdout_groups_stay_neutral",
                {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "holdout_groups": [{"properties": [], "rollout_percentage": 10}],
                },
                False,
                10,
            ),
            (
                "feature_enrollment_stays_neutral",
                {"groups": [{"properties": [], "rollout_percentage": 0}], "feature_enrollment": True},
                True,
                10,
            ),
            (
                "holdout_stays_neutral",
                {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "holdout": {"id": 1, "exclusion_percentage": 10},
                },
                False,
                10,
            ),
            (
                "super_groups_stay_neutral",
                {
                    "groups": [{"properties": [], "rollout_percentage": 0}],
                    "super_groups": [{"properties": [], "rollout_percentage": 100}],
                },
                True,
                10,
            ),
            (
                "early_exit_stays_neutral",
                {"groups": [{"properties": [], "rollout_percentage": 10}], "early_exit": True},
                True,
                10,
            ),
        ]
    )
    def test_user_blast_radius_with_flag_dependency(self, _name, filters, value, expected_affected):
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters=filters,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": str(dependency_flag.pk),
                            "type": "flag",
                            "value": value,
                            "operator": "flag_evaluates_to",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    @parameterized.expand(
        [
            # A disabled dependency is pre-seeded false, so `false` still matches everyone. A missing,
            # deleted or non-v1 dependency makes the dependent flag false whatever the condition asks.
            ("inactive_flag", {"active": False}, "id", True, 0),
            ("inactive_flag_negated", {"active": False}, "id", False, 10),
            ("deleted_flag", {"deleted": True}, "id", True, 0),
            ("deleted_flag_negated", {"deleted": True}, "id", False, 0),
            ("missing_flag", {}, "missing", True, 0),
            ("missing_flag_negated", {}, "missing", False, 0),
            ("v2_config_flag_negated", {"filters": {"version": 2, "rules": []}}, "id", False, 0),
            ("key_reference_never_resolves", {}, "key", True, 0),
        ]
    )
    def test_user_blast_radius_with_unresolvable_flag_dependency(
        self, _name, flag_kwargs, reference, value, expected_affected
    ):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})

        dependency_flag = FeatureFlag.objects.create(
            **{
                "team": self.team,
                "key": "dependency-flag",
                "created_by": self.user,
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                **flag_kwargs,
            }
        )
        key = {"id": str(dependency_flag.pk), "key": dependency_flag.key, "missing": "999999999"}[reference]

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [{"key": key, "type": "flag", "value": value, "operator": "flag_evaluates_to"}],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    @parameterized.expand(
        [
            ("live_cohort", False, 3),
            # The dependency's broken targeting is not the caller's input, so it sizes neutrally.
            ("hard_deleted_cohort", True, 10),
        ]
    )
    def test_user_blast_radius_with_cohort_targeted_flag_dependency(self, _name, delete_cohort, expected_affected):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[
                {"properties": [{"key": "group", "type": "person", "value": ["0", "1", "2"], "operator": "exact"}]}
            ],
        )
        cohort.calculate_people_ch(pending_version=0)

        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={
                "groups": [
                    {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}], "rollout_percentage": 100}
                ]
            },
        )
        if delete_cohort:
            Cohort.objects.filter(pk=cohort.pk).delete()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": str(dependency_flag.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_with_a_cycle_through_a_variant(self):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        # A needs B, B needs A=control at 50%, and the condition asks for A=true. The enclosing
        # `true` does not settle a variant, so the cycle guard is what stops the recursion.
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ]
                },
            },
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_a.pk), "type": "flag", "value": "control", "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 50,
                    }
                ]
            },
        )
        flag_a.filters["groups"][0]["properties"].append(
            {"key": str(flag_b.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
        )
        flag_a.save()
        expected_affected = 5

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": str(flag_a.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_falls_back_when_the_dependency_budget_runs_out(self):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        half = FeatureFlag.objects.create(
            team=self.team,
            key="half",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )
        two_fifths = FeatureFlag.objects.create(
            team=self.team,
            key="two-fifths",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 40}]},
        )
        # A partially expanded weight would size one dependency and ignore the other.
        expected_affected = 10

        with patch("products.feature_flags.backend.blast_radius_flag_deps.MAX_DEPENDENCY_NODES", 1):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
                {
                    "condition": {
                        "properties": [
                            {"key": str(half.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                            {"key": str(two_fifths.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                        ],
                        "rollout_percentage": 100,
                    }
                },
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_falls_back_past_the_dependency_depth(self):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        # A chain one longer than the cap, ending in a flag that targets four persons. Sizing part
        # of it would report 4; the whole weight is neutral instead.
        head = FeatureFlag.objects.create(
            team=self.team,
            key="leaf",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "group", "type": "person", "value": ["0", "1", "2", "3"], "operator": "exact"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        for level in range(MAX_DEPENDENCY_DEPTH + 1):
            head = FeatureFlag.objects.create(
                team=self.team,
                key=f"level-{level}",
                created_by=self.user,
                filters={
                    "groups": [
                        {
                            "properties": [
                                {"key": str(head.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
            )
        expected_affected = 10

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": str(head.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_with_a_dependency_of_many_condition_sets(self):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        # One running max per set as nested calls would exceed the recursion limit and return a 500.
        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 1}] * 399
                + [{"properties": [], "rollout_percentage": 100}]
            },
        )
        expected_affected = 10

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": str(dependency_flag.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    @parameterized.expand(
        [
            ("nested_dependency", False, 2),
            # The enclosing `true` settles the repeated flag, so a cycle stops there instead of recursing until a 500.
            ("cyclic_dependency", True, 2),
        ]
    )
    def test_user_blast_radius_with_nested_flag_dependency(self, _name, cyclic, expected_affected):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})

        root_flag = FeatureFlag.objects.create(
            team=self.team,
            key="root-flag",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "group", "type": "person", "value": ["0", "1", "2", "3"], "operator": "exact"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        middle_flag = FeatureFlag.objects.create(
            team=self.team,
            key="middle-flag",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(root_flag.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 50,
                    }
                ]
            },
        )
        if cyclic:
            root_flag.filters["groups"][0]["properties"].append(
                {"key": str(middle_flag.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
            )
            root_flag.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": str(middle_flag.pk), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    @parameterized.expand(
        [
            # The flags service evaluates a flag once, so repeats do not compound and contradictions never match.
            ("repeated_dependency_counts_once", [("half", True), ("half", True)], 5),
            ("contradictory_values_never_match", [("half", True), ("half", False)], 0),
            ("independent_dependencies_multiply", [("half", True), ("two_fifths", True)], 2),
            # needs_half depends on half, so requesting both is one draw of half, not two.
            ("transitive_dependency_counts_once", [("half", True), ("needs_half", True)], 5),
            ("transitive_contradiction_never_matches", [("half", False), ("needs_half", True)], 0),
            # With split fixed to true, its control variant is conditional on that draw: 0.5 * 0.4.
            ("variant_given_true_is_conditional", [("split", True), ("needs_split_control", True)], 2),
            # split=control stays the narrower value down the chain, so the deeper split=test contradicts it.
            (
                "deeper_variant_contradiction_never_matches",
                [("split", "control"), ("needs_split_true_and_test", True)],
                0,
            ),
        ]
    )
    def test_user_blast_radius_with_several_flag_dependencies(self, _name, dependencies, expected_affected):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        flags: dict[str, FeatureFlag] = {}

        def create(key: str, properties: list[dict], rollout: int, multivariate: Optional[dict] = None) -> None:
            flags[key] = FeatureFlag.objects.create(
                team=self.team,
                key=key,
                created_by=self.user,
                filters={
                    "groups": [{"properties": properties, "rollout_percentage": rollout}],
                    "multivariate": multivariate,
                },
            )

        def depends_on(key: str, value: Any) -> dict:
            return {"key": str(flags[key].pk), "type": "flag", "value": value, "operator": "flag_evaluates_to"}

        create("half", [], 50)
        create("two_fifths", [], 40)
        create("needs_half", [depends_on("half", True)], 100)
        create(
            "split",
            [],
            50,
            {"variants": [{"key": "control", "rollout_percentage": 40}, {"key": "test", "rollout_percentage": 60}]},
        )
        create("needs_split_control", [depends_on("split", "control")], 100)
        create("needs_split_test", [depends_on("split", "test")], 100)
        create("needs_split_true_and_test", [depends_on("split", True), depends_on("needs_split_test", True)], 100)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [depends_on(key, value) for key, value in dependencies],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_with_flag_dependency_in_an_or_group_stays_neutral(self):
        for i in range(10):
            _create_person(team_id=self.team.pk, distinct_ids=[f"person{i}"], properties={"group": f"{i}"})
        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 0}]},
        )
        expected_affected = 10

        # The flags service cannot evaluate an OR condition, so the weight does not apply and the
        # flag's 0% must not zero out the persons the other branch matches.
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "key": str(dependency_flag.pk),
                                "type": "flag",
                                "value": True,
                                "operator": "flag_evaluates_to",
                            },
                            {"key": "group", "type": "person", "value": ["0", "1", "2"], "operator": "exact"},
                        ],
                    },
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": expected_affected, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_with_flag_dependency_and_person_property(self):
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

        # The person property filter keeps 4 persons and the 50% dependency halves them
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": str(dependency_flag.pk),
                            "type": "flag",
                            "value": True,
                            "operator": "flag_evaluates_to",
                        },
                        {
                            "key": "group",
                            "type": "person",
                            "value": [0, 1, 2, 3],
                            "operator": "exact",
                        },
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": 2, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_with_groups_and_flag_dependency(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # The flag dependency is neutral for group-scoped blast radius too: it must not raise
        # on the missing group_type_index, and the group property filter still applies
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": str(dependency_flag.pk),
                            "type": "flag",
                            "value": True,
                            "operator": "flag_evaluates_to",
                        },
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [0, 1, 2, 3],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 25,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": 4, "total": 10}.items(), response.json().items())

    def test_user_blast_radius_persons_with_groups_and_flag_dependency(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        dependency_flag = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # The persons path runs the same flag-dependency skip as the count path: a group-scoped flag
        # dependency must not raise on the missing group_type_index, and the group filter still applies.
        affected = get_user_blast_radius_persons(
            self.team,
            {
                "properties": [
                    {
                        "key": str(dependency_flag.pk),
                        "type": "flag",
                        "value": True,
                        "operator": "flag_evaluates_to",
                    },
                    {
                        "key": "industry",
                        "type": "group",
                        "value": [0, 1, 2, 3],
                        "operator": "exact",
                        "group_type_index": 0,
                    },
                ],
                "rollout_percentage": 25,
            },
            group_type_index=0,
        )

        self.assertEqual(set(affected), {"org:0", "org:1", "org:2", "org:3"})

    @time_machine.travel("2024-01-11", tick=False)
    def test_user_blast_radius_with_relative_date_filters(self):
        for i in range(8):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}", "created_at": f"2023-0{i + 1}-04"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "created_at",
                            "type": "person",
                            "value": "-10m",
                            "operator": "is_date_before",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 3, "total": 8}.items(), response_json.items())

    def test_user_blast_radius_with_zero_users(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "group",
                            "type": "person",
                            "value": [0, 1, 2, 3],
                            "operator": "exact",
                        }
                    ],
                    "rollout_percentage": 25,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 0, "total": 0}.items(), response_json.items())

    def test_user_blast_radius_with_zero_selected_users(self):
        for i in range(5):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "group",
                            "type": "person",
                            "value": [8],
                            "operator": "exact",
                        }
                    ],
                    "rollout_percentage": 25,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 0, "total": 5}.items(), response_json.items())

    def test_user_blast_radius_with_all_selected_users(self):
        for i in range(5):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {"condition": {"properties": [], "rollout_percentage": 100}},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 5, "total": 5}.items(), response_json.items())

    def test_user_blast_radius_with_distinct_id_filter(self):
        # Regression: distinct_id is not stored in person.properties — it lives in the
        # person_distinct_id2 table and must be joined via pdi. Filtering by distinct_id
        # in a release condition should match the persons that own that distinct_id.
        for i in range(5):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "distinct_id",
                            "type": "person",
                            "value": ["person1", "person3"],
                            "operator": "exact",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 2, "total": 5}.items(), response_json.items())

    def test_user_blast_radius_with_distinct_id_filter_multiple_distinct_ids_per_person(self):
        # A single person can own multiple distinct_ids; filtering by any one should still
        # count that person exactly once.
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["alias-a", "alias-b"],
            properties={"group": "0"},
        )
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["other"],
            properties={"group": "1"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "distinct_id",
                            "type": "person",
                            "value": ["alias-a", "alias-b"],
                            "operator": "exact",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 1, "total": 2}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_single_cohort(self):
        # Just to shake things up, we're using integers for the group property
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": i},
            )

        cohort1 = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {"key": "group", "value": "none", "type": "person"},
                                {
                                    "key": "group",
                                    "value": ["1", "2", "3"],
                                    "type": "person",
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort1",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [{"key": "id", "type": "cohort", "value": cohort1.pk}],
                    "rollout_percentage": 50,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 3, "total": 10}.items(), response_json.items())

        # test the same with precalculated cohort. Snapshots shouldn't have group property filter
        cohort1.calculate_people_ch(pending_version=0)

        with self.settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
                {
                    "condition": {
                        "properties": [{"key": "id", "type": "cohort", "value": cohort1.pk}],
                        "rollout_percentage": 50,
                    }
                },
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            response_json = response.json()
            self.assertLessEqual({"affected": 3, "total": 10}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_multiple_precalculated_cohorts(self):
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        cohort1 = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {"key": "group", "value": "none", "type": "person"},
                                {
                                    "key": "group",
                                    "value": ["1", "2", "3"],
                                    "type": "person",
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort1",
        )

        cohort2 = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "group",
                                    "value": ["1", "2", "4", "5", "6"],
                                    "type": "person",
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort2",
        )

        # converts to precalculated-cohort due to simplify filters
        cohort1.calculate_people_ch(pending_version=0)
        cohort2.calculate_people_ch(pending_version=0)

        with self.settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
                {
                    "condition": {
                        "properties": [
                            {"key": "id", "type": "cohort", "value": cohort1.pk},
                            {"key": "id", "type": "cohort", "value": cohort2.pk},
                        ],
                        "rollout_percentage": 50,
                    }
                },
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            response_json = response.json()
            self.assertLessEqual({"affected": 2, "total": 10}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_multiple_static_cohorts(self):
        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"group": f"{i}"},
            )

        cohort1 = Cohort.objects.create(team=self.team, groups=[], is_static=True, last_calculation=now())
        cohort1.insert_users_by_list(["person0", "person1", "person2"])

        cohort2 = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "group",
                                    "value": ["1", "2", "4", "5", "6"],
                                    "type": "person",
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort2",
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {"key": "id", "type": "cohort", "value": cohort1.pk},
                        {"key": "id", "type": "cohort", "value": cohort2.pk},
                    ],
                    "rollout_percentage": 50,
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 2, "total": 10}.items(), response_json.items())

        cohort1.calculate_people_ch(pending_version=0)
        # converts to precalculated-cohort due to simplify filters
        cohort2.calculate_people_ch(pending_version=0)

        with self.settings(USE_PRECALCULATED_CH_COHORT_PEOPLE=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
                {
                    "condition": {
                        "properties": [
                            {"key": "id", "type": "cohort", "value": cohort1.pk},
                            {"key": "id", "type": "cohort", "value": cohort2.pk},
                        ],
                        "rollout_percentage": 50,
                    }
                },
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            response_json = response.json()
            self.assertLessEqual({"affected": 2, "total": 10}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_groups(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [0, 1, 2, 3],
                            "operator": "exact",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 25,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 4, "total": 10}.items(), response_json.items())

    def test_user_blast_radius_with_boolean_group_property(self):
        # ClickHouse rejects this condition unless the query passes the group type. See
        # _group_property_globals.
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="is_paying",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=0,
            property_type="Boolean",
        )
        for i in range(4):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"is_paying": i < 2},
            )

        condition = {
            "properties": [
                {
                    "key": "is_paying",
                    "type": "group",
                    "value": ["true"],
                    "operator": "exact",
                    "group_type_index": 0,
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {"condition": condition, "group_type_index": 0},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertLessEqual({"affected": 2, "total": 4}.items(), response.json().items())
        self.assertEqual(
            set(get_user_blast_radius_persons(self.team, condition, group_type_index=0)), {"org:0", "org:1"}
        )

    def test_user_blast_radius_with_groups_zero_selected(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(5):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [8],
                            "operator": "exact",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 25,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 0, "total": 5}.items(), response_json.items())

    def test_user_blast_radius_with_groups_all_selected(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="company",
            group_type_index=1,
        )

        for i in range(5):
            create_group(
                team_id=self.team.pk,
                group_type_index=1,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )
        # A property update writes a second ClickHouse row for the same key; it is still one group.
        raw_create_group_ch(self.team.pk, 1, "org:0", {"industry": "updated"}, created_at=now())

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [],
                    "rollout_percentage": 25,
                },
                "group_type_index": 1,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 5, "total": 5}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_groups_multiple_queries(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="company",
            group_type_index=1,
        )

        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [0, 1, 2, 3, 4],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [2, 3, 4, 5, 6],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 25,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertLessEqual({"affected": 3, "total": 10}.items(), response_json.items())

    @snapshot_clickhouse_queries
    def test_user_blast_radius_with_group_key_property(self):
        """Test that $group_key property correctly identifies groups by their key"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        # Create groups with specific keys
        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"tech-{i}"},
            )

        # Create one specific group we'll target
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="special-workspace",
            properties={"industry": "special"},
        )

        # Test filtering by exact group key match
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": "special-workspace",
                            "operator": "exact",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Should match exactly 1 group out of 11 total
        self.assertLessEqual({"affected": 1, "total": 11}.items(), response_json.items())

        # Test filtering by group key pattern
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": "org:",
                            "operator": "icontains",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Should match 10 groups that have "org:" in their key
        self.assertLessEqual({"affected": 10, "total": 11}.items(), response_json.items())

    def test_user_blast_radius_with_integer_property_values(self):
        """Test that integer property values are correctly normalized to strings for matching"""
        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"age": 25, "score": 100},
        )
        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"age": "25", "score": "100"},
        )
        _create_person(
            distinct_ids=["p3"],
            team_id=self.team.pk,
            properties={"age": 30, "score": 200},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "age",
                            "type": "person",
                            "value": [25],
                            "operator": "exact",
                        },
                    ],
                    "rollout_percentage": 100,
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Both p1 (int 25) and p2 (string "25") should match
        self.assertEqual(response_json["affected"], 2)
        self.assertEqual(response_json["total"], 3)

    @parameterized.expand(
        [
            # (name, value, operator, expected_affected, expected_total)
            ("regex", "^org-(prod|staging)-\\d+$", "regex", 2, 3),
            ("not_regex", "^org-(prod|staging)-\\d+$", "not_regex", 1, 3),
            ("not_icontains", "ORG", "not_icontains", 1, 3),
            ("starts_with", "org-", "starts_with", 2, 3),
            ("not_starts_with", "org-", "not_starts_with", 1, 3),
            ("ends_with", "001", "ends_with", 1, 3),
            ("not_ends_with", "001", "not_ends_with", 2, 3),
        ]
    )
    def test_user_blast_radius_with_group_key_operators(
        self, _name, value, operator, expected_affected, expected_total
    ):
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-prod-001",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-staging-002",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="workspace-test-003",
            properties={},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": value,
                            "operator": operator,
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], expected_affected)
        self.assertEqual(response_json["total"], expected_total)

    def test_user_blast_radius_with_group_key_and_regular_properties(self):
        """Test combining $group_key with regular group properties"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:premium",
            properties={"plan": "enterprise"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:free",
            properties={"plan": "free"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="workspace:premium",
            properties={"plan": "enterprise"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": "org:",
                            "operator": "icontains",
                            "group_type_index": 0,
                        },
                        {
                            "key": "plan",
                            "type": "group",
                            "value": "enterprise",
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Should match only "org:premium" (has both org: prefix AND enterprise plan)
        self.assertEqual(response_json["affected"], 1)
        self.assertEqual(response_json["total"], 3)

    def test_user_blast_radius_with_dynamic_cohort(self):
        """Test that dynamic cohorts are evaluated correctly"""
        cohort = Cohort.objects.create(
            team=self.team,
            name="Dynamic cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "key": "email",
                            "type": "person",
                            "value": "@posthog.com",
                            "operator": "icontains",
                        }
                    ],
                }
            },
        )

        _create_person(
            distinct_ids=["p1"],
            team_id=self.team.pk,
            properties={"email": "user@posthog.com"},
        )
        _create_person(
            distinct_ids=["p2"],
            team_id=self.team.pk,
            properties={"email": "user@example.com"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [{"key": "id", "type": "cohort", "value": cohort.id}],
                    "rollout_percentage": 100,
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 1)
        self.assertEqual(response_json["total"], 2)

    def test_user_blast_radius_with_groups_incorrect_group_type(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="company",
            group_type_index=1,
        )

        for i in range(10):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"industry": f"{i}"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [0, 1, 2, 3, 4],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                        {
                            "key": "industry",
                            "type": "group",
                            "value": [2, 3, 4, 5, 6],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 25,
                },
                "group_type_index": 1,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        response_json = response.json()
        self.assertLessEqual(
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Invalid group type index for feature flag condition.",
            }.items(),
            response_json.items(),
        )

    def test_user_blast_radius_with_group_key_unsupported_operator(self):
        """Test that unsupported operators on $group_key raise validation errors"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="test-org",
            properties={},
        )

        # Test with unsupported operator (e.g., 'gt' - greater than)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": "5",
                            "operator": "gt",  # Greater than is not supported for $group_key
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not supported", response.json()["detail"].lower())

    def test_user_blast_radius_with_group_key_exact_list_values(self):
        """Test that EXACT operator with list values uses IN logic"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-alpha",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-beta",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-gamma",
            properties={},
        )

        # Test EXACT with list of values (should match any value in the list)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": ["org-alpha", "org-beta"],  # List of values
                            "operator": "exact",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Should match org-alpha and org-beta (2 out of 3)
        self.assertEqual(response_json["affected"], 2)
        self.assertEqual(response_json["total"], 3)

    def test_user_blast_radius_with_group_key_is_not_list_values(self):
        """Test that IS_NOT operator with list values uses NOT IN logic"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-alpha",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-beta",
            properties={},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-gamma",
            properties={},
        )

        # Test IS_NOT with list of values (should exclude all values in the list)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": [
                                "org-alpha",
                                "org-beta",
                            ],  # List of values to exclude
                            "operator": "is_not",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        # Should only match org-gamma (1 out of 3)
        self.assertEqual(response_json["affected"], 1)
        self.assertEqual(response_json["total"], 3)

    def test_user_blast_radius_with_group_key_icontains_list_values_raises_error(self):
        """Test that ICONTAINS operator with list values raises validation error"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-alpha",
            properties={},
        )

        # Test ICONTAINS with list of values (should raise validation error)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": [
                                "alpha",
                                "beta",
                            ],  # List not supported for icontains
                            "operator": "icontains",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not support list values", response.json()["detail"].lower())

    def test_user_blast_radius_with_group_key_starts_with_list_values_raises_error(self):
        """Test that starts_with/ends_with operators with list values raise a validation error.

        The four operators share a single list-value guard in _build_group_query, so one
        representative operator is enough to cover it.
        """
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org-alpha",
            properties={},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": ["alpha", "beta"],  # List not supported for starts_with
                            "operator": "starts_with",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not support list values", response.json()["detail"].lower())

    def test_user_blast_radius_with_semver_operators(self):
        """Test all semver comparison operators"""
        versions = [
            "0.9.0",
            "1.0.0",
            "1.2.0",
            "1.2.3",
            "1.2.5",
            "1.3.0",
            "2.0.0",
            "2.1.0",
        ]
        for version in versions:
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person_{version}"],
                properties={"app_version": version},
            )

        # Test semver_eq
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_eq",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 1)
        self.assertEqual(response_json["total"], 8)

        # Test semver_gt
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_gt",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 4)  # 1.2.5, 1.3.0, 2.0.0, 2.1.0
        self.assertEqual(response_json["total"], 8)

        # Test semver_gte
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_gte",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 5)  # 1.2.3, 1.2.5, 1.3.0, 2.0.0, 2.1.0
        self.assertEqual(response_json["total"], 8)

        # Test semver_lt
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_lt",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 3)  # 0.9.0, 1.0.0, 1.2.0
        self.assertEqual(response_json["total"], 8)

        # Test semver_lte
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_lte",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 4)  # 0.9.0, 1.0.0, 1.2.0, 1.2.3
        self.assertEqual(response_json["total"], 8)

        # Test semver_tilde (~1.2.3 means >=1.2.3 <1.3.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_tilde",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 2)  # 1.2.3, 1.2.5
        self.assertEqual(response_json["total"], 8)

        # Test semver_caret (^1.2.3 means >=1.2.3 <2.0.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.3",
                            "operator": "semver_caret",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 3)  # 1.2.3, 1.2.5, 1.3.0
        self.assertEqual(response_json["total"], 8)

        # Test semver_wildcard (1.2.* means >=1.2.0 <1.3.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.2.*",
                            "operator": "semver_wildcard",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 3)  # 1.2.0, 1.2.3, 1.2.5
        self.assertEqual(response_json["total"], 8)

        # Test semver_wildcard with major version (1.* means >=1.0.0 <2.0.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "1.*",
                            "operator": "semver_wildcard",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 5)  # 1.0.0, 1.2.0, 1.2.3, 1.2.5, 1.3.0
        self.assertEqual(response_json["total"], 8)

    def test_user_blast_radius_with_semver_caret_0x_versions(self):
        """Test semver caret operator handles 0.x.y versions per spec"""
        # Test data with 0.x.y versions to verify caret operator behavior
        versions = [
            "0.0.1",
            "0.0.3",
            "0.0.5",
            "0.1.0",
            "0.2.3",
            "0.2.5",
            "0.3.0",
            "1.0.0",
        ]
        for version in versions:
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person_{version}"],
                properties={"app_version": version},
            )

        # Test ^0.2.3 means >=0.2.3 <0.3.0 (not <1.0.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "0.2.3",
                            "operator": "semver_caret",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 2)  # 0.2.3, 0.2.5 (NOT 0.3.0 or 1.0.0)
        self.assertEqual(response_json["total"], 8)

        # Test ^0.0.3 means >=0.0.3 <0.0.4 (not <1.0.0 or <0.1.0)
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "app_version",
                            "type": "person",
                            "value": "0.0.3",
                            "operator": "semver_caret",
                        }
                    ],
                    "rollout_percentage": 100,
                }
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 1)  # Only 0.0.3 (NOT 0.0.5, 0.1.0, etc.)
        self.assertEqual(response_json["total"], 8)

    def test_user_blast_radius_with_semver_operators_on_groups(self):
        """Test semver operators work with group properties"""
        create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        versions = ["1.0.0", "1.5.0", "2.0.0", "2.5.0", "3.0.0"]
        for version in versions:
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org-{version}",
                properties={"min_version": version},
            )

        # Create persons in organizations
        for i, version in enumerate(versions):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person_{i}"],
                properties={"$group_0": f"org-{version}"},
            )

        # Test semver_gte on group property
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "min_version",
                            "type": "group",
                            "value": "2.0.0",
                            "operator": "semver_gte",
                            "group_type_index": 0,
                        }
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = response.json()
        self.assertEqual(response_json["affected"], 3)  # 2.0.0, 2.5.0, 3.0.0
        self.assertEqual(response_json["total"], 5)

    def test_user_blast_radius_person_condition_separate_from_group_condition(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(10):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"plan": "pro" if i < 6 else "free"},
            )

        for i in range(8):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"size": "enterprise" if i < 3 else "startup"},
            )

        # Person-aggregated condition: only person properties
        person_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "plan",
                            "type": "person",
                            "value": ["pro"],
                            "operator": "exact",
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": None,
            },
        )
        self.assertEqual(person_response.status_code, status.HTTP_200_OK)
        self.assertEqual(person_response.json()["affected"], 6)
        self.assertEqual(person_response.json()["total"], 10)

        # Group-aggregated condition: only group properties
        group_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "size",
                            "type": "group",
                            "value": ["enterprise"],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )
        self.assertEqual(group_response.status_code, status.HTTP_200_OK)
        self.assertEqual(group_response.json()["affected"], 3)
        self.assertEqual(group_response.json()["total"], 8)

    def test_user_blast_radius_pure_person_condition_has_no_group_counts(self):
        for i in range(5):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"plan": "pro" if i < 3 else "free"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "plan",
                            "type": "person",
                            "value": ["pro"],
                            "operator": "exact",
                        },
                    ],
                    "rollout_percentage": 100,
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertEqual(response_json["affected"], 3)
        self.assertEqual(response_json["total"], 5)

    def test_user_blast_radius_with_group_key_filter(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(6):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"size": "large"},
            )

        # Group-aggregated condition with $group_key filter
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "$group_key",
                            "type": "group",
                            "value": ["org:0", "org:1"],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_json = response.json()
        self.assertEqual(response_json["affected"], 2)
        self.assertEqual(response_json["total"], 6)

    def test_user_blast_radius_cohort_condition_and_group_condition_separate(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )

        for i in range(8):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"plan": "pro" if i < 5 else "free"},
            )

        for i in range(4):
            create_group(
                team_id=self.team.pk,
                group_type_index=0,
                group_key=f"org:{i}",
                properties={"tier": "enterprise" if i < 2 else "startup"},
            )

        cohort = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [{"key": "plan", "value": ["pro"], "type": "person", "operator": "exact"}],
                        }
                    ],
                }
            },
            name="Pro users",
        )
        cohort.calculate_people_ch(pending_version=0)

        # Person-aggregated condition with cohort filter
        person_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "id",
                            "type": "cohort",
                            "value": cohort.pk,
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": None,
            },
        )
        self.assertEqual(person_response.status_code, status.HTTP_200_OK)
        self.assertEqual(person_response.json()["affected"], 5)
        self.assertEqual(person_response.json()["total"], 8)

        # Group-aggregated condition with group property filter
        group_response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "tier",
                            "type": "group",
                            "value": ["enterprise"],
                            "operator": "exact",
                            "group_type_index": 0,
                        },
                    ],
                    "rollout_percentage": 100,
                },
                "group_type_index": 0,
            },
        )
        self.assertEqual(group_response.status_code, status.HTTP_200_OK)
        self.assertEqual(group_response.json()["affected"], 2)
        self.assertEqual(group_response.json()["total"], 4)

    def test_user_blast_radius_no_error_fields_for_successful_queries(self):
        for i in range(3):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[f"person{i}"],
                properties={"plan": "pro"},
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/user_blast_radius",
            {
                "condition": {
                    "properties": [
                        {
                            "key": "plan",
                            "type": "person",
                            "value": ["pro"],
                            "operator": "exact",
                        },
                    ],
                    "rollout_percentage": 100,
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestFeatureFlagEvaluationContexts(APIBaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()

        # Mock FLAG_EVALUATION_TAGS feature flag to be enabled by default
        self.feature_flag_patcher = patch("posthoganalytics.feature_enabled")
        self.mock_feature_enabled = self.feature_flag_patcher.start()
        self.mock_feature_enabled.return_value = True

    def tearDown(self):
        self.feature_flag_patcher.stop()
        super().tearDown()

    @pytest.mark.ee
    def test_create_feature_flag_with_evaluation_contexts(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Flag with evaluation contexts",
                "key": "flag-with-eval-tags",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                "tags": ["app", "marketing", "docs"],
                "evaluation_contexts": ["app", "docs"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        flag = FeatureFlag.objects.get(key="flag-with-eval-tags")

        # Check that tags are created
        tagged_items = TaggedItem.objects.for_object(flag)
        self.assertEqual(tagged_items.count(), 3)
        tag_names = sorted([item.tag.name for item in tagged_items])
        self.assertEqual(tag_names, ["app", "docs", "marketing"])

        # Check that evaluation contexts are created (using new model)
        from products.feature_flags.backend.models.evaluation_context import FeatureFlagEvaluationContext

        eval_contexts = FeatureFlagEvaluationContext.objects.filter(feature_flag=flag)
        self.assertEqual(eval_contexts.count(), 2)
        eval_context_names = sorted([ctx.evaluation_context.name for ctx in eval_contexts])
        self.assertEqual(eval_context_names, ["app", "docs"])

    @pytest.mark.ee
    def test_update_feature_flag_evaluation_contexts(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            name="Test Flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "tags": ["app", "marketing"],
                "evaluation_contexts": ["app"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        from products.feature_flags.backend.models.evaluation_context import (
            EvaluationContext,
            FeatureFlagEvaluationContext,
        )

        eval_contexts = FeatureFlagEvaluationContext.objects.filter(feature_flag=flag)
        self.assertEqual(eval_contexts.count(), 1)
        first_context = eval_contexts.first()
        assert first_context is not None
        self.assertEqual(first_context.evaluation_context.name, "app")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "tags": ["app", "marketing", "docs"],
                "evaluation_contexts": ["marketing", "   ", "docs"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        eval_contexts = FeatureFlagEvaluationContext.objects.filter(feature_flag=flag)
        self.assertEqual(eval_contexts.count(), 2)
        eval_context_names = sorted([ctx.evaluation_context.name for ctx in list(eval_contexts)])
        self.assertEqual(eval_context_names, ["docs", "marketing"])
        self.assertFalse(EvaluationContext.objects.filter(team=self.team, name="").exists())

    @pytest.mark.ee
    def test_remove_all_evaluation_contexts(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            name="Test Flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
        )

        self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "tags": ["app", "marketing"],
                "evaluation_contexts": ["app", "marketing"],
            },
            format="json",
        )

        from products.feature_flags.backend.models.evaluation_context import FeatureFlagEvaluationContext

        self.assertEqual(FeatureFlagEvaluationContext.objects.filter(feature_flag=flag).count(), 2)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "tags": ["app", "marketing"],
                "evaluation_contexts": [],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Evaluation contexts should be removed
        self.assertEqual(FeatureFlagEvaluationContext.objects.filter(feature_flag=flag).count(), 0)

        # Regular tags should still exist
        tagged_items = TaggedItem.objects.for_object(flag)
        self.assertEqual(tagged_items.count(), 2)

    @pytest.mark.ee
    def test_evaluation_contexts_in_minimal_serializer(self):
        from products.feature_flags.backend.api.feature_flag import MinimalFeatureFlagSerializer
        from products.feature_flags.backend.models.evaluation_context import (
            EvaluationContext,
            FeatureFlagEvaluationContext,
        )

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            name="Test Flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
        )

        app_context = EvaluationContext.objects.create(name="app", team=self.team)
        docs_context = EvaluationContext.objects.create(name="docs", team=self.team)

        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=app_context)
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=docs_context)

        serializer = MinimalFeatureFlagSerializer(flag)
        data = serializer.data

        self.assertIn("evaluation_contexts", data)
        self.assertEqual(sorted(data["evaluation_contexts"]), ["app", "docs"])

    @pytest.mark.ee
    def test_evaluation_contexts_independent_from_tags(self):
        """Evaluation contexts are independent from tags — no subset constraint."""
        # Contexts and tags can be completely different
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Independent contexts",
                "key": "independent-contexts",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                "tags": ["app", "docs"],
                "evaluation_contexts": ["production", "staging"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(sorted(response.json()["evaluation_contexts"]), ["production", "staging"])

        # Contexts without any tags
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Contexts without tags",
                "key": "contexts-no-tags",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                "tags": [],
                "evaluation_contexts": ["production"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["evaluation_contexts"], ["production"])

    @pytest.mark.ee
    def test_evaluation_contexts_hidden_when_feature_flag_disabled(self):
        self.mock_feature_enabled.return_value = False

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "name": "Flag with evaluation contexts",
                "key": "flag-with-eval-tags-disabled",
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                "tags": ["web", "mobile"],
                "evaluation_contexts": ["web"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        flag = FeatureFlag.objects.get(key="flag-with-eval-tags-disabled")
        self.assertEqual(flag.flag_evaluation_contexts.count(), 0)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["evaluation_contexts"], [])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {
                "name": "Updated flag with disabled feature flag",
                "evaluation_contexts": ["web", "mobile"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        flag.refresh_from_db()
        self.assertEqual(flag.flag_evaluation_contexts.count(), 0)

        self.mock_feature_enabled.return_value = True

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["evaluation_contexts"], [])

    def _get_eval_context_activity_entries(self, flag_id: int, activity: str = "updated") -> list:
        from posthog.models.activity_logging.activity_log import ActivityLog

        def _has_eval_context_change(entry: ActivityLog) -> bool:
            detail = entry.detail
            if detail is None:
                return False
            changes = detail.get("changes") or []
            return any(c.get("field") == "evaluation_contexts" for c in changes)

        return [
            entry
            for entry in ActivityLog.objects.filter(
                team_id=self.team.id,
                scope="FeatureFlag",
                item_id=str(flag_id),
                activity=activity,
            ).order_by("-created_at")
            if _has_eval_context_change(entry)
        ]

    @staticmethod
    def _get_eval_context_change(entry) -> dict:
        assert entry.detail is not None
        changes = entry.detail["changes"]
        return next(c for c in changes if c["field"] == "evaluation_contexts")

    @parameterized.expand(
        [
            ("add_contexts", [], ["production", "staging"], [], ["production", "staging"]),
            (
                "update_contexts",
                ["production", "staging"],
                ["production", "docs"],
                ["production", "staging"],
                ["docs", "production"],
            ),
            ("remove_all_contexts", ["production", "staging"], [], ["production", "staging"], []),
        ]
    )
    def test_evaluation_context_change_is_logged(
        self,
        _name: str,
        initial: list[str],
        updated: list[str],
        expected_before: list[str],
        expected_after: list[str],
    ):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key=f"activity-test-{_name}",
            name="Activity Test",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
        )

        if initial:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
                {"evaluation_contexts": initial},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"evaluation_contexts": updated},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        entries = self._get_eval_context_activity_entries(flag.id)
        self.assertGreaterEqual(len(entries), 1)

        latest_change = self._get_eval_context_change(entries[0])
        self.assertEqual(latest_change["before"], expected_before)
        self.assertEqual(latest_change["after"], expected_after)

    @pytest.mark.ee
    def test_no_activity_log_when_evaluation_contexts_unchanged(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="no-change-test",
            name="No Change Test",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
        )

        self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"evaluation_contexts": ["production"]},
            format="json",
        )

        # Send same evaluation contexts again
        self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"evaluation_contexts": ["production"]},
            format="json",
        )

        # Only 1 from the initial set, none from the no-op update
        entries = self._get_eval_context_activity_entries(flag.id)
        self.assertEqual(len(entries), 1)


class TestFeatureFlagStatusResponseSerializer(SimpleTestCase):
    def test_fractional_rollout_percentage_is_not_truncated(self):
        # Release conditions accept decimals, so a rollout can be 0.5. IntegerField dropped that
        # to 0, which made the stale banner read "0% of all users" for a flag still gating users.
        serialized = FeatureFlagStatusResponseSerializer(
            {
                "status": FeatureFlagStatus.STALE,
                "reason": "Flag has not been called in 45 days",
                "reason_states_rollout": False,
                "rollout": {
                    "effectively_full_rollout": False,
                    "has_targeting_conditions": False,
                    "max_rollout_percentage": 0.5,
                    "is_multivariate": False,
                },
            }
        ).data
        assert serialized["rollout"]["max_rollout_percentage"] == 0.5


class TestFlagEditConflictMessage(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "another_user",
                User(pk=2, email="other@example.com"),
                "other@example.com changed this feature flag",
                "editor@example.com",
            ),
            (
                "same_account",
                User(pk=1, email="editor@example.com"),
                "Your account changed this feature flag",
                "editor@example.com",
            ),
            ("unknown_writer", None, "This feature flag changed", "editor@example.com"),
        ]
    )
    def test_names_where_the_newer_change_came_from(self, _name, last_modified_by, expected_start, forbidden):
        message = flag_edit_conflict_message(last_modified_by, User(pk=1, email="editor@example.com"))

        assert message.startswith(expected_start)
        assert "since you started editing it" in message
        assert forbidden not in message


class TestFeatureFlagStatus(APIBaseTest, ClickhouseTestMixin):
    def setUp(self):
        cache.clear()

        # delete all keys in redis
        r = redis.get_client()
        for key in r.scan_iter("*"):
            r.delete(key)
        return super().setUp()

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

    def assert_expected_response(
        self,
        feature_flag_id: int,
        expected_status: FeatureFlagStatus,
        expected_reason: Optional[str] = None,
    ):
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{feature_flag_id}/status",
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_200_OK,
        )
        response_data = response.json()
        self.assertEqual(response_data.get("status"), expected_status)
        if expected_reason is not None:
            self.assertEqual(response_data.get("reason"), expected_reason)

    def test_flag_status_reasons(self):
        FeatureFlag.objects.all().delete()

        # Request status for non-existent flag returns 404
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/1/status")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Request status for flag that has been soft deleted
        deleted_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Deleted feature flag",
            key="deleted-feature-flag",
            team=self.team,
            deleted=True,
            active=True,
        )
        self.assert_expected_response(deleted_flag.id, FeatureFlagStatus.DELETED, "Flag has been deleted")

        # Request status for flag that is disabled, but recently called
        disabled_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Disabled feature flag",
            key="disabled-feature-flag",
            team=self.team,
            active=False,
            last_called_at=datetime.now(UTC) - timedelta(days=1),  # Recently called
        )

        self.assert_expected_response(disabled_flag.id, FeatureFlagStatus.ACTIVE)

        feature_enrollment_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="feature enrollment flag",
            key="feature-enrollment-flag",
            team=self.team,
            active=True,
            filters={"feature_enrollment": True},
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(feature_enrollment_flag.id, FeatureFlagStatus.ACTIVE)

        # Request status for flag with holdout at <100% exclusion
        holdout_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="50 percent holdout flag",
            key="50-percent-holdout-flag",
            team=self.team,
            active=True,
            filters={"holdout": {"id": 1, "exclusion_percentage": 50}},
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(holdout_flag.id, FeatureFlagStatus.ACTIVE)

        # Request status for flag with holdout at 100% exclusion
        fully_excluded_holdout_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="100 percent holdout flag",
            key="100-percent-holdout-flag",
            team=self.team,
            active=True,
            filters={"holdout": {"id": 2, "exclusion_percentage": 100}},
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            fully_excluded_holdout_flag.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for multivariate flag with no variants set to 100%
        multivariate_flag_no_rolled_out_variants = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with no variants set to 100%",
            key="multivariate-no-rolled-out-variants-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "var1key", "name": "test", "rollout_percentage": 50},
                        {"key": "var2key", "name": "control", "rollout_percentage": 50},
                    ],
                }
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(multivariate_flag_no_rolled_out_variants.id, FeatureFlagStatus.ACTIVE)

        # Request status for multivariate flag with variant set to 100% and no usage data
        # This tests config-based staleness detection
        multivariate_flag_rolled_out_variant = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with variant set to 100%",
            key="multivariate-rolled-out-variant-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "test", "rollout_percentage": 100},
                        {"key": "control", "rollout_percentage": 0},
                    ],
                },
                "groups": [{"variant": None, "properties": [], "rollout_percentage": 100}],
            },
            last_called_at=None,  # No usage data - falls back to config-based detection
        )
        self.assert_expected_response(
            multivariate_flag_rolled_out_variant.id,
            FeatureFlagStatus.STALE,
            'This flag will always use the variant "test"',
        )

        # Request status for multivariate flag with a variant set to 100% but no release condition set to 100%
        multivariate_flag_rolled_out_variant_no_rolled_out_release = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with variant set to 100%, no release condition set to 100%",
            key="multivariate-rolled-out-variant-no-release-rolled-out-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "var1key", "name": "test", "rollout_percentage": 100},
                        {"key": "var2key", "name": "control", "rollout_percentage": 0},
                    ],
                },
                "groups": [
                    {"variant": None, "properties": [], "rollout_percentage": 20},
                    {"variant": None, "properties": [], "rollout_percentage": 30},
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            multivariate_flag_rolled_out_variant_no_rolled_out_release.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for multivariate flag with a variant set to 100% but no release condition set to 100%
        multivariate_flag_rolled_out_release_condition_half_variant = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with release condition set to 100%, but variants still 50%",
            key="multivariate-rolled-out-release-half-variant-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "var1key", "name": "test", "rollout_percentage": 50},
                        {"key": "var2key", "name": "control", "rollout_percentage": 50},
                    ],
                },
                "groups": [
                    {"variant": None, "properties": [], "rollout_percentage": 100},
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            multivariate_flag_rolled_out_release_condition_half_variant.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for multivariate flag with variants set to 100% and a filtered release condition
        multivariate_flag_rolled_out_variant_rolled_out_filtered_release = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with variant and release condition set to 100%",
            key="multivariate-rolled-out-variant-and-release-condition-with-properties-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "var1key", "name": "test", "rollout_percentage": 100},
                        {"key": "var2key", "name": "control", "rollout_percentage": 0},
                    ],
                },
                "groups": [
                    {
                        "variant": None,
                        "properties": [
                            {
                                "key": "name",
                                "type": "person",
                                "value": ["Smith"],
                                "operator": "contains",
                            }
                        ],
                        "rollout_percentage": 100,
                    }
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            multivariate_flag_rolled_out_variant_rolled_out_filtered_release.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for multivariate flag with no variants set to 100%, but a filtered and fully rolled out release condition has variant override
        multivariate_flag_filtered_rolled_out_release_with_override = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with release condition set to 100% and override",
            key="multivariate-rolled-out-filtered-release-condition-and-override-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "var1key", "name": "test", "rollout_percentage": 60},
                        {"key": "var2key", "name": "control", "rollout_percentage": 40},
                    ],
                },
                "groups": [
                    {
                        "variant": "var1key",
                        "properties": [
                            {
                                "key": "name",
                                "type": "person",
                                "value": ["Smith"],
                                "operator": "contains",
                            }
                        ],
                        "rollout_percentage": 100,
                    }
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            multivariate_flag_filtered_rolled_out_release_with_override.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for multivariate flag with no variants set to 100%, but fully rolled out release condition has variant override
        # This tests config-based staleness detection
        multivariate_flag_rolled_out_release_with_override = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Multivariate flag with release condition set to 100% and override",
            key="multivariate-rolled-out-release-condition-and-override-flag",
            team=self.team,
            active=True,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "test", "rollout_percentage": 60},
                        {"key": "control", "rollout_percentage": 40},
                    ],
                },
                "groups": [
                    {
                        "variant": "test",
                        "properties": [],
                        "rollout_percentage": 100,
                    }
                ],
            },
            last_called_at=None,  # No usage data - falls back to config-based detection
        )
        self.assert_expected_response(
            multivariate_flag_rolled_out_release_with_override.id,
            FeatureFlagStatus.STALE,
            'This flag will always use the variant "test"',
        )

        # Request status for boolean flag with empty filters
        # This tests config-based staleness detection
        boolean_flag_empty_filters = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Boolean flag with empty filters",
            key="boolean-empty-filters-flag",
            team=self.team,
            active=True,
            filters={},
            last_called_at=None,  # No usage data - falls back to config-based detection
        )
        self.assert_expected_response(
            boolean_flag_empty_filters.id,
            FeatureFlagStatus.STALE,
            'This boolean flag will always evaluate to "true"',
        )

        # Request status for boolean flag with no fully rolled out release conditions
        boolean_flag_no_rolled_out_release_conditions = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Boolean flag with no release condition set to 100%",
            key="boolean-no-rolled-out-release-conditions-flag",
            team=self.team,
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [],
                        "rollout_percentage": 99,
                    },
                    {
                        "properties": [],
                        "rollout_percentage": 99,
                    },
                    {
                        "properties": [
                            {
                                "key": "name",
                                "type": "person",
                                "value": ["Smith"],
                                "operator": "contains",
                            }
                        ],
                        "rollout_percentage": 100,
                    },
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )

        self.assert_expected_response(
            boolean_flag_no_rolled_out_release_conditions.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for boolean flag with a fully rolled out release condition
        # This tests config-based staleness detection
        boolean_flag_rolled_out_release_condition = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Boolean flag with a release condition set to 100%",
            key="boolean-rolled-out-release-condition-flag",
            team=self.team,
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": "name",
                                "type": "person",
                                "value": ["Smith"],
                                "operator": "contains",
                            }
                        ],
                        "rollout_percentage": 50,
                    },
                    {
                        "properties": [],
                        "rollout_percentage": 100,
                    },
                ],
            },
            last_called_at=None,  # No usage data - falls back to config-based detection
        )
        self.assert_expected_response(
            boolean_flag_rolled_out_release_condition.id,
            FeatureFlagStatus.STALE,
            'This boolean flag will always evaluate to "true"',
        )

        # Request status for boolean flag with a fully rolled out release condition
        boolean_flag_rolled_out_release_condition_created_twenty_nine_days_ago = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=29),
            name="Boolean flag with a release condition set to 100%, created 29 days ago",
            key="boolean-rolled-out-release-condition-29-days-ago-flag",
            team=self.team,
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [],
                        "rollout_percentage": 100,
                    },
                ],
            },
        )
        self.assert_expected_response(
            boolean_flag_rolled_out_release_condition_created_twenty_nine_days_ago.id,
            FeatureFlagStatus.ACTIVE,
        )

        # Request status for a boolean flag with no rolled out release conditions and has
        # been called recently
        boolean_flag_no_rolled_out_release_condition_recently_evaluated = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Boolean flag with a release condition set to 100%",
            key="boolean-recently-evaluated-flag",
            team=self.team,
            active=True,
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": "name",
                                "type": "person",
                                "value": ["Smith"],
                                "operator": "contains",
                            }
                        ],
                        "rollout_percentage": 50,
                    },
                ],
            },
            last_called_at=datetime.now(UTC) - timedelta(days=1),  # Recently called
        )

        self.assert_expected_response(
            boolean_flag_no_rolled_out_release_condition_recently_evaluated.id,
            FeatureFlagStatus.ACTIVE,
        )

    def test_flag_status_old_flag_no_usage_data_not_fully_rolled_out_is_active(self):
        """Old flag without usage data and not fully rolled out should be ACTIVE (can't determine staleness)"""
        old_never_called_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=31),
            name="Never called flag",
            key="never-called-flag",
            team=self.team,
            active=True,
            last_called_at=None,
            # Use 50% rollout so it's not fully rolled out
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        # Without usage data (last_called_at) and not fully rolled out, we can't determine if it's stale
        self.assert_expected_response(
            old_never_called_flag.id,
            FeatureFlagStatus.ACTIVE,
        )

    def test_flag_status_stale_by_usage_not_recently_called(self):
        """Flag that hasn't been called in 30+ days should be STALE (usage-based detection)"""
        stale_usage_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            name="Not recently called flag",
            key="not-recently-called-flag",
            team=self.team,
            active=True,
            last_called_at=datetime.now(UTC) - timedelta(days=35),
            # Use 50% rollout - not fully rolled out but still STALE because not called
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        self.assert_expected_response(
            stale_usage_flag.id,
            FeatureFlagStatus.STALE,
        )

    def test_flag_status_new_flag_without_calls_not_stale(self):
        """New flag (< 30 days) without usage data should be ACTIVE (grace period)"""
        new_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=5),
            name="New flag",
            key="new-flag",
            team=self.team,
            active=True,
            last_called_at=None,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        self.assert_expected_response(new_flag.id, FeatureFlagStatus.ACTIVE)

    def test_flag_status_cross_team_returns_404(self):
        other_team = Team.objects.create(organization=Organization.objects.create(name="other org"))
        other_flag = FeatureFlag.objects.create(
            name="Other team flag",
            key="other-team-flag",
            team=other_team,
            active=True,
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{other_flag.id}/status",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_flag_status_recently_called_at_100_rollout_is_active(self):
        """Flag that was recently called at 100% should be ACTIVE (usage data takes precedence)"""
        recently_called_flag = FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            name="Recently called flag",
            key="recently-called-flag",
            team=self.team,
            active=True,
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
            last_called_at=datetime.now(UTC) - timedelta(days=1),
        )
        # Usage data shows flag is being called, so it's ACTIVE even at 100% rollout
        self.assert_expected_response(
            recently_called_flag.id,
            FeatureFlagStatus.ACTIVE,
        )

    # (name, filters, expected_rollout) — exercises the rollout summary end-to-end through the serializer.
    @parameterized.expand(
        [
            (
                "full_rollout",
                {"groups": [{"rollout_percentage": 100, "properties": []}]},
                {
                    "effectively_full_rollout": True,
                    "has_targeting_conditions": False,
                    "max_rollout_percentage": 100,
                    "is_multivariate": False,
                },
            ),
            (
                "targeted",
                {"groups": [{"rollout_percentage": 50, "properties": [{"key": "email", "value": "x"}]}]},
                {
                    "effectively_full_rollout": False,
                    "has_targeting_conditions": True,
                    "max_rollout_percentage": 50,
                    "is_multivariate": False,
                },
            ),
            # Multivariate flag guards the is_multivariate field through the serializer path.
            (
                "multivariate",
                {
                    "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
                    "groups": [{"rollout_percentage": 100, "properties": []}],
                },
                {
                    "effectively_full_rollout": True,
                    "has_targeting_conditions": False,
                    "max_rollout_percentage": 100,
                    "is_multivariate": True,
                },
            ),
        ]
    )
    def test_flag_status_includes_rollout_summary(self, name, filters, expected_rollout):
        """The status response exposes a rollout summary so callers can determine full rollout / GA."""
        flag = FeatureFlag.objects.create(
            name=f"{name} flag",
            key=f"{name}-flag",
            team=self.team,
            active=True,
            filters=filters,
            last_called_at=datetime.now(UTC),
        )
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/status")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["rollout"], expected_rollout)

    # (name, last_called_at, expected) — the route the stale verdict came from.
    @parameterized.expand(
        [
            ("config_route", None, True),
            ("usage_route", datetime.now(UTC) - timedelta(days=45), False),
        ]
    )
    def test_flag_status_reports_whether_reason_states_rollout(self, name, last_called_at, expected):
        flag = FeatureFlag.objects.create(
            name=f"{name} flag",
            key=f"{name}-flag",
            team=self.team,
            active=True,
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
            last_called_at=last_called_at,
            created_at=datetime.now(UTC) - timedelta(days=45),
        )
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/status")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["status"], FeatureFlagStatus.STALE)
        self.assertEqual(response.json()["reason_states_rollout"], expected)

    def test_flag_status_keeps_whole_rollout_percentages_as_integers(self):
        """A whole rollout stays the integer the endpoint has always sent; a fractional one keeps its value."""
        for key, percentage, expected in (("whole", 100, 100), ("fractional", 0.5, 0.5)):
            flag = FeatureFlag.objects.create(
                name=f"{key} flag",
                key=f"{key}-rollout-flag",
                team=self.team,
                active=True,
                filters={"groups": [{"rollout_percentage": percentage, "properties": []}]},
                last_called_at=datetime.now(UTC),
            )
            response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/status")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            returned = response.json()["rollout"]["max_rollout_percentage"]
            self.assertEqual(returned, expected)
            self.assertIsInstance(returned, type(expected))

    def test_get_flags_with_stale_filter_usage_and_config_based(self):
        """Test filtering by STALE status with both usage and config-based detection"""
        FeatureFlag.objects.all().delete()

        # Create a stale flag (usage-based: old + not called in 30+ days)
        FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            team=self.team,
            created_by=self.user,
            key="stale_by_usage_flag",
            active=True,
            last_called_at=datetime.now(UTC) - timedelta(days=35),
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Create a stale flag (config-based: old + 100% rollout + no usage data)
        FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            team=self.team,
            created_by=self.user,
            key="stale_by_config_flag",
            active=True,
            last_called_at=None,
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )

        # Create an active flag (recently called)
        FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            team=self.team,
            created_by=self.user,
            key="active_flag",
            active=True,
            last_called_at=datetime.now(UTC) - timedelta(hours=1),
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Create an active flag (no usage data + not fully rolled out = can't determine staleness)
        FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=60),
            team=self.team,
            created_by=self.user,
            key="no_data_partial_rollout_flag",
            active=True,
            last_called_at=None,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Create a new flag that hasn't been called (should be ACTIVE, grace period)
        FeatureFlag.objects.create(
            created_at=datetime.now(UTC) - timedelta(days=5),
            team=self.team,
            created_by=self.user,
            key="new_uncalled_flag",
            active=True,
            last_called_at=None,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Test filtering by STALE status
        response = self.client.get("/api/projects/@current/feature_flags?active=STALE")
        results = response.json()["results"]

        assert len(results) == 2
        result_keys = {r["key"] for r in results}
        assert result_keys == {"stale_by_usage_flag", "stale_by_config_flag"}
        for result in results:
            assert result["status"] == "STALE"


class TestFeatureFlagServingStateContract(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.disabled_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="disabled-flag",
            active=False,
        )
        self.enabled_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="enabled-flag",
            active=True,
        )

    def test_active_false_filters_on_the_column_and_not_on_status(self):
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags?active=false")
        assert response.status_code == status.HTTP_200_OK

        results = response.json()["results"]
        assert [result["key"] for result in results] == ["disabled-flag"]
        assert results[0]["active"] is False
        assert results[0]["status"] == "ACTIVE"

        enabled = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.enabled_flag.id}").json()
        assert enabled["status"] == "ACTIVE"

    def test_stale_filter_skips_old_uncalled_flag_with_empty_groups(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="unconfigured-old-flag",
            active=True,
            filters={"groups": []},
            created_at=datetime.now(UTC) - timedelta(days=60),
        )
        stale = self.client.get(f"/api/projects/{self.team.id}/feature_flags?active=STALE").json()["results"]
        assert "unconfigured-old-flag" not in {r["key"] for r in stale}
        retrieved = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag.id}").json()
        assert retrieved["status"] == "STALE"

    def test_list_definition_and_status_endpoint_agree_on_a_disabled_flag(self):
        list_row = self.client.get(f"/api/projects/{self.team.id}/feature_flags?active=false").json()["results"][0]
        definition = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.disabled_flag.id}").json()
        staleness = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.disabled_flag.id}/status").json()

        assert list_row["active"] is False
        assert definition["active"] is False
        assert list_row["status"] == definition["status"] == "ACTIVE"
        assert staleness["status"] == "active"
        assert staleness["reason"] == "Flag is disabled (not evaluated for staleness)"


class TestFeatureFlagMatchingIds(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Clean up any existing flags to ensure test isolation
        FeatureFlag.objects.filter(team=self.team).delete()

    def test_matching_ids_returns_all_flags(self):
        # Create several flags
        flags = []
        for i in range(5):
            flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
            flags.append(flag)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 5
        assert set(data["ids"]) == {f.id for f in flags}

    def test_matching_ids_respects_search_filter(self):
        # Create flags with different keys
        flag1 = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test_feature_a",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        flag2 = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test_feature_b",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="other_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/?search=test_feature")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 2
        assert set(data["ids"]) == {flag1.id, flag2.id}

    def test_matching_ids_respects_active_filter(self):
        active_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="active_flag",
            active=True,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="inactive_flag",
            active=False,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/?active=true")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["ids"] == [active_flag.id]

    def test_matching_ids_excludes_archived_by_default(self):
        visible_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="visible_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        archived_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="archived_flag",
            archived=True,
            active=False,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Default: archived flag is absent from the "select all matching" set.
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/")
        assert response.status_code == 200
        ids = response.json()["ids"]
        assert visible_flag.id in ids
        assert archived_flag.id not in ids

        # ?archived=true returns only archived flags.
        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/?archived=true")
        assert response.status_code == 200
        assert response.json()["ids"] == [archived_flag.id]

    def test_matching_ids_excludes_deleted_flags(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="active_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="deleted_flag",
            deleted=True,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["ids"] == [flag.id]

    def test_matching_ids_cross_project_isolation(self):
        # Create a flag in the current team
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="my_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Create another team and a flag there
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        FeatureFlag.objects.create(
            team=other_team,
            created_by=self.user,
            key="other_team_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["ids"] == [flag.id]

    def test_matching_ids_respects_type_filter(self):
        boolean_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="boolean_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="multivariate_flag",
            filters={
                "groups": [{"rollout_percentage": 50, "properties": []}],
                "multivariate": {
                    "variants": [
                        {"key": "a", "rollout_percentage": 50},
                        {"key": "b", "rollout_percentage": 50},
                    ]
                },
            },
        )

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/matching_ids/?type=boolean")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert data["ids"] == [boolean_flag.id]


class TestFeatureFlagBulkDelete(APIBaseTest):
    """Tests for the bulk_delete endpoint that accepts filter criteria or explicit IDs."""

    def setUp(self):
        super().setUp()
        # Clean up any existing flags to ensure test isolation
        FeatureFlag.objects.filter(team=self.team).delete()

    def test_bulk_delete_by_filter_with_search(self):
        """Test deleting flags matching a search term."""
        flag1 = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test_feature_a",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        flag2 = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test_feature_b",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        other_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="other_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"search": "test_feature"}},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 2
        assert {d["id"] for d in data["deleted"]} == {flag1.id, flag2.id}
        assert len(data["errors"]) == 0

        # Verify flags are deleted
        flag1.refresh_from_db()
        flag2.refresh_from_db()
        other_flag.refresh_from_db()
        assert flag1.deleted is True
        assert flag2.deleted is True
        assert other_flag.deleted is False

    def test_bulk_delete_by_filter_with_active_status(self):
        """Test deleting only inactive flags."""
        active_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="active_flag",
            active=True,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        inactive_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="inactive_flag",
            active=False,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"active": "false"}},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 1
        assert data["deleted"][0]["id"] == inactive_flag.id

        # Verify only inactive flag is deleted
        active_flag.refresh_from_db()
        inactive_flag.refresh_from_db()
        assert active_flag.deleted is False
        assert inactive_flag.deleted is True

    def test_bulk_delete_by_filter_excludes_archived_by_default(self):
        """An archived flag must not be deleted by a filter-based bulk delete, even when it
        matches the filter (archived flags are inactive, so an active=false filter matches them)."""
        archived_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="archived_inactive_flag",
            archived=True,
            active=False,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        inactive_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="plain_inactive_flag",
            active=False,
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"active": "false"}},
        )

        assert response.status_code == 200
        archived_flag.refresh_from_db()
        inactive_flag.refresh_from_db()
        assert archived_flag.deleted is False
        assert inactive_flag.deleted is True

    def test_bulk_delete_by_ids_no_limit(self):
        """Test that ID-based deletion has no 100 limit (unlike the old endpoint)."""
        # Create 150 flags
        flags = []
        for i in range(150):
            flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
            flags.append(flag)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [f.id for f in flags]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 150
        assert len(data["errors"]) == 0

    def _query_count(self, endpoint: str, flag_count: int) -> int:
        key_prefix = f"query_count_flag_{flag_count}_"
        flags = [
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"{key_prefix}{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
            for i in range(flag_count)
        ]
        flag_ids = [f.id for f in flags]
        with CaptureQueriesContext(connection) as ctx:
            if endpoint == "bulk_delete":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
                    {"ids": flag_ids},
                )
            else:
                response = self.client.get(
                    f"/api/projects/{self.team.id}/feature_flags/matching_ids/?search={key_prefix}"
                )
        assert response.status_code == 200
        if endpoint == "bulk_delete":
            assert len(response.json()["deleted"]) == flag_count
        else:
            assert sorted(response.json()["ids"]) == sorted(flag_ids)
        return len(ctx.captured_queries)

    def _warm_session_caches(self, endpoint: str) -> None:
        self._query_count(endpoint, 1)

    @parameterized.expand([("bulk_delete",), ("matching_ids",)])
    def test_query_count_does_not_grow_with_flag_count(self, endpoint: str) -> None:
        self._warm_session_caches(endpoint)
        few = self._query_count(endpoint, 2)
        many = self._query_count(endpoint, 6)

        assert few == many, f"{endpoint} over 6 flags cost {many} queries vs {few} for 2, so something N+1s"

    def test_bulk_delete_validates_running_experiments(self):
        """Test that flags linked to running experiments are rejected."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="experiment_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            name="Test Experiment",
            created_by_id=self.user.id,
            start_date=now(),
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 0
        assert len(data["errors"]) == 1
        # The error names the blocking experiment, matching the single-delete path's formatting.
        assert (
            'Cannot delete a feature flag linked to running experiment(s): "Test Experiment"'
            in (data["errors"][0]["reason"])
        )

        # Verify flag is NOT deleted
        flag.refresh_from_db()
        assert flag.deleted is False

    def test_bulk_delete_allows_flag_linked_to_stopped_experiment(self):
        """Flags linked to stopped/draft experiments can be deleted while preserving experiment history."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="stopped_experiment_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        create_experiment(
            team_id=self.team.id,
            feature_flag_id=flag.id,
            name="Stopped Experiment",
            created_by_id=self.user.id,
            start_date=now(),
            end_date=now(),
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 1
        assert len(data["errors"]) == 0

        flag.refresh_from_db()
        assert flag.deleted is True
        # Key is freed up for reuse
        assert flag.key == f"stopped_experiment_flag:deleted:{flag.id}"

    @parameterized.expand(["linked_flag", "trigger_group"])
    def test_bulk_delete_blocks_a_flag_gating_session_replay(self, stored_in: str):
        # Deleting a flag a team gates recording on stops that team recording, and bulk_delete
        # writes through bulk_update, so no signal fires to relink them.
        gated_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay_gate")
        unrelated_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrelated")
        if stored_in == "linked_flag":
            set_linked_flag(self.team, {"id": gated_flag.id, "key": "replay_gate"})
        else:
            set_trigger_groups(self.team, {"flag": "replay_gate"})

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [gated_flag.id, unrelated_flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert {d["id"] for d in data["deleted"]} == {unrelated_flag.id}
        assert [e["id"] for e in data["errors"]] == [gated_flag.id]
        assert "session replay settings" in data["errors"][0]["reason"]

        gated_flag.refresh_from_db()
        unrelated_flag.refresh_from_db()
        assert gated_flag.deleted is False
        assert unrelated_flag.deleted is True

    def test_bulk_delete_blocks_a_flag_a_sibling_team_links(self):
        # Replay links are project-scoped: a team can gate recording on a flag owned by a sibling
        # team, so a team-scoped lookup would let this delete through.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay_gate")
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        sibling_team.session_recording_linked_flag = {"id": flag.id, "key": "replay_gate"}
        sibling_team.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 0
        assert len(data["errors"]) == 1
        flag.refresh_from_db()
        assert flag.deleted is False

    @parameterized.expand(
        [
            ("bool_id", lambda flag_id: {"id": True, "key": "replay_gate"}),
            ("string_id", lambda flag_id: {"id": "abc", "key": "replay_gate"}),
            ("missing_id", lambda flag_id: {"key": "replay_gate"}),
            # A text id matching the flag's number is malformed, not linked: the team API
            # normalizes numeric-string ids to ints at write time (see
            # validate_session_recording_linked_flag), so jsonb's type-sensitive equality
            # can safely ignore it, same as the single-flag guard's containment check.
            ("numeric_string_id", lambda flag_id: {"id": str(flag_id), "key": "replay_gate"}),
        ]
    )
    def test_bulk_delete_ignores_a_malformed_replay_link(self, _case, stored_link_factory):
        # One team's malformed stored link must not block or 500 the project's bulk deletes:
        # the guard's jsonb filter matches no flag for these shapes, so it ignores them.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="unrelated")
        self.team.session_recording_linked_flag = stored_link_factory(flag.id)
        self.team.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert {d["id"] for d in data["deleted"]} == {flag.id}
        assert data["errors"] == []
        flag.refresh_from_db()
        assert flag.deleted is True

    @parameterized.expand([("same_project", True, False), ("other_project", False, True)])
    def test_bulk_delete_gate_reaches_trigger_groups_within_the_project_only(
        self, _name: str, same_project: bool, expect_deleted: bool
    ) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay_gate")
        gating_team = Team.objects.create(
            organization=self.organization, **({"project": self.team.project} if same_project else {})
        )
        set_trigger_groups(gating_team, {"flag": "replay_gate"})

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        flag.refresh_from_db()
        assert flag.deleted is expect_deleted

    def test_bulk_delete_requires_filters_or_ids(self):
        """Test validation error when neither filters nor ids provided."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {},
        )

        assert response.status_code == 400
        assert "Must provide either filters or ids" in response.json()["error"]

    def test_bulk_delete_rejects_both_filters_and_ids(self):
        """Test validation error when both filters and ids provided."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="test_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"search": "test"}, "ids": [flag.id]},
        )

        assert response.status_code == 400
        assert "either filters or ids, not both" in response.json()["error"]

    def test_bulk_delete_cross_project_isolation(self):
        """Test that flags from other teams are not deleted."""
        # Create a flag in the current team
        my_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="my_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Create another team and a flag there
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_flag = FeatureFlag.objects.create(
            team=other_team,
            created_by=self.user,
            key="other_team_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Try to delete the other team's flag from our team's endpoint
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [my_flag.id, other_flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        # Only our flag should be deleted
        assert len(data["deleted"]) == 1
        assert data["deleted"][0]["id"] == my_flag.id

        # The other team's flag should be reported as not found
        assert len(data["errors"]) == 1
        assert data["errors"][0]["id"] == other_flag.id
        assert data["errors"][0]["reason"] == "Flag not found"

        # Verify the other team's flag is NOT deleted
        other_flag.refresh_from_db()
        assert other_flag.deleted is False

    def test_bulk_delete_by_filter_with_type(self):
        """Test deleting only boolean flags."""
        boolean_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="boolean_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        multivariate_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="multivariate_flag",
            filters={
                "groups": [{"rollout_percentage": 50, "properties": []}],
                "multivariate": {
                    "variants": [
                        {"key": "a", "rollout_percentage": 50},
                        {"key": "b", "rollout_percentage": 50},
                    ]
                },
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"type": "boolean"}},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 1
        assert data["deleted"][0]["id"] == boolean_flag.id

        # Verify only boolean flag is deleted
        boolean_flag.refresh_from_db()
        multivariate_flag.refresh_from_db()
        assert boolean_flag.deleted is True
        assert multivariate_flag.deleted is False

    def test_bulk_delete_includes_rollout_state(self):
        """Test that rollout_state and active_variant are included in delete responses."""
        # 100% boolean flag
        fully_rolled_out = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="fully_rolled_out",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        # 0% rollout flag
        zero_rollout = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="zero_rollout",
            filters={"groups": [{"rollout_percentage": 0, "properties": []}]},
        )
        # Partial rollout flag
        partial = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="partial_rollout",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        # Multivariate flag with 100% rollout and active variant
        multivariate = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="multivariate_full",
            filters={
                "groups": [{"rollout_percentage": 100, "properties": [], "variant": "winner"}],
                "multivariate": {
                    "variants": [
                        {"key": "winner", "rollout_percentage": 100},
                        {"key": "loser", "rollout_percentage": 0},
                    ]
                },
            },
        )
        # Empty-variants block routes through the boolean branch: a 100% group is fully rolled out.
        empty_variants = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="empty_variants",
            filters={
                "groups": [{"rollout_percentage": 100, "properties": []}],
                "multivariate": {"variants": []},
            },
        )
        targeted_override = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="targeted_override",
            filters={
                "groups": [
                    {"properties": [{"key": "email", "value": "x"}], "rollout_percentage": 100, "variant": "test"},
                    {"properties": [], "rollout_percentage": 100},
                ],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 100},
                        {"key": "test", "rollout_percentage": 0},
                    ]
                },
            },
        )
        overallocated = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="overallocated",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 40},
                        {"key": "test", "rollout_percentage": 100},
                    ]
                },
            },
        )
        # Requests without a group key skip the first condition and get "control" from the second.
        mixed_aggregation = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="mixed_aggregation",
            filters={
                "groups": [
                    {"properties": [], "rollout_percentage": 100, "variant": "test", "aggregation_group_type_index": 0},
                    {"properties": [], "rollout_percentage": 100, "aggregation_group_type_index": None},
                ],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 100},
                        {"key": "test", "rollout_percentage": 0},
                    ]
                },
            },
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {
                "ids": [
                    fully_rolled_out.id,
                    zero_rollout.id,
                    partial.id,
                    multivariate.id,
                    empty_variants.id,
                    targeted_override.id,
                    overallocated.id,
                    mixed_aggregation.id,
                ]
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 8

        by_key = {d["key"]: d for d in data["deleted"]}

        assert by_key["fully_rolled_out"]["rollout_state"] == "fully_rolled_out"
        assert by_key["fully_rolled_out"]["active_variant"] is None

        assert by_key["zero_rollout"]["rollout_state"] == "not_rolled_out"
        assert by_key["zero_rollout"]["active_variant"] is None

        assert by_key["partial_rollout"]["rollout_state"] == "partial"
        assert by_key["partial_rollout"]["active_variant"] is None

        assert by_key["multivariate_full"]["rollout_state"] == "fully_rolled_out"
        assert by_key["multivariate_full"]["active_variant"] == "winner"

        assert by_key["empty_variants"]["rollout_state"] == "fully_rolled_out"
        assert by_key["empty_variants"]["active_variant"] is None

        assert by_key["targeted_override"]["rollout_state"] == "partial"
        assert by_key["targeted_override"]["active_variant"] is None

        assert by_key["overallocated"]["rollout_state"] == "partial"
        assert by_key["overallocated"]["active_variant"] is None

        assert by_key["mixed_aggregation"]["rollout_state"] == "partial"
        assert by_key["mixed_aggregation"]["active_variant"] is None

    @parameterized.expand(
        [
            ("well_formed_dependent", []),
            ("dependent_with_null_properties_group", [{"rollout_percentage": 100, "properties": None}]),
            ("version_2_dependent", None),
        ]
    )
    def test_bulk_delete_with_dependent_flags(self, _name: str, extra_groups: list[dict] | None):
        """Test that flags with dependents cannot be deleted."""
        # Create a flag that other flags depend on
        base_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="base_flag",
            filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
        )
        if extra_groups is None:
            # A legacy row marked version 2 that still carries a groups array naming the base flag.
            # The SQL candidate query matches it on that array, and the model cannot read it as v1.
            # It also names a flag outside the delete batch, which the fallback must ignore.
            other_flag = FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key="other_flag",
                filters={"groups": [{"rollout_percentage": 100, "properties": []}]},
            )
            dependent_filters = {
                "version": 2,
                "groups": [
                    {
                        "rollout_percentage": 100,
                        "properties": [
                            {"key": str(base_flag.id), "type": "flag", "value": "true"},
                            {"key": str(other_flag.id), "type": "flag", "value": "true"},
                        ],
                    }
                ],
            }
        else:
            dependent_filters = {
                "groups": [
                    *extra_groups,
                    {
                        "rollout_percentage": 100,
                        "properties": [{"key": str(base_flag.id), "type": "flag", "value": "true"}],
                    },
                ]
            }
        # Create a flag that depends on the base flag
        FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="dependent_flag", filters=dependent_filters
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [base_flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 0
        assert len(data["errors"]) == 1
        assert "other flags depend on it" in data["errors"][0]["reason"]

        # Verify flag is not deleted
        base_flag.refresh_from_db()
        assert base_flag.deleted is False

    def test_bulk_delete_renames_key_with_soft_deleted_experiment(self):
        """Test that deleting a flag with a soft-deleted experiment renames the key."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="flag_with_deleted_exp",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["deleted"]) == 1

        # Verify flag key is renamed
        flag.refresh_from_db()
        assert flag.deleted is True
        assert flag.key == f"flag_with_deleted_exp:deleted:{flag.id}"

    def test_bulk_delete_rejects_unknown_filter_keys(self):
        """Test that unknown filter keys are rejected to prevent accidental mass deletion."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"filters": {"invalid_key": "value", "another_bad_key": "test"}},
        )

        assert response.status_code == 400
        data = response.json()
        assert "Unknown filter keys" in data["error"]
        assert "another_bad_key" in data["error"]
        assert "invalid_key" in data["error"]

    def test_bulk_delete_creates_activity_logs_for_all_deleted_flags(self):
        """Test that activity logs are created for each deleted flag."""
        from posthog.models.activity_logging.activity_log import ActivityLog

        flags = [
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
            for i in range(5)
        ]
        flag_ids = {f.id for f in flags}

        # Clear any existing activity logs
        ActivityLog.objects.filter(team_id=self.team.id, scope="FeatureFlag").delete()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [f.id for f in flags]},
        )

        assert response.status_code == 200
        assert len(response.json()["deleted"]) == 5

        # Verify activity logs were created for each flag
        activity_logs = ActivityLog.objects.filter(team_id=self.team.id, scope="FeatureFlag", activity="deleted")
        assert activity_logs.count() == 5

        logged_item_ids = {int(log.item_id) for log in activity_logs if log.item_id is not None}
        assert logged_item_ids == flag_ids

        # Verify each log has the correct structure
        for log in activity_logs:
            assert log.user == self.user
            assert log.detail is not None
            assert log.detail.get("name") is not None

    def test_bulk_delete_sets_last_modified_by(self):
        """Test that last_modified_by is set to the requesting user for all deleted flags."""
        flags = [
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
                last_modified_by=None,
            )
            for i in range(3)
        ]

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [f.id for f in flags]},
        )

        assert response.status_code == 200
        assert len(response.json()["deleted"]) == 3

        # Verify last_modified_by is set on all flags
        for flag in flags:
            flag.refresh_from_db()
            assert flag.deleted is True
            assert flag.last_modified_by == self.user

    @override_settings(FLAGS_REDIS_URL="redis://test")
    def test_bulk_delete_invalidates_cache_efficiently(self):
        """Test that cache invalidation happens once, not per flag."""
        flags = [
            FeatureFlag.objects.create(
                team=self.team,
                created_by=self.user,
                key=f"flag_{i}",
                filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
            )
            for i in range(10)
        ]

        # Mock on_commit to execute callbacks immediately (Django test transactions don't commit)
        # Patch at source module since the import happens inside the function
        with patch(
            "products.feature_flags.backend.api.feature_flag.transaction.on_commit", side_effect=lambda fn: fn()
        ):
            with patch("products.feature_flags.backend.tasks.update_team_service_flags_cache") as mock_cache_task:
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
                    {"ids": [f.id for f in flags]},
                )

                assert response.status_code == 200
                assert len(response.json()["deleted"]) == 10

                # Cache should be invalidated only once, not 10 times
                assert mock_cache_task.delay.call_count == 1

    def test_bulk_delete_handles_mixed_key_rename_scenarios(self):
        """Test bulk delete correctly handles mix of flags needing key rename and not."""
        # Flag without deleted experiment (no rename needed)
        normal_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="normal_flag",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )

        # Flag with deleted experiment (rename needed)
        flag_with_deleted_exp = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="flag_with_deleted_exp",
            filters={"groups": [{"rollout_percentage": 50, "properties": []}]},
        )
        create_experiment(
            team_id=self.team.id, feature_flag_id=flag_with_deleted_exp.id, created_by_id=self.user.id, deleted=True
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/",
            {"ids": [normal_flag.id, flag_with_deleted_exp.id]},
        )

        assert response.status_code == 200
        assert len(response.json()["deleted"]) == 2

        # Verify normal flag keeps its key
        normal_flag.refresh_from_db()
        assert normal_flag.deleted is True
        assert normal_flag.key == "normal_flag"

        # Verify flag with deleted experiment has renamed key
        flag_with_deleted_exp.refresh_from_db()
        assert flag_with_deleted_exp.deleted is True
        assert flag_with_deleted_exp.key == f"flag_with_deleted_exp:deleted:{flag_with_deleted_exp.id}"


class TestFeatureFlagLimits(APIBaseTest):
    """Tests for feature flag creation and update limits."""

    def _create_flag(self, key: str, filters: Optional[dict] = None) -> FeatureFlag:
        """Helper to create a flag directly in the database."""
        if filters is None:
            filters = {"groups": [{"rollout_percentage": 100, "properties": []}]}
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=key,
            filters=filters,
        )

    def test_cannot_create_flag_when_team_exceeds_count_limit(self):
        # Create flags up to the limit
        self._create_flag("flag-1")
        self._create_flag("flag-2")
        self._create_flag("flag-3")

        # Attempting to create a new flag should fail
        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=3):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "key": "flag-4",
                    "filters": {"groups": [{"rollout_percentage": 100, "properties": []}]},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maximum of 3 feature flags allowed per team" in response.json()["detail"]

    def test_cannot_create_flag_without_filters_when_team_exceeds_count_limit(self):
        self._create_flag("flag-1")
        self._create_flag("flag-2")
        self._create_flag("flag-3")

        # Omitting filters should still enforce the count limit
        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=3):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {"key": "flag-4"},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maximum of 3 feature flags allowed per team" in response.json()["detail"]

    def test_can_update_existing_flag_when_team_at_count_limit(self):
        # Create flags up to the limit
        flag1 = self._create_flag("flag-1")
        self._create_flag("flag-2")

        # Updating an existing flag should succeed even at the limit
        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=2):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag1.id}",
                {"name": "Updated description"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "Updated description"

    def test_deleted_flags_do_not_count_toward_limit(self):
        # Create two flags
        flag1 = self._create_flag("flag-1")
        self._create_flag("flag-2")

        # Soft-delete one
        flag1.deleted = True
        flag1.save()

        # Now we should be able to create a new flag
        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=2):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "key": "flag-3",
                    "filters": {"groups": [{"rollout_percentage": 100, "properties": []}]},
                },
            )

        assert response.status_code == status.HTTP_201_CREATED

    def test_per_flag_filter_size_limit_on_create(self):
        # Create a filter with many properties that exceeds 1KB
        properties = [
            {"key": f"prop_{i}", "type": "person", "value": f"value_{i}", "operator": "exact"} for i in range(50)
        ]
        with self.settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=1024):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "key": "large-flag",
                    "filters": {
                        "groups": [{"rollout_percentage": 100, "properties": properties}],
                    },
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "exceed maximum size" in str(response.json())

    def test_per_flag_filter_size_limit_on_update(self):
        flag = self._create_flag("small-flag")

        properties = [
            {"key": f"prop_{i}", "type": "person", "value": f"value_{i}", "operator": "exact"} for i in range(50)
        ]
        with self.settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=1024):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}",
                {
                    "filters": {
                        "groups": [{"rollout_percentage": 100, "properties": properties}],
                    }
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "exceed maximum size" in str(response.json())

    def test_other_team_flags_do_not_count_toward_limit(self):
        other_team = Team.objects.create(
            organization=self.organization,
            api_token="token_other_team",
            name="Other Team",
        )
        # Create 2 flags for the other team directly in DB
        FeatureFlag.objects.create(team=other_team, created_by=self.user, key="other-1", filters={"groups": []})
        FeatureFlag.objects.create(team=other_team, created_by=self.user, key="other-2", filters={"groups": []})

        # Create 2 flags for our team
        self._create_flag("flag-1")
        self._create_flag("flag-2")

        # Should be able to create a 3rd flag for our team (limit is 3, we have 2)
        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=3):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "key": "flag-3",
                    "filters": {"groups": [{"rollout_percentage": 100, "properties": []}]},
                },
            )

        assert response.status_code == status.HTTP_201_CREATED

    def test_survey_creation_blocked_when_at_flag_limit(self):
        """Survey creation should fail when team is at the flag limit."""
        self._create_flag("flag-1")
        self._create_flag("flag-2")

        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=2):
            response = self.client.post(
                f"/api/projects/{self.team.id}/surveys",
                {
                    "name": "Test Survey",
                    "type": "popover",
                    "questions": [{"type": "open", "question": "Test?"}],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maximum of 2 feature flags allowed per team" in str(response.json())

    def test_web_experiment_creation_blocked_when_at_flag_limit(self):
        """Web experiment creation should fail when team is at the flag limit."""
        self._create_flag("flag-1")
        self._create_flag("flag-2")

        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=2):
            response = self.client.post(
                f"/api/projects/{self.team.id}/web_experiments",
                {
                    "name": "Test Web Experiment",
                    "variants": {
                        "control": {"transforms": [], "rollout_percentage": 50},
                        "test": {"transforms": [], "rollout_percentage": 50},
                    },
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maximum of 2 feature flags allowed per team" in str(response.json())

    @parameterized.expand(
        [
            ("override_raises_the_limit", 3, status.HTTP_201_CREATED, None),
            ("override_lowers_the_limit", 1, status.HTTP_400_BAD_REQUEST, 1),
            ("no_override_falls_back_to_global", None, status.HTTP_400_BAD_REQUEST, 2),
        ]
    )
    def test_flag_limit_uses_the_teams_effective_limit(self, _name, override, expected_status, rejected_at_limit):
        # Guards the wiring: check_flag_limits_for_team must read get_max_feature_flags_for_team,
        # not settings.MAX_FEATURE_FLAGS_PER_TEAM directly. A regression that reverts to reading
        # the global would pass every other test in this class (they all use the global) but
        # ignore a per-team override in either direction.
        self._create_flag("flag-1")
        self._create_flag("flag-2")

        config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        config.max_feature_flags_override = override
        config.save(update_fields=["max_feature_flags_override"])

        with self.settings(MAX_FEATURE_FLAGS_PER_TEAM=2):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags",
                {
                    "key": "flag-3",
                    "filters": {"groups": [{"rollout_percentage": 100, "properties": []}]},
                },
            )

        assert response.status_code == expected_status
        if rejected_at_limit is not None:
            assert f"Maximum of {rejected_at_limit} feature flags allowed per team" in response.json()["detail"]


class TestFeatureFlagVersions(APIBaseTest):
    def _create_flag_via_api(self, key="test-flag", **kwargs):
        data = {
            "name": "Test Flag",
            "key": key,
            "filters": {"groups": [{"rollout_percentage": 100}]},
            **kwargs,
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags",
            data,
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _update_flag_via_api(self, flag_id, **kwargs):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag_id}",
            kwargs,
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def test_get_version_1_after_update(self):
        flag = self._create_flag_via_api(name="V1 Name")
        flag_id = flag["id"]

        self._update_flag_via_api(flag_id, name="V2 Name", version=flag["version"])

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/")
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        assert data["version"] == 1
        assert data["name"] == "V1 Name"
        assert data["is_historical"] is True
        assert data["id"] == flag_id

    def test_get_current_version(self):
        flag = self._create_flag_via_api(name="V1 Name")
        flag_id = flag["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/")
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        assert data["version"] == 1
        assert data["is_historical"] is False

    def test_version_not_found_returns_404(self):
        flag = self._create_flag_via_api()
        flag_id = flag["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/999/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_version_zero_returns_404(self):
        flag = self._create_flag_via_api()
        flag_id = flag["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/0/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_reconstruct_filters_change(self):
        v1_filters = {"groups": [{"rollout_percentage": 50}]}
        v2_filters = {
            "groups": [
                {
                    "rollout_percentage": 100,
                    "properties": [{"key": "email", "value": "test@example.com", "type": "person"}],
                }
            ]
        }

        flag = self._create_flag_via_api(filters=v1_filters)
        flag_id = flag["id"]

        self._update_flag_via_api(flag_id, filters=v2_filters, version=flag["version"])

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/")
        assert response.status_code == status.HTTP_200_OK

        data = response.json()
        assert data["filters"]["groups"][0]["rollout_percentage"] == 50

    def test_multiple_versions(self):
        flag = self._create_flag_via_api(name="V1")
        flag_id = flag["id"]

        updated = self._update_flag_via_api(flag_id, name="V2", version=flag["version"])
        self._update_flag_via_api(flag_id, name="V3", version=updated["version"])

        v1 = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/").json()
        v2 = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/2/").json()
        v3 = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/3/").json()

        assert v1["name"] == "V1"
        assert v1["is_historical"] is True
        assert v2["name"] == "V2"
        assert v2["is_historical"] is True
        assert v3["name"] == "V3"
        assert v3["is_historical"] is False

    def test_incomplete_history_returns_422(self):
        flag = self._create_flag_via_api()
        flag_id = flag["id"]

        FeatureFlag.objects.filter(id=flag_id).update(version=5)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/2/")
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert "incomplete" in response.json()["detail"].lower()

    def test_encrypted_payloads_flag_returns_400(self):
        flag = self._create_flag_via_api()
        flag_id = flag["id"]

        FeatureFlag.objects.filter(id=flag_id).update(has_encrypted_payloads=True)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not available" in response.json()["detail"].lower()

    def test_plaintext_remote_config_flag_is_reachable(self):
        flag = self._create_flag_via_api()
        flag_id = flag["id"]

        FeatureFlag.objects.filter(id=flag_id).update(is_remote_configuration=True)

        response = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{flag_id}/versions/1/")
        assert response.status_code == status.HTTP_200_OK


_V1_ON = {"groups": [{"properties": [], "rollout_percentage": 100}]}
_V2_OFF = {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}


class TestFeatureFlagTestEvaluation(APIBaseTest, ClickhouseTestMixin):
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @patch("products.feature_flags.backend.api.feature_flag.get_person_and_distinct_ids_for_identifier")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_happy_path(self, mock_get_person, mock_get_flags):
        """Test successful evaluation of a feature flag."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={"groups": [{"properties": [{"key": "email", "type": "person", "value": "test@example.com"}]}]},
        )
        person = create_person(team=self.team, distinct_ids=["test-user"], properties={"email": "test@example.com"})

        # Mock person lookup
        mock_get_person.return_value = (person, ["test-user"])

        # Mock successful flag evaluation response
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {"payload": None},
                    "conditions": [
                        {
                            "index": 0,
                            "matched": True,
                            "explanation": "Condition matched",
                            "rollout_percentage": 100.0,
                            "rollout_excluded": False,
                            "variant": None,
                            "properties": [],
                        }
                    ],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["flag_key"], "test-flag")
        self.assertEqual(data["result"], True)
        self.assertEqual(data["reason"], "condition_match")
        self.assertEqual(data["condition_index"], 0)
        self.assertIsInstance(data["person_properties"], dict)
        # Caller-provided distinct_id resolves to the person → it must drive bucketing.
        self.assertEqual(data["evaluation_distinct_id"], "test-user")
        self.assertEqual(mock_get_flags.call_args.kwargs["distinct_id"], "test-user")
        self.assertEqual(mock_get_flags.call_args.kwargs["max_retries"], 1)
        self.assertNotIn("conditions_unavailable_reason", data)

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_explains_missing_conditions_for_v2_flag(self, mock_get_flags):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="rules-flag",
            filters={
                "version": 2,
                "return_type": "string",
                "default_value": "off",
                "rules": [
                    {
                        "id": "rule-a",
                        "rule_type": "targeted_release",
                        "targeting": {"properties": []},
                        "value": "on",
                    }
                ],
            },
        )
        create_person(team=self.team, distinct_ids=["test-user"])
        mock_get_flags.return_value = {
            "flags": {
                "rules-flag": {
                    "enabled": True,
                    "variant": "on",
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {"payload": None},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual((data["result"], data["condition_index"], data["conditions"]), ("on", 0, []))
        self.assertEqual(data["conditions_unavailable_reason"], V2_CONDITIONS_UNAVAILABLE_REASON)

    @parameterized.expand(
        [
            ("v2_before_v1", _V2_OFF, _V1_ON, True),
            ("v1_before_v2", _V1_ON, _V2_OFF, False),
            ("v2_before_v2", _V2_OFF, {**_V2_OFF, "default_value": True}, True),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_at_timestamp_reads_the_historical_config_format(
        self, _name, historical_filters, current_filters, explains_conditions, mock_get_flags, _mock_build_props
    ):
        from posthog.models.activity_logging.activity_log import Change, Detail, log_activity

        flag = FeatureFlag.objects.create(team=self.team, key="format-flag", filters=historical_filters, version=1)
        flag.filters = current_filters
        flag.version = 2
        flag.save()
        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=self.user,
            was_impersonated=False,
            item_id=flag.id,
            scope="FeatureFlag",
            activity="updated",
            detail=Detail(
                name=flag.key,
                changes=[
                    Change(type="FeatureFlag", action="changed", field="version", before=1, after=2),
                    Change(
                        type="FeatureFlag",
                        action="changed",
                        field="filters",
                        before=historical_filters,
                        after=current_filters,
                    ),
                ],
            ),
        )
        mock_get_flags.return_value = {
            "flags": {
                "format-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match", "condition_index": None},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        sent = mock_get_flags.call_args.kwargs["override_flags_definitions"]["format-flag"]
        self.assertEqual(sent["filters"], historical_filters)
        self.assertEqual("conditions_unavailable_reason" in response.json(), explains_conditions)

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @patch("products.feature_flags.backend.api.feature_flag.get_person_and_distinct_ids_for_identifier")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_with_person_id_uses_smallest_distinct_id(self, mock_get_person, mock_get_flags):
        """When the caller passes person_id (no distinct_id), bucketing must
        pick the lexicographically smallest distinct_id so two calls with the
        same person_id are deterministic — proto_person_to_model / the ORM
        don't guarantee a stable order. The response must NOT echo the chosen
        distinct_id back, otherwise feature_flag:read tokens could enumerate
        distinct_ids for any person UUID."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        person = create_person(team=self.team, distinct_ids=["zzz", "aaa", "mmm"])

        # Hand the resolver back distinct_ids in deliberately non-sorted order
        # to prove the sort happens in feature_flag.py, not upstream.
        mock_get_person.return_value = (person, ["zzz", "aaa", "mmm"])

        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"person_id": str(person.uuid)},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Bucketing still uses the resolved smallest distinct_id...
        self.assertEqual(mock_get_flags.call_args.kwargs["distinct_id"], "aaa")
        # ...but the response must NOT leak it back to the caller.
        self.assertIsNone(response.json()["evaluation_distinct_id"])

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_with_timestamp(self, mock_get_flags):
        """Historical evaluation must drive the Rust call with reconstructed
        person properties + override definitions, not the live flag's data."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={"groups": [{"properties": [{"key": "email", "type": "person", "value": "x"}]}]},
            bucketing_identifier="device_id",
            evaluation_runtime="server",
            ensure_experience_continuity=True,
        )

        create_person(team=self.team, distinct_ids=["test-user"])

        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        with patch(
            "products.feature_flags.backend.api.feature_flag.build_person_properties_at_time"
        ) as mock_build_props:
            mock_build_props.return_value = {"email": "historical@example.com"}

            # Use a recent timestamp that's after flag creation
            from datetime import datetime

            recent_timestamp = datetime.now(UTC).isoformat()

            response = self.client.post(
                f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
                {"distinct_id": "test-user", "timestamp": recent_timestamp},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_build_props.assert_called_once()

        # Build was given the requested timestamp and the resolved distinct_ids,
        # so the historical props lookup actually targeted the right window/person.
        _, build_kwargs = mock_build_props.call_args
        self.assertEqual(build_kwargs["distinct_ids"], ["test-user"])
        self.assertTrue(build_kwargs["include_set_once"])
        self.assertEqual(build_kwargs["timestamp"].isoformat(), recent_timestamp)

        # The whole point of the timestamp branch: the Rust call must use
        # the reconstructed person_properties, not the live person row, and
        # must include the historical override definition keyed by flag key.
        _, get_flags_kwargs = mock_get_flags.call_args
        self.assertTrue(get_flags_kwargs["only_use_override_person_properties"])
        self.assertEqual(get_flags_kwargs["person_properties"], {"email": "historical@example.com"})
        self.assertIn("test-flag", get_flags_kwargs["override_flags_definitions"])
        self.assertEqual(get_flags_kwargs["override_flags_definitions"]["test-flag"]["id"], flag.id)
        self.assertEqual(get_flags_kwargs["override_flags_definitions"]["test-flag"]["team_id"], self.team.pk)
        self.assertEqual(get_flags_kwargs["override_flags_definitions"]["test-flag"]["key"], "test-flag")
        self.assertEqual(
            get_flags_kwargs["override_flags_definitions"]["test-flag"]["bucketing_identifier"], "device_id"
        )
        self.assertEqual(get_flags_kwargs["override_flags_definitions"]["test-flag"]["evaluation_runtime"], "server")
        self.assertEqual(
            get_flags_kwargs["override_flags_definitions"]["test-flag"]["ensure_experience_continuity"], True
        )

        # Filtered person_properties in the response only carry keys referenced
        # by the (reconstructed) flag's conditions.
        self.assertEqual(response.json()["person_properties"], {"email": "historical@example.com"})

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_before_single_soft_delete_sends_undeleted_override(
        self, mock_get_flags, _mock_build_props
    ):
        """A timestamp before a single soft delete must ship the reconstructed
        definition with deleted=False in the override payload. The flags service
        excludes deleted flags from the team's flag list, so this payload is the
        only vehicle for the historical definition — a deleted=True (or dropped)
        override surfaces as result=False, reason=flag_not_found in the UI
        Testing tab and the MCP tool."""
        filters = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="historical-deleted-flag",
            filters=filters,
            created_by=self.user,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        # Soft delete through the API so the real activity-logging path runs.
        delete_response = self.client.patch(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/",
            {"deleted": True},
            format="json",
        )
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())
        flag.refresh_from_db()
        self.assertTrue(flag.deleted)

        mock_get_flags.return_value = {
            "flags": {
                "historical-deleted-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        sent = mock_get_flags.call_args.kwargs["override_flags_definitions"]["historical-deleted-flag"]
        self.assertIs(sent["deleted"], False, f"override payload must undelete the flag, got {sent!r}")
        self.assertEqual(sent["filters"], filters)
        self.assertEqual(sent["team_id"], self.team.pk)
        self.assertEqual(response.json()["result"], True)

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_before_bulk_delete_sends_undeleted_override(self, mock_get_flags, _mock_build_props):
        """Bulk delete of a non-v2 flag writes deleted=True via .update() without a
        version bump and logs activity="deleted" with empty changes. Reconstruction
        starts from the current (deleted) row and the walk-back never undoes the
        deletion, so without a correction the override payload ships deleted=True
        and the flags service skips the flag. The endpoint must force
        deleted=False: a successful reconstruction already proves the flag existed
        and was not deleted at the timestamp."""
        filters = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="bulk-deleted-flag",
            filters=filters,
            created_by=self.user,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        delete_response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/bulk_delete/",
            {"ids": [flag.id]},
            format="json",
        )
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())
        flag.refresh_from_db()
        self.assertTrue(flag.deleted)

        mock_get_flags.return_value = {
            "flags": {
                "bulk-deleted-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        sent = mock_get_flags.call_args.kwargs["override_flags_definitions"]["bulk-deleted-flag"]
        self.assertIs(sent["deleted"], False, f"override payload must undelete the flag, got {sent!r}")
        self.assertEqual(sent["filters"], filters)
        self.assertEqual(response.json()["result"], True)

        # A timestamp after the deletion must still refuse: with deleted=False
        # forced onto the override, this 400 is the only thing stopping a
        # deleted flag from evaluating as live.
        after_response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": now().isoformat()},
            format="json",
        )
        self.assertEqual(after_response.status_code, status.HTTP_400_BAD_REQUEST, after_response.json())
        self.assertIn("did not exist", after_response.json()["error"])
        self.assertEqual(mock_get_flags.call_count, 1)

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_with_timestamp_rejects_encrypted_payload_flags(self, mock_get_flags, mock_build_props):
        """The reconstructed override would carry the stored ciphertext for a flag the
        team's flag list deliberately excludes, so historical evaluation must refuse
        encrypted-payload flags the same way the versions endpoint does. The first
        gate fires before any ClickHouse or flags-service work."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="encrypted-flag",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": "ciphertext"},
            },
            has_encrypted_payloads=True,
            created_by=self.user,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("encrypted payloads", response.json()["error"])
        mock_build_props.assert_not_called()
        mock_get_flags.assert_not_called()

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_rejects_flag_encrypted_at_timestamp(self, mock_get_flags, _mock_build_props):
        """The second encrypted gate: a flag that is plaintext now but had
        encrypted payloads at the timestamp must still be refused, or the
        reconstruction would ship the activity log's stored ciphertext to the
        flags service and echo it back as the payload."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="downgraded-flag",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": "ciphertext"},
            },
            is_remote_configuration=True,
            has_encrypted_payloads=True,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        # Downgrade through the API so the change is activity-logged.
        downgrade = self.client.patch(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/",
            {
                "has_encrypted_payloads": False,
                "is_remote_configuration": False,
                "filters": {"groups": [{"properties": [], "rollout_percentage": 100}], "payloads": {}},
            },
            format="json",
        )
        self.assertEqual(downgrade.status_code, status.HTTP_200_OK, downgrade.json())

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("encrypted payloads", response.json()["error"])
        mock_get_flags.assert_not_called()

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_deleted_experiment_flag_uses_original_key(self, mock_get_flags, _mock_build_props):
        """Deleting a flag linked to an experiment renames its key to
        "<key>:deleted:<id>". Bucketing hashes the key, so the override must
        carry the original key or historical evaluation reports the wrong
        bucket (and on a multivariate split, the wrong variant)."""
        filters = {"groups": [{"properties": [], "rollout_percentage": 50}]}
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="exp-flag",
            filters=filters,
            created_by=self.user,
            version=1,
        )
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)
        create_person(team=self.team, distinct_ids=["test-user"])

        delete_response = self.client.patch(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/",
            {"deleted": True},
            format="json",
        )
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())
        flag.refresh_from_db()
        self.assertEqual(flag.key, f"exp-flag:deleted:{flag.id}")

        mock_get_flags.return_value = {
            "flags": {
                "exp-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        overrides = mock_get_flags.call_args.kwargs["override_flags_definitions"]
        self.assertEqual(list(overrides.keys()), ["exp-flag"])
        self.assertEqual(overrides["exp-flag"]["key"], "exp-flag")
        self.assertEqual(mock_get_flags.call_args.kwargs["flag_keys"], ["exp-flag"])
        self.assertEqual(response.json()["result"], True)

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_tombstoned_key_reclaimed_by_live_flag_refuses(self, mock_get_flags, _mock_build_props):
        """When a live flag has reclaimed a deleted flag's original key, the
        flags service would match the live flag by key and answer with its
        current state, which would read as a historical result. Refuse instead."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="reclaimed-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
            created_by=self.user,
            version=1,
        )
        create_experiment(team_id=self.team.id, feature_flag_id=flag.id, created_by_id=self.user.id, deleted=True)
        create_person(team=self.team, distinct_ids=["test-user"])

        delete_response = self.client.patch(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/",
            {"deleted": True},
            format="json",
        )
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())
        FeatureFlag.objects.create(team=self.team, key="reclaimed-flag", created_by=self.user, version=1)

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("original key", response.json()["error"])
        mock_get_flags.assert_not_called()

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_failed_flag_result_returns_evaluation_error(self, mock_get_flags, _mock_build_props):
        """A failed per-flag result (e.g. a cohort the service could not
        resolve) must surface as an evaluation error, not as the 502 that
        blames INTERNAL_REQUEST_TOKEN configuration."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="failing-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        mock_get_flags.return_value = {
            "flags": {
                "failing-flag": {
                    "enabled": False,
                    "failed": True,
                    "variant": None,
                    "reason": {"code": "dependency_not_found_cohort", "description": "Cohort dependency not found"},
                    "metadata": {},
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertIn("Cohort dependency not found", response.json()["error"])

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={})
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_transient_failure_returns_502(self, mock_get_flags, _mock_build_props):
        """A transient service failure (timeout, connection exhaustion) is not a
        property of the request, so it keeps a 5xx that retries and alerting
        can see, unlike the deterministic dependency 400 above."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="transient-failing-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            created_by=self.user,
            version=1,
        )
        create_person(team=self.team, distinct_ids=["test-user"])

        mock_get_flags.return_value = {
            "flags": {
                "transient-failing-flag": {
                    "enabled": False,
                    "failed": True,
                    "variant": None,
                    "reason": {"code": "group_mapping_retry", "description": "Failed to fetch group mapping"},
                    "metadata": {},
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": flag.created_at.isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY, response.json())
        self.assertIn("Failed to fetch group mapping", response.json()["error"])

    def test_test_evaluation_distinct_id_person_id_conflict(self):
        """Test validation error when both distinct_id and person_id are provided."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "person_id": "123"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Cannot provide both distinct_id and person_id", response.json()["detail"])

    def test_test_evaluation_person_id_not_found(self):
        """A person_id we can't resolve still 404s — there's no distinct_id to bucket on."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")

        missing_person_id = "00000000-0000-0000-0000-000000000000"
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"person_id": missing_person_id},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.json()["detail"], f"Person not found for person_id: {missing_person_id}")

    @patch("products.feature_flags.backend.api.feature_flag.get_person_and_distinct_ids_for_identifier")
    def test_test_evaluation_personhog_rpc_failure_returns_503(self, mock_get_person):
        # A personhog RPC outage must surface a distinct retryable 503, not the opaque 500 that
        # used to swallow it alongside genuine "person not found" and bad-input cases.
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        mock_get_person.side_effect = grpc.RpcError("personhog unavailable")

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.json()["error"], "Person lookup service temporarily unavailable. Please retry.")

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @patch("products.feature_flags.backend.api.feature_flag.get_person_and_distinct_ids_for_identifier")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_distinct_id_without_person(self, mock_get_person, mock_get_flags):
        """A synthetic distinct_id with no person (server-to-server / webhook automation,
        groups-only) must still evaluate instead of 404ing — bucketing on the given
        distinct_id with empty person properties."""
        flag = FeatureFlag.objects.create(team=self.team, key="org-flag")

        # No person resolves for this distinct_id.
        mock_get_person.return_value = (None, [])

        mock_get_flags.return_value = {
            "flags": {
                "org-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {"payload": None},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "webhook-synthetic-id", "groups": {"organization": "org_123"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["result"], True)
        # Bucketing uses the provided distinct_id and it is echoed back.
        self.assertEqual(mock_get_flags.call_args.kwargs["distinct_id"], "webhook-synthetic-id")
        self.assertEqual(mock_get_flags.call_args.kwargs["groups"], {"organization": "org_123"})
        self.assertEqual(data["evaluation_distinct_id"], "webhook-synthetic-id")
        # No person → empty person properties passed to the evaluation service.
        self.assertEqual(mock_get_flags.call_args.kwargs["person_properties"], {})

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="")
    def test_test_evaluation_missing_internal_token_error(self, mock_get_flags):
        """Test 500 when INTERNAL_REQUEST_TOKEN is not set."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(response.json()["error"], "Internal request token not configured")

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_historical_missing_conditions_502(self, mock_get_flags):
        """Test 502 when historical evaluation returns no conditions (misconfigured token)."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        # Mock service to return flag dict without 'conditions' key - indicates token issue
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    # Missing 'conditions' key indicates token misconfiguration
                }
            }
        }

        with patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time", return_value={}):
            # Use a recent timestamp that's after flag creation
            from datetime import datetime

            recent_timestamp = datetime.now(UTC).isoformat()

            response = self.client.post(
                f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
                {"distinct_id": "test-user", "timestamp": recent_timestamp},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.json()["error"], "Historical evaluation unavailable. Check service configuration.")

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_current_missing_conditions_200(self, mock_get_flags):
        """Test 200 when current evaluation returns no conditions (no 502 for current evaluation)."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        # Mock service to return flag dict without 'conditions' key
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    # Missing 'conditions' key - should not cause 502 for current evaluation
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            # No timestamp = current evaluation
            format="json",
        )

        # The key test: current evaluation should not return 502 even with missing conditions
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Verify the response is still valid
        self.assertIn("result", response.json())

    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time")
    def test_test_evaluation_build_properties_failure(self, mock_build_props):
        """Test 500 when build_person_properties_at_time raises exception."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        # Mock exception during property building
        mock_build_props.side_effect = Exception("Database error")

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user", "timestamp": "2023-01-01T00:00:00Z"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(response.json()["error"], "Failed to build person properties at specified timestamp.")

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_filters_person_properties(self, mock_get_flags):
        """Test that person_properties are filtered to only flag-referenced keys."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={"groups": [{"properties": [{"key": "email", "type": "person", "value": "test@example.com"}]}]},
        )
        create_person(
            team=self.team,
            distinct_ids=["test-user"],
            properties={"email": "test@example.com", "name": "Test User", "age": 30},
        )

        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match"},
                    "metadata": {},
                    "conditions": [
                        {
                            "index": 0,
                            "matched": True,
                            "explanation": "Condition matched",
                            "rollout_percentage": 100.0,
                            "rollout_excluded": False,
                            "variant": None,
                            "properties": [],
                        }
                    ],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # Should only include 'email' since that's referenced in the flag, not 'name' or 'age'
        self.assertEqual(data["person_properties"], {"email": "test@example.com"})

    @parameterized.expand(
        [
            ("restricted_member", False, False, 0),
            ("restricted_member_at_timestamp", False, True, 0),
            ("member_with_read_access", True, False, 0),
            ("group_restriction_on_other_group_type", False, False, 1),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.build_person_properties_at_time")
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_applies_property_access_control(
        self, _name, can_read, at_timestamp, restricted_group_type_index, mock_get_flags, mock_build_props
    ):
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        restricted_definitions = [
            PropertyDefinition.objects.create(
                team=self.team, name="email", property_type="String", type=PropertyDefinition.Type.PERSON
            ),
            PropertyDefinition.objects.create(
                team=self.team,
                name="industry",
                property_type="String",
                type=PropertyDefinition.Type.GROUP,
                group_type_index=restricted_group_type_index,
            ),
        ]
        for definition in restricted_definitions:
            create_property_access_control(
                team_id=self.team.pk,
                property_definition_id=definition.id,
                access_level=PropertyAccessLevel.NONE.value,
            )
            if can_read:
                create_property_access_control(
                    team_id=self.team.pk,
                    property_definition_id=definition.id,
                    access_level=PropertyAccessLevel.READ.value,
                    organization_member_id=self.organization_membership.id,
                )

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "email", "type": "person", "value": "test@example.com"},
                            {"key": "plan", "type": "person", "value": "pro"},
                            {"key": "industry", "type": "group", "group_type_index": 0, "value": "retail"},
                        ]
                    },
                    {
                        "aggregation_group_type_index": 0,
                        "properties": [{"key": "industry", "type": "group", "value": "retail"}],
                    },
                ]
            },
        )
        properties = {"email": "test@example.com", "plan": "pro"}
        conditions_values = [
            [*(("person", key, value) for key, value in properties.items()), ("group", "industry", "retail")],
            [("group", "industry", "retail")],
        ]
        create_person(team=self.team, distinct_ids=["test-user"], properties=properties)
        mock_build_props.return_value = properties
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {},
                    "conditions": [
                        {
                            "index": index,
                            "matched": index == 0,
                            "explanation": "Condition matched",
                            "rollout_percentage": 100.0,
                            "rollout_excluded": False,
                            "variant": None,
                            "properties": [
                                {
                                    "key": key,
                                    "operator": "exact",
                                    "value": value,
                                    "type": prop_type,
                                    "actual_value": value,
                                    "matched": True,
                                    "explanation": f"Property '{key}' matched",
                                }
                                for prop_type, key, value in condition_values
                            ],
                        }
                        for index, condition_values in enumerate(conditions_values)
                    ],
                }
            }
        }

        body: dict[str, Any] = {"distinct_id": "test-user", "groups": {"organization": "acme"}}
        if at_timestamp:
            body["timestamp"] = datetime.now(UTC).isoformat()
        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/", body, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(mock_get_flags.call_args.kwargs["person_properties"], properties)
        self.assertEqual((data["result"], data["reason"], data["condition_index"]), (True, "condition_match", 0))
        visible = properties if can_read else {"plan": "pro"}
        self.assertEqual(data["person_properties"], visible)
        group_visible = can_read or restricted_group_type_index != 0
        self.assertEqual(
            {prop["key"]: prop["actual_value"] for prop in data["conditions"][0]["properties"]},
            {
                "email": "test@example.com" if can_read else None,
                "plan": "pro",
                "industry": "retail" if group_visible else None,
            },
        )
        self.assertEqual(
            [prop["actual_value"] for prop in data["conditions"][1]["properties"]],
            ["retail" if group_visible else None],
        )

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_applies_nested_property_rule(self, mock_get_flags):
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        definition = PropertyDefinition.objects.create(
            team=self.team, name="profile.tax_id", property_type="String", type=PropertyDefinition.Type.PERSON
        )
        create_property_access_control(
            team_id=self.team.pk, property_definition_id=definition.id, access_level=PropertyAccessLevel.NONE.value
        )
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={
                "groups": [
                    {"properties": [{"key": "profile", "type": "person", "value": "x", "operator": "icontains"}]}
                ]
            },
        )
        create_person(
            team=self.team, distinct_ids=["test-user"], properties={"profile": {"tax_id": "T-1", "plan": "pro"}}
        )
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {},
                    "conditions": [
                        {
                            "index": 0,
                            "matched": True,
                            "explanation": "Condition matched",
                            "rollout_percentage": 100.0,
                            "rollout_excluded": False,
                            "variant": None,
                            "properties": [
                                {
                                    "key": "profile",
                                    "operator": "icontains",
                                    "value": "x",
                                    "type": "person",
                                    "actual_value": {"tax_id": "T-1", "plan": "pro"},
                                    "matched": True,
                                    "explanation": "Property 'profile' matched",
                                }
                            ],
                        }
                    ],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["person_properties"], {"profile": {"plan": "pro"}})
        self.assertIsNone(data["conditions"][0]["properties"][0]["actual_value"])

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_filters_feature_enrollment_property(self, mock_get_flags):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="enroll-flag",
            filters={"feature_enrollment": True, "groups": [{"properties": []}]},
        )
        enrollment_key = f"$feature_enrollment/{flag.key}"
        create_person(
            team=self.team,
            distinct_ids=["test-user"],
            properties={enrollment_key: True, "email": "x@y.com"},
        )

        mock_get_flags.return_value = {
            "flags": {
                "enroll-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "super_condition_value"},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        # enrollment key is kept; unrelated 'email' is filtered out
        self.assertEqual(data["person_properties"], {enrollment_key: True})

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_unexpected_response_type(self, mock_get_flags):
        """Test 502 when flag service returns unexpected response format."""
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        # Mock unexpected response format (not a dict)
        mock_get_flags.return_value = {"flags": {"test-flag": "unexpected_string"}}

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.json()["error"], "Unexpected response format from flag evaluation service")

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_accepts_blank_variant_and_valueless_property(self, mock_get_flags):
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {"payload": None},
                    "conditions": [
                        {
                            "index": 0,
                            "matched": True,
                            "explanation": "Condition matched",
                            "rollout_percentage": 100.0,
                            "rollout_excluded": False,
                            "variant": "",
                            "properties": [
                                {
                                    "key": "email",
                                    "operator": "is_set",
                                    "value": None,
                                    "type": "person",
                                    "actual_value": None,
                                    "matched": True,
                                    "explanation": "email is set",
                                }
                            ],
                        }
                    ],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        condition = response.json()["conditions"][0]
        self.assertEqual(condition["variant"], "")
        self.assertIsNone(condition["properties"][0]["value"])

    @patch("products.feature_flags.backend.api.feature_flag.capture_exception")
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_invalid_condition_shape_returns_502(self, mock_get_flags, mock_capture_exception):
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                    "metadata": {"payload": None},
                    "conditions": [{"index": 0, "explanation": "Condition matched", "properties": []}],
                }
            }
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertEqual(response.json()["error"], "Unexpected response format from flag evaluation service")
        mock_capture_exception.assert_called_once()

    @parameterized.expand(
        [
            (
                "connection_error",
                requests.exceptions.ConnectionError("Connection reset by peer"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Flag evaluation service temporarily unavailable. Please retry.",
                False,
            ),
            (
                "timeout",
                requests.exceptions.Timeout("Read timed out"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Flag evaluation service temporarily unavailable. Please retry.",
                False,
            ),
            (
                "service_unavailable",
                requests.exceptions.HTTPError(response=MagicMock(status_code=503)),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Flag evaluation service temporarily unavailable. Please retry.",
                False,
            ),
            (
                "service_bad_request",
                requests.exceptions.HTTPError(response=MagicMock(status_code=400)),
                status.HTTP_502_BAD_GATEWAY,
                "Flag evaluation service returned HTTP 400. Please retry.",
                True,
            ),
            (
                "service_server_error",
                requests.exceptions.HTTPError(response=MagicMock(status_code=500)),
                status.HTTP_502_BAD_GATEWAY,
                "Flag evaluation service returned HTTP 500. Please retry.",
                True,
            ),
            (
                "malformed_json",
                requests.exceptions.JSONDecodeError("Expecting value", "", 0),
                status.HTTP_502_BAD_GATEWAY,
                "Unexpected response format from flag evaluation service",
                True,
            ),
            (
                "chunked_encoding_error",
                requests.exceptions.ChunkedEncodingError("Connection broken: incomplete read"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Flag evaluation service temporarily unavailable. Please retry.",
                True,
            ),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.capture_exception")
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_flags_service_failure(
        self, _name, failure, expected_status, expected_error, expected_captured, mock_get_flags, mock_capture_exception
    ):
        mock_get_flags.side_effect = failure
        flag = FeatureFlag.objects.create(team=self.team, key="test-flag")
        create_person(team=self.team, distinct_ids=["test-user"])

        response = self.client.post(
            f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
            {"distinct_id": "test-user"},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.json()["error"], expected_error)
        self.assertEqual(mock_capture_exception.called, expected_captured)

    def test_test_evaluation_missing_distinct_id(self):
        """Test validation error when distinct_id is missing."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            name="Test Flag",
            key="test-flag",
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/test_evaluation/",
            data={"flag_key": "test-flag"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)

    @parameterized.expand(
        [
            ("invalid_timestamp", {"timestamp": "invalid"}, "timestamp"),
            ("groups_as_string", {"groups": '{"company": "acme"}'}, "groups"),
            ("groups_as_list", {"groups": ["acme"]}, "groups"),
        ]
    )
    def test_test_evaluation_invalid_input(self, _name, payload, expected_attr):
        flag = FeatureFlag.objects.create(
            team=self.team,
            name="Test Flag",
            key="test-flag",
            created_by=self.user,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/test_evaluation/",
            data={"distinct_id": "user123", **payload},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], expected_attr)

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_build_properties_value_error_no_leak(self, mock_get_flags):
        """Test that ValueError from build_person_properties_at_time doesn't leak sensitive information."""
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            filters={"groups": [{"properties": [{"key": "email", "type": "person", "value": "x"}]}]},
            bucketing_identifier="device_id",
            evaluation_runtime="server",
            ensure_experience_continuity=True,
        )

        create_person(team=self.team, distinct_ids=["test-user"])

        with patch(
            "products.feature_flags.backend.api.feature_flag.build_person_properties_at_time"
        ) as mock_build_props:
            # Mock build_person_properties_at_time to raise ValueError with sensitive information
            mock_build_props.side_effect = ValueError("naive datetime: /secret/path/user123")

            # Use a recent timestamp that's after flag creation
            recent_timestamp = datetime.now(UTC).isoformat()

            response = self.client.post(
                f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
                {"distinct_id": "test-user", "timestamp": recent_timestamp},
                format="json",
            )

        # Should return 400 with generic message
        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["error"], "Invalid timestamp format.")

        # Ensure the sensitive information doesn't leak into the response
        response_content = response.content.decode()
        self.assertNotIn("secret", response_content.lower())
        self.assertNotIn("/secret/path/user123", response_content)
        self.assertNotIn("naive datetime", response_content)

        # Verify the mock was called
        mock_build_props.assert_called_once()

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    @override_settings(INTERNAL_REQUEST_TOKEN="test-token")
    def test_test_evaluation_reconstruct_flag_value_error_no_leak(self, mock_get_flags):
        """Test that ValueError from reconstruct_flag_at_timestamp doesn't leak sensitive information."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            name="Test Flag",
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        create_person(team=self.team, distinct_ids=["test-user"])
        mock_get_flags.return_value = {
            "flags": {
                "test-flag": {
                    "enabled": False,
                    "variant": None,
                    "reason": {"code": "no_condition_match"},
                    "metadata": {},
                    "conditions": [],
                }
            }
        }

        with patch("products.feature_flags.backend.api.feature_flag.reconstruct_flag_at_timestamp") as mock_reconstruct:
            # Mock reconstruct_flag_at_timestamp to raise ValueError with sensitive information
            mock_reconstruct.side_effect = ValueError("timestamp must be timezone-aware: /secret/config/token")

            # Use a recent timestamp that's after flag creation
            recent_timestamp = datetime.now(UTC).isoformat()

            response = self.client.post(
                f"/api/projects/{self.team.pk}/feature_flags/{flag.id}/test_evaluation/",
                {"distinct_id": "test-user", "timestamp": recent_timestamp},
                format="json",
            )

        # Should return 400 with generic message
        self.assertEqual(response.status_code, 400)
        response_data = response.json()
        self.assertEqual(response_data["error"], "Invalid timestamp.")

        # Ensure the sensitive information doesn't leak into the response
        response_content = response.content.decode()
        self.assertNotIn("secret", response_content.lower())
        self.assertNotIn("/secret/config/token", response_content)
        self.assertNotIn("timezone-aware", response_content)

        # Verify the mock was called
        mock_reconstruct.assert_called_once()


class TestFeatureFlagEvaluationReasons(APIBaseTest, ClickhouseTestMixin):
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_passes_runtime_all(self, mock_get_flags):
        """The Person → Feature flags tab must bypass Rust's header-based
        runtime detection — otherwise flags whose evaluation_runtime is
        "client" or "server" disappear from the tab."""
        mock_get_flags.return_value = {"flags": {}}

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_get_flags.call_args.kwargs["evaluation_runtime"], "all")

    @parameterized.expand(
        [
            ("all",),
            ("client",),
            ("server",),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_surfaces_flag_for_runtime(self, runtime, mock_get_flags):
        """Each stored runtime must round-trip through evaluation_reasons with
        its evaluation.reason intact — this is the shape
        relatedFeatureFlagsLogic.ts depends on."""
        flag = FeatureFlag.objects.create(team=self.team, key=f"flag-{runtime}", evaluation_runtime=runtime)
        mock_get_flags.return_value = {
            "flags": {
                flag.key: {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                },
            }
        }

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertIn(flag.key, data)
        self.assertEqual(data[flag.key]["evaluation"]["reason"], "condition_match")

    @parameterized.expand(
        [
            ("repeated_params", {"flag_keys": ["wanted-active", "wanted-disabled"]}),
            ("mcp_json_array_string", {"flag_keys": '["wanted-active", "wanted-disabled"]'}),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_scopes_to_flag_keys(self, _name, query_flag_keys, mock_get_flags):
        # flag_keys must be forwarded to the flags service and also scope the disabled-flag
        # rows appended afterwards, otherwise the response still lists every flag in the project.
        # MCP clients JSON-stringify array query params into a single value, so that encoding
        # must scope the response exactly like repeated query params do.
        FeatureFlag.objects.create(team=self.team, key="wanted-active")
        FeatureFlag.objects.create(team=self.team, key="wanted-disabled", active=False)
        FeatureFlag.objects.create(team=self.team, key="other-disabled", active=False)
        mock_get_flags.return_value = {
            "flags": {
                "wanted-active": {
                    "enabled": True,
                    "variant": None,
                    "reason": {"code": "condition_match", "condition_index": 0},
                },
            }
        }

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1", **query_flag_keys},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_get_flags.call_args.kwargs["flag_keys"], ["wanted-active", "wanted-disabled"])
        data = response.json()
        self.assertIn("wanted-active", data)
        self.assertIn("wanted-disabled", data)
        self.assertNotIn("other-disabled", data)

    @parameterized.expand(
        [
            ("connection_error", requests.exceptions.ConnectionError("connection refused")),
            ("timeout", requests.exceptions.Timeout("timed out")),
            # Not in the retryable tuple, but still a requests failure rather than an
            # actual HTTP response — must fall into the catch-all 503, not an unhandled 500.
            ("ssl_error", requests.exceptions.SSLError("certificate verify failed")),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_returns_503_when_flags_service_unreachable(self, _name, exception, mock_get_flags):
        # A flags-service connection failure must surface as a clean 503 the person-profile
        # tab can react to, not an unhandled 500 that renders as an empty (looks like "no flags") table.
        mock_get_flags.side_effect = exception

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1"},
        )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertIn("error", response.json())

    @parameterized.expand(
        [
            ("http_error", requests.exceptions.HTTPError("500 Server Error", response=MagicMock(status_code=500))),
            ("malformed_json", requests.exceptions.JSONDecodeError("Expecting value", "", 0)),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_returns_502_for_non_retryable_failures(self, _name, exception, mock_get_flags):
        # A real HTTP error or an unparseable body from the flags service is not a transient
        # connection blip: it must not be folded into the same 503 used for those, and a
        # malformed response must not fall through to an unhandled 500 either.
        mock_get_flags.side_effect = exception

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1"},
        )

        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn("error", response.json())

    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_evaluation_reasons_omits_flags_the_user_cannot_access(self, mock_get_flags):
        enable_access_control(self.organization, role_based=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="open")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="open-off", active=False)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="gone-off", active=False, deleted=True)
        for key, active in (("denied", True), ("denied-off", False)):
            flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key=key, active=active)
            AccessControl.objects.create(
                resource="feature_flag", resource_id=flag.id, team=self.team, access_level="none"
            )
        mock_get_flags.return_value = {"flags": {key: {"enabled": True} for key in ("open", "denied")}}

        self.client.force_login(self._create_user("caller@posthog.com", level=OrganizationMembership.Level.MEMBER))
        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/evaluation_reasons/",
            {"distinct_id": "user-1"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(set(response.json()), {"open", "open-off"})


class TestFeatureFlagMyFlags(APIBaseTest, ClickhouseTestMixin):
    @parameterized.expand(
        [
            ("repeated_params", {"flag_keys": ["wanted"]}),
            ("mcp_json_array_string", {"flag_keys": '["wanted"]'}),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_my_flags_scopes_to_flag_keys(self, _name, query_flag_keys, mock_get_flags):
        # flag_keys must scope both the flag definitions returned and the flags service call,
        # otherwise the response lists every flag in the project. MCP clients JSON-stringify
        # array query params into a single value, so that encoding must scope the same way.
        FeatureFlag.objects.create(team=self.team, key="wanted")
        FeatureFlag.objects.create(team=self.team, key="other")
        mock_get_flags.return_value = {"flags": {"wanted": {"enabled": True, "variant": None}}}

        response = self.client.get(
            f"/api/projects/{self.team.pk}/feature_flags/my_flags/",
            query_flag_keys,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_get_flags.call_args.kwargs["flag_keys"], ["wanted"])
        # Must request all runtimes, otherwise the flags service reads the internal
        # python-requests User-Agent as a server runtime and drops client-only flags,
        # reporting a client-only flag that is on as false.
        self.assertEqual(mock_get_flags.call_args.kwargs["evaluation_runtime"], "all")
        returned_keys = {item["feature_flag"]["key"] for item in response.json()}
        self.assertEqual(returned_keys, {"wanted"})

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, {"open"}),
            ("creator", OrganizationMembership.Level.MEMBER, True, {"open", "denied"}),
            ("org_admin", OrganizationMembership.Level.ADMIN, False, {"open", "denied"}),
        ]
    )
    @patch("products.feature_flags.backend.api.feature_flag.get_flags_from_service")
    def test_my_flags_returns_only_flags_the_list_shows(self, _name, level, is_creator, expected_keys, mock_get):
        enable_access_control(self.organization, role_based=True)
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="open")
        denied = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="denied")
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="soft-deleted", deleted=True)
        other_project = Team.objects.create(organization=self.organization, name="Other project")
        FeatureFlag.objects.create(team=other_project, created_by=self.user, key="other-project")
        AccessControl.objects.create(
            resource="feature_flag", resource_id=denied.id, team=self.team, access_level="none"
        )
        mock_get.return_value = {
            "flags": {key: {"enabled": True} for key in ("open", "denied", "soft-deleted", "other-project")}
        }

        user = self.user if is_creator else self._create_user("caller@posthog.com", level=level)
        self.client.force_login(user)
        response = self.client.get(f"/api/projects/{self.team.pk}/feature_flags/my_flags/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({item["feature_flag"]["key"] for item in response.json()}, expected_keys)


class TestFeatureFlagFiltersMetrics(APIBaseTest):
    def _write_count(self, operation: str, outcome: str) -> float:
        return FLAG_FILTERS_WRITE_COUNTER.labels(operation=operation, outcome=outcome, source="ui")._value.get()

    def test_write_outcomes_and_violations_are_counted(self) -> None:
        accepted_before = self._write_count("create", "accepted")
        rejected_before = self._write_count("create", "rejected")
        violation_before = FLAG_FILTERS_VIOLATION_COUNTER.labels(
            stage="merged_structural",
            rule="structural.groups[].rollout_percentage.max_value",
            operation="create",
            source="ui",
        )._value.get()

        ok = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "metrics-ok", "filters": {"groups": [{"properties": [], "rollout_percentage": 50}]}},
            format="json",
        )
        self.assertEqual(ok.status_code, status.HTTP_201_CREATED)

        bad = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "metrics-bad", "filters": {"groups": [{"properties": [], "rollout_percentage": 150}]}},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(self._write_count("create", "accepted"), accepted_before + 1)
        self.assertEqual(self._write_count("create", "rejected"), rejected_before + 1)
        self.assertEqual(
            FLAG_FILTERS_VIOLATION_COUNTER.labels(
                stage="merged_structural",
                rule="structural.groups[].rollout_percentage.max_value",
                operation="create",
                source="ui",
            )._value.get(),
            violation_before + 1,
        )

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_bypassed_write_is_not_also_counted_as_accepted(self) -> None:
        accepted_before = self._write_count("create", "accepted")
        bypassed_before = self._write_count("create", "bypassed")

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "metrics-bypassed",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {"variants": [{"key": "x" * 401, "rollout_percentage": 100}]},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(self._write_count("create", "bypassed"), bypassed_before + 1)
        self.assertEqual(self._write_count("create", "accepted"), accepted_before)

    @parameterized.expand(
        [
            ("no request at all", None, "internal"),
            ("facade system write", ServiceRequest(None, is_system=True), "internal"),
            ("facade write for a user", ServiceRequest(object()), "other"),
        ]
    )
    def test_write_source_of_non_http_callers(self, _name: str, request: object, expected: str) -> None:
        self.assertEqual(_flag_write_source(request), expected)

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_violations_are_attributed_to_the_caller_that_made_them(self) -> None:
        rule = "cross_field.variant_rollout_sum_not_100"
        ui_before = self._violation_count("cross_field", rule, "create", "ui")
        api_before = self._violation_count("cross_field", rule, "create", "api")
        filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {
                "variants": [{"key": "a", "rollout_percentage": 30}, {"key": "b", "rollout_percentage": 30}]
            },
        }

        session_write = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", {"key": "from-ui", "filters": filters}, format="json"
        )
        self.assertEqual(session_write.status_code, status.HTTP_201_CREATED, session_write.json())

        auth_token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="metrics-source", user=self.user, scopes=["*"], secure_value=hash_key_value(auth_token)
        )
        self.client.logout()
        api_write = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {"key": "from-api", "filters": filters},
            format="json",
            headers={"authorization": f"Bearer {auth_token}"},
        )
        self.assertEqual(api_write.status_code, status.HTTP_201_CREATED, api_write.json())

        self.assertEqual(self._violation_count("cross_field", rule, "create", "ui"), ui_before + 1)
        self.assertEqual(self._violation_count("cross_field", rule, "create", "api"), api_before + 1)

    def _violation_count(self, stage: str, rule: str, operation: str, source: str = "ui") -> float:
        return FLAG_FILTERS_VIOLATION_COUNTER.labels(
            stage=stage, rule=rule, operation=operation, source=source
        )._value.get()

    def _create_flag_via_orm(self, key: str, filters: dict) -> FeatureFlag:
        return FeatureFlag.objects.create(team=self.team, created_by=self.user, key=key, name=key, filters=filters)

    def test_update_writes_are_counted_under_their_own_operation(self) -> None:
        # update() increments through a different call site than create(); without this the
        # operation="update" series could stop reporting and CI would stay green.
        flag = self._create_flag_via_orm("metrics-update", {"groups": [{"properties": [], "rollout_percentage": 10}]})
        accepted_before = self._write_count("update", "accepted")
        rejected_before = self._write_count("update", "rejected")

        ok = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": [{"properties": [], "rollout_percentage": 20}]}},
            format="json",
        )
        self.assertEqual(ok.status_code, status.HTTP_200_OK)

        bad = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"filters": {"groups": [{"properties": [], "rollout_percentage": 150}]}},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(self._write_count("update", "accepted"), accepted_before + 1)
        self.assertEqual(self._write_count("update", "rejected"), rejected_before + 1)

    def test_preexisting_rejections_are_counted_apart_from_enforcement(self) -> None:
        # A missing cohort rejected long before this rollout, so counting it as `rejected`
        # would leave that series unreadable as "what enforcement rejects".
        rejected_before = self._write_count("create", "rejected")
        preexisting_before = self._write_count("create", "rejected_preexisting")

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "metrics-missing-cohort",
                "filters": {
                    "groups": [
                        {"properties": [{"key": "id", "type": "cohort", "value": 9999999}], "rollout_percentage": 100}
                    ]
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._write_count("create", "rejected_preexisting"), preexisting_before + 1)
        self.assertEqual(self._write_count("create", "rejected"), rejected_before)

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_cross_field_bypass_is_logged_counted_and_persisted(self) -> None:
        # The branch production runs while the switch is off: structurally valid input with a
        # cross-field violation. It marks the write bypassed, counts the rule, and saves anyway.
        bypassed_before = self._write_count("create", "bypassed")
        rule_before = self._violation_count("cross_field", "cross_field.variant_rollout_sum_not_100", "create")

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "metrics-cross-field-bypass",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {"variants": [{"key": "control", "rollout_percentage": 40}]},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(self._write_count("create", "bypassed"), bypassed_before + 1)
        self.assertEqual(
            self._violation_count("cross_field", "cross_field.variant_rollout_sum_not_100", "create"),
            rule_before + 1,
        )

    @override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=set())
    def test_structural_failure_records_cross_field_as_not_evaluated(self) -> None:
        # Cross-field checks need structurally valid input, so they never run for these writes.
        # The dashboard has to see that, or a bare zero reads as "nothing left to fix".
        not_evaluated_before = self._violation_count("cross_field", "not_evaluated", "create")

        # An overlong variant key fails the structural tier but not the serde guard, which rejects
        # regardless of the switch. A guard-rejected shape would never reach this branch.
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/",
            {
                "key": "metrics-not-evaluated",
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {"variants": [{"key": "x" * 401, "rollout_percentage": 100}]},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(self._violation_count("cross_field", "not_evaluated", "create"), not_evaluated_before + 1)


class TestFeatureFlagReplayLinkFollowsRename(APIBaseTest):
    def _rename(self, flag: FeatureFlag, new_key: str) -> Response:
        # The relink runs on transaction commit, which a TestCase never reaches on its own.
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"key": new_key})

    def test_rename_outside_the_api_still_rewrites_the_stored_key(self) -> None:
        # A rename from the Django admin or a shell never reaches FeatureFlagSerializer, so the
        # relink hangs off the model signal instead.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        set_linked_flag(self.team, {"id": flag.id, "key": "replay-gate"})

        flag.key = "replay-gate-v2"
        with self.captureOnCommitCallbacks(execute=True):
            flag.save()

        self.team.refresh_from_db()
        assert self.team.session_recording_linked_flag == {"id": flag.id, "key": "replay-gate-v2"}

    @parameterized.expand([("same_project", True, "replay-gate-v2"), ("other_project", False, "replay-gate")])
    def test_rename_rewrites_stored_key_only_within_the_project(
        self, _name: str, same_project: bool, expected_key: str
    ) -> None:
        # A sibling team can gate recording on a flag owned by another team in its project, so the
        # lookup is project-scoped; a team in a different project holding the same id must not move.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        linking_team = Team.objects.create(
            organization=self.organization, **({"project": self.team.project} if same_project else {})
        )
        set_linked_flag(linking_team, {"id": flag.id, "key": "replay-gate"})

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        linking_team.refresh_from_db()
        assert linking_team.session_recording_linked_flag == {"id": flag.id, "key": expected_key}

    def test_rename_rewrites_stored_key_for_the_flags_own_team_and_keeps_the_variant(self) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        set_linked_flag(self.team, {"id": flag.id, "key": "replay-gate", "variant": "control"})

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        self.team.refresh_from_db()
        assert self.team.session_recording_linked_flag == {
            "id": flag.id,
            "key": "replay-gate-v2",
            "variant": "control",
        }

    @patch("posthog.models.remote_config._update_team_remote_config")
    def test_rename_refreshes_remote_config_for_a_relinked_sibling_team(self, mock_refresh: MagicMock) -> None:
        # The flag's own team is refreshed by the FeatureFlag post_save receiver, but a sibling
        # team that gates recording on the same flag only gets a fresh SDK payload if we save it.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        set_linked_flag(sibling_team, {"id": flag.id, "key": "replay-gate"})

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert sibling_team.id in {call.args[0] for call in mock_refresh.call_args_list}

    @parameterized.expand(
        [("stored_key_already_matches",), ("links_a_different_flag",), ("trigger_group_key_already_matches",)]
    )
    @patch("posthog.models.remote_config._update_team_remote_config")
    def test_rename_does_not_save_teams_it_has_nothing_to_change(self, scope: str, mock_refresh: MagicMock) -> None:
        # Every team save enqueues a RemoteConfig sync, so a rewrite that changes nothing costs a
        # write and a Celery task for no benefit.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        if scope == "stored_key_already_matches":
            set_linked_flag(sibling_team, {"id": flag.id, "key": "replay-gate-v2"})
        elif scope == "trigger_group_key_already_matches":
            # The stored id still selects this team, so the rewrite has to decide there is
            # nothing to move rather than rely on the team never being picked up.
            set_trigger_groups(sibling_team, {"flag": {"id": flag.id, "key": "replay-gate-v2"}})
        else:
            other_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="other-gate")
            set_linked_flag(sibling_team, {"id": other_flag.id, "key": "other-gate"})
        linked_flag_before = sibling_team.session_recording_linked_flag
        trigger_groups_before = sibling_team.session_recording_trigger_groups

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        sibling_team.refresh_from_db()
        assert sibling_team.session_recording_linked_flag == linked_flag_before
        assert sibling_team.session_recording_trigger_groups == trigger_groups_before
        assert sibling_team.id not in {call.args[0] for call in mock_refresh.call_args_list}

    def test_rename_still_relinks_teams_while_the_activity_signal_is_muted(self) -> None:
        # mute_selected_signals is for mass-deletion scenarios where firing the activity-log
        # signal thousands of times would be wasteful, but it silences every @mutable_receiver
        # indiscriminately. Muting the audit log must not also stop teams recording sessions.
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        set_linked_flag(self.team, {"id": flag.id, "key": "replay-gate"})

        with self.captureOnCommitCallbacks(execute=True):
            with mute_selected_signals():
                flag.key = "replay-gate-v2"
                flag.save()

        self.team.refresh_from_db()
        assert self.team.session_recording_linked_flag == {"id": flag.id, "key": "replay-gate-v2"}

    @parameterized.expand(
        [
            ("create_linked_flag", "create", "linked_flag"),
            ("rename_linked_flag", "rename", "linked_flag"),
            ("create_trigger_group", "create", "trigger_group"),
            ("rename_trigger_group", "rename", "trigger_group"),
        ]
    )
    def test_freeing_a_tombstoned_key_relinks_teams_to_the_tombstone(
        self, _name: str, mode: str, gated_by: str
    ) -> None:
        # Nothing here blocks the hard delete, which is what makes this the interesting case:
        # a hard delete fires no save, so a team gating replay on this tombstone would be left
        # on the key the new flag is about to claim. _free_key_held_by_soft_deleted_flags keeps
        # the row and renames it instead, and the relink follows it to the tombstone. The rename
        # path frees the key inside the update transaction, where the tombstone and the claiming
        # flag each schedule their own relink, so it needs its own coverage.
        old_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate", deleted=True)
        if gated_by == "linked_flag":
            set_linked_flag(self.team, {"id": old_flag.id, "key": "replay-gate"})
        else:
            set_trigger_groups(self.team, {"flag": "replay-gate"})

        with self.captureOnCommitCallbacks(execute=True):
            if mode == "create":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/",
                    {"name": "New gate", "key": "replay-gate"},
                )
            else:
                claiming_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate-tmp")
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/feature_flags/{claiming_flag.id}/",
                    {"key": "replay-gate"},
                )

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        old_flag.refresh_from_db()
        assert old_flag.key == f"replay-gate:deleted:{old_flag.id}"
        self.team.refresh_from_db()
        if gated_by == "linked_flag":
            assert self.team.session_recording_linked_flag == {"id": old_flag.id, "key": old_flag.key}
        else:
            assert self.team.session_recording_trigger_groups["groups"][0]["conditions"]["flag"] == old_flag.key

    @parameterized.expand(
        [
            ("string_form", lambda flag: "replay-gate", lambda flag: "replay-gate-v2"),
            (
                "object_form",
                lambda flag: {"id": flag.id, "key": "replay-gate", "variant": "control"},
                lambda flag: {"id": flag.id, "key": "replay-gate-v2", "variant": "control"},
            ),
            # The stored id names the flag whatever key the reference still holds, so the rename
            # brings a reference that has drifted off the key up to date too.
            (
                "object_form_with_a_stale_key",
                lambda flag: {"id": flag.id, "key": "long-gone"},
                lambda flag: {"id": flag.id, "key": "replay-gate-v2"},
            ),
        ]
    )
    def test_rename_rewrites_a_trigger_group_reference_in_its_stored_shape(
        self, _name: str, build_stored: Any, build_expected: Any
    ) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        set_trigger_groups(self.team, {"flag": build_stored(flag)})

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        self.team.refresh_from_db()
        assert self.team.session_recording_trigger_groups["groups"][0]["conditions"]["flag"] == build_expected(flag)

    def test_rename_rewrites_only_the_group_that_names_the_flag(self) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        set_trigger_groups(
            self.team,
            {"events": ["$pageview"]},
            {"flag": "another-gate"},
            {"flag": "replay-gate", "minDurationMs": 5000},
        )
        groups_before = self.team.session_recording_trigger_groups["groups"]

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        self.team.refresh_from_db()
        assert self.team.session_recording_trigger_groups["groups"] == [
            groups_before[0],
            groups_before[1],
            {**groups_before[2], "conditions": {**groups_before[2]["conditions"], "flag": "replay-gate-v2"}},
        ]

    def test_rename_leaves_a_linked_flag_naming_a_different_flag_alone(self) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        other_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="other-gate")
        set_linked_flag(self.team, {"id": other_flag.id, "key": "other-gate"})
        set_trigger_groups(self.team, {"flag": "replay-gate"})

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        self.team.refresh_from_db()
        assert self.team.session_recording_linked_flag == {"id": other_flag.id, "key": "other-gate"}
        assert self.team.session_recording_trigger_groups["groups"][0]["conditions"]["flag"] == "replay-gate-v2"

    @patch("posthog.models.remote_config._update_team_remote_config")
    def test_rename_saves_a_team_holding_both_kinds_of_reference_once(self, mock_refresh: MagicMock) -> None:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="replay-gate")
        sibling_team = Team.objects.create(organization=self.organization, project=self.team.project)
        sibling_team.session_recording_linked_flag = {"id": flag.id, "key": "replay-gate"}
        sibling_team.session_recording_trigger_groups = trigger_groups({"flag": "replay-gate"})
        # Drained here so the setup's own rebuild doesn't land inside the rename's capture block.
        with self.captureOnCommitCallbacks(execute=True):
            sibling_team.save()
        mock_refresh.reset_mock()

        response = self._rename(flag, "replay-gate-v2")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [call.args[0] for call in mock_refresh.call_args_list].count(sibling_team.id) == 1
        sibling_team.refresh_from_db()
        assert sibling_team.session_recording_linked_flag == {"id": flag.id, "key": "replay-gate-v2"}
        assert sibling_team.session_recording_trigger_groups["groups"][0]["conditions"]["flag"] == "replay-gate-v2"


class TestFeatureFlagServerOwnedTimestamps(APIBaseTest):
    """`created_at` and `last_called_at` back staleness detection, so only the server writes them.
    The flag editor echoes the whole loaded flag back on save, which would otherwise let a client
    overwrite its own usage telemetry."""

    @parameterized.expand(["created_at", "last_called_at"])
    def test_timestamp_is_ignored_on_update(self, field: str):
        original = now() - timedelta(days=30)
        flag = FeatureFlag.objects.create(team=self.team, key="server-owned", created_by=self.user, **{field: original})

        response = self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/",
            {"name": "renamed", field: (now() - timedelta(days=1)).isoformat()},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        flag.refresh_from_db()
        assert getattr(flag, field) == original


FULL = {"groups": [{"properties": [], "rollout_percentage": 100}]}


def _shape(rollout: float) -> dict[str, Any]:
    return {
        "active": True,
        "holdout": False,
        "enrollment": False,
        "multivariate": False,
        "early_exit": False,
        "evaluation_runtime": "all",
        "conditions": [{"rollout": rollout, "has_properties": False, "aggregation": None}],
        "variants": [],
    }


class TestFeatureFlagLaunchCheck(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.sent: list[dict[str, Any]] = []
        client = posthoganalytics.Client("phc_launch_check_test", send=False, before_send=self._record)
        recorder = patch("posthog.event_usage.posthoganalytics.capture", side_effect=client.capture)
        recorder.start()
        self.addCleanup(recorder.stop)

    def _record(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["event"] == "feature flag targeting changed":
            self.sent.append(message)
        return message

    def _flag(self, filters: dict[str, Any]) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team, key="launch-check", name="Launch check", created_by=self.user, filters=filters
        )

    def _patch(self, flag: FeatureFlag, body: dict[str, Any], **kwargs: Any) -> Response:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", body, format="json", **kwargs
            )

    def _own_properties(self) -> list[dict[str, Any]]:
        return [
            {key: value for key, value in event["properties"].items() if not key.startswith("$")} for event in self.sent
        ]

    def test_targeting_change_sends_both_descriptions_to_the_team(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})

        response = self._patch(flag, {"filters": FULL})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [event["distinct_id"] for event in self.sent] == [str(self.team.uuid)]
        assert self.sent[0]["properties"]["$groups"] == {
            "instance": ANY,
            "organization": str(self.team.organization_id),
            "project": str(self.team.uuid),
        }
        assert self._own_properties() == [
            {"before": _shape(50.0), "after": _shape(100.0), "source": "web", "was_impersonated": False}
        ]

    def test_launch_event_carries_nothing_from_the_request_context(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})

        with posthoganalytics.new_context(fresh=True, capture_exceptions=False):
            posthoganalytics.tag("email", "user@example.com")
            posthoganalytics.tag("$current_url", "https://example.com/feature_flags")
            posthoganalytics.set_context_session("session-from-the-request")
            response = self._patch(flag, {"filters": FULL})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [sorted(properties) for properties in self._own_properties()] == [
            ["after", "before", "source", "was_impersonated"]
        ]
        assert {"$current_url", "$session_id"} & set(self.sent[0]["properties"]) == set()

    def test_save_with_token_minted_during_impersonation_is_marked_impersonated(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})
        application = OAuthApplication.objects.create(
            name="Launch check app",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_launch_check_token",
            expires=now() + timedelta(hours=1),
            scope="feature_flag:write",
            impersonated_by=User.objects.create_and_join(self.organization, "staff@example.com", None),
        )
        self.client.logout()

        response = self._patch(flag, {"filters": FULL}, headers={"authorization": f"Bearer {token.token}"})

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [properties["was_impersonated"] for properties in self._own_properties()] == [True]

    @parameterized.expand(
        [
            ("name_only", {"name": "Renamed"}),
            (
                "property_value_only",
                {
                    "filters": {
                        "groups": [
                            {
                                "properties": [{"key": "email", "type": "person", "value": "b@example.com"}],
                                "rollout_percentage": 50,
                            }
                        ]
                    }
                },
            ),
        ]
    )
    def test_save_that_keeps_the_description_sends_nothing(self, _name: str, body: dict[str, Any]):
        flag = self._flag(
            {
                "groups": [
                    {
                        "properties": [{"key": "email", "type": "person", "value": "a@example.com"}],
                        "rollout_percentage": 50,
                    }
                ]
            }
        )

        response = self._patch(flag, body)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert self.sent == []

    def test_outer_rollback_sends_nothing(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})

        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(IntegrityError), transaction.atomic():
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", {"filters": FULL}, format="json"
                )
                assert response.status_code == status.HTTP_200_OK, response.content
                raise IntegrityError("outer rollback")

        assert self.sent == []
        flag.refresh_from_db()
        assert flag.filters["groups"][0]["rollout_percentage"] == 50

    def test_save_succeeds_when_sending_the_event_fails(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})

        def fail_launch_event(**kwargs: Any) -> None:
            if kwargs["event"] == "feature flag targeting changed":
                raise ConnectionError("capture down")

        with (
            patch("posthog.event_usage.posthoganalytics.capture", side_effect=fail_launch_event) as capture,
            self.assertLogs("django.test", level="ERROR") as logs,
        ):
            response = self._patch(flag, {"filters": FULL})

        assert "feature flag targeting changed" in [call.kwargs["event"] for call in capture.call_args_list]
        assert self.team.name not in "\n".join(logs.output)

        assert response.status_code == status.HTTP_200_OK, response.content
        flag.refresh_from_db()
        assert flag.filters["groups"][0]["rollout_percentage"] == 100

    def test_save_succeeds_when_the_stored_flag_cannot_be_described(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=Value(None, JSONField()))

        with patch("products.feature_flags.backend.api.feature_flag.capture_exception") as captured:
            response = self._patch(flag, {"filters": FULL})

        assert response.status_code == status.HTTP_200_OK, response.content
        flag.refresh_from_db()
        assert flag.filters["groups"][0]["rollout_percentage"] == 100
        assert self.sent == []
        assert [type(call.args[0]) for call in captured.call_args_list] == [AttributeError]

    def test_save_succeeds_when_the_event_cannot_be_built(self):
        flag = self._flag({"groups": [{"properties": [], "rollout_percentage": 50}]})
        failure = RuntimeError("description down")

        with (
            patch(
                "products.feature_flags.backend.api.feature_flag.describe_flag",
                side_effect=[describe_flag(flag), failure],
            ),
            patch("products.feature_flags.backend.api.feature_flag.capture_exception") as captured,
        ):
            response = self._patch(flag, {"filters": FULL})

        assert response.status_code == status.HTTP_200_OK, response.content
        flag.refresh_from_db()
        assert flag.filters["groups"][0]["rollout_percentage"] == 100
        assert self.sent == []
        assert [call.args[0] for call in captured.call_args_list] == [failure]
