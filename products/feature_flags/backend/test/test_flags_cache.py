"""
Tests for the flags HyperCache for feature-flags service.

Tests cover:
- Basic cache operations (get, update, clear)
- Signal handlers for automatic cache invalidation
- Celery task integration
- Data format compatibility with service
"""

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import unittest
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.management.base import OutputWrapper
from django.db import connection
from django.db.models import JSONField, Value
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from confluent_kafka import KafkaError
from parameterized import parameterized
from structlog.testing import capture_logs

from posthog.kafka_client.client import ProduceResult
from posthog.kafka_client.topics import KAFKA_FLAGS_CACHE_INVALIDATION
from posthog.models import Team
from posthog.storage import object_storage
from posthog.storage.cache_expiry_manager import CacheRefreshCounts, RefreshPacing

from products.cohorts.backend.models.cohort import Cohort
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.flags_cache import (
    FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
    KAFKA_ROUTING_FLAG,
    SHADOW_COMPARE_FLAG,
    _blank_inactive_filters,
    _compare_flag_fields,
    _compute_flag_dependencies,
    _drop_unreferenced_unevaluable_flags,
    _extract_cohort_ids_from_flag_filters,
    _extract_direct_dependency_ids,
    _get_feature_flags_for_service,
    _get_feature_flags_for_teams_batch,
    _get_referenced_cohorts,
    _serialize_cohort,
    _strip_null_values,
    awaited_cohort_invalidation_deliveries,
    cleanup_stale_expiry_tracking,
    clear_flags_cache,
    coalesced_cohort_flags_cache_rebuilds,
    flags_hypercache,
    get_flags_from_cache,
    get_team_ids_with_recently_updated_flags,
    get_team_primary_flags_writer,
    get_teams_with_flags_queryset,
    publish_shadow_invalidation,
    route_refresh_to_kafka,
    update_flags_cache,
    verify_team_flags,
)
from products.feature_flags.backend.flags_cache_messages import FlagsCacheInvalidation
from products.feature_flags.backend.models.evaluation_context import EvaluationContext, FeatureFlagEvaluationContext
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.tasks import invalidate_team_flags_cache_for_cohorts
from products.feature_flags.backend.test.experiment_change_fixtures import EXPERIMENT_CHANGES, seed_experiment_change


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestServiceFlagsCache(BaseTest):
    """Test basic cache operations for service flags HyperCache."""

    def setUp(self):
        super().setUp()
        # Clear cache before each test
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def test_cache_key_format(self):
        """Test that cache key is formatted correctly for service flags."""
        key = flags_hypercache.get_cache_key(self.team.id)
        assert key == f"cache/teams/{self.team.id}/feature_flags/flags.json"

    def test_get_feature_flags_for_service_empty(self):
        """Test fetching flags when team has no flags."""
        result = _get_feature_flags_for_service(self.team)

        assert result == {
            "flags": [],
            "evaluation_metadata": {
                "dependency_stages": [],
                "flags_with_missing_deps": [],
                "transitive_deps": {},
            },
            "cohorts": [],
        }

    def test_get_feature_flags_for_service_with_flags(self):
        """Test fetching flags returns correct format for service."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            name="Test Flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
            },
        )

        result = _get_feature_flags_for_service(self.team)
        flags = result["flags"]

        assert len(flags) == 1
        flag_data = flags[0]

        # Verify service-compatible fields are present
        assert flag_data["id"] == flag.id
        assert flag_data["team_id"] == self.team.id
        assert flag_data["key"] == "test-flag"
        assert flag_data["name"] == "Test Flag"
        assert flag_data["deleted"] is False
        assert flag_data["active"] is True
        assert "filters" in flag_data
        assert "version" in flag_data

    def test_get_feature_flags_for_service_excludes_deleted(self):
        """Test that deleted flags are excluded from cache."""
        # Create active flag
        FeatureFlag.objects.create(
            team=self.team,
            key="active-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Create deleted flag
        FeatureFlag.objects.create(
            team=self.team,
            key="deleted-flag",
            created_by=self.user,
            deleted=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_service(self.team)
        flags = result["flags"]

        assert len(flags) == 1
        assert flags[0]["key"] == "active-flag"

    def _create_referenced_and_unreferenced_inactive_flags(self) -> None:
        # An inactive flag with no referrer carries no evaluation weight and is dropped;
        # one referenced by an active dependent stays so the dependency evaluates it as
        # false rather than raising DependencyNotFound.
        FeatureFlag.objects.create(
            team=self.team,
            key="unreferenced-inactive-flag",
            created_by=self.user,
            active=False,
            filters=_dependency_filters(),
        )
        referenced_inactive = FeatureFlag.objects.create(
            team=self.team,
            key="referenced-inactive-flag",
            created_by=self.user,
            active=False,
            filters=_dependency_filters(),
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="dependent-flag",
            created_by=self.user,
            filters=_dependency_filters(referenced_inactive.id),
        )

    def _assert_keeps_referenced_inactive_drops_unreferenced(self, flags: list[dict]) -> None:
        assert {f["key"] for f in flags} == {"referenced-inactive-flag", "dependent-flag"}
        kept_inactive_flag = next(f for f in flags if f["key"] == "referenced-inactive-flag")
        assert kept_inactive_flag["active"] is False

    def test_get_feature_flags_for_service_keeps_referenced_inactive_drops_unreferenced(self):
        self._create_referenced_and_unreferenced_inactive_flags()

        result = _get_feature_flags_for_service(self.team)

        self._assert_keeps_referenced_inactive_drops_unreferenced(result["flags"])

    def test_get_feature_flags_for_teams_batch_keeps_referenced_inactive_drops_unreferenced(self):
        self._create_referenced_and_unreferenced_inactive_flags()

        result = _get_feature_flags_for_teams_batch([self.team])

        self._assert_keeps_referenced_inactive_drops_unreferenced(result[self.team.id]["flags"])

    def test_get_feature_flags_for_service_excludes_encrypted_remote_config(self):
        """Test that encrypted remote config flags are excluded from cache.

        Encrypted remote config flags can only be accessed via the dedicated
        /remote_config endpoint which handles decryption. Including them in
        /flags would return unusable encrypted ciphertext.

        Unencrypted remote config flags should still be included since they
        work with useFeatureFlagPayload.
        """
        # Create regular feature flag
        FeatureFlag.objects.create(
            team=self.team,
            key="regular-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Create unencrypted remote config flag (should be included)
        FeatureFlag.objects.create(
            team=self.team,
            key="unencrypted-remote-config",
            created_by=self.user,
            is_remote_configuration=True,
            has_encrypted_payloads=False,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Create encrypted remote config flag (should be excluded)
        FeatureFlag.objects.create(
            team=self.team,
            key="encrypted-remote-config",
            created_by=self.user,
            is_remote_configuration=True,
            has_encrypted_payloads=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_service(self.team)
        flags = result["flags"]

        # Regular and unencrypted remote config should be included
        # Encrypted remote config should be excluded
        assert len(flags) == 2
        flag_keys = {f["key"] for f in flags}
        assert flag_keys == {"regular-flag", "unencrypted-remote-config"}

    def test_get_feature_flags_for_teams_batch_excludes_encrypted_remote_config(self):
        """Test that batch function excludes encrypted remote config flags.

        This tests the same behavior as test_get_feature_flags_for_service_excludes_encrypted_remote_config
        but for the batch function used in management commands and cache warming.
        """
        # Create regular feature flag
        FeatureFlag.objects.create(
            team=self.team,
            key="regular-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Create unencrypted remote config flag (should be included)
        FeatureFlag.objects.create(
            team=self.team,
            key="unencrypted-remote-config",
            created_by=self.user,
            is_remote_configuration=True,
            has_encrypted_payloads=False,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Create encrypted remote config flag (should be excluded)
        FeatureFlag.objects.create(
            team=self.team,
            key="encrypted-remote-config",
            created_by=self.user,
            is_remote_configuration=True,
            has_encrypted_payloads=True,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_teams_batch([self.team])
        flags = result[self.team.id]["flags"]

        # Regular and unencrypted remote config should be included
        # Encrypted remote config should be excluded
        assert len(flags) == 2
        flag_keys = {f["key"] for f in flags}
        assert flag_keys == {"regular-flag", "unencrypted-remote-config"}
        assert "encrypted-remote-config" not in flag_keys

    @parameterized.expand(
        [
            # (is_remote_config, has_encrypted, should_include, description)
            (False, False, True, "regular_flag"),
            (False, True, False, "encrypted_but_not_remote_config"),
            (True, False, True, "unencrypted_remote_config"),
            (True, True, False, "encrypted_remote_config"),
            (None, False, True, "null_remote_config_unencrypted"),
            (None, True, False, "null_remote_config_encrypted"),
            (False, None, True, "regular_flag_null_encrypted"),
            (True, None, True, "remote_config_null_encrypted"),
            (None, None, True, "legacy_flag_both_null"),
        ]
    )
    def test_filtering_matrix_for_service(self, is_remote_config, has_encrypted, should_include, desc):
        """Test filtering behavior for all combinations of is_remote_configuration and has_encrypted_payloads.

        Any flag with has_encrypted_payloads=True is excluded — these can only be
        accessed via /remote_config. The model invariant (clean() + serializer
        validation) guarantees True implies is_remote_configuration=True, but the
        filter is intentionally strict to defend against invariant violations.
        NULL has_encrypted_payloads is preserved (legacy flags pre-dating the field).
        """
        FeatureFlag.objects.create(
            team=self.team,
            key=f"flag-{desc}",
            created_by=self.user,
            is_remote_configuration=is_remote_config,
            has_encrypted_payloads=has_encrypted,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_service(self.team)
        flag_keys = {f["key"] for f in result["flags"]}

        if should_include:
            assert f"flag-{desc}" in flag_keys, f"Expected flag-{desc} to be included"
        else:
            assert f"flag-{desc}" not in flag_keys, f"Expected flag-{desc} to be excluded"

    @parameterized.expand(
        [
            # (is_remote_config, has_encrypted, should_include, description)
            (False, False, True, "regular_flag"),
            (False, True, False, "encrypted_but_not_remote_config"),
            (True, False, True, "unencrypted_remote_config"),
            (True, True, False, "encrypted_remote_config"),
            (None, False, True, "null_remote_config_unencrypted"),
            (None, True, False, "null_remote_config_encrypted"),
            (False, None, True, "regular_flag_null_encrypted"),
            (True, None, True, "remote_config_null_encrypted"),
            (None, None, True, "legacy_flag_both_null"),
        ]
    )
    def test_filtering_matrix_for_teams_batch(self, is_remote_config, has_encrypted, should_include, desc):
        """Mirrors test_filtering_matrix_for_service for the batch loader path."""
        FeatureFlag.objects.create(
            team=self.team,
            key=f"flag-{desc}",
            created_by=self.user,
            is_remote_configuration=is_remote_config,
            has_encrypted_payloads=has_encrypted,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_teams_batch([self.team])
        flag_keys = {f["key"] for f in result[self.team.id]["flags"]}

        if should_include:
            assert f"flag-{desc}" in flag_keys, f"Expected flag-{desc} to be included"
        else:
            assert f"flag-{desc}" not in flag_keys, f"Expected flag-{desc} to be excluded"

    def test_get_flags_from_cache_redis_hit(self):
        """Test getting flags from Redis cache."""
        # Create a flag
        FeatureFlag.objects.create(
            team=self.team,
            key="cached-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Warm the cache
        update_flags_cache(self.team)

        # Get from cache (should hit Redis)
        flags = get_flags_from_cache(self.team)
        assert flags is not None
        assert len(flags) == 1
        assert flags[0]["key"] == "cached-flag"

    def test_update_flags_cache(self):
        """Test explicitly updating the service flags cache."""
        # Create a flag
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Update cache
        update_flags_cache(self.team)

        # Verify cache was updated
        flags = get_flags_from_cache(self.team)
        assert flags is not None
        assert len(flags) == 1
        assert flags[0]["key"] == "test-flag"

    def test_clear_flags_cache(self):
        """Test clearing the service flags cache."""
        # Create and cache a flag
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)

        # Clear the cache
        clear_flags_cache(self.team)

        # Cache should now load from DB (source will be "db")
        flags, source = flags_hypercache.get_from_cache_with_source(self.team)
        assert source == "db"

    def test_update_flags_cache_writes_etag(self):
        """The Rust in-memory FlagDefinitionsCache keys on the etag Django writes
        alongside the payload. Without it, the etag_missing branch fires on every
        request and the perf opt is wasted. Pin enable_etag=True for this hypercache.
        """
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        update_flags_cache(self.team)

        etag = flags_hypercache.get_etag(self.team)
        assert etag is not None
        # _compute_etag returns the first 16 hex chars of sha256
        assert len(etag) == 16
        assert all(c in "0123456789abcdef" for c in etag)

    def test_clear_flags_cache_clears_etag(self):
        """clear_cache must remove both the payload and the etag — otherwise
        a stale etag would point at evicted data on the next read."""
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)
        assert flags_hypercache.get_etag(self.team) is not None

        clear_flags_cache(self.team)

        assert flags_hypercache.get_etag(self.team) is None

    def test_missing_sentinel_clears_etag(self):
        """The __missing__ sentinel write (empty team) must clear any prior etag —
        the Rust loader expects sentinel to land on the `sentinel` reason, not
        `etag_missing`, which only fires when data is present without an etag."""
        # Prime an etag by writing real data first
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)
        assert flags_hypercache.get_etag(self.team) is not None

        # Write the sentinel (data=None) and confirm etag is cleared
        flags_hypercache.set_cache_value(self.team, None)

        assert flags_hypercache.get_etag(self.team) is None

    def test_get_feature_flags_for_service_includes_referenced_cohorts(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="cohort-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [{"type": "cohort", "value": cohort.id}], "rollout_percentage": 100}],
            },
        )
        result = _get_feature_flags_for_service(self.team)
        assert len(result["cohorts"]) == 1
        assert result["cohorts"][0]["id"] == cohort.id
        assert result["cohorts"][0]["name"] == "Test Cohort"

    def test_get_feature_flags_for_teams_batch_isolates_cohorts_per_team(self):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        cohort_a = Cohort.objects.create(
            team=self.team,
            name="Cohort A",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        cohort_b = Cohort.objects.create(
            team=other_team,
            name="Cohort B",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "b@b.com", "type": "person"}]}],
                }
            },
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            created_by=self.user,
            filters={"groups": [{"properties": [{"type": "cohort", "value": cohort_a.id}], "rollout_percentage": 100}]},
        )
        FeatureFlag.objects.create(
            team=other_team,
            key="flag-b",
            created_by=self.user,
            filters={"groups": [{"properties": [{"type": "cohort", "value": cohort_b.id}], "rollout_percentage": 100}]},
        )
        result = _get_feature_flags_for_teams_batch([self.team, other_team])
        assert len(result[self.team.id]["cohorts"]) == 1
        assert result[self.team.id]["cohorts"][0]["id"] == cohort_a.id
        assert len(result[other_team.id]["cohorts"]) == 1
        assert result[other_team.id]["cohorts"][0]["id"] == cohort_b.id

    def _create_cohort(self, name: str) -> Cohort:
        return Cohort.objects.create(
            team=self.team,
            name=name,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {"type": "OR", "values": [{"key": "email", "value": "a@example.com", "type": "person"}]}
                    ],
                }
            },
        )

    def test_get_feature_flags_for_service_reads_explicit_config_version_1_like_absent(self):
        cohort = self._create_cohort("referenced")
        target = FeatureFlag.objects.create(
            team=self.team,
            key="dependency-target",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        stored_filters = {
            "version": 1,
            "groups": [
                {
                    "properties": [
                        {"type": "cohort", "value": cohort.id},
                        {"type": "flag", "key": str(target.id), "value": ["true"], "operator": "exact"},
                    ],
                    "rollout_percentage": 100,
                }
            ],
        }
        flag = FeatureFlag.objects.create(
            team=self.team, key="explicit-version-1", created_by=self.user, filters=stored_filters
        )

        result = _get_feature_flags_for_service(self.team)

        assert {f["key"] for f in result["flags"]} == {"dependency-target", "explicit-version-1"}
        assert [c["id"] for c in result["cohorts"]] == [cohort.id]
        assert result["evaluation_metadata"]["dependency_stages"] == [[target.id], [flag.id]]
        assert result["evaluation_metadata"]["transitive_deps"][str(flag.id)] == [target.id]
        flag.refresh_from_db()
        assert flag.filters == stored_filters

    def test_update_flags_cache_publishes_without_unsupported_flag_and_its_dependent(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="v1-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        assert update_flags_cache(self.team) is True
        etag_before = flags_hypercache.get_etag(self.team)

        # A v2 discriminator over v1-looking groups: reading it as v1 would publish the
        # document into the service payload, and failing the team would freeze v1-flag's
        # cached targeting at whatever it was before the row arrived.
        unsupported_filters = {"version": 2, "groups": [{"properties": [], "rollout_percentage": 100}]}
        unsupported = FeatureFlag.objects.create(
            team=self.team, key="unsupported-format", created_by=self.user, filters=unsupported_filters
        )
        FeatureFlag.objects.create(
            team=self.team, key="dependent", created_by=self.user, filters=_dependency_filters(unsupported.id)
        )

        assert update_flags_cache(self.team) is True

        cached = get_flags_from_cache(self.team)
        assert cached is not None
        assert [f["key"] for f in cached] == ["v1-flag"]
        # The published bytes are those of the v1-only team, so the content ETag is unchanged.
        assert flags_hypercache.get_etag(self.team) == etag_before
        unsupported.refresh_from_db()
        assert unsupported.filters == unsupported_filters


def _insert_config_format_fixture(team: Team, user) -> tuple[dict, dict[str, FeatureFlag]]:
    fixture = json.loads(
        (_REPO_ROOT / "rust" / "feature-flags" / "tests" / "fixtures" / "flags_cache_config_formats.json").read_text()
    )
    flags = {
        row["key"]: FeatureFlag.objects.create(
            team=team,
            key=row["key"],
            created_by=user,
            active=row["active"],
            archived=row.get("archived", False),
            filters={},
        )
        for row in fixture["flags"]
    }
    for row in fixture["flags"]:
        filters = copy.deepcopy(row["filters"])
        groups = filters.get("groups") if isinstance(filters, dict) else None
        for group in groups if isinstance(groups, list) else []:
            properties = group.get("properties") if isinstance(group, dict) else None
            for prop in properties if isinstance(properties, list) else []:
                if isinstance(prop, dict) and prop.get("type") == "flag":
                    reference = prop["key"]
                    prop["key"] = str(
                        fixture["missing_dependency_id"] if reference == "$missing" else flags[reference].id
                    )
        flags[row["key"]].filters = filters
        # Written like a stored row, past the model save hooks that assume a v1 document.
        # A JSON null needs an expression, or the ORM writes SQL NULL and the column refuses it.
        FeatureFlag.objects.filter(id=flags[row["key"]].id).update(
            filters=Value(None, output_field=JSONField()) if filters is None else filters
        )
    return fixture, flags


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestOmitUnsupportedFlags(BaseTest):
    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def _assert_fixture_payload(self, payload: dict, fixture: dict, flags: dict[str, FeatureFlag]) -> None:
        published = {f["id"]: f for f in payload["flags"]}
        assert {f["key"] for f in payload["flags"]} == {r["key"] for r in fixture["flags"] if r["expect"] == "kept"}
        for row in fixture["flags"]:
            if row["expect"] != "kept":
                continue
            filters = published[flags[row["key"]].id]["filters"]
            if row.get("blanked"):
                assert filters == {"groups": []}, row["key"]
            else:
                assert filters == flags[row["key"]].filters, row["key"]

        metadata = payload["evaluation_metadata"]
        expected_missing = sorted(flags[r["key"]].id for r in fixture["flags"] if r.get("missing_dependency"))
        assert metadata["flags_with_missing_deps"] == expected_missing
        staged = {flag_id for stage in metadata["dependency_stages"] for flag_id in stage}
        assert staged == set(published) - {flags["cycle-a"].id, flags["cycle-b"].id}
        assert metadata["transitive_deps"][str(flags["depends-true-on-v1-true"].id)] == [flags["v1-boolean-true"].id]

    def test_single_and_batch_builders_omit_unsupported_configs_and_their_dependents(self):
        fixture, flags = _insert_config_format_fixture(self.team, self.user)
        stored = {key: copy.deepcopy(flag.filters) for key, flag in flags.items()}

        with capture_logs() as log_events:
            single = _get_feature_flags_for_service(self.team)
            batch = _get_feature_flags_for_teams_batch([self.team])[self.team.id]

        self._assert_fixture_payload(single, fixture, flags)
        assert {f["id"]: f for f in batch["flags"]} == {f["id"]: f for f in single["flags"]}
        assert batch["evaluation_metadata"] == single["evaluation_metadata"]
        assert batch["cohorts"] == single["cohorts"] == []
        for key, flag in flags.items():
            flag.refresh_from_db()
            assert flag.filters == stored[key], key

        # The warning is the only operator-visible record of what a team's cache left out.
        def omitted_ids(expect: str) -> list[int]:
            return sorted(flags[row["key"]].id for row in fixture["flags"] if row["expect"] == expect)

        expected = {
            "team_id": self.team.id,
            "unsupported_flag_ids": omitted_ids("unsupported"),
            "dependent_flag_ids": omitted_ids("dependent"),
        }
        omissions = [e for e in log_events if e["event"] == "Omitted flags the service cache cannot carry"]
        assert [{k: e[k] for k in expected} for e in omissions] == [expected, expected]

    def test_supported_v2_row_is_dropped_over_the_deployed_limit(self):
        flag = FeatureFlag.objects.create(team=self.team, key="v2-flag", created_by=self.user, filters={})
        FeatureFlag.objects.filter(id=flag.id).update(
            filters={"version": 2, "return_type": "boolean", "default_value": False, "rules": []}
        )

        assert [f["key"] for f in _get_feature_flags_for_service(self.team)["flags"]] == ["v2-flag"]
        with override_settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=32):
            assert _get_feature_flags_for_service(self.team)["flags"] == []

    def test_rule_targeting_references_reach_the_builders(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="targeted",
            filters={"properties": {"type": "OR", "values": [{"key": "email", "value": "a", "type": "person"}]}},
        )
        unsupported = FeatureFlag.objects.create(
            team=self.team, key="unsupported", created_by=self.user, filters={"version": 3}
        )
        rows = {
            "rules-cohort": _rules_filters({"key": "id", "type": "cohort", "value": cohort.id}),
            "rules-dependent": _rules_filters(
                {"key": str(unsupported.id), "type": "flag", "operator": "flag_evaluates_to", "value": True}
            ),
        }
        created: dict[str, FeatureFlag] = {}
        for key, filters in rows.items():
            created[key] = FeatureFlag.objects.create(team=self.team, key=key, created_by=self.user, filters={})
            FeatureFlag.objects.filter(id=created[key].id).update(filters=filters)

        # Admitted here because the validator does not admit cohort or flag targeting yet.
        with (
            patch("products.feature_flags.backend.flags_cache._validates_v2", return_value=True),
            capture_logs() as log_events,
        ):
            single = _get_feature_flags_for_service(self.team)
            batch = _get_feature_flags_for_teams_batch([self.team])[self.team.id]

        for payload in (single, batch):
            assert [f["key"] for f in payload["flags"]] == ["rules-cohort"]
            assert [c["id"] for c in payload["cohorts"]] == [cohort.id]
        # Omitted as a dependent, which only a read of its flag reference can decide.
        expected = {"unsupported_flag_ids": [unsupported.id], "dependent_flag_ids": [created["rules-dependent"].id]}
        omissions = [e for e in log_events if e["event"] == "Omitted flags the service cache cannot carry"]
        assert [{k: e[k] for k in expected} for e in omissions] == [expected, expected]

    def test_unsupported_flag_in_one_team_leaves_other_teams_in_the_batch_intact(self):
        other_team = Team.objects.create(organization=self.organization, name="other")
        FeatureFlag.objects.create(
            team=self.team, key="unsupported", created_by=self.user, filters={"version": 2, "groups": "junk"}
        )
        FeatureFlag.objects.create(
            team=other_team,
            key="v1-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_teams_batch([self.team, other_team])

        assert result[self.team.id]["flags"] == []
        assert [f["key"] for f in result[other_team.id]["flags"]] == ["v1-flag"]

    def test_cohorts_are_collected_from_surviving_flags_only(self):
        def cohort(name: str) -> Cohort:
            return Cohort.objects.create(
                team=self.team,
                name=name,
                filters={"properties": {"type": "OR", "values": [{"key": "email", "value": "a", "type": "person"}]}},
            )

        def cohort_filters(cohort_id: int, **extra) -> dict:
            return {
                **extra,
                "groups": [{"properties": [{"type": "cohort", "value": cohort_id}], "rollout_percentage": 100}],
            }

        kept_cohort, unsupported_cohort, dependent_cohort = cohort("kept"), cohort("unsupported"), cohort("dependent")
        FeatureFlag.objects.create(
            team=self.team, key="v1-flag", created_by=self.user, filters=cohort_filters(kept_cohort.id)
        )
        unsupported = FeatureFlag.objects.create(
            team=self.team,
            key="unsupported",
            created_by=self.user,
            filters=cohort_filters(unsupported_cohort.id, version=2),
        )
        dependent_filters = _dependency_filters(unsupported.id)
        dependent_filters["groups"][0]["properties"].append({"type": "cohort", "value": dependent_cohort.id})
        FeatureFlag.objects.create(team=self.team, key="dependent", created_by=self.user, filters=dependent_filters)

        single = _get_feature_flags_for_service(self.team)
        batch = _get_feature_flags_for_teams_batch([self.team])[self.team.id]

        assert [c["id"] for c in single["cohorts"]] == [kept_cohort.id]
        assert [c["id"] for c in batch["cohorts"]] == [kept_cohort.id]

    @patch("products.feature_flags.backend.tasks.publish_shadow_invalidation")
    def test_celery_task_publishes_the_omitted_payload(self, mock_publish_shadow_invalidation):
        from products.feature_flags.backend.tasks import update_team_service_flags_cache

        FeatureFlag.objects.create(
            team=self.team,
            key="v1-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        unsupported = FeatureFlag.objects.create(
            team=self.team, key="unsupported", created_by=self.user, filters={"version": 2, "rules": []}
        )
        FeatureFlag.objects.create(
            team=self.team, key="dependent", created_by=self.user, filters=_dependency_filters(unsupported.id)
        )

        update_team_service_flags_cache(self.team.id)

        cached = get_flags_from_cache(self.team)
        assert cached is not None
        assert [f["key"] for f in cached] == ["v1-flag"]
        assert flags_hypercache.get_etag(self.team) is not None
        mock_publish_shadow_invalidation.assert_called_once_with(self.team.id)


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestHasExperimentField(BaseTest):
    """has_experiment reflects whether a flag has a non-deleted linked experiment."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def _make_flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            key=key,
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def _load_flags(self, loader: str) -> list[dict[str, Any]]:
        if loader == "batch":
            return _get_feature_flags_for_teams_batch([self.team])[self.team.id]["flags"]
        return _get_feature_flags_for_service(self.team)["flags"]

    @parameterized.expand(
        [
            (f"{name}_{loader}", state, expected, loader)
            for name, state, expected in [
                ("no_experiment", "none", False),
                ("active_experiment", "active", True),
                ("stopped_not_deleted_experiment", "stopped", True),
                ("deleted_experiment", "deleted", False),
            ]
            for loader in ("per_team", "batch")
        ]
    )
    def test_has_experiment_value(self, _name: str, experiment_state: str, expected: bool, loader: str):
        flag = self._make_flag("exp-flag")
        self._make_flag("other-flag")
        if experiment_state == "active":
            create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="exp")
        elif experiment_state == "stopped":
            create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="exp", end_date=datetime.now(UTC))
        elif experiment_state == "deleted":
            create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="exp", deleted=True)

        flags = self._load_flags(loader)
        assert {f["key"]: f["has_experiment"] for f in flags} == {"exp-flag": expected, "other-flag": False}

    @parameterized.expand(["per_team", "batch"])
    def test_has_experiment_no_n_plus_one(self, loader: str):
        """has_experiment is computed from one bulk read of the experiment flag ids, so the number of queries
        touching the experiment table stays constant as flags/experiments grow. Counting only
        experiment-table queries isolates this from unrelated per-flag queries on other paths."""

        def experiment_query_count(ctx: CaptureQueriesContext) -> int:
            return sum(1 for q in ctx.captured_queries if "posthog_experiment" in q["sql"])

        first = self._make_flag("flag-0")
        create_experiment(team_id=self.team.id, feature_flag_id=first.id, name="exp-0")

        with CaptureQueriesContext(connection) as baseline:
            self._load_flags(loader)

        for i in range(1, 6):
            extra = self._make_flag(f"flag-{i}")
            create_experiment(team_id=self.team.id, feature_flag_id=extra.id, name=f"exp-{i}")

        with CaptureQueriesContext(connection) as scaled:
            self._load_flags(loader)

        assert experiment_query_count(scaled) == experiment_query_count(baseline), (
            f"Experiment-table query count grew from {experiment_query_count(baseline)} to "
            f"{experiment_query_count(scaled)} as flags/experiments were added — "
            "indicates an N+1 in the has_experiment computation."
        )


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestServiceFlagsSignals(BaseTest):
    """Test Django signal handlers for automatic cache invalidation."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_flag_create(self, mock_task):
        """Test that signal fires when a flag is created."""
        FeatureFlag.objects.create(
            team=self.team,
            key="new-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Signal should trigger the Celery task
        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_flag_update(self, mock_task):
        """Test that signal fires when a flag is updated."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

        # Reset mock to ignore the create signal
        mock_task.reset_mock()

        # Update the flag
        flag.filters = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        flag.save()

        # Signal should trigger the Celery task
        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_flag_delete(self, mock_task):
        """Test that signal fires when a flag is deleted."""
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Reset mock to ignore the create signal
        mock_task.reset_mock()

        # Delete the flag
        flag.delete()

        # Signal should trigger the Celery task
        mock_task.delay.assert_called_once_with(self.team.id)

    @parameterized.expand(EXPERIMENT_CHANGES)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_experiment_change(self, action, mock_task):
        change = seed_experiment_change(action, team=self.team, user=self.user)
        mock_task.reset_mock()
        change()

        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_team_create(self, mock_task):
        """Test that signal fires when a team is created."""
        # Create a new team
        new_team = Team.objects.create(
            organization=self.organization,
            name="New Test Team",
        )

        # Signal should trigger the Celery task to warm cache
        mock_task.delay.assert_called_once_with(new_team.id)

    @parameterized.expand([("with_flags_redis", "redis://test"), ("without_flags_redis", "")])
    def test_team_delete_clears_flags_cache_in_redis_and_s3(self, _name, deleting_process_flags_redis_url):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)
        cache_key = flags_hypercache.get_cache_key(self.team)
        assert flags_hypercache.cache_client.get(cache_key) is not None
        assert object_storage.read(cache_key, missing_ok=True) is not None

        with (
            override_settings(FLAGS_REDIS_URL=deleting_process_flags_redis_url),
            self.captureOnCommitCallbacks() as queued_clears,
        ):
            self.team.delete()
        # The Celery worker that runs the queued clear has the flags Redis config.
        for queued_clear in queued_clears:
            queued_clear()

        assert flags_hypercache.cache_client.get(cache_key) is None
        assert object_storage.read(cache_key, missing_ok=True) is None

    @parameterized.expand([("clear_team_evaluation_cache",), ("clear_team_definitions_cache",)])
    def test_team_delete_succeeds_when_the_broker_rejects_the_clear(self, task_name):
        team = Team.objects.create(organization=self.organization, name="Doomed team")
        team_id = team.id

        with (
            patch(
                f"products.feature_flags.backend.tasks.{task_name}.delay",
                side_effect=ConnectionError("broker down"),
            ) as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            team.delete()

        mock_delay.assert_called_once_with(team_id)
        assert not Team.objects.filter(id=team_id).exists()


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestServiceFlagsKafkaRouting(BaseTest):
    """Kafka/Celery routing side of the signal handlers. The per-team feature
    flag exclusively routes each invalidation to Kafka or Celery — never both —
    and a Kafka produce failure must not break the signal handler."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=False)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_off_routes_to_celery_only(self, mock_task, mock_gate, mock_produce):
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-off",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        mock_task.delay.assert_called_once_with(self.team.id)
        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_on_routes_to_kafka_only(self, mock_task, mock_gate, mock_producer_scope):
        mock_producer = MagicMock()
        mock_producer_scope.return_value.__enter__.return_value = mock_producer

        FeatureFlag.objects.create(
            team=self.team,
            key="flag-on",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        mock_task.delay.assert_not_called()
        mock_producer_scope.assert_called_once()
        scope_kwargs = mock_producer_scope.call_args.kwargs
        assert scope_kwargs["topic"] == KAFKA_FLAGS_CACHE_INVALIDATION
        assert scope_kwargs["flush_timeout"] == 0

        mock_producer.produce.assert_called_once()
        produce_kwargs = mock_producer.produce.call_args.kwargs
        assert produce_kwargs["topic"] == KAFKA_FLAGS_CACHE_INVALIDATION
        # team_id-keyed partitioning gives the future consumer per-team ordering.
        assert produce_kwargs["key"] == str(self.team.id)

        # `data` must be a dict — the producer's default serializer does
        # `json.dumps(data)` and would `TypeError` on bytes.
        data = produce_kwargs["data"]
        assert isinstance(data, dict), f"expected dict, got {type(data).__name__}"
        envelope = FlagsCacheInvalidation.model_validate(data)
        assert envelope.version == 1
        assert envelope.team_id == self.team.id
        assert envelope.operation == "invalidate"
        # A builder that predates `source` rejects any message carrying it through
        # deny_unknown_fields, and counts it as a parse error the DLQ does not keep.
        # The edit path must stay on the default so it reaches those builders.
        assert "source" not in data

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_on_kafka_failure_does_not_raise_or_fall_back_to_celery(
        self, mock_task, mock_gate, mock_producer_scope
    ):
        mock_producer_scope.side_effect = RuntimeError("kafka cluster unreachable")

        # Should not raise — Kafka outage must not break flag editing. Celery
        # is not a fallback when the flag is on, so it must stay untouched.
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-on-kafka-error",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        mock_task.delay.assert_not_called()
        mock_gate.assert_called_once_with(self.team.id)
        mock_producer_scope.assert_called_once()

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=False)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_off_celery_broker_failure_propagates(self, mock_task, mock_gate, mock_produce):
        mock_task.delay.side_effect = RuntimeError("celery broker unreachable")

        # Celery is the sole path when the flag is off, so a broker failure
        # must be loud rather than swallowed.
        with pytest.raises(RuntimeError, match="celery broker unreachable"):
            FeatureFlag.objects.create(
                team=self.team,
                key="flag-off-celery-down",
                created_by=self.user,
                filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            )

        mock_gate.assert_called_once_with(self.team.id)
        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch(
        "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
        side_effect=RuntimeError("posthoganalytics borked"),
    )
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_gate_exception_falls_back_to_celery_only(self, mock_task, mock_feature_enabled, mock_produce):
        FeatureFlag.objects.create(
            team=self.team,
            key="gate-broken",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        mock_task.delay.assert_called_once_with(self.team.id)
        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache.TOMBSTONE_COUNTER")
    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch(
        "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
        return_value=None,
    )
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_gate_cache_cold_falls_back_to_celery_and_increments_tombstone(
        self, mock_task, mock_feature_enabled, mock_produce, mock_tombstone
    ):
        FeatureFlag.objects.create(
            team=self.team,
            key="gate-cache-cold",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        mock_task.delay.assert_called_once_with(self.team.id)
        mock_produce.assert_not_called()
        mock_tombstone.labels.assert_called_once_with(
            namespace="flags",
            operation="dual_write_gate_cache_cold",
            component="flags_cache",
        )
        mock_tombstone.labels.return_value.inc.assert_called_once()

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_team_create_routes_to_kafka_when_flag_on(self, mock_task, mock_gate, mock_produce):
        new_team = Team.objects.create(organization=self.organization, name="Kafka Routing Team")
        mock_task.delay.assert_not_called()
        mock_produce.assert_called_with(new_team.id, source="edit", raise_on_error=False)

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_evaluation_context_save_routes_to_kafka_when_flag_on(self, mock_task, mock_gate, mock_produce):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="flag-on-ctx-save",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        # Ignore signals from the FeatureFlag create — only assert on the context save.
        mock_task.reset_mock()
        mock_produce.reset_mock()

        ctx = EvaluationContext.objects.create(team=self.team, name="ctx-kafka-routing")
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=ctx)

        mock_task.delay.assert_not_called()
        mock_produce.assert_called_with(self.team.id, source="edit", raise_on_error=False)


class TestRefreshRoutingHook(SimpleTestCase):
    TEAM_ID = 11

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    def test_produces_a_message_the_builder_reads_as_a_refresh(self, mock_producer_scope):
        mock_producer = MagicMock()
        mock_producer_scope.return_value.__enter__.return_value = mock_producer

        assert route_refresh_to_kafka(self.TEAM_ID) is True

        produce_kwargs = mock_producer.produce.call_args.kwargs
        assert produce_kwargs["key"] == str(self.TEAM_ID)
        envelope = FlagsCacheInvalidation.model_validate(produce_kwargs["data"])
        assert envelope.team_id == self.TEAM_ID
        assert envelope.source == "refresh"
        assert envelope.shadow is False

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    def test_a_produce_failure_is_reported_rather_than_counted_as_enqueued(self, mock_producer_scope):
        mock_producer_scope.side_effect = RuntimeError("kafka cluster unreachable")

        # Never True: the sweep counts a team as enqueued from this returning True, so
        # returning it here would report a hand-off that never happened for every team
        # of a run whose producer is down. The sweep turns the error into a failed team
        # and still skips its own Python build, which the hook contract test in
        # posthog/storage/test/test_cache_expiry_manager.py pins.
        with pytest.raises(RuntimeError, match="kafka cluster unreachable"):
            route_refresh_to_kafka(self.TEAM_ID)


class TestShadowInvalidationPublishing(SimpleTestCase):
    """Shadow parity publishing. It runs at the tail of the Celery build rather
    than at invalidation time, so the Rust builder diffs against a cache entry
    Python has already written."""

    TEAM_ID = 7

    @parameterized.expand([("gate_off", False), ("gate_on", True)])
    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled")
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=False)
    def test_publishes_only_when_the_shadow_gate_is_open(
        self, name, shadow_gate_open, mock_gate, mock_shadow_gate, mock_produce
    ):
        mock_shadow_gate.return_value = shadow_gate_open

        publish_shadow_invalidation(self.TEAM_ID)

        mock_shadow_gate.assert_called_once_with(self.TEAM_ID)
        if shadow_gate_open:
            mock_produce.assert_called_once_with(self.TEAM_ID, shadow=True)
        else:
            mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled", return_value=True)
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=True)
    def test_kafka_owned_team_never_shadow_publishes(self, mock_gate, mock_shadow_gate, mock_produce):
        # Cohort invalidation dispatches this build task for every team, so a team
        # Rust already serves reaches here and would diff Rust output against itself.
        publish_shadow_invalidation(self.TEAM_ID)

        mock_shadow_gate.assert_not_called()
        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled", return_value=True)
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=False)
    def test_shadow_message_carries_the_shadow_flag_on_the_wire(self, mock_gate, mock_shadow_gate, mock_producer_scope):
        mock_producer = MagicMock()
        mock_producer_scope.return_value.__enter__.return_value = mock_producer

        publish_shadow_invalidation(self.TEAM_ID)

        # The consumer reads this field to decide whether to write the cache, so a
        # dropped `shadow` would make the Rust builder overwrite an entry Celery owns.
        envelope = FlagsCacheInvalidation.model_validate(mock_producer.produce.call_args.kwargs["data"])
        assert envelope.shadow is True

    @patch(
        "products.feature_flags.backend.flags_cache.producer_scope",
        side_effect=RuntimeError("kafka cluster unreachable"),
    )
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled", return_value=True)
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=False)
    @patch("products.feature_flags.backend.flags_cache.logger")
    def test_produce_failure_does_not_raise_into_the_build(
        self, mock_logger, mock_gate, mock_shadow_gate, mock_producer_scope
    ):
        # Parity evidence is telemetry, so an unhealthy Kafka must not raise back
        # into the task that just wrote the cache.
        publish_shadow_invalidation(self.TEAM_ID)

        mock_producer_scope.assert_called_once()
        # Real and shadow invalidations share a topic and a log event, so this field
        # is the only thing telling on-call the lost message was telemetry.
        assert mock_logger.warning.call_args.args[0] == "flags_cache_invalidation_produce_failed"
        assert mock_logger.warning.call_args.kwargs["shadow"] is True

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled")
    def test_inert_while_the_shadow_flag_does_not_exist(self, mock_feature_enabled, mock_produce):
        # The state this ships in. The routing flag resolves, because it is live for
        # the canary projects. SHADOW_COMPARE_FLAG does not exist yet, so local
        # evaluation cannot resolve it and returns None.
        mock_feature_enabled.side_effect = lambda key, *a, **kw: False if key == KAFKA_ROUTING_FLAG else None

        publish_shadow_invalidation(self.TEAM_ID)

        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache.TOMBSTONE_COUNTER")
    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled")
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=None)
    def test_unresolved_ownership_skips_without_ticking_the_routing_tombstone(
        self, mock_gate, mock_shadow_gate, mock_produce, mock_tombstone
    ):
        publish_shadow_invalidation(self.TEAM_ID)

        # Cohort invalidation and the backfill finalizer dispatch this build task
        # without reading the routing gate, so ticking its cold-cache counter here
        # would spike a panel that means the flag polling thread is wedged.
        mock_tombstone.labels.assert_not_called()
        # Ownership is unknown, and shadow-building a team Rust owns would diff the
        # Rust output against itself.
        mock_shadow_gate.assert_not_called()
        mock_produce.assert_not_called()

    @patch("products.feature_flags.backend.flags_cache.logger")
    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled")
    @patch(
        "products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag",
        side_effect=RuntimeError("flag client down"),
    )
    def test_routing_evaluation_failure_publishes_nothing(self, mock_gate, mock_shadow_gate, mock_produce, mock_logger):
        # Not raising is the assertion. The task sets no autoretry_for, so an escape
        # does not re-run the build. It marks the task FAILURE and posts a Sentry
        # error per rebuild, fleet-wide, for a telemetry failure.
        publish_shadow_invalidation(self.TEAM_ID)

        mock_shadow_gate.assert_not_called()
        mock_produce.assert_not_called()
        # The shadow gate never runs, so its own warning cannot fire. This is the
        # only record that the worker stopped publishing.
        assert mock_logger.warning.call_args.args[0] == "flags_cache_shadow_routing_evaluation_failed"

    @patch("products.feature_flags.backend.flags_cache.logger")
    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    @patch(
        "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
        side_effect=RuntimeError("flag client down"),
    )
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=False)
    def test_shadow_gate_failure_publishes_nothing_and_warns(
        self, mock_gate, mock_feature_enabled, mock_produce, mock_logger
    ):
        publish_shadow_invalidation(self.TEAM_ID)

        mock_produce.assert_not_called()
        # The warning is the only signal for a fleet-wide silent disable, because
        # the gate reports its own failure as "shadow off".
        assert mock_logger.warning.call_args.args[0] == "flags_cache_shadow_compare_flag_evaluation_failed"

    @patch("products.feature_flags.backend.flags_cache._produce_invalidation")
    # `_shadow_compare_enabled` reaches the SDK through ph_client rather than this
    # module's import. Patching here still covers it, because both names resolve to
    # the same posthoganalytics module object.
    @patch("products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled", return_value=False)
    def test_every_gate_evaluates_locally_and_captures_nothing(self, mock_feature_enabled, mock_produce):
        publish_shadow_invalidation(self.TEAM_ID)

        # A remote evaluation would put a blocking flags-API call inside every cache
        # build, and an event capture would bill each rebuild as product usage.
        assert {call.args[0] for call in mock_feature_enabled.call_args_list} == {
            KAFKA_ROUTING_FLAG,
            SHADOW_COMPARE_FLAG,
        }
        for call in mock_feature_enabled.call_args_list:
            assert call.kwargs["only_evaluate_locally"] is True
            assert call.kwargs["send_feature_flag_events"] is False
        # Inert at 0%. This is the only test that runs the real gates, so nothing
        # else catches one publishing while its flag is off.
        mock_produce.assert_not_called()


class TestGetTeamPrimaryFlagsWriter(unittest.TestCase):
    @parameterized.expand(
        [
            ("routed_to_kafka", True, "rust"),
            ("routed_to_celery", False, "python"),
            ("flag_cache_cold", None, "unknown"),
        ]
    )
    def test_maps_routing_flag_result_to_writer(self, _name, flag_result, expected_writer):
        with (
            patch(
                "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
                return_value=flag_result,
            ),
            patch("products.feature_flags.backend.flags_cache.logger") as mock_logger,
        ):
            assert get_team_primary_flags_writer(42) == expected_writer
        # A cold flag cache is expected at boot and must stay silent; only a raising
        # client warrants the evaluation-failed warning.
        mock_logger.warning.assert_not_called()

    def test_flag_evaluation_error_is_unknown_and_warns(self):
        with (
            patch(
                "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
                side_effect=RuntimeError("posthoganalytics borked"),
            ),
            patch("products.feature_flags.backend.flags_cache.logger") as mock_logger,
        ):
            assert get_team_primary_flags_writer(42) == "unknown"
        mock_logger.warning.assert_called_once()
        assert mock_logger.warning.call_args.args[0] == "flags_cache_writer_attribution_flag_evaluation_failed"
        assert mock_logger.warning.call_args.kwargs["team_id"] == 42

    def test_flags_config_attributes_fixes_via_the_routing_gate(self):
        with patch(
            "products.feature_flags.backend.flags_cache.posthoganalytics.feature_enabled",
            return_value=True,
        ) as mock_feature_enabled:
            assert FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.get_primary_writer_fn is not None
            assert FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.get_primary_writer_fn(42) == "rust"
        assert mock_feature_enabled.call_args.args[1] == "team-42"

    def test_flags_config_binds_the_refresh_routing_hook(self):
        # The lambda on the config is the only wire between the sweep and the hook.
        # Unbound, the sweep silently keeps building in Python and the enqueued gauge
        # stays at zero.
        with patch("products.feature_flags.backend.flags_cache._produce_invalidation") as mock_produce:
            assert FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.route_refresh_fn is not None
            assert FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.route_refresh_fn(42) is True

        assert mock_produce.call_args.kwargs["source"] == "refresh"


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestServiceFlagsCeleryTasks(BaseTest):
    """Test Celery task integration for service flags cache updates."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def test_failed_clear_leaves_the_entry_for_the_daily_cleanup(self):
        from products.feature_flags.backend.tasks import clear_team_evaluation_cache

        team = Team.objects.create(organization=self.organization, name="Doomed team")
        team_id = team.id
        update_flags_cache(team)
        cache_key = flags_hypercache.get_cache_key(team_id)
        self.addCleanup(flags_hypercache.delete_cache_entry, team_id)
        team.delete()

        with patch.object(object_storage, "delete", side_effect=ConnectionError("s3 down")):
            with self.assertRaises(ConnectionError):
                clear_team_evaluation_cache(team_id)
        assert object_storage.read(cache_key, missing_ok=True) is not None

        cleanup_stale_expiry_tracking()

        assert object_storage.read(cache_key, missing_ok=True) is None

    def test_update_team_service_flags_cache_task(self):
        """Test the Celery task that updates service flags cache."""
        from products.feature_flags.backend.tasks import update_team_service_flags_cache

        # Create a flag
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Run the task synchronously
        update_team_service_flags_cache(self.team.id)

        # Verify cache was updated
        flags = get_flags_from_cache(self.team)
        assert flags is not None
        assert len(flags) == 1
        assert flags[0]["key"] == "test-flag"

    @parameterized.expand([("build_succeeded", True), ("build_failed", False)])
    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._shadow_compare_enabled", return_value=True)
    @patch("products.feature_flags.backend.flags_cache._evaluate_kafka_routing_flag", return_value=False)
    @patch("products.feature_flags.backend.tasks.update_flags_cache")
    def test_task_publishes_shadow_invalidation_only_after_a_successful_build(
        self, name, build_succeeded, mock_update, mock_gate, mock_shadow_gate, mock_producer_scope
    ):
        from products.feature_flags.backend.tasks import update_team_service_flags_cache

        mock_update.return_value = build_succeeded

        update_team_service_flags_cache(self.team.id)

        # A failed build leaves the stale entry live, so a shadow diff against it
        # would report Python's failure as Rust drift.
        assert mock_producer_scope.called is build_succeeded

    def test_update_team_service_flags_cache_task_team_not_found(self):
        """Test the Celery task handles missing team gracefully."""
        from products.feature_flags.backend.tasks import update_team_service_flags_cache

        # Run task with non-existent team ID
        # Should not raise an exception
        update_team_service_flags_cache(999999)


# Path from this test file up to the repo root (4 levels: test/ -> feature_flag/ -> models/ -> posthog/ -> repo)
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _extract_schema(obj: Any) -> Any:
    """Extract a type skeleton from a JSON-like object for structural comparison.

    Returns a nested structure of dicts, lists, and leaf type names.
    Dicts with all-numeric keys (e.g. transitive_deps keyed by flag ID) are
    treated as maps — represented as {"<map>": value_schema} so the comparison
    checks value structure, not specific keys.
    """
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, int):
        return "int"
    if isinstance(obj, float):
        return "float"
    if isinstance(obj, str):
        return "str"
    if isinstance(obj, list):
        if not obj:
            return ["empty_list"]
        # Assumes homogeneous lists (all elements same type), which holds for
        # the hypercache JSON schema. Only the first element is inspected.
        return [_extract_schema(obj[0])]
    if isinstance(obj, dict):
        if not obj:
            return {}
        # Dicts with all-numeric keys are ID-keyed maps, not fixed schemas.
        # Derive the map value schema from the first informative (non-empty-list) value
        # so that a breaking type change in non-empty entries isn't masked by leading
        # empty lists (e.g. transitive_deps: {"1": [], "4": [2]}).
        if all(k.isdigit() for k in obj.keys()):
            map_schema = None
            fallback_schema = None
            for val in obj.values():
                candidate = _extract_schema(val)
                if fallback_schema is None:
                    fallback_schema = candidate
                if isinstance(candidate, list) and candidate and candidate[0] == "empty_list":
                    continue
                map_schema = candidate
                break
            return {"<map>": map_schema if map_schema is not None else fallback_schema}
        return {k: _extract_schema(v) for k, v in sorted(obj.items())}
    return type(obj).__name__


def _compare_schemas(fixture_schema: Any, result_schema: Any, path: str = "") -> list[str]:
    """Compare two type skeletons and return human-readable diffs."""
    diffs: list[str] = []
    # If the fixture declares a field as null, the serializer must also return null.
    # This prevents null in the fixture from acting as a wildcard that accepts any
    # non-null type, which would allow breaking type changes on nullable fields to
    # slip through undetected (e.g. changing an Option<i32> field to emit a string).
    if fixture_schema == "null":
        if result_schema != "null":
            diffs.append(f"Fixture expects null at `{path}` but serializer returned {result_schema}")
        return diffs
    if result_schema == "null":
        diffs.append(f"Fixture expects non-null at `{path}` ({fixture_schema}) but serializer returned null")
        return diffs
    if type(fixture_schema) is not type(result_schema):
        diffs.append(f"Type mismatch at `{path}`: fixture={fixture_schema}, serializer={result_schema}")
        return diffs
    if isinstance(fixture_schema, dict):
        all_keys = set(fixture_schema.keys()) | set(result_schema.keys())
        for key in sorted(all_keys):
            child_path = f"{path}.{key}" if path else key
            if key not in result_schema:
                diffs.append(f"Key `{child_path}` in fixture but not in serializer output")
            elif key not in fixture_schema:
                diffs.append(f"Key `{child_path}` in serializer output but not in fixture")
            else:
                diffs.extend(_compare_schemas(fixture_schema[key], result_schema[key], child_path))
    elif isinstance(fixture_schema, list) and fixture_schema:
        # If the serializer returned an empty list we can't check element type
        if result_schema[0] == "empty_list":
            return diffs
        diffs.extend(_compare_schemas(fixture_schema[0], result_schema[0], f"{path}[]"))
    elif fixture_schema != result_schema:
        diffs.append(f"Type mismatch at `{path}`: fixture={fixture_schema}, serializer={result_schema}")
    return diffs


class TestExtractSchema:
    @parameterized.expand(
        [
            ("none", None, "null"),
            ("bool_true", True, "bool"),
            ("bool_false", False, "bool"),
            ("int", 42, "int"),
            ("float", 3.14, "float"),
            ("str", "hi", "str"),
            ("empty_list", [], ["empty_list"]),
            ("list_of_int", [1, 2], ["int"]),
            ("empty_dict", {}, {}),
            ("simple_dict", {"a": 1}, {"a": "int"}),
            ("map_skips_empty", {"1": [], "2": [3]}, {"<map>": ["int"]}),
            ("map_all_empty", {"1": [], "2": []}, {"<map>": ["empty_list"]}),
        ]
    )
    def test_extract_schema(self, _name: str, obj: Any, expected: Any):
        assert _extract_schema(obj) == expected

    @parameterized.expand(
        [
            ("null_match", "null", "null", []),
            ("null_vs_str", "null", "str", ["Fixture expects null at `root` but serializer returned str"]),
            ("str_vs_null", "str", "null", ["Fixture expects non-null at `root` (str) but serializer returned null"]),
            ("int_vs_float", "int", "float", ["Type mismatch at `root`: fixture=int, serializer=float"]),
            ("empty_list_compat_rhs", ["int"], ["empty_list"], []),
            (
                "empty_list_compat_lhs",
                ["empty_list"],
                ["str"],
                ["Type mismatch at `root[]`: fixture=empty_list, serializer=str"],
            ),
            (
                "extra_key",
                {"a": "int"},
                {"a": "int", "b": "str"},
                ["Key `root.b` in serializer output but not in fixture"],
            ),
            ("matching_dict", {"a": "int"}, {"a": "int"}, []),
        ]
    )
    def test_compare_schemas(self, _name: str, fixture_schema: Any, result_schema: Any, expected_diffs: list[str]):
        diffs = _compare_schemas(fixture_schema, result_schema, "root")
        assert diffs == expected_diffs


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestServiceFlagsDataFormat(BaseTest):
    """Test that cached data format matches service expectations."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def test_serializer_output_matches_fixture_schema(self):
        """Golden fixture validation: Python serializer output must match the fixture schema.

        Recursively compares the type skeleton (keys + value types at every nesting
        level) of the fixture against actual serializer output. If this test fails,
        update the golden fixture and verify Rust tests pass.
        """
        fixture_path = _REPO_ROOT / "rust" / "feature-flags" / "tests" / "fixtures" / "hypercache_contract.json"
        fixture = json.loads(fixture_path.read_text())

        # --- Create test data mirroring the fixture flag variants ---

        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            created_by=self.user,
            version=1,
            count=42,
            filters={
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {"key": "email", "value": "test@example.com", "type": "person", "operator": "exact"}
                            ],
                        }
                    ],
                }
            },
            last_backfill_person_properties_at=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
            last_backfill_events_at=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
            last_realtime_cohort_calculation_at=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
        )

        # 1) full-flag: exercises all optional nested structures.
        # Every nullable field that has a typed schema should be non-null here
        # so _compare_schemas can verify its type.
        full_flag = FeatureFlag.objects.create(
            team=self.team,
            key="full-flag",
            name="Full feature flag",
            created_by=self.user,
            ensure_experience_continuity=True,
            version=3,
            evaluation_runtime="all",
            bucketing_identifier="device_id",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "email", "value": "test@example.com", "type": "person", "operator": "exact"}
                        ],
                        "rollout_percentage": 50,
                        "variant": None,
                    }
                ],
                "multivariate": {
                    "variants": [
                        {"key": "control", "name": "Control", "rollout_percentage": 50},
                        {"key": "test", "name": "Test", "rollout_percentage": 50},
                    ]
                },
                "payloads": {"control": "payload-value"},
                "super_groups": [
                    {
                        "properties": [
                            {
                                "key": "$feature_enrollment/full-flag",
                                "type": "person",
                                "value": ["true"],
                                "operator": "exact",
                            }
                        ],
                        "rollout_percentage": None,
                        "variant": None,
                    }
                ],
                "feature_enrollment": True,
                "holdout": {"id": 42, "exclusion_percentage": 10.0},
                "aggregation_group_type_index": None,
            },
        )

        # Attach evaluation contexts to full-flag
        for ctx_name in ["docs-page", "marketing-site"]:
            ctx, _ = EvaluationContext.objects.get_or_create(team=self.team, name=ctx_name)
            FeatureFlagEvaluationContext.objects.create(feature_flag=full_flag, evaluation_context=ctx)

        # 2) minimal-flag: only required fields, empty/null optionals
        minimal_flag = FeatureFlag.objects.create(
            team=self.team,
            key="minimal-flag",
            name="",
            created_by=self.user,
            version=1,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100, "variant": None}],
                "multivariate": None,
                "payloads": {},
            },
        )

        # 3) cohort-flag: cohort-type property
        FeatureFlag.objects.create(
            team=self.team,
            key="cohort-flag",
            name="Cohort flag",
            created_by=self.user,
            version=1,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [
                    {
                        "properties": [{"key": "id", "value": cohort.id, "type": "cohort", "operator": "in"}],
                        "rollout_percentage": 100,
                        "variant": None,
                    }
                ],
                "multivariate": None,
                "payloads": {},
            },
        )

        # 4) dependent-flag: flag-type property with label
        FeatureFlag.objects.create(
            team=self.team,
            key="dependent-flag",
            name="Flag with dependency",
            created_by=self.user,
            version=2,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": str(minimal_flag.id),
                                "label": "minimal-flag",
                                "operator": "flag_evaluates_to",
                                "type": "flag",
                                "value": True,
                            }
                        ],
                        "rollout_percentage": 100,
                        "variant": None,
                    }
                ],
                "multivariate": None,
                "payloads": {},
            },
        )

        # 5) missing-dep-flag: depends on a flag that doesn't exist,
        # exercises flags_with_missing_deps element type (int)
        FeatureFlag.objects.create(
            team=self.team,
            key="missing-dep-flag",
            name="Flag with missing dependency",
            created_by=self.user,
            version=1,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": "99999",
                                "label": "nonexistent-flag",
                                "operator": "flag_evaluates_to",
                                "type": "flag",
                                "value": True,
                            }
                        ],
                        "rollout_percentage": 100,
                        "variant": None,
                    }
                ],
                "multivariate": None,
                "payloads": {},
            },
        )

        # 6) referenced-disabled-flag: inactive but referenced by 7), so both writers
        # keep the row and blank its filters. Created with real targeting so the
        # fixture's empty shape proves the blank, not an empty input.
        referenced_disabled = FeatureFlag.objects.create(
            team=self.team,
            key="referenced-disabled-flag",
            name="Referenced disabled flag",
            created_by=self.user,
            active=False,
            version=1,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100, "variant": None}],
                "multivariate": None,
                "payloads": {},
            },
        )

        # 7) disabled-dependent-flag: active, its condition points at 6)
        FeatureFlag.objects.create(
            team=self.team,
            key="disabled-dependent-flag",
            name="Dependent on disabled flag",
            created_by=self.user,
            version=1,
            evaluation_runtime="all",
            bucketing_identifier=None,
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": str(referenced_disabled.id),
                                "label": "referenced-disabled-flag",
                                "operator": "flag_evaluates_to",
                                "type": "flag",
                                "value": False,
                            }
                        ],
                        "rollout_percentage": 100,
                        "variant": None,
                    }
                ],
                "multivariate": None,
                "payloads": {},
            },
        )

        result = _get_feature_flags_for_service(self.team)

        # --- Deep recursive schema comparison ---

        all_diffs: list[str] = []

        # Top-level keys
        fixture_top = set(fixture.keys())
        result_top = set(result.keys())
        if fixture_top != result_top:
            if fixture_top - result_top:
                all_diffs.append(f"Top-level keys in fixture but not in serializer: {sorted(fixture_top - result_top)}")
            if result_top - fixture_top:
                all_diffs.append(f"Top-level keys in serializer but not in fixture: {sorted(result_top - fixture_top)}")

        # Per-flag comparison by key — guard against KeyError when "flags" is missing
        # (missing-key diffs are already recorded above; we continue to collect other diffs)
        if "flags" in fixture and "flags" in result:
            fixture_flags_by_key = {f["key"]: f for f in fixture["flags"]}
            result_flags_by_key = {f["key"]: f for f in result["flags"]}

            fixture_keys = set(fixture_flags_by_key.keys())
            result_keys = set(result_flags_by_key.keys())
            missing = fixture_keys - result_keys
            extra = result_keys - fixture_keys
            if missing:
                all_diffs.append(f"Fixture flag keys not in serializer output: {sorted(missing)}")
            if extra:
                all_diffs.append(f"Serializer flag keys not in fixture: {sorted(extra)}")
            for key in sorted(fixture_keys & result_keys):
                all_diffs.extend(
                    _compare_schemas(
                        _extract_schema(fixture_flags_by_key[key]),
                        _extract_schema(result_flags_by_key[key]),
                        f"flags[key={key}]",
                    )
                )

        # evaluation_metadata
        if "evaluation_metadata" in fixture and "evaluation_metadata" in result:
            all_diffs.extend(
                _compare_schemas(
                    _extract_schema(fixture["evaluation_metadata"]),
                    _extract_schema(result["evaluation_metadata"]),
                    "evaluation_metadata",
                )
            )

        # cohorts
        assert result.get("cohorts"), "Expected cohorts in serializer output (flags reference a cohort)"
        if "cohorts" in fixture and "cohorts" in result:
            assert len(result["cohorts"]) == len(fixture["cohorts"]), (
                f"Cohort count mismatch: fixture has {len(fixture['cohorts'])}, serializer has {len(result['cohorts'])}"
            )
            for i, (f_cohort, r_cohort) in enumerate(zip(fixture["cohorts"], result["cohorts"])):
                all_diffs.extend(
                    _compare_schemas(
                        _extract_schema(f_cohort),
                        _extract_schema(r_cohort),
                        f"cohorts[{i}]",
                    )
                )

        assert not all_diffs, (
            "\n"
            + "=" * 78
            + "\n"
            + " WARNING: HYPERCACHE BOUNDARY CONTRACT VIOLATION\n"
            + "=" * 78
            + "\n\n"
            + f"  {len(all_diffs)} schema difference(s) between the Python serializer and\n"
            + "  the golden fixture used by the Rust feature-flags service:\n\n"
            + "\n".join(f"    - {d}" for d in all_diffs)
            + "\n\n"
            + "-" * 78
            + "\n"
            + "  DO NOT just update the fixture to make this test green.\n"
            + "  The Rust service deserializes this data — a schema change can\n"
            + "  break flag evaluation in production.\n\n"
            + "  Before proceeding, consider:\n"
            + "    1. Is the change backwards-compatible? (adding a new nullable\n"
            + "       field is usually safe; renaming/removing a field is not)\n"
            + "    2. Do you need a phased rollout? (deploy Rust changes first\n"
            + "       so the new schema is understood before Python writes it)\n"
            + "    3. Will the cache need re-warming? (old cached payloads will\n"
            + "       still have the previous shape until they expire or are\n"
            + "       invalidated)\n\n"
            + "  Once you have a plan:\n"
            + "    - Update the fixture: rust/feature-flags/tests/fixtures/hypercache_contract.json\n"
            + "    - Verify Rust tests: cargo test -p feature-flags test_hypercache_contract\n"
            + "=" * 78
        )

    def test_flag_data_serializes_to_json(self):
        """Test that flag data can be serialized to JSON (for Redis/S3 storage)."""
        FeatureFlag.objects.create(
            team=self.team,
            key="json-test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = _get_feature_flags_for_service(self.team)

        # Should serialize without errors
        json_str = json.dumps(result)
        assert json_str is not None

        # Should deserialize back to same structure
        deserialized = json.loads(json_str)
        assert "flags" in deserialized
        assert len(deserialized["flags"]) == 1
        assert deserialized["flags"][0]["key"] == "json-test-flag"


class TestCacheStats(BaseTest):
    """Test cache statistics functionality."""

    @patch("posthog.storage.hypercache_manager.get_client")
    def test_get_cache_stats_basic(self, mock_get_client):
        """Test basic cache stats gathering with Redis pipelining."""
        from products.feature_flags.backend.flags_cache import get_cache_stats

        # Mock Redis client with pipelining support
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis

        # scan_iter is called twice: once for TTL collection, once for memory sampling
        # Each call needs to return a fresh iterator
        mock_redis.scan_iter.side_effect = [
            iter(
                [
                    b"cache/teams/1/feature_flags/flags.json",
                    b"cache/teams/2/feature_flags/flags.json",
                ]
            ),  # TTL scan
            iter(
                [
                    b"cache/teams/1/feature_flags/flags.json",
                    b"cache/teams/2/feature_flags/flags.json",
                ]
            ),  # Memory scan
        ]

        # Mock pipeline for batched operations
        mock_pipeline = MagicMock()
        mock_redis.pipeline.return_value = mock_pipeline
        mock_pipeline.execute.side_effect = [
            [3600, 86400],  # TTL results: 1 hour, 1 day
            [1024, 2048],  # Memory usage results
        ]

        # Mock zcard for expiry tracking count
        mock_redis.zcard.return_value = 2

        with patch("posthog.models.team.team.Team.objects.count", return_value=5):
            stats = get_cache_stats()

        self.assertEqual(stats["total_cached"], 2)
        self.assertEqual(stats["total_teams"], 5)
        self.assertEqual(stats["expiry_tracked"], 2)
        self.assertEqual(stats["ttl_distribution"]["expires_1h"], 1)
        self.assertEqual(stats["ttl_distribution"]["expires_24h"], 1)
        self.assertEqual(stats["size_statistics"]["sample_count"], 2)
        self.assertEqual(stats["size_statistics"]["avg_size_bytes"], 1536)  # (1024 + 2048) / 2


class TestGetTeamsWithExpiringCaches(BaseTest):
    """Test get_teams_with_expiring_flags_caches functionality."""

    @patch("posthog.storage.cache_expiry_manager.get_client")
    @patch("posthog.storage.cache_expiry_manager.time")
    def test_returns_teams_with_expiring_ttl(self, mock_time, mock_get_client):
        """Teams with expiration timestamp < threshold should be returned."""
        from products.feature_flags.backend.flags_cache import (
            FLAGS_CACHE_EXPIRY_SORTED_SET,
            get_teams_with_expiring_flags_caches,
        )

        team1 = self.team
        team2 = Team.objects.create(
            organization=self.organization,
            name="Team 2",
        )

        # Mock current time and Redis sorted set query
        mock_time.time.return_value = 1000000
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis

        # Return teams expiring within next 24 hours
        mock_redis.zrangebyscore.return_value = [
            str(team1.id).encode(),
            str(team2.id).encode(),
        ]

        result = get_teams_with_expiring_flags_caches(ttl_threshold_hours=24)

        # Both teams have expiring caches
        self.assertEqual(len(result), 2)
        self.assertIn(team1, result)
        self.assertIn(team2, result)

        # Verify sorted set query was called correctly
        mock_redis.zrangebyscore.assert_called_once_with(
            FLAGS_CACHE_EXPIRY_SORTED_SET,
            "-inf",
            1000000 + (24 * 3600),  # current_time + 24 hours
            start=0,
            num=5000,
        )

    @patch("posthog.storage.cache_expiry_manager.get_client")
    @patch("posthog.storage.cache_expiry_manager.time")
    def test_skips_teams_with_fresh_ttl(self, mock_time, mock_get_client):
        """Teams with expiration timestamp > threshold should not be returned."""
        from products.feature_flags.backend.flags_cache import get_teams_with_expiring_flags_caches

        # Mock Redis sorted set returning empty (no teams expiring soon)
        mock_time.time.return_value = 1000000
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis
        mock_redis.zrangebyscore.return_value = []  # No teams expiring within threshold

        result = get_teams_with_expiring_flags_caches(ttl_threshold_hours=24)

        # No teams returned
        self.assertEqual(len(result), 0)

    @patch("posthog.storage.cache_expiry_manager.get_client")
    def test_returns_empty_when_no_expiring_caches(self, mock_get_client):
        """Should return empty list when sorted set is empty."""
        from products.feature_flags.backend.flags_cache import get_teams_with_expiring_flags_caches

        # Mock Redis to return empty sorted set
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis
        mock_redis.zrangebyscore.return_value = []

        result = get_teams_with_expiring_flags_caches(ttl_threshold_hours=24)

        self.assertEqual(len(result), 0)

    @patch("posthog.storage.cache_expiry_manager.get_client")
    def test_uses_correct_redis_url(self, mock_get_client):
        """Test that get_client is called with FLAGS_REDIS_URL, not default REDIS_URL.

        This is a regression test for a bug where cache_expiry_manager was using
        the default Redis database (0) instead of the dedicated flags cache database (1).
        """
        from products.feature_flags.backend.flags_cache import (
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
            get_teams_with_expiring_caches,
        )

        # Mock Redis to return empty sorted set
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis
        mock_redis.zrangebyscore.return_value = []

        get_teams_with_expiring_caches(FLAGS_HYPERCACHE_MANAGEMENT_CONFIG, ttl_threshold_hours=24)

        # Verify get_client was called with the hypercache's redis_url
        mock_get_client.assert_called_once_with(FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.hypercache.redis_url)


@override_settings(FLAGS_REDIS_URL="redis://test:6379/0")
class TestBatchOperations(BaseTest):
    """Test batch operations for flags cache."""

    @patch("products.feature_flags.backend.flags_cache.refresh_expiring_caches")
    def test_refresh_expiring_caches(self, mock_refresh):
        """Test refreshing expiring caches calls generic function."""
        from products.feature_flags.backend.flags_cache import (
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
            refresh_expiring_flags_caches,
        )

        mock_refresh.return_value = CacheRefreshCounts(successful=2, failed=0)

        counts = refresh_expiring_flags_caches(ttl_threshold_hours=24)

        # Should return result from generic function
        self.assertEqual(counts.successful, 2)
        self.assertEqual(counts.failed, 0)

        # Should call generic refresh_expiring_caches with correct config, and take the
        # pacing for routed teams from settings rather than pinning it in code.
        mock_refresh.assert_called_once_with(
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
            24,
            settings.FLAGS_CACHE_REFRESH_LIMIT,
            pacing=RefreshPacing(
                chunk_size=settings.FLAGS_CACHE_REFRESH_KAFKA_CHUNK_SIZE,
                delay_seconds=settings.FLAGS_CACHE_REFRESH_KAFKA_CHUNK_DELAY_SECONDS,
                window_seconds=settings.FLAGS_CACHE_REFRESH_KAFKA_WINDOW_SECONDS,
            ),
        )

    @patch("posthog.storage.hypercache.get_client")
    @patch("posthog.storage.hypercache.time")
    def test_warm_without_stagger_tracks_expiry_with_default_ttl(self, mock_time, mock_get_client):
        """Test that expiry tracking happens even when stagger_ttl=False (uses batch path)."""
        from posthog.storage.hypercache_manager import warm_caches

        from products.feature_flags.backend.flags_cache import (
            FLAGS_CACHE_EXPIRY_SORTED_SET,
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
        )

        # Create a flag so batch loading succeeds
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        mock_time.time.return_value = 1000000
        mock_redis = MagicMock()
        mock_get_client.return_value = mock_redis

        # Call warm WITHOUT staggering (ttl_seconds will be None in batch path)
        warm_caches(
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG,
            stagger_ttl=False,  # This should still track expiry!
            batch_size=1,
            team_ids=[self.team.id],  # Ensure we warm only self.team
        )

        # Should have tracked expiry with default TTL
        mock_redis.zadd.assert_called()
        call_args = mock_redis.zadd.call_args

        # Verify it was added to the correct sorted set
        self.assertEqual(call_args[0][0], FLAGS_CACHE_EXPIRY_SORTED_SET)

        # Verify the TTL is the default (since stagger_ttl=False)
        team_id_str = str(self.team.id)
        expiry_timestamp = call_args[0][1][team_id_str]
        expected_expiry = 1000000 + settings.FLAGS_CACHE_TTL
        self.assertEqual(expiry_timestamp, expected_expiry)


@override_settings(
    FLAGS_REDIS_URL="redis://test:6379/0",
    CACHES={
        **settings.CACHES,
        "flags_dedicated": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "flags-test",
        },
    },
)
class TestManagementCommands(BaseTest):
    """Test management commands for flags cache."""

    @patch("posthog.management.commands.analyze_flags_cache_sizes._get_feature_flags_for_teams_batch")
    def test_analyze_command(self, mock_batch_get_flags):
        """Test analyze_flags_cache_sizes command."""
        from django.core.management import call_command

        # Mock flags data
        mock_batch_get_flags.return_value = {
            self.team.id: {
                "flags": [
                    {
                        "id": 1,
                        "team_id": self.team.id,
                        "key": "test-flag",
                        "name": "Test Flag",
                        "active": True,
                        "deleted": False,
                        "filters": {},
                    }
                ]
            }
        }

        # Call command - should complete without error
        call_command("analyze_flags_cache_sizes", "--sample-size=1")

        # Should have called the batch function
        mock_batch_get_flags.assert_called()

    def test_verify_command(self):
        """Test verify_flags_cache command."""
        from io import StringIO

        from django.core.management import call_command

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Call command with specific team
        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # Should show verification results
        self.assertIn("Verification Results", output)
        self.assertIn("Total teams verified: 1", output)

    def test_warm_command_specific_teams(self):
        """Test warm_flags_cache command with specific teams."""
        from io import StringIO

        from django.core.management import call_command

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Call command with specific team
        out = StringIO()
        call_command("warm_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # Should show warming results
        self.assertIn("Flags cache warm completed", output)
        self.assertIn("Total teams: 1", output)
        self.assertIn("Successful: 1", output)

    def test_analyze_command_validates_sample_size_too_small(self):
        """Test analyze command rejects sample_size < 1."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=0", stdout=out)

        output = out.getvalue()
        self.assertIn("must be at least 1", output)

    def test_analyze_command_validates_sample_size_too_large(self):
        """Test analyze command rejects sample_size > 10000."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=10001", stdout=out)

        output = out.getvalue()
        self.assertIn("cannot exceed 10000", output)

    def test_verify_command_validates_sample_too_small(self):
        """Test verify command rejects sample < 1."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("verify_flags_cache", "--sample=0", stdout=out)

        output = out.getvalue()
        self.assertIn("must be at least 1", output)

    def test_verify_command_validates_sample_too_large(self):
        """Test verify command rejects sample > 10000."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("verify_flags_cache", "--sample=10001", stdout=out)

        output = out.getvalue()
        self.assertIn("cannot exceed 10000", output)

    @patch("posthog.storage.hypercache_manager.warm_caches")
    def test_warm_command_validates_batch_size_too_small(self, mock_warm):
        """Test warm command rejects batch_size < 1."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", "--batch-size=0", stdout=out)

        output = out.getvalue()
        self.assertIn("must be at least 1", output)
        mock_warm.assert_not_called()

    @patch("posthog.storage.hypercache_manager.warm_caches")
    def test_warm_command_validates_batch_size_too_large(self, mock_warm):
        """Test warm command rejects batch_size > 5000."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", "--batch-size=5001", stdout=out)

        output = out.getvalue()
        self.assertIn("cannot be greater than 5000", output)
        mock_warm.assert_not_called()

    @patch("posthog.storage.hypercache_manager.warm_caches")
    def test_warm_command_validates_ttl_days_too_small(self, mock_warm):
        """Test warm command rejects min_ttl_days < 1."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", "--min-ttl-days=0", stdout=out)

        output = out.getvalue()
        self.assertIn("must be at least 1", output)
        mock_warm.assert_not_called()

    @patch("posthog.storage.hypercache_manager.warm_caches")
    def test_warm_command_validates_ttl_days_too_large(self, mock_warm):
        """Test warm command rejects max_ttl_days > 30."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", "--max-ttl-days=31", stdout=out)

        output = out.getvalue()
        self.assertIn("cannot be greater than 30 days", output)
        mock_warm.assert_not_called()

    @patch("posthog.storage.hypercache_manager.warm_caches")
    def test_warm_command_validates_min_greater_than_max_ttl(self, mock_warm):
        """Test warm command rejects min_ttl_days > max_ttl_days."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", "--min-ttl-days=10", "--max-ttl-days=5", stdout=out)

        output = out.getvalue()
        self.assertIn("cannot be greater than", output)
        mock_warm.assert_not_called()

    # Comprehensive tests for analyze_flags_cache_sizes

    @patch("products.feature_flags.backend.flags_cache._get_feature_flags_for_teams_batch")
    def test_analyze_percentile_calculation(self, mock_batch_get_flags):
        """Test that percentile calculation is accurate."""
        from io import StringIO

        from django.core.management import call_command

        # Create multiple teams with varying flag counts to test percentile calculation
        teams = [self.team]
        for i in range(9):  # Total 10 teams
            team = Team.objects.create(organization=self.organization, name=f"Team {i}")
            teams.append(team)

        # Mock flags with different sizes
        mock_batch_get_flags.return_value = {
            team.id: {
                "flags": [
                    {
                        "id": j,
                        "team_id": team.id,
                        "key": f"flag-{j}",
                        "name": f"Flag {j}",
                        "active": True,
                        "deleted": False,
                        "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                    }
                    for j in range((i + 1) * 10)  # 10, 20, 30... flags per team
                ]
            }
            for i, team in enumerate(teams)
        }

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=10", stdout=out)

        output = out.getvalue()
        # Should show P95 and P99 values
        self.assertIn("P95:", output)
        self.assertIn("P99:", output)
        # Should show flag counts
        self.assertIn("Flag counts per team:", output)

    def test_analyze_no_teams_in_database(self):
        """Test analyze command handles empty database gracefully."""
        from io import StringIO

        from django.core.management import call_command

        # Delete all teams
        Team.objects.all().delete()

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=100", stdout=out)

        output = out.getvalue()
        self.assertIn("No teams found", output)

    @patch("posthog.management.commands.analyze_flags_cache_sizes._get_feature_flags_for_teams_batch")
    def test_analyze_detailed_field_analysis(self, mock_batch_get_flags):
        """Test analyze command with --detailed flag shows field breakdown."""
        from io import StringIO

        from django.core.management import call_command

        # Delete all other teams so our test team is the only one selected
        Team.objects.exclude(id=self.team.id).delete()

        # Mock flags with various field sizes
        mock_batch_get_flags.return_value = {
            self.team.id: {
                "flags": [
                    {
                        "id": 1,
                        "team_id": self.team.id,
                        "key": "test-flag",
                        "name": "Test Flag",
                        "active": True,
                        "deleted": False,
                        "filters": {
                            "groups": [
                                {
                                    "properties": [{"key": "email", "value": "test@example.com", "type": "person"}],
                                    "rollout_percentage": 100,
                                }
                            ]
                        },
                    }
                ]
            }
        }

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=1", "--detailed", stdout=out)

        output = out.getvalue()
        # Should show field-level breakdown
        self.assertIn("FLAG FIELD SIZE ANALYSIS", output)
        self.assertIn("Largest flag fields", output)

    @patch("products.feature_flags.backend.flags_cache._get_feature_flags_for_teams_batch")
    def test_analyze_compression_ratio(self, mock_batch_get_flags):
        """Test that compression ratios are calculated correctly."""
        from io import StringIO

        from django.core.management import call_command

        mock_batch_get_flags.return_value = {
            self.team.id: {
                "flags": [
                    {
                        "id": 1,
                        "team_id": self.team.id,
                        "key": "test-flag",
                        "name": "Test Flag with a long name that should compress well" * 10,
                        "active": True,
                        "deleted": False,
                        "filters": {},
                    }
                ]
            }
        }

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=1", stdout=out)

        output = out.getvalue()
        # Should show compression ratios
        self.assertIn("Compression ratios:", output)
        self.assertIn(":1", output)  # Ratio format like "3.5:1"

    # Comprehensive tests for warm_flags_cache

    def test_warm_all_teams_success(self):
        """Test warming all teams completes successfully."""
        from io import StringIO

        from django.core.management import call_command

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        out = StringIO()
        call_command("warm_flags_cache", "--batch-size=50", stdout=out)

        output = out.getvalue()
        self.assertIn("successful", output.lower())
        self.assertIn("Batch size: 50", output)

    def test_warm_batch_processing_with_failures(self):
        """Test warm command reports partial failures correctly."""
        from io import StringIO

        from unittest.mock import patch

        from django.core.management import call_command

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Make the cache write fail by mocking set_cache_value to raise an exception
        call_count = 0

        def failing_set_cache(team, value, **kwargs):
            nonlocal call_count
            call_count += 1
            # Fail to simulate a cache write error
            raise Exception("Cache write failed")

        # Mock the hypercache's set_cache_value to fail
        with patch(
            "products.feature_flags.backend.flags_cache.flags_hypercache.set_cache_value", side_effect=failing_set_cache
        ):
            out = StringIO()
            call_command("warm_flags_cache", stdout=out)

            output = out.getvalue()
            # Should show failed count
            self.assertIn("Failed:", output)
            self.assertIn("1", output)  # 1 team failed

    def test_warm_staggered_ttl_range(self):
        """Test that TTL staggering parameters are passed correctly."""
        from io import StringIO

        from django.core.management import call_command

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        out = StringIO()
        call_command("warm_flags_cache", "--min-ttl-days=3", "--max-ttl-days=10", stdout=out)

        output = out.getvalue()
        # Should show TTL range in output
        self.assertIn("TTL range: 3-10 days", output)

    @patch("products.feature_flags.backend.flags_cache.update_flags_cache")
    def test_warm_missing_team_ids_warning(self, mock_update):
        """Test that warming with non-existent team IDs shows warning."""
        from io import StringIO

        from django.core.management import call_command

        mock_update.return_value = True

        out = StringIO()
        call_command("warm_flags_cache", "--team-ids", str(self.team.id), "99999", "88888", stdout=out)

        output = out.getvalue()
        self.assertIn("Warning", output)
        self.assertIn("99999", output)
        self.assertIn("88888", output)

    # Comprehensive tests for verify_flags_cache

    @override_settings(FLAGS_CACHE_VERIFICATION_GRACE_PERIOD_MINUTES=0)
    def test_verify_cache_miss_detection_and_fix(self):
        """Test that cache misses are detected and can be fixed."""
        from io import StringIO

        from django.core.management import call_command

        from products.feature_flags.backend.flags_cache import clear_flags_cache

        # Clear any cache from previous tests
        clear_flags_cache(self.team, kinds=["redis", "s3"])

        # Create a real flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--fix", stdout=out)

        output = out.getvalue()
        # The cache starts empty, so this is a CACHE_MISS (no cache entry exists)
        # This is correct regardless of whether the team has 0 or N flags in DB
        self.assertIn("CACHE_MISS", output)
        self.assertIn("FIXED", output)
        self.assertIn("Cache fixes applied:  1", output)

    @override_settings(FLAGS_CACHE_VERIFICATION_GRACE_PERIOD_MINUTES=0)
    def test_verify_cache_mismatch_detection_and_fix(self):
        """Test that cache mismatches are detected and fixed."""
        from io import StringIO

        from django.core.management import call_command

        from products.feature_flags.backend.flags_cache import update_flags_cache

        # Create a real flag
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Warm the cache first
        update_flags_cache(self.team)

        # Modify the flag (creates a mismatch)
        flag.key = "modified-flag"
        flag.save()

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--fix", stdout=out)

        output = out.getvalue()
        self.assertIn("DATA_MISMATCH", output)
        self.assertIn("FIXED", output)

    def test_verify_cache_detects_evaluation_context_rename(self):
        """Test that verification detects when an evaluation context is renamed."""
        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags
        from products.feature_flags.backend.models.evaluation_context import (
            EvaluationContext,
            FeatureFlagEvaluationContext,
        )

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        # Out of alphabetical order on purpose. The assertions below also cover the sort that
        # ArrayAgg(distinct=True) applies, which the Rust builder matches with
        # ARRAY_AGG(DISTINCT ...). Remove distinct=True and the two write different arrays.
        ctx = EvaluationContext.objects.create(team=self.team, name="zulu-context")
        other_ctx = EvaluationContext.objects.create(team=self.team, name="alpha-context")
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=ctx)
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=other_ctx)

        # Warm the cache
        update_flags_cache(self.team)

        # Rename the context directly in DB (bypassing signals to simulate stale cache)
        EvaluationContext.objects.filter(id=ctx.id).update(name="mike-context")

        # Verify should detect the mismatch
        result = verify_team_flags(self.team, verbose=True)

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(len(result["diffs"]), 1)
        self.assertEqual(result["diffs"][0]["type"], "FIELD_MISMATCH")
        self.assertIn("evaluation_contexts", result["diffs"][0]["diff_fields"])

        field_diffs = result["diffs"][0]["field_diffs"]
        eval_tag_diff = next(d for d in field_diffs if d["field"] == "evaluation_contexts")
        self.assertEqual(eval_tag_diff["cached_value"], ["alpha-context", "zulu-context"])
        self.assertEqual(eval_tag_diff["db_value"], ["alpha-context", "mike-context"])

        # Mismatch result should include db_data for cache fix optimization
        self.assertIn("db_data", result)
        self.assertIsInstance(result["db_data"], dict)

    @parameterized.expand(
        [
            (
                "extra_key_in_cache_is_tolerated",
                lambda flag: flag.__setitem__("legacy_field_that_no_longer_exists", True),
                "match",
                None,
            ),
            (
                "missing_key_in_cache_still_flagged",
                lambda flag: flag.pop("filters"),
                "mismatch",
                "filters",
            ),
        ]
    )
    def test_verify_handles_key_drift_between_cache_and_db(
        self, _name, mutate_cached_flag, expected_status, expected_diff_field
    ):
        """The DB serialization is the source of truth: stale extras in the
        cache must be ignored (otherwise a benign serializer field removal
        rewrites every team's cache), but a key the DB has and the cache
        doesn't is a real divergence and must still be flagged."""
        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)

        cached_data, _source = flags_hypercache.get_from_cache_with_source(self.team)
        assert cached_data is not None
        assert len(cached_data["flags"]) == 1
        mutate_cached_flag(cached_data["flags"][0])
        flags_hypercache.set_cache_value(self.team, cached_data)

        result = verify_team_flags(self.team, verbose=True)

        self.assertEqual(result["status"], expected_status)
        if expected_diff_field is not None:
            field_mismatches = [d for d in result["diffs"] if d["type"] == "FIELD_MISMATCH"]
            self.assertEqual(len(field_mismatches), 1)
            self.assertIn(expected_diff_field, field_mismatches[0]["diff_fields"])

    def test_verify_miss_includes_db_data(self):
        """Test that cache miss result includes db_data for direct cache write."""
        from products.feature_flags.backend.flags_cache import clear_flags_cache, verify_team_flags

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        clear_flags_cache(self.team, kinds=["redis", "s3"])

        result = verify_team_flags(self.team)

        self.assertEqual(result["status"], "miss")
        self.assertIn("db_data", result)
        self.assertIsInstance(result["db_data"], dict)
        self.assertIn("flags", result["db_data"])

    def test_verify_detects_missing_evaluation_metadata(self):
        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Warm the cache normally (includes evaluation_metadata)
        update_flags_cache(self.team)

        # Simulate a pre-evaluation_metadata cache entry by removing the key
        cached_data, _source = flags_hypercache.get_from_cache_with_source(self.team)
        assert cached_data is not None
        del cached_data["evaluation_metadata"]
        flags_hypercache.set_cache_value(self.team, cached_data)

        result = verify_team_flags(self.team)

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["issue"], "MISSING_EVALUATION_METADATA")
        self.assertIn("db_data", result)
        self.assertIn("evaluation_metadata", result["db_data"])

    def test_verify_detects_missing_etag(self):
        """Without an etag, the Rust in-memory cache bypasses every request via
        the etag_missing branch. The verifier must surface this as a counted
        mismatch so the regression class cannot recur silently."""
        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Warm the cache normally (writes payload + etag together)
        update_flags_cache(self.team)
        assert flags_hypercache.get_etag(self.team) is not None

        # Simulate the regression class: payload present, etag absent.
        flags_hypercache.cache_client.delete(flags_hypercache.get_etag_key(self.team))
        assert flags_hypercache.get_etag(self.team) is None

        result = verify_team_flags(self.team)

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["issue"], "MISSING_ETAG")
        self.assertIn("db_data", result)

    def test_verify_missing_etag_takes_priority_over_data_drift(self):
        """Pin the verifier's priority: when a team has both a missing etag AND
        drifted cached flags, MISSING_ETAG is reported, not DATA_MISMATCH. The
        repair path writes db_data back and corrects both, so this is purely
        about which signal surfaces first."""
        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )
        update_flags_cache(self.team)

        # Drift the DB out of sync with the cache by bypassing signals.
        FeatureFlag.objects.filter(id=flag.id).update(
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]}
        )
        # And remove the etag key. Now both MISSING_ETAG and DATA_MISMATCH apply.
        flags_hypercache.cache_client.delete(flags_hypercache.get_etag_key(self.team))

        result = verify_team_flags(self.team)

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["issue"], "MISSING_ETAG")

    def test_verify_uses_batched_etag_no_extra_redis_get(self):
        """In the verifier hot path the etag must come from cache_batch_data, not
        from a per-team Redis GET. Otherwise verify_and_fix_flags_cache_task
        re-introduces an N+1 Redis round trip across ~hundreds of thousands of
        teams every 30 minutes — exactly the load this PR is trying to reduce."""
        from unittest.mock import patch

        from products.feature_flags.backend.flags_cache import update_flags_cache, verify_team_flags

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)

        # Pre-fetch the batch (one MGET) the way the verifier does.
        cache_batch_data = flags_hypercache.batch_get_from_cache([self.team])
        db_batch_data = {self.team.id: _get_feature_flags_for_service(self.team)}

        with patch.object(flags_hypercache, "get_etag") as m:
            result = verify_team_flags(
                self.team,
                db_batch_data=db_batch_data,
                cache_batch_data=cache_batch_data,
            )

        assert m.call_count == 0, "verifier hot path called get_etag per-team"
        # And the result is sane: etag was present in the batch, status matches.
        self.assertEqual(result["status"], "match")

    @override_settings(FLAGS_CACHE_VERIFICATION_GRACE_PERIOD_MINUTES=0)
    def test_verify_fix_failures_reported(self):
        """Test that fix failures are properly reported."""
        from io import StringIO

        from unittest.mock import patch

        from django.core.management import call_command

        # Create a real flag
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Make the hypercache update fail by mocking update_cache
        with patch("products.feature_flags.backend.flags_cache.flags_hypercache.update_cache", return_value=False):
            out = StringIO()
            call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--fix", stdout=out)

            output = out.getvalue()
            self.assertIn("Failed to fix", output)
            self.assertIn("Cache fixes failed:   1", output)

    @patch("products.feature_flags.backend.flags_cache.get_flags_from_cache")
    @patch("products.feature_flags.backend.flags_cache._get_feature_flags_for_teams_batch")
    def test_verify_with_sample(self, mock_batch_get_flags, mock_get_cache):
        """Test verify command with --sample parameter."""
        from io import StringIO

        from django.core.management import call_command

        # Create additional teams with flags so they appear in the scoped queryset
        for i in range(5):
            team = Team.objects.create(organization=self.organization, name=f"Team {i}")
            FeatureFlag.objects.create(
                team=team,
                key="test-flag",
                created_by=self.user,
                filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            )

        mock_get_cache.return_value = []
        mock_batch_get_flags.return_value = {}

        out = StringIO()
        call_command("verify_flags_cache", "--sample=3", stdout=out)

        output = out.getvalue()
        # Should verify exactly 3 teams (randomly sampled)
        self.assertIn("3", output)

    def test_verify_all_caches_match(self):
        """Test verify command when all caches are correct."""
        from io import StringIO

        from django.core.management import call_command

        from products.feature_flags.backend.flags_cache import update_flags_cache

        # Create a real flag
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Warm the cache so it matches
        update_flags_cache(self.team)

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # When cache matches, there are no issues
        self.assertIn("Cache matches:", output)
        self.assertIn("1 (100.0%)", output)  # 100% match rate

    def test_verify_detects_missing_cache_for_team_with_zero_flags(self):
        """Test that teams with 0 flags but no cache entry are detected as CACHE_MISS."""
        from io import StringIO

        from django.core.management import call_command

        from products.feature_flags.backend.flags_cache import clear_flags_cache

        # Delete any existing flags for this team from previous tests
        FeatureFlag.objects.filter(team=self.team).delete()

        # Clear any cache from previous tests to ensure clean state (both Redis and S3)
        clear_flags_cache(self.team, kinds=["redis", "s3"])

        # Team has no flags in DB and no cache entry
        # This should be detected as CACHE_MISS because ALL teams should be cached
        # (even empty ones) to prevent Rust service from hitting database

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # Should detect cache miss for team with 0 flags
        self.assertIn("CACHE_MISS", output)
        self.assertIn("Cache misses:", output)

    @patch("products.feature_flags.backend.flags_cache._get_feature_flags_for_teams_batch")
    def test_analyze_batch_load_fallback(self, mock_batch_get_flags):
        """Test analyze command falls back gracefully when batch load fails."""
        from io import StringIO

        from django.core.management import call_command

        # Create a flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Mock batch load to raise exception
        mock_batch_get_flags.side_effect = Exception("Database connection failed")

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=1", stdout=out)

        output = out.getvalue()
        # Should show warning about fallback
        self.assertIn("Batch load failed", output)
        self.assertIn("falling back", output)
        # But should still complete successfully using individual loads
        self.assertIn("ANALYSIS RESULTS", output)

    def test_verify_batch_load_fallback(self):
        """Test verify command falls back gracefully when batch load fails."""
        from io import StringIO

        from django.core.management import call_command

        from products.feature_flags.backend.flags_cache import FLAGS_HYPERCACHE_MANAGEMENT_CONFIG

        # Create a flag for the team
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Mock the batch_load_fn on the hypercache instance to raise an exception
        original_batch_fn = FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.hypercache.batch_load_fn

        def failing_batch_load(teams):
            raise Exception("Database error")

        FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.hypercache.batch_load_fn = failing_batch_load

        try:
            out = StringIO()
            call_command("verify_flags_cache", f"--team-ids={self.team.id}", stdout=out)

            output = out.getvalue()
            # Should show warning about fallback
            self.assertIn("Batch load failed", output)
            self.assertIn("falling back", output)
            # Should still complete verification (using individual loads)
            self.assertIn("Verification Results", output)
        finally:
            # Restore original batch function
            FLAGS_HYPERCACHE_MANAGEMENT_CONFIG.hypercache.batch_load_fn = original_batch_fn

    def test_verify_tolerates_old_shape_cache_with_extra_unevaluable_flag(self):
        # Entries written before unreferenced unevaluable flags were dropped still hold
        # rows the DB side no longer produces. Reporting those as STALE_IN_CACHE would
        # flag every pre-existing entry as drifted at once.
        FeatureFlag.objects.create(
            team=self.team,
            key="active-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)

        cached_data, _source = flags_hypercache.get_from_cache_with_source(self.team)
        assert cached_data is not None
        # Simulate an old-shape entry by injecting an extra unreferenced-inactive flag
        # dict that a pre-change writer would have included but the DB side never
        # produces anymore.
        cached_data["flags"].append(
            {
                "id": 999999,
                "team_id": self.team.id,
                "key": "old-shape-unreferenced-inactive",
                "active": False,
                "deleted": False,
                "filters": {"groups": []},
            }
        )
        flags_hypercache.set_cache_value(self.team, cached_data)

        result = verify_team_flags(self.team)

        self.assertEqual(result["status"], "match")

    def test_verify_reports_missing_referenced_inactive_flag(self):
        # A referenced inactive flag stays in the expected payload, so a cache entry
        # missing that row is a real gap the stale-row suppression must not swallow.
        dep = FeatureFlag.objects.create(
            team=self.team,
            key="referenced-inactive-flag",
            created_by=self.user,
            active=False,
            filters=_dependency_filters(),
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="dependent-flag",
            created_by=self.user,
            filters=_dependency_filters(dep.id),
        )
        update_flags_cache(self.team)

        cached_data, _source = flags_hypercache.get_from_cache_with_source(self.team)
        assert cached_data is not None
        cached_data["flags"] = [f for f in cached_data["flags"] if f["id"] != dep.id]
        flags_hypercache.set_cache_value(self.team, cached_data)

        result = verify_team_flags(self.team, verbose=True)

        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["issue"], "DATA_MISMATCH")
        missing = [d for d in result["diffs"] if d["type"] == "MISSING_IN_CACHE"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["flag_id"], dep.id)


@override_settings(
    FLAGS_REDIS_URL=None,
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "default-test",
        },
    },
)
class TestManagementCommandsWithoutDedicatedCache(BaseTest):
    """Test management commands properly reject execution without dedicated cache."""

    def test_analyze_command_errors_without_flags_redis_url(self):
        """Test analyze command errors when FLAGS_REDIS_URL not set."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("analyze_flags_cache_sizes", "--sample-size=1", stdout=out)

        output = out.getvalue()
        # Should error and explain FLAGS_REDIS_URL requirement
        self.assertIn("FLAGS_REDIS_URL", output)
        self.assertIn("NOT configured", output)

    def test_verify_command_errors_without_flags_redis_url(self):
        """Test verify command errors when FLAGS_REDIS_URL not set."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # Should error and explain FLAGS_REDIS_URL requirement
        self.assertIn("FLAGS_REDIS_URL", output)
        self.assertIn("NOT configured", output)

    def test_warm_command_errors_without_flags_redis_url(self):
        """Test warm command errors when FLAGS_REDIS_URL not set."""
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("warm_flags_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        # Should error and explain FLAGS_REDIS_URL requirement
        self.assertIn("FLAGS_REDIS_URL", output)
        self.assertIn("NOT configured", output)


@override_settings(
    FLAGS_REDIS_URL="redis://test",
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "flags_dedicated": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    },
)
class TestVerifyFlagsCacheVerboseOutput(BaseTest):
    """Test verbose output formatting for verify_flags_cache command."""

    def setUp(self):
        super().setUp()
        clear_flags_cache(self.team, kinds=["redis", "s3"])

    def test_verbose_missing_in_cache(self):
        """Test verbose output for MISSING_IN_CACHE diff type."""
        from io import StringIO

        from django.core.management import call_command

        # Create flag but don't cache it - this creates a MISSING_IN_CACHE scenario
        FeatureFlag.objects.create(
            team=self.team,
            key="uncached-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # First warm the cache to establish it, then create a new flag
        update_flags_cache(self.team)

        # Create another flag that won't be in cache
        FeatureFlag.objects.create(
            team=self.team,
            key="new-uncached-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--verbose", stdout=out)

        output = out.getvalue()
        self.assertIn("new-uncached-flag", output)
        self.assertIn("exists in DB but missing from cache", output)

    def test_verbose_stale_in_cache(self):
        """Test verbose output for STALE_IN_CACHE diff type."""
        from io import StringIO

        from django.core.management import call_command

        # Create flag and cache it
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="stale-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flags_cache(self.team)

        # Delete the flag (cache now stale)
        flag.delete()

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--verbose", stdout=out)

        output = out.getvalue()
        self.assertIn("stale-flag", output)
        self.assertIn("exists in cache but deleted from DB", output)

    def test_verbose_field_mismatch(self):
        """Test verbose output for FIELD_MISMATCH diff type with field details."""
        from io import StringIO

        from django.core.management import call_command

        # Create flag and cache it
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="mismatch-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
        )
        update_flags_cache(self.team)

        # Modify the flag to create a mismatch
        flag.filters = {"groups": [{"properties": [], "rollout_percentage": 100}]}
        flag.save()

        out = StringIO()
        call_command("verify_flags_cache", f"--team-ids={self.team.id}", "--verbose", stdout=out)

        output = out.getvalue()
        self.assertIn("mismatch-flag", output)
        self.assertIn("field values differ", output)
        self.assertIn("Field:", output)
        self.assertIn("DB:", output)
        self.assertIn("Cache:", output)

    def test_verbose_unknown_diff_type_fallback(self):
        """Test verbose output falls back gracefully for unknown diff types."""
        from io import StringIO

        from posthog.management.commands.verify_flags_cache import Command

        # Directly test the format_verbose_diff method with an unknown type
        command = Command()
        out = StringIO()
        command.stdout = OutputWrapper(out)

        unknown_diff = {
            "type": "UNKNOWN_TYPE",
            "flag_key": "test-flag",
        }
        command.format_verbose_diff(unknown_diff)

        output = out.getvalue()
        self.assertIn("Flag 'test-flag'", output)
        self.assertIn("UNKNOWN_TYPE", output)

    def test_verbose_missing_flag_key_uses_flag_id(self):
        """Test verbose output uses flag_id when flag_key is missing."""
        from io import StringIO

        from posthog.management.commands.verify_flags_cache import Command

        # Directly test the format_verbose_diff method without flag_key
        command = Command()
        out = StringIO()
        command.stdout = OutputWrapper(out)

        diff_without_key = {
            "type": "MISSING_IN_CACHE",
            "flag_id": 12345,
            # Note: no flag_key
        }
        command.format_verbose_diff(diff_without_key)

        output = out.getvalue()
        self.assertIn("Flag '12345'", output)

    def test_verbose_empty_field_diffs(self):
        """Test verbose output handles empty field_diffs gracefully."""
        from io import StringIO

        from posthog.management.commands.verify_flags_cache import Command

        # Directly test the format_verbose_diff method with empty field_diffs
        command = Command()
        out = StringIO()
        command.stdout = OutputWrapper(out)

        diff_with_empty_field_diffs = {
            "type": "FIELD_MISMATCH",
            "flag_key": "test-flag",
            "field_diffs": [],  # Empty list
        }
        command.format_verbose_diff(diff_with_empty_field_diffs)

        output = out.getvalue()
        self.assertIn("Flag 'test-flag'", output)
        self.assertIn("field values differ", output)
        # Should not crash despite empty field_diffs

    def test_verbose_missing_field_in_field_diff(self):
        """Test verbose output handles missing 'field' key in field_diff gracefully."""
        from io import StringIO

        from posthog.management.commands.verify_flags_cache import Command

        # Directly test the format_verbose_diff method with malformed field_diff
        command = Command()
        out = StringIO()
        command.stdout = OutputWrapper(out)

        diff_with_malformed_field_diffs = {
            "type": "FIELD_MISMATCH",
            "flag_key": "test-flag",
            "field_diffs": [
                {
                    # Missing 'field' key
                    "db_value": "db_val",
                    "cached_value": "cached_val",
                }
            ],
        }
        command.format_verbose_diff(diff_with_malformed_field_diffs)

        output = out.getvalue()
        self.assertIn("Flag 'test-flag'", output)
        self.assertIn("unknown_field", output)  # Falls back to default
        self.assertIn("db_val", output)
        self.assertIn("cached_val", output)


@override_settings(FLAGS_REDIS_URL=None)
class TestServiceFlagsGuards(BaseTest):
    """Test that cache functions guard against writes when FLAGS_REDIS_URL is not set."""

    def setUp(self):
        super().setUp()
        # Create a flag for testing
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def test_get_flags_from_cache_returns_none_without_redis_url(self):
        """Test that get_flags_from_cache returns None when FLAGS_REDIS_URL is not set."""
        flags = get_flags_from_cache(self.team)
        assert flags is None

    def test_update_flags_cache_no_op_without_redis_url(self):
        """Test that update_flags_cache is a no-op when FLAGS_REDIS_URL is not set."""
        # This should not raise an error and should be a no-op
        result = update_flags_cache(self.team)

        # Should return False
        assert result is False

        # Since it's a no-op, attempting to get from cache should return None
        flags = get_flags_from_cache(self.team)
        assert flags is None

    def test_clear_flags_cache_no_op_without_redis_url(self):
        """Test that clear_flags_cache is a no-op when FLAGS_REDIS_URL is not set."""
        # This should not raise an error and should be a no-op
        clear_flags_cache(self.team)

        # Should complete without error (nothing to verify as it's a no-op)


@override_settings(FLAGS_REDIS_URL="redis://test", FLAGS_CACHE_VERIFICATION_GRACE_PERIOD_MINUTES=5)
class TestGetTeamIdsWithRecentlyUpdatedFlags(BaseTest):
    """Test get_team_ids_with_recently_updated_flags batch helper for grace period logic."""

    def test_returns_empty_set_for_team_with_no_flags(self):
        """Test returns empty set for team with no flags."""
        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == set()

    def test_returns_team_id_for_recently_updated_flag(self):
        """Test returns team ID for team with recently updated flag."""
        FeatureFlag.objects.create(
            team=self.team,
            key="recent-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == {self.team.id}

    def test_returns_empty_set_for_old_flag(self):
        """Test returns empty set for team with flag updated outside grace period."""
        from datetime import timedelta

        from django.utils import timezone

        flag = FeatureFlag.objects.create(
            team=self.team,
            key="old-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        # Manually set updated_at to outside grace period
        FeatureFlag.objects.filter(id=flag.id).update(updated_at=timezone.now() - timedelta(minutes=10))

        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == set()

    @override_settings(FLAGS_CACHE_VERIFICATION_GRACE_PERIOD_MINUTES=0)
    def test_returns_empty_set_when_grace_period_is_zero(self):
        """Test returns empty set when grace period is disabled (0 minutes)."""
        FeatureFlag.objects.create(
            team=self.team,
            key="recent-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == set()

    def test_returns_empty_set_for_empty_team_ids_list(self):
        """Test returns empty set when given empty list of team IDs."""
        result = get_team_ids_with_recently_updated_flags([])
        assert result == set()

    def test_returns_team_id_if_any_flag_is_recent(self):
        """Test returns team ID if ANY flag is recent (OR logic across team flags)."""
        from datetime import timedelta

        from django.utils import timezone

        # Old flag outside grace period
        old_flag = FeatureFlag.objects.create(
            team=self.team,
            key="old-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        FeatureFlag.objects.filter(id=old_flag.id).update(updated_at=timezone.now() - timedelta(minutes=10))

        # Recent flag within grace period
        FeatureFlag.objects.create(
            team=self.team,
            key="recent-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Should return team ID because at least one flag is recent
        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == {self.team.id}

    def test_batch_returns_only_teams_with_recent_flags(self):
        """Test batch query returns only team IDs that have recently updated flags."""
        from datetime import timedelta

        from django.utils import timezone

        # Create second team
        team2 = Team.objects.create(organization=self.organization, name="Team 2")

        # Team 1 has a recent flag
        FeatureFlag.objects.create(
            team=self.team,
            key="recent-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        # Team 2 has an old flag
        old_flag = FeatureFlag.objects.create(
            team=team2,
            key="old-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        FeatureFlag.objects.filter(id=old_flag.id).update(updated_at=timezone.now() - timedelta(minutes=10))

        # Query both teams - should only return team 1
        result = get_team_ids_with_recently_updated_flags([self.team.id, team2.id])
        assert result == {self.team.id}

    def test_ignores_recently_deleted_flags(self):
        """Test returns empty set for team with recently deleted flag.

        When a flag is deleted, the cache update removes it. We shouldn't skip
        verification just because a deleted flag was recently updated.
        """
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="deleted-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            deleted=True,  # Flag is deleted
        )
        # Ensure updated_at is recent (within grace period)
        assert flag.updated_at is not None

        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == set()

    def test_ignores_recently_deactivated_flags(self):
        """Test returns empty set for team with recently deactivated flag.

        The grace period function only considers active flags when determining
        whether to skip cache verification. Inactive flags are included in the
        cache (for dependency resolution), but their recent updates should not
        trigger the grace period because their evaluation is deterministic (always false).
        """
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="inactive-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
            active=False,  # Flag is inactive
        )
        # Ensure updated_at is recent (within grace period)
        assert flag.updated_at is not None

        result = get_team_ids_with_recently_updated_flags([self.team.id])
        assert result == set()


class TestGetTeamsWithFlagsQueryset(BaseTest):
    def test_includes_team_with_active_flag(self):
        FeatureFlag.objects.create(team=self.team, key="active-flag", created_by=self.user)
        qs = get_teams_with_flags_queryset()
        assert self.team.id in qs.values_list("id", flat=True)

    def test_includes_team_with_soft_deleted_flag(self):
        FeatureFlag.objects.create(team=self.team, key="del", created_by=self.user, deleted=True)
        qs = get_teams_with_flags_queryset()
        assert self.team.id in qs.values_list("id", flat=True)

    def test_includes_team_with_inactive_flag(self):
        FeatureFlag.objects.create(team=self.team, key="off", created_by=self.user, active=False)
        qs = get_teams_with_flags_queryset()
        assert self.team.id in qs.values_list("id", flat=True)

    def test_excludes_team_with_no_flags(self):
        team_no_flags = Team.objects.create(organization=self.organization, name="No Flags")
        qs = get_teams_with_flags_queryset()
        assert team_no_flags.id not in qs.values_list("id", flat=True)

    def test_queryset_does_not_include_parent_team_join(self):
        """The Q() wrapper in get_teams_with_flags_queryset bypasses
        RootTeamQuerySet.filter() to keep the EXISTS subquery simple.
        If someone removes the Q() wrapper, the query will regress to
        include parent_team joins that are unusable at scale."""
        qs = get_teams_with_flags_queryset()
        sql = str(qs.query).lower()
        # Extract the EXISTS subquery — this is where the regression would appear.
        # The SELECT column list legitimately contains parent_team_id as a Team field.
        exists_start = sql.index("exists(")
        subquery_sql = sql[exists_start:]
        assert "parent_team" not in subquery_sql, (
            f"EXISTS subquery should not reference parent_team, got: {subquery_sql}"
        )

    def test_team_with_multiple_flags_returned_once(self):
        FeatureFlag.objects.create(team=self.team, key="flag-1", created_by=self.user)
        FeatureFlag.objects.create(team=self.team, key="flag-2", created_by=self.user)
        qs = get_teams_with_flags_queryset()
        team_ids = list(qs.values_list("id", flat=True))
        assert team_ids.count(self.team.id) == 1


def _dependency_filters(*dep_ids: int) -> dict:
    return {
        "groups": [
            {
                "properties": [
                    {"type": "flag", "key": str(dep_id), "value": ["true"], "operator": "exact"} for dep_id in dep_ids
                ],
                "rollout_percentage": 100,
            }
        ]
    }


def _make_flag(id: int, key: str, deps: list[int] | None = None, active: bool = True, deleted: bool = False) -> dict:
    return {
        "id": id,
        "key": key,
        "active": active,
        "deleted": deleted,
        "filters": _dependency_filters(*(deps or [])),
    }


def _rules_filters(*properties: dict) -> dict:
    # Cohort and flag targeting is written past the validator, which does not admit it yet.
    return {
        "version": 2,
        "return_type": "boolean",
        "default_value": False,
        "rules": [
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "rule_type": "targeted_release",
                "targeting": {"properties": list(properties)},
                "value": True,
            }
        ],
    }


class TestExtractDirectDependencyIds:
    @parameterized.expand(
        [
            ("no_dependencies", _make_flag(1, "flag_a"), set()),
            ("single_dependency", _make_flag(1, "flag_a", deps=[2]), {2}),
            ("multiple_dependencies", _make_flag(1, "flag_a", deps=[2, 3]), {2, 3}),
            ("inactive_flag_returns_empty", _make_flag(1, "flag_a", deps=[2], active=False), set()),
            ("deleted_flag_returns_empty", _make_flag(1, "flag_a", deps=[2], deleted=True), set()),
            (
                "inactive_unsupported_format_returns_empty",
                {**_make_flag(1, "flag_a", active=False), "filters": {"version": 2, **_dependency_filters(2)}},
                set(),
            ),
            (
                "rule_targeting",
                {
                    **_make_flag(1, "flag_a"),
                    "filters": _rules_filters(
                        {"type": "cohort", "key": "id", "value": 9},
                        {"type": "flag", "key": "2", "value": True, "operator": "flag_evaluates_to"},
                    ),
                },
                {2},
            ),
            (
                "non_flag_properties_ignored",
                {
                    "id": 1,
                    "key": "flag_a",
                    "active": True,
                    "deleted": False,
                    "filters": {
                        "groups": [
                            {
                                "properties": [
                                    {"type": "person", "key": "email", "value": "test@example.com"},
                                    {"type": "flag", "key": "2", "value": ["true"], "operator": "exact"},
                                ]
                            }
                        ]
                    },
                },
                {2},
            ),
            (
                "non_numeric_flag_key_ignored",
                {
                    "id": 1,
                    "key": "flag_a",
                    "active": True,
                    "deleted": False,
                    "filters": {
                        "groups": [
                            {
                                "properties": [
                                    {"type": "flag", "key": "not_a_number", "value": ["true"]},
                                ]
                            }
                        ]
                    },
                },
                set(),
            ),
        ]
    )
    def test_extract_direct_dependency_ids(self, _name, flag, expected):
        assert _extract_direct_dependency_ids(flag) == expected


class TestBlankInactiveFilters:
    @parameterized.expand(
        [
            ("active_flag_keeps_filters", _make_flag(1, "flag_a", deps=[2]), False),
            ("inactive_flag_blanked", _make_flag(1, "flag_a", deps=[2], active=False), True),
            ("deleted_flag_blanked", _make_flag(1, "flag_a", deps=[2], deleted=True), True),
        ]
    )
    def test_blanks_only_unevaluatable_flags(self, _name, flag, expect_blanked):
        # `payloads` makes clearing only `groups` distinguishable from replacing the whole
        # dict. A partial clear would keep keys the Rust writer's blank shape never has.
        flag["filters"]["payloads"] = {"true": "payload"}
        original_filters = copy.deepcopy(flag["filters"])

        _blank_inactive_filters([flag])

        if expect_blanked:
            assert flag["filters"] == {"groups": []}
        else:
            assert flag["filters"] == original_filters

    def test_absent_active_key_keeps_filters(self):
        # A serializer that stops emitting ``active`` must not overwrite every flag's
        # targeting in the payload, so the default fails toward keeping filters.
        flag = _make_flag(1, "flag_a", deps=[2])
        del flag["active"]
        original_filters = copy.deepcopy(flag["filters"])

        _blank_inactive_filters([flag])

        assert flag["filters"] == original_filters


class TestDropUnreferencedUnevaluableFlags:
    @parameterized.expand(
        [
            (
                "active_flags_always_kept",
                [_make_flag(1, "flag_a"), _make_flag(2, "flag_b")],
                {1, 2},
            ),
            (
                "unreferenced_inactive_flag_dropped",
                [_make_flag(1, "flag_a"), _make_flag(2, "flag_b", active=False)],
                {1},
            ),
            (
                "unreferenced_deleted_flag_dropped",
                [_make_flag(1, "flag_a"), _make_flag(2, "flag_b", deleted=True)],
                {1},
            ),
            (
                "inactive_flag_referenced_by_active_dependent_kept",
                [_make_flag(1, "flag_a", deps=[2]), _make_flag(2, "flag_b", active=False)],
                {1, 2},
            ),
            (
                "deleted_flag_referenced_by_active_dependent_kept",
                [_make_flag(1, "flag_a", deps=[2]), _make_flag(2, "flag_b", deleted=True)],
                {1, 2},
            ),
        ]
    )
    def test_drop_unreferenced_unevaluable_flags(self, _name, flags, expected_ids):
        result = _drop_unreferenced_unevaluable_flags(flags)

        assert {f["id"] for f in result} == expected_ids

    def test_absent_active_key_keeps_flag(self):
        # A serializer regression that stops emitting ``active`` must fail toward
        # keeping the flag rather than silently dropping it from the payload.
        flag = _make_flag(2, "flag_b")
        del flag["active"]

        result = _drop_unreferenced_unevaluable_flags([_make_flag(1, "flag_a"), flag])

        assert {f["id"] for f in result} == {1, 2}

    def test_two_hop_chain_keeps_referenced_but_drops_unreferenced_transitive(self):
        # Active A(1) -> inactive B(2) -> inactive C(3). B is kept because A references
        # it, but B is itself unevaluable, so its reference to C does not count: C has
        # no evaluable referrer and is dropped.
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", deps=[3], active=False),
            _make_flag(3, "flag_c", active=False),
        ]

        result = _drop_unreferenced_unevaluable_flags(flags)

        assert {f["id"] for f in result} == {1, 2}

    def test_preserves_order(self):
        flags = [
            _make_flag(3, "flag_c", deps=[1]),
            _make_flag(2, "flag_b", active=False),
            _make_flag(1, "flag_a"),
        ]

        result = _drop_unreferenced_unevaluable_flags(flags)

        assert [f["id"] for f in result] == [3, 1]


class TestComputeFlagDependencies:
    def test_no_dependencies(self):
        flags = [_make_flag(1, "flag_a"), _make_flag(2, "flag_b")]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[1, 2]]
        assert ctx["flags_with_missing_deps"] == []
        assert ctx["transitive_deps"] == {"1": [], "2": []}

    def test_linear_chain(self):
        # A(1) -> B(2) -> C(3)
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", deps=[3]),
            _make_flag(3, "flag_c"),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[3], [2], [1]]
        assert ctx["flags_with_missing_deps"] == []
        assert ctx["transitive_deps"] == {"1": [2, 3], "2": [3], "3": []}

    def test_diamond(self):
        # A(1) -> B(2), C(3); B(2) -> D(4); C(3) -> D(4)
        flags = [
            _make_flag(1, "flag_a", deps=[2, 3]),
            _make_flag(2, "flag_b", deps=[4]),
            _make_flag(3, "flag_c", deps=[4]),
            _make_flag(4, "flag_d"),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[4], [2, 3], [1]]
        assert ctx["flags_with_missing_deps"] == []
        assert ctx["transitive_deps"] == {"1": [2, 3, 4], "2": [4], "3": [4], "4": []}

    def test_missing_dependency(self):
        # A(1) -> 999 (missing)
        flags = [_make_flag(1, "flag_a", deps=[999])]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[1]]
        assert ctx["flags_with_missing_deps"] == [1]
        assert ctx["transitive_deps"] == {"1": []}

    def test_cycle_both_flags_marked(self):
        # A(1) -> B(2) -> A(1)
        # Kahn's: neither flag reaches in-degree 0, so both are excluded from stages.
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", deps=[1]),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == []
        assert ctx["flags_with_missing_deps"] == [1, 2]

    def test_transitive_missing_propagation(self):
        # A(1) -> B(2) -> 999 (missing)
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", deps=[999]),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["flags_with_missing_deps"] == [1, 2]
        assert ctx["dependency_stages"] == [[2], [1]]

    def test_inactive_flag_empty_deps(self):
        # Inactive A(1) has a dep on B(2), but since inactive, deps should be empty
        flags = [
            _make_flag(1, "flag_a", deps=[2], active=False),
            _make_flag(2, "flag_b"),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[1, 2]]

    def test_dependency_on_inactive_flag_not_missing(self):
        # A(1) -> inactive B(2). B exists so dependency is valid, but B evaluates to false.
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", active=False),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == [[2], [1]]
        assert ctx["flags_with_missing_deps"] == []

    def test_self_cycle(self):
        # A(1) -> A(1)
        flags = [_make_flag(1, "flag_a", deps=[1])]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == []
        assert ctx["flags_with_missing_deps"] == [1]

    def test_three_node_cycle(self):
        # A(1) -> B(2) -> C(3) -> A(1), plus D(4) -> A(1)
        # Kahn's: A, B, C never reach in-degree 0 (cycle). D depends on cycled A,
        # so D also never reaches in-degree 0. All excluded from stages.
        flags = [
            _make_flag(1, "flag_a", deps=[2]),
            _make_flag(2, "flag_b", deps=[3]),
            _make_flag(3, "flag_c", deps=[1]),
            _make_flag(4, "flag_d", deps=[1]),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["dependency_stages"] == []
        assert ctx["flags_with_missing_deps"] == [1, 2, 3, 4]
        # Cycled flags get empty transitive deps (never peeled by Kahn's)
        assert ctx["transitive_deps"] == {"1": [], "2": [], "3": [], "4": []}

    def test_empty_flags_list(self):
        ctx = _compute_flag_dependencies([])

        assert ctx["dependency_stages"] == []
        assert ctx["flags_with_missing_deps"] == []
        assert ctx["transitive_deps"] == {}

    def test_partial_missing_branch(self):
        # A(1) -> 999 (missing), B(2) -> C(3) (valid)
        flags = [
            _make_flag(1, "flag_a", deps=[999]),
            _make_flag(2, "flag_b", deps=[3]),
            _make_flag(3, "flag_c"),
        ]
        ctx = _compute_flag_dependencies(flags)

        assert ctx["flags_with_missing_deps"] == [1]
        assert ctx["dependency_stages"] == [[1, 3], [2]]


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestComputeFlagDependenciesIntegration(BaseTest):
    def test_get_feature_flags_for_service_includes_dependency_fields(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        result = _get_feature_flags_for_service(self.team)

        assert "evaluation_metadata" in result
        ctx = result["evaluation_metadata"]
        assert "dependency_stages" in ctx
        assert "flags_with_missing_deps" in ctx
        assert "transitive_deps" in ctx
        assert ctx["dependency_stages"] == [[flag.id]]
        assert ctx["flags_with_missing_deps"] == []
        assert ctx["transitive_deps"] == {str(flag.id): []}

        # Per-flag fields should not exist
        flag_data = result["flags"][0]
        assert "direct_dependency_flag_ids" not in flag_data
        assert "dependency_flag_ids" not in flag_data
        assert "has_missing_dependencies" not in flag_data

    def test_batch_includes_dependency_fields(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        result = _get_feature_flags_for_teams_batch([self.team])

        assert "evaluation_metadata" in result[self.team.id]

    def test_service_computes_transitive_deps(self):
        flag_c = FeatureFlag.objects.create(
            team=self.team,
            key="flag-c",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [{"type": "flag", "key": str(flag_c.id), "value": ["true"], "operator": "exact"}],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [{"type": "flag", "key": str(flag_b.id), "value": ["true"], "operator": "exact"}],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        result = _get_feature_flags_for_service(self.team)
        ctx = result["evaluation_metadata"]

        assert sorted(ctx["transitive_deps"][str(flag_a.id)]) == sorted([flag_b.id, flag_c.id])
        assert ctx["transitive_deps"][str(flag_b.id)] == [flag_c.id]
        assert ctx["transitive_deps"][str(flag_c.id)] == []
        assert ctx["dependency_stages"] == [[flag_c.id], [flag_b.id], [flag_a.id]]


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestBlankInactiveFiltersInPayload(BaseTest):
    def _targeting(self):
        # `payloads` makes the blanked assertions prove the whole dict was replaced rather
        # than just `groups` emptied, which would leave keys the Rust writer drops.
        return {"groups": [{"properties": [], "rollout_percentage": 100}], "payloads": {"true": "payload"}}

    def _create_flags(self):
        active = FeatureFlag.objects.create(
            team=self.team, key="active-flag", created_by=self.user, filters=self._targeting()
        )
        disabled = FeatureFlag.objects.create(
            team=self.team, key="disabled-flag", created_by=self.user, active=False, filters=self._targeting()
        )
        # An active dependent references `disabled` via a dependency property so it
        # survives the drop step (kept, then blanked) instead of being removed as
        # unreferenced.
        FeatureFlag.objects.create(
            team=self.team,
            key="dependent-flag",
            created_by=self.user,
            filters=_dependency_filters(disabled.id),
        )
        # The archived_flag_must_be_disabled constraint means archived flags are always
        # inactive. Unlike `disabled`, nothing references `archived`, so it is dropped
        # from the payload entirely rather than kept-and-blanked.
        archived = FeatureFlag.objects.create(
            team=self.team,
            key="archived-flag",
            created_by=self.user,
            active=False,
            archived=True,
            filters=self._targeting(),
        )
        return active, disabled, archived

    def _assert_blanked(self, flags_data, active, disabled, archived):
        by_id = {f["id"]: f for f in flags_data}

        assert archived.id not in by_id
        assert by_id[active.id]["filters"] == self._targeting()
        assert by_id[disabled.id]["filters"] == {"groups": []}

    def test_single_team_payload_blanks_inactive_filters(self):
        active, disabled, archived = self._create_flags()

        result = _get_feature_flags_for_service(self.team)

        self._assert_blanked(result["flags"], active, disabled, archived)

    def test_batch_payload_blanks_inactive_filters(self):
        active, disabled, archived = self._create_flags()

        result = _get_feature_flags_for_teams_batch([self.team])

        self._assert_blanked(result[self.team.id]["flags"], active, disabled, archived)

    def test_dropped_flag_absent_from_dependency_metadata(self):
        # `archived` is dropped entirely (unreferenced), so it must not appear in
        # dependency_stages or as a transitive_deps key. `disabled` is kept because
        # `dependent-flag` references it, and that reference is what dependency
        # metadata is built from.
        active, disabled, archived = self._create_flags()

        result = _get_feature_flags_for_service(self.team)
        metadata = result["evaluation_metadata"]

        staged_ids = {flag_id for stage in metadata["dependency_stages"] for flag_id in stage}
        assert archived.id not in staged_ids
        assert str(archived.id) not in metadata["transitive_deps"]

        assert disabled.id in staged_ids
        dependent = next(f for f in result["flags"] if f["key"] == "dependent-flag")
        assert metadata["transitive_deps"][str(dependent["id"])] == [disabled.id]
        # The referenced flag survives the drop, so no dependent is missing a dep.
        assert metadata["flags_with_missing_deps"] == []

    def test_dependency_on_disabled_flag_survives_blanking(self):
        disabled = FeatureFlag.objects.create(
            team=self.team, key="disabled-dep", created_by=self.user, active=False, filters=self._targeting()
        )
        dependent = FeatureFlag.objects.create(
            team=self.team,
            key="dependent",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [
                            {"type": "flag", "key": str(disabled.id), "value": ["true"], "operator": "exact"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        result = _get_feature_flags_for_service(self.team)

        # The disabled flag keeps its entry so the matcher can seed it as false rather
        # than failing the dependent flag with DependencyNotFound.
        assert {f["id"] for f in result["flags"]} == {disabled.id, dependent.id}
        assert result["evaluation_metadata"]["transitive_deps"][str(dependent.id)] == [disabled.id]


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestExtractCohortIdsFromFlagFilters(SimpleTestCase):
    def test_extracts_cohort_ids_from_active_flag(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": 42}]}],
                },
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == {42}

    @parameterized.expand(
        [
            ("inactive", {"active": False}, {}),
            ("deleted", {"active": True, "deleted": True}, {}),
            ("inactive_unsupported_format", {"active": False}, {"version": 2}),
        ]
    )
    def test_skips_excluded_flag(self, _name, flag_overrides, filters_overrides):
        flags_data = [
            {
                **flag_overrides,
                "filters": {
                    **filters_overrides,
                    "groups": [{"properties": [{"type": "cohort", "value": 42}]}],
                },
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == set()

    def test_extracts_cohort_ids_from_rule_targeting(self):
        flags_data = [
            {
                "active": True,
                "filters": _rules_filters(
                    {"type": "cohort", "key": "id", "value": 42},
                    {"type": "flag", "key": "7", "value": True, "operator": "flag_evaluates_to"},
                ),
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == {42}

    def test_handles_string_cohort_value(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": "42"}]}],
                },
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == {42}

    def test_skips_non_cohort_properties(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [
                        {
                            "properties": [
                                {"type": "person", "key": "email", "value": "test@test.com"},
                                {"type": "cohort", "value": 5},
                            ]
                        }
                    ],
                },
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == {5}

    def test_handles_malformed_value(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": "not_a_number"}]}],
                },
            }
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == set()

    def test_returns_empty_for_no_flags(self):
        assert _extract_cohort_ids_from_flag_filters([]) == set()

    def test_deduplicates_cohort_ids(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [
                        {"properties": [{"type": "cohort", "value": 42}]},
                        {"properties": [{"type": "cohort", "value": 42}]},
                    ],
                },
            },
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": 42}]}],
                },
            },
        ]
        assert _extract_cohort_ids_from_flag_filters(flags_data) == {42}


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestGetReferencedCohorts(BaseTest):
    def test_returns_empty_when_no_cohorts_referenced(self):
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "person", "key": "email", "value": "x"}]}],
                },
            }
        ]
        assert _get_referenced_cohorts(self.team.id, flags_data) == []

    def test_returns_referenced_cohort(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": cohort.id}]}],
                },
            }
        ]
        result = _get_referenced_cohorts(self.team.id, flags_data)
        assert len(result) == 1
        assert result[0]["id"] == cohort.id
        assert result[0]["name"] == "Test Cohort"

    def test_includes_transitive_cohort_deps(self):
        cohort_b = Cohort.objects.create(
            team=self.team,
            name="Leaf Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "b@b.com", "type": "person"}]}],
                }
            },
        )
        cohort_a = Cohort.objects.create(
            team=self.team,
            name="Parent Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "id", "value": cohort_b.id, "type": "cohort"}]}],
                }
            },
        )
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": cohort_a.id}]}],
                },
            }
        ]
        result = _get_referenced_cohorts(self.team.id, flags_data)
        result_ids = {c["id"] for c in result}
        assert cohort_a.id in result_ids
        assert cohort_b.id in result_ids

    def test_excludes_deleted_cohorts(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Deleted",
            deleted=True,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": cohort.id}]}],
                },
            }
        ]
        assert _get_referenced_cohorts(self.team.id, flags_data) == []

    def test_excludes_other_team_cohorts(self):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        cohort = Cohort.objects.create(
            team=other_team,
            name="Other Team Cohort",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": cohort.id}]}],
                },
            }
        ]
        assert _get_referenced_cohorts(self.team.id, flags_data) == []

    def test_handles_circular_cohort_deps(self):
        cohort_a = Cohort.objects.create(
            team=self.team,
            name="A",
            filters={"properties": {"type": "OR", "values": []}},
        )
        cohort_b = Cohort.objects.create(
            team=self.team,
            name="B",
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "id", "value": cohort_a.id, "type": "cohort"}]}],
                }
            },
        )
        # Update A to reference B (creating a cycle)
        cohort_a.filters = {
            "properties": {
                "type": "OR",
                "values": [{"type": "OR", "values": [{"key": "id", "value": cohort_b.id, "type": "cohort"}]}],
            }
        }
        cohort_a.save()

        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": cohort_a.id}]}],
                },
            }
        ]
        # Should terminate without infinite loop
        result = _get_referenced_cohorts(self.team.id, flags_data)
        result_ids = {c["id"] for c in result}
        assert cohort_a.id in result_ids
        assert cohort_b.id in result_ids

    def test_terminates_at_depth_limit(self):
        chain: list[Cohort] = []
        for i in range(25):
            filters: dict[str, Any] = {"properties": {"type": "OR", "values": []}}
            if chain:
                filters["properties"]["values"] = [
                    {"type": "OR", "values": [{"key": "id", "value": chain[-1].id, "type": "cohort"}]}
                ]
            cohort = Cohort.objects.create(team=self.team, name=f"chain-{i}", filters=filters)
            chain.append(cohort)

        flags_data = [
            {
                "active": True,
                "filters": {
                    "groups": [{"properties": [{"type": "cohort", "value": chain[-1].id}]}],
                },
            }
        ]
        result = _get_referenced_cohorts(self.team.id, flags_data)
        # BFS should stop at depth 20, returning fewer than all 25 cohorts
        assert len(result) <= 20  # BFS loads at most 20 cohorts
        assert len(result) < 25


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestSerializeCohort(BaseTest):
    def test_serializes_all_required_fields(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test",
            description="A test cohort",
            last_realtime_cohort_calculation_at=datetime(2024, 1, 15, 12, 0, 0, tzinfo=UTC),
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
        )
        result = _serialize_cohort(cohort)

        # Hypercache/service cohort schema: every one of these fields must be present in the serialized payload
        expected_fields = {
            "id",
            "name",
            "description",
            "team_id",
            "deleted",
            "filters",
            "query",
            "version",
            "pending_version",
            "count",
            "is_calculating",
            "is_static",
            "errors_calculating",
            "groups",
            "created_by_id",
            "cohort_type",
            "condition_type",
            "last_backfill_person_properties_at",
            "last_backfill_events_at",
            "last_realtime_cohort_calculation_at",
        }
        assert set(result.keys()) == expected_fields
        assert result["id"] == cohort.id
        assert result["team_id"] == self.team.id
        assert result["name"] == "Test"
        assert result["deleted"] is False
        assert result["is_static"] is False
        assert result["is_calculating"] is False
        assert result["last_realtime_cohort_calculation_at"] == "2024-01-15T12:00:00+00:00"

        cohort.last_realtime_cohort_calculation_at = None
        assert _serialize_cohort(cohort)["last_realtime_cohort_calculation_at"] is None


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestCohortChangedFlagsCacheSignal(BaseTest):
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_fires_on_cohort_definition_change(self, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        cohort.name = "updated"
        cohort.save()
        mock_task.delay.assert_called_with(self.team.id)

    @parameterized.expand(
        [
            ("is_calculating", "is_calculating", True),
            ("count", "count", 100),
            ("version", "version", 2),
            ("last_import_total_count", "last_import_total_count", 5),
            ("last_import_unmatched_count", "last_import_unmatched_count", 3),
            ("pending_population_mode", "pending_population_mode", "replace"),
            ("population_marker", "population_marker", datetime(2026, 11, 7, 12, 0, tzinfo=UTC)),
            ("population_claimed_at", "population_claimed_at", datetime(2026, 11, 7, 12, 0, tzinfo=UTC)),
            ("population_copy_started", "population_copy_started", True),
            ("population_first_marker", "population_first_marker", datetime(2026, 11, 7, 12, 0, tzinfo=UTC)),
            ("population_run_failed", "population_run_failed", True),
        ]
    )
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_skips_recalculation_only_save(self, _name, field, value, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        setattr(cohort, field, value)
        cohort.save(update_fields=[field])
        mock_task.delay.assert_not_called()

    def test_recalculation_fields_match_expected_set(self):
        from products.feature_flags.backend.flags_cache import _COHORT_RECALCULATION_FIELDS

        self.assertEqual(
            _COHORT_RECALCULATION_FIELDS,
            frozenset(
                {
                    "count",
                    "version",
                    "pending_version",
                    "is_calculating",
                    "last_calculation",
                    "last_calculation_duration_ms",
                    "errors_calculating",
                    "last_error_at",
                    "last_import_total_count",
                    "last_import_unmatched_count",
                    "pending_population_mode",
                    "population_marker",
                    "population_claimed_at",
                    "population_copy_started",
                    "population_first_marker",
                    "population_run_failed",
                    "last_replace_marker",
                    "last_replace_floor",
                    "groups",
                    "cohort_type",
                }
            ),
        )

    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_skips_cohort_type_only_save(self, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        cohort.cohort_type = "behavioral"
        cohort.save(update_fields=["cohort_type"])
        mock_task.delay.assert_not_called()

    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_fires_on_mixed_recalculation_and_definition_fields(self, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        cohort.name = "updated"
        cohort.count = 50
        cohort.save(update_fields=["name", "count"])
        mock_task.delay.assert_called_with(self.team.id)

    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_fires_on_cohort_delete(self, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        cohort.delete()
        mock_task.delay.assert_called_with(self.team.id)

    @override_settings(FLAGS_REDIS_URL=None)
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_skips_when_no_flags_redis_url(self, mock_task):
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_task.reset_mock()
        cohort.name = "updated"
        cohort.save()
        mock_task.delay.assert_not_called()

    @parameterized.expand(
        [
            ("save", lambda cohort: cohort.save(update_fields=["filters"])),
            ("delete", lambda cohort: cohort.delete()),
            ("coalesced_save", lambda cohort: _save_inside_coalescing_block(cohort)),
            ("finalizer_task", lambda cohort: invalidate_team_flags_cache_for_cohorts(cohort.team_id)),
        ]
    )
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_kafka_routed_team_gets_a_cohort_invalidation_and_no_celery_build(
        self, _name, change, mock_service, _mock_definitions, _mock_gate, mock_producer_scope
    ):
        mock_producer = MagicMock()
        mock_producer_scope.return_value.__enter__.return_value = mock_producer
        cohort = Cohort.objects.create(team=self.team, name="test")
        mock_producer.reset_mock()
        mock_service.reset_mock()
        cohort.filters = {"properties": {"type": "AND", "values": []}}

        change(cohort)

        mock_service.delay.assert_not_called()
        mock_producer.produce.assert_called_once()
        produce_kwargs = mock_producer.produce.call_args.kwargs
        assert produce_kwargs["key"] == str(self.team.id)
        assert produce_kwargs["data"]["team_id"] == self.team.id
        assert produce_kwargs["data"]["source"] == "cohort"


def _save_inside_coalescing_block(cohort: Cohort) -> None:
    with coalesced_cohort_flags_cache_rebuilds():
        cohort.save(update_fields=["filters"])


@override_settings(FLAGS_REDIS_URL="redis://test")
@patch("django.db.transaction.on_commit", lambda fn: fn())
@patch("products.feature_flags.backend.tasks.update_team_flags_cache")
@patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
class TestCoalescedFlagsCacheRebuilds(BaseTest):
    def _save_definition(self, cohort: Cohort) -> None:
        cohort.filters = {"properties": {"type": "AND", "values": []}}
        cohort.save(update_fields=["filters"])

    def test_saves_inside_the_block_dispatch_once_on_exit(self, mock_service, mock_definitions):
        cohort_one = Cohort.objects.create(team=self.team, name="one")
        cohort_two = Cohort.objects.create(team=self.team, name="two")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        with coalesced_cohort_flags_cache_rebuilds() as stale_cache_teams:
            self._save_definition(cohort_one)
            self._save_definition(cohort_two)
            mock_service.delay.assert_not_called()
            mock_definitions.delay.assert_not_called()

        mock_service.delay.assert_called_once_with(self.team.id)
        mock_definitions.delay.assert_called_once_with(self.team.id)
        assert stale_cache_teams == set()

    def test_dispatches_once_per_team(self, mock_service, mock_definitions):
        other_team = Team.objects.create(organization=self.organization)
        cohort_here = Cohort.objects.create(team=self.team, name="here")
        cohort_there = Cohort.objects.create(team=other_team, name="there")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        with coalesced_cohort_flags_cache_rebuilds():
            self._save_definition(cohort_here)
            self._save_definition(cohort_there)
            self._save_definition(cohort_here)

        assert sorted(call.args[0] for call in mock_service.delay.call_args_list) == sorted(
            [self.team.id, other_team.id]
        )
        assert sorted(call.args[0] for call in mock_definitions.delay.call_args_list) == sorted(
            [self.team.id, other_team.id]
        )

    def test_dispatches_recorded_teams_when_the_block_raises(self, mock_service, mock_definitions):
        cohort = Cohort.objects.create(team=self.team, name="one")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        with pytest.raises(RuntimeError):
            with coalesced_cohort_flags_cache_rebuilds():
                self._save_definition(cohort)
                raise RuntimeError("interrupted")

        mock_service.delay.assert_called_once_with(self.team.id)
        mock_definitions.delay.assert_called_once_with(self.team.id)

    @override_settings(FLAGS_REDIS_URL=None)
    def test_skips_the_service_cache_when_no_flags_redis_url(self, mock_service, mock_definitions):
        cohort = Cohort.objects.create(team=self.team, name="one")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        with coalesced_cohort_flags_cache_rebuilds():
            self._save_definition(cohort)
            mock_definitions.delay.assert_not_called()

        mock_service.delay.assert_not_called()
        mock_definitions.delay.assert_called_once_with(self.team.id)

    def test_receivers_enqueue_again_after_the_block_exits(self, mock_service, mock_definitions):
        cohort = Cohort.objects.create(team=self.team, name="one")

        with coalesced_cohort_flags_cache_rebuilds():
            self._save_definition(cohort)

        mock_service.reset_mock()
        mock_definitions.reset_mock()
        self._save_definition(cohort)

        mock_service.delay.assert_called_once_with(self.team.id)
        mock_definitions.delay.assert_called_once_with(self.team.id)

    def test_a_cohort_saved_while_dispatching_still_enqueues(self, mock_service, mock_definitions):
        cohort = Cohort.objects.create(team=self.team, name="one")
        saved_during_dispatch = Cohort.objects.create(team=self.team, name="two")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        def save_another_cohort(_team_id):
            # Clear the side effect first: the nested save dispatches inline, which would
            # otherwise call back into here forever.
            mock_definitions.delay.side_effect = None
            self._save_definition(saved_during_dispatch)

        # Stands in for eager Celery, which runs the rebuild inline.
        mock_definitions.delay.side_effect = save_another_cohort

        with coalesced_cohort_flags_cache_rebuilds():
            self._save_definition(cohort)

        assert mock_definitions.delay.call_count == 2

    @parameterized.expand([("definitions",), ("service",)])
    def test_a_failed_publish_is_reported_and_does_not_drop_the_other_rebuild(
        self, mock_service, mock_definitions, failing
    ):
        cohort = Cohort.objects.create(team=self.team, name="one")
        mock_service.reset_mock()
        mock_definitions.reset_mock()
        failing_mock, surviving_mock = (
            (mock_definitions, mock_service) if failing == "definitions" else (mock_service, mock_definitions)
        )
        failing_mock.delay.side_effect = RuntimeError("broker unreachable")

        with coalesced_cohort_flags_cache_rebuilds() as stale_cache_teams:
            self._save_definition(cohort)

        assert stale_cache_teams == {self.team.id}
        surviving_mock.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.flags_cache.producer_scope")
    @patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
    def test_a_failed_cohort_invalidation_produce_is_reported(
        self, _mock_gate, mock_producer_scope, mock_service, mock_definitions
    ):
        cohort = Cohort.objects.create(team=self.team, name="one")
        mock_definitions.reset_mock()
        mock_producer_scope.side_effect = RuntimeError("kafka producer queue full")

        with coalesced_cohort_flags_cache_rebuilds() as stale_cache_teams:
            self._save_definition(cohort)

        assert stale_cache_teams == {self.team.id}
        mock_definitions.delay.assert_called_once_with(self.team.id)
        mock_service.delay.assert_not_called()


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestCoalescedRebuildsWaitForTheCommit(BaseTest):
    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("products.feature_flags.backend.tasks.update_team_service_flags_cache")
    def test_dispatch_is_deferred_to_the_commit(self, mock_service, mock_definitions):
        cohort = Cohort.objects.create(team=self.team, name="one")
        mock_service.reset_mock()
        mock_definitions.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            with coalesced_cohort_flags_cache_rebuilds():
                cohort.filters = {"properties": {"type": "AND", "values": []}}
                cohort.save(update_fields=["filters"])
            # A worker started here would read the cohort rows before they commit.
            mock_service.delay.assert_not_called()
            mock_definitions.delay.assert_not_called()

        mock_service.delay.assert_called_once_with(self.team.id)
        mock_definitions.delay.assert_called_once_with(self.team.id)


def _acknowledged_result() -> ProduceResult:
    result = ProduceResult(topic=KAFKA_FLAGS_CACHE_INVALIDATION)
    result.set_result(None, None)
    return result


def _failed_result() -> ProduceResult:
    result = ProduceResult(topic=KAFKA_FLAGS_CACHE_INVALIDATION)
    result.set_result(KafkaError(KafkaError._MSG_TIMED_OUT), None)
    return result


@override_settings(FLAGS_REDIS_URL="redis://test")
@patch("django.db.transaction.on_commit", lambda fn: fn())
@patch("products.feature_flags.backend.flags_cache.get_producer")
@patch("products.feature_flags.backend.flags_cache.producer_scope")
@patch("products.feature_flags.backend.flags_cache._route_to_kafka", return_value=True)
@patch("products.feature_flags.backend.tasks.update_team_flags_cache")
class TestAwaitedCohortInvalidationDeliveries(BaseTest):
    @parameterized.expand(
        [
            ("acknowledged", lambda producer: setattr(producer.produce, "return_value", _acknowledged_result()), False),
            (
                "not_acknowledged_in_time",
                lambda producer: setattr(
                    producer.produce, "return_value", ProduceResult(topic=KAFKA_FLAGS_CACHE_INVALIDATION)
                ),
                True,
            ),
            ("delivery_failed", lambda producer: setattr(producer.produce, "return_value", _failed_result()), True),
            (
                "produce_raised",
                lambda producer: setattr(producer.produce, "side_effect", BufferError("queue full")),
                True,
            ),
        ]
    )
    def test_reports_teams_whose_cohort_invalidation_kafka_did_not_acknowledge(
        self, _mock_definitions, _mock_gate, mock_producer_scope, mock_get_producer, _name, configure, reported
    ):
        producer = mock_producer_scope.return_value.__enter__.return_value
        producer.produce.return_value = _acknowledged_result()
        cohort = Cohort.objects.create(team=self.team, name="test")
        configure(producer)

        with awaited_cohort_invalidation_deliveries() as undelivered:
            cohort.filters = {"properties": {"type": "AND", "values": []}}
            cohort.save(update_fields=["filters"])

        mock_get_producer.return_value.flush.assert_called_once()
        assert undelivered == ({self.team.id} if reported else set())


class TestStripNullValues(unittest.TestCase):
    """Pure-function tests for ``_strip_null_values``.

    The helper normalizes the absent-vs-explicit-null divergence between the
    Django JSONB passthrough and the Rust typed deserializer before
    ``_compare_flag_fields`` runs ``!=``. See
    plans/verify-flags-cache-loose-comparison.md.
    """

    @parameterized.expand(
        [
            ("scalar_string_unchanged", "hello", "hello"),
            ("scalar_none_unchanged", None, None),
            ("scalar_zero_unchanged", 0, 0),
            ("scalar_false_unchanged", False, False),
            ("empty_dict_unchanged", {}, {}),
            ("empty_list_unchanged", [], []),
            ("dict_drops_top_level_null", {"a": 1, "b": None}, {"a": 1}),
            (
                "dict_recurses_into_nested_dict",
                {"outer": {"keep": 1, "drop": None}},
                {"outer": {"keep": 1}},
            ),
            (
                "list_preserves_null_elements",
                [None, {"a": None, "b": 1}],
                [None, {"b": 1}],
            ),
            (
                "list_of_dicts_strips_nulls_in_each",
                [{"variant": None, "rp": 100}, {"variant": "x", "rp": None}],
                [{"rp": 100}, {"variant": "x"}],
            ),
            (
                "deeply_nested_filters_shape",
                {
                    "groups": [
                        {
                            "properties": [
                                {"key": "email", "value": "a", "operator": None},
                            ],
                            "rollout_percentage": None,
                            "variant": None,
                        }
                    ],
                    "payloads": None,
                },
                {
                    "groups": [
                        {
                            "properties": [{"key": "email", "value": "a"}],
                        }
                    ],
                },
            ),
            (
                # filters-level ``aggregation_group_type_index: null`` is stripped because
                # the Rust ``FlagFilters`` field is plain ``Option<i32>`` with no
                # ``skip_serializing_if`` — the warmer always emits ``null`` here for
                # both PG-null and PG-absent, so preserving it would flag every
                # PG-absent team as drifted.
                "filters_level_aggregation_group_type_index_null_stripped",
                {"groups": [], "aggregation_group_type_index": None},
                {"groups": []},
            ),
            (
                # group-level ``aggregation_group_type_index: null`` is preserved because
                # the Rust ``FlagPropertyGroup`` field is ``Option<Option<i32>>`` with
                # ``skip_serializing_if`` — null and absent are semantically distinct
                # (null forces person-level aggregation; absent falls back to the
                # flag-level group type).
                "group_level_aggregation_group_type_index_null_preserved",
                {"groups": [{"properties": [], "aggregation_group_type_index": None}]},
                {"groups": [{"properties": [], "aggregation_group_type_index": None}]},
            ),
            (
                # Same rule applies inside ``super_groups``: they hold the same
                # ``FlagPropertyGroup`` shape so the same group-level distinction holds.
                "super_groups_aggregation_group_type_index_null_preserved",
                {"super_groups": [{"properties": [], "aggregation_group_type_index": None}]},
                {"super_groups": [{"properties": [], "aggregation_group_type_index": None}]},
            ),
        ]
    )
    def test_strip_null_values(self, _name, value, expected):
        self.assertEqual(_strip_null_values(value), expected)


def _flag(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 1,
        "key": "test-flag",
        "filters": {"groups": []},
    }
    base.update(overrides)
    return base


class TestCompareFlagFieldsLooseness(unittest.TestCase):
    """Pure-function tests for ``_compare_flag_fields`` after the looseness fix.

    Covers the absent-vs-explicit-null collapse that previously caused
    ~66k flags to report spurious ``FIELD_MISMATCH`` against the Rust warmer.
    See plans/verify-flags-cache-loose-comparison.md.
    """

    @parameterized.expand(
        [
            (
                # db has ``variant: null``, cache has the key absent → no mismatch.
                "absent_vs_explicit_null_at_group_level",
                _flag(filters={"groups": [{"properties": [], "variant": None, "rollout_percentage": 100}]}),
                _flag(filters={"groups": [{"properties": [], "rollout_percentage": 100}]}),
            ),
            (
                # Pre-existing equal-null case still passes after null-stripping.
                "aggregation_group_type_index_null_on_both_sides",
                _flag(filters={"groups": [], "aggregation_group_type_index": None}),
                _flag(filters={"groups": [], "aggregation_group_type_index": None}),
            ),
            (
                # Filters-level ``aggregation_group_type_index`` lacks
                # ``skip_serializing_if`` in the Rust ``FlagFilters`` struct, so the
                # warmer emits ``null`` whether the PG value was null or absent. The
                # verifier must tolerate PG-absent vs cache-null at this level so it
                # doesn't flag every PG-absent team as drifted.
                "filters_level_agg_index_absent_vs_null",
                _flag(filters={"groups": []}),
                _flag(filters={"groups": [], "aggregation_group_type_index": None}),
            ),
            (
                # Symmetry check: PG-null vs cache-absent at the filters level (rarely
                # reachable today since the warmer always emits the key, but the
                # normalization should still be symmetric).
                "filters_level_agg_index_null_vs_absent",
                _flag(filters={"groups": [], "aggregation_group_type_index": None}),
                _flag(filters={"groups": []}),
            ),
            (
                # Rust's ``#[serde(flatten)]`` round-trips unknown keys, so both
                # sides carry ``cohort_name``. See Layer 2 in the plan.
                "cohort_name_runtime_annotation_on_both_sides",
                _flag(
                    filters={
                        "groups": [
                            {
                                "properties": [{"key": "id", "type": "cohort", "value": 5, "cohort_name": "QA users"}],
                                "rollout_percentage": 100,
                            }
                        ]
                    }
                ),
                _flag(
                    filters={
                        "groups": [
                            {
                                "properties": [{"key": "id", "type": "cohort", "value": 5, "cohort_name": "QA users"}],
                                "rollout_percentage": 100,
                            }
                        ]
                    }
                ),
            ),
            (
                # Pre-existing tolerance: extras in the cache that aren't in db are ignored.
                "extra_key_in_cache",
                _flag(),
                {**_flag(), "legacy_field": True},
            ),
            (
                # Per-property ``operator: null`` vs absent across a properties list.
                "properties_array_per_property_null_drops",
                _flag(
                    filters={
                        "groups": [
                            {
                                "properties": [
                                    {"key": "email", "value": "a", "operator": None},
                                    {"key": "name", "value": "b", "operator": None},
                                ],
                                "rollout_percentage": 100,
                            }
                        ]
                    }
                ),
                _flag(
                    filters={
                        "groups": [
                            {
                                "properties": [
                                    {"key": "email", "value": "a"},
                                    {"key": "name", "value": "b"},
                                ],
                                "rollout_percentage": 100,
                            }
                        ]
                    }
                ),
            ),
        ]
    )
    def test_no_diff(self, _name: str, db_flag: dict[str, Any], cached_flag: dict[str, Any]) -> None:
        self.assertEqual(_compare_flag_fields(db_flag, cached_flag), [])

    @parameterized.expand(
        [
            (
                # db has ``variant: "x"``, cache lacks the key → real divergence.
                "absent_vs_non_null_value",
                "filters",
                _flag(filters={"groups": [{"properties": [], "variant": "x", "rollout_percentage": 100}]}),
                _flag(filters={"groups": [{"properties": [], "rollout_percentage": 100}]}),
            ),
            (
                # db has ``variant: "x"``, cache has ``variant: "y"`` → real divergence.
                "different_non_null_values",
                "filters",
                _flag(filters={"groups": [{"properties": [], "variant": "x", "rollout_percentage": 100}]}),
                _flag(filters={"groups": [{"properties": [], "variant": "y", "rollout_percentage": 100}]}),
            ),
            (
                # 0 (explicit group aggregation) vs absent → real divergence.
                "aggregation_group_type_index_value_vs_absent",
                "filters",
                _flag(filters={"groups": [], "aggregation_group_type_index": 0}),
                _flag(filters={"groups": []}),
            ),
            (
                # Group-level absent-vs-null is the semantic distinction the Rust
                # matcher actually cares about (``Option<Option<i32>>`` +
                # ``skip_serializing_if`` on ``FlagPropertyGroup.aggregation_group_type_index``):
                # absent falls back to the flag-level group type, explicit null
                # forces person-level aggregation. The verifier must keep flagging
                # this as a real diff.
                "group_level_agg_index_absent_vs_null",
                "filters",
                _flag(filters={"groups": [{"properties": []}]}),
                _flag(filters={"groups": [{"properties": [], "aggregation_group_type_index": None}]}),
            ),
            (
                # Top-level scalar mismatch is reported as such.
                "top_level_scalar_mismatch",
                "key",
                _flag(key="renamed-flag"),
                _flag(key="test-flag"),
            ),
        ]
    )
    def test_single_field_diff(
        self,
        _name: str,
        expected_field: str,
        db_flag: dict[str, Any],
        cached_flag: dict[str, Any],
    ) -> None:
        diffs = _compare_flag_fields(db_flag, cached_flag)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["field"], expected_field)

    def test_blanked_filters_tolerance_is_opt_in(self) -> None:
        # flags.json blanks an inactive flag's filters, so an entry still holding the full
        # blob is not drift there. flags_with_cohorts.json shares this function and never
        # blanks, so the same difference is real drift that a repair can settle.
        db_flag = _flag(active=False, filters={"groups": []})
        cached_flag = _flag(active=False, filters={"groups": [{"properties": [], "rollout_percentage": 100}]})

        self.assertEqual(_compare_flag_fields(db_flag, cached_flag, tolerate_blanked_filters=True), [])

        diffs = _compare_flag_fields(db_flag, cached_flag)
        self.assertEqual([d["field"] for d in diffs], ["filters"])

    @parameterized.expand(
        [
            # Even with the tolerance on, only a flag both sides agree is inactive gets it.
            # An active flag's filters are what the matcher evaluates, and a cache entry
            # still marked inactive after the flag was re-enabled is stale, so suppressing
            # either would hide targeting the matcher is using.
            ("both_active", True, True, {"filters"}),
            ("reenabled_but_cache_stale", True, False, {"active", "filters"}),
        ]
    )
    def test_tolerance_only_applies_when_both_sides_are_inactive(
        self, _name: str, db_active: bool, cached_active: bool, expected_fields: set[str]
    ) -> None:
        db_flag = _flag(active=db_active, filters={"groups": [{"properties": [], "rollout_percentage": 100}]})
        cached_flag = _flag(active=cached_active, filters={"groups": []})

        diffs = _compare_flag_fields(db_flag, cached_flag, tolerate_blanked_filters=True)

        self.assertEqual({d["field"] for d in diffs}, expected_fields)
