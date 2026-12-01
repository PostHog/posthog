from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache, caches
from django.db import DatabaseError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized

from posthog.caching.flags_redis_cache import FLAGS_DEDICATED_CACHE_ALIAS
from posthog.models.group_type_mapping import GROUP_TYPES_STALE_CACHE_KEY_PREFIX, GroupTypesUnavailable
from posthog.models.project import Project
from posthog.models.tag import Tag
from posthog.models.team.team import Team
from posthog.personhog_client.fake_client import get_active_fake
from posthog.storage import object_storage
from posthog.test.persons import _seed_group_type_mapping_into_fake, create_group_type_mapping
from posthog.test.test_utils import create_group_type_mapping_without_created_at
from posthog.utils import safe_cache_delete

from products.cohorts.backend.models.cohort import Cohort
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.cache_keys import EU_CROSS_REGION_MIRROR_CACHE_KEY
from products.feature_flags.backend.flags_cache import get_team_ids_with_recently_updated_flags
from products.feature_flags.backend.local_evaluation import (
    FLAG_DEFINITIONS_HYPERCACHE_MANAGEMENT_CONFIG,
    FLAG_PROCESSING_ERROR_COUNTER,
    _build_flag_definitions_hypercache,
    _get_flags_response_for_local_evaluation,
    _get_flags_response_for_local_evaluation_batch,
    _transform_flag_property_dependencies,
    _update_flag_definitions,
    clear_flag_definition_caches,
    flag_definitions_hypercache,
    update_flag_caches,
    update_flag_definitions_cache,
    verify_team_flag_definitions,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.team_feature_flags_config import TeamFeatureFlagsConfig
from products.feature_flags.backend.test.experiment_change_fixtures import EXPERIMENT_CHANGES, seed_experiment_change
from products.surveys.backend.models import Survey


class TestLocalEvaluationCache(BaseTest):
    def setUp(self):
        super().setUp()
        project, team = Project.objects.create_with_team(
            initiating_user=self.user,
            organization=self.organization,
            name="Test project",
        )
        self.team = team
        self._create_examples(self.team)
        clear_flag_definition_caches(self.team)

    def _create_examples(self, team: Team):
        FeatureFlag.objects.all().delete()

        cohorts = []
        flags = []

        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        cohort_valid_for_ff = Cohort.objects.create(
            team=self.team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "$some_prop",
                                    "value": "nomatchihope",
                                    "type": "person",
                                },
                                {
                                    "key": "$some_prop2",
                                    "value": "nomatchihope2",
                                    "type": "person",
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort1",
        )
        cohorts.append(cohort_valid_for_ff)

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
                                    "key": "$some_prop",
                                    "value": "nomatchihope",
                                    "type": "person",
                                },
                                {
                                    "key": "$some_prop2",
                                    "value": "nomatchihope2",
                                    "type": "person",
                                },
                                {
                                    "key": "id",
                                    "value": cohort_valid_for_ff.pk,
                                    "type": "cohort",
                                    "negation": True,
                                },
                            ],
                        }
                    ],
                }
            },
            name="cohort2",
        )
        cohorts.append(cohort2)

        ff1 = FeatureFlag.objects.create(
            team=self.team,
            key="alpha-feature",
            filters={
                "groups": [
                    {
                        "rollout_percentage": 20,
                        "properties": [{"key": "id", "type": "cohort", "value": cohort2.pk}],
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
        )
        flags.append(ff1)

        ff2 = FeatureFlag.objects.create(
            team=self.team,
            key="alpha-feature-2",
            filters={
                "groups": [
                    {
                        "rollout_percentage": 20,
                        "properties": [{"key": "id", "type": "cohort", "value": cohort_valid_for_ff.pk}],
                    }
                ],
            },
        )

        flags.append(ff2)

        return flags, cohorts

    def _assert_payload_valid_with_cohorts(self, response: dict | None):
        assert response is not None
        assert len(response.get("flags", [])) == 2
        assert response.get("group_type_mapping", {}) == {"0": "organization"}
        assert len(response.get("cohorts", {})) == 2

    def test_generates_correct_local_evaluation_response(self):
        response = flag_definitions_hypercache.get_from_cache(self.team)
        assert response
        assert len(response.get("flags", [])) == 2
        assert response.get("group_type_mapping", {}) == {"0": "organization"}
        assert len(response.get("cohorts", {})) == 2
        assert response.get("property_matching_version") == 1

    def test_get_flags_cache_hot(self):
        update_flag_caches(self.team)
        response, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "redis"
        self._assert_payload_valid_with_cohorts(response)

    def test_get_flags_cache_warm(self):
        update_flag_caches(self.team)
        clear_flag_definition_caches(self.team, kinds=["redis"])
        response, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "s3"
        self._assert_payload_valid_with_cohorts(response)

    def test_get_flags_cold(self):
        clear_flag_definition_caches(self.team, kinds=["redis", "s3"])
        response, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "db"
        self._assert_payload_valid_with_cohorts(response)

        # second request should be cached in redis
        response, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "redis"
        self._assert_payload_valid_with_cohorts(response)


class TestUpdateFlagCachesGroupMappingGuards(BaseTest):
    def setUp(self):
        super().setUp()
        project, team = Project.objects.create_with_team(
            initiating_user=self.user,
            organization=self.organization,
            name="Guard project",
        )
        self.team = team
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="group-flag",
            filters={"aggregation_group_type_index": 0, "groups": [{"rollout_percentage": 100}]},
        )
        clear_flag_definition_caches(self.team)
        self._clear_stale()

    def tearDown(self):
        self._clear_stale()
        super().tearDown()

    def _clear_stale(self):
        safe_cache_delete(f"{GROUP_TYPES_STALE_CACHE_KEY_PREFIX}{self.team.project_id}")

    def _cached_group_type_mapping(self) -> dict:
        response, _ = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        return (response or {}).get("group_type_mapping", {})

    @patch("posthog.storage.hypercache.HYPERCACHE_WRITE_SKIPPED_UNCHANGED_COUNTER")
    def test_unchanged_rebuild_skips_write(self, mock_skip_counter):
        # The signal path opts into skip_if_unchanged=True. A second rebuild with no flag
        # changes must skip the rewrite; dropping the kwarg silently reverts the
        # optimization and only this assertion would catch it.
        update_flag_caches(self.team)
        mock_skip_counter.labels.assert_not_called()

        update_flag_caches(self.team)

        mock_skip_counter.labels.assert_called_once_with(namespace="feature_flags", value="flags_with_cohorts.json")
        assert mock_skip_counter.labels.return_value.inc.call_count == 1

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_REBUILD_SKIPPED_COUNTER")
    def test_skips_write_on_group_types_unavailable(self, mock_skipped_counter):
        # Warm with the real fetch so a prior good entry exists
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}

        # Persons DB now unavailable with no recoverable last-known-good
        with patch(
            "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
            side_effect=GroupTypesUnavailable([self.team.project_id]),
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                update_flag_caches(self.team)
                mock_set.assert_not_called()

        mock_skipped_counter.labels.assert_called_once_with(namespace="feature_flags", reason="group_types_unavailable")
        # Prior good entry survives untouched
        assert self._cached_group_type_mapping() == {"0": "organization"}

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_skips_write_when_mapping_would_be_emptied(self, mock_emptied_counter):
        # Warm with the real fetch so the non-empty last-known-good stale exists
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}

        # Fetch now returns empty without erroring, while last-known-good is non-empty
        with patch(
            "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
            return_value={self.team.project_id: []},
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                update_flag_caches(self.team)
                mock_set.assert_not_called()

        mock_emptied_counter.labels.assert_called_once_with(namespace="feature_flags")
        assert self._cached_group_type_mapping() == {"0": "organization"}

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_refresh_path_skips_write_when_mapping_would_be_emptied(self, mock_emptied_counter):
        # The periodic refresh/warm path goes through update_cache, not update_flag_caches.
        # It must apply the same guard so a silent empty can't overwrite good data here either.
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}

        with patch(
            "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
            return_value={self.team.project_id: []},
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                assert _update_flag_definitions(self.team) is False
                mock_set.assert_not_called()

        mock_emptied_counter.labels.assert_called_once_with(namespace="feature_flags")
        assert self._cached_group_type_mapping() == {"0": "organization"}

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_single_project_empty_success_does_not_defeat_guard(self, mock_emptied_counter):
        # Layer interaction: the high-frequency single-project fetch shares the stale
        # key with the rebuild guard. A single-project empty-success must not clobber
        # that key, or a later rebuild would wave the empty mapping through.
        from posthog.models.group_type_mapping import GROUP_TYPES_CACHE_KEY_PREFIX, get_group_types_for_project

        # Warm with the real fetch so the non-empty last-known-good stale exists.
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}

        # A single-project fetch returns empty without erroring (the empty-but-not-
        # erroring upstream). It must not overwrite the populated stale fallback.
        safe_cache_delete(f"{GROUP_TYPES_CACHE_KEY_PREFIX}{self.team.project_id}")
        with (
            patch("posthog.personhog_client.client.get_personhog_client", return_value=MagicMock()),
            patch("posthog.models.group_type_mapping._fetch_group_types_via_personhog", return_value=[]),
        ):
            assert get_group_types_for_project(self.team.project_id) == []

        # Stale survived, so a subsequent empty-success rebuild still trips the guard.
        with patch(
            "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
            return_value={self.team.project_id: []},
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                update_flag_caches(self.team)
                mock_set.assert_not_called()

        mock_emptied_counter.labels.assert_called_once_with(namespace="feature_flags")
        assert self._cached_group_type_mapping() == {"0": "organization"}

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_writes_when_genuinely_empty(self, mock_emptied_counter):
        # A team that truly has no group types must still rebuild normally
        fake = get_active_fake()
        fake._group_type_mappings_by_project.pop(self.team.project_id, None)
        fake._group_type_mappings_by_team.pop(self.team.id, None)
        self._clear_stale()
        clear_flag_definition_caches(self.team)

        update_flag_caches(self.team)

        # Wrote an empty mapping (correct for this team) without tripping the guard
        assert self._cached_group_type_mapping() == {}
        mock_emptied_counter.labels.assert_not_called()

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_skips_write_when_stale_absent_but_primary_has_group_types(self, mock_emptied_counter):
        # TOCTOU / replica-lag: the stale key was deleted by a concurrent
        # invalidate_group_types_cache (or expired) while the group type still exists.
        # The guard must confirm against the primary, not wave the empty through.
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}

        # Simulate the concurrent invalidation deleting the last-known-good stale key.
        self._clear_stale()

        # Fetch returns empty without erroring, but the row still exists in the DB.
        with patch(
            "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
            return_value={self.team.project_id: []},
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                update_flag_caches(self.team)
                mock_set.assert_not_called()

        mock_emptied_counter.labels.assert_called_once_with(namespace="feature_flags")
        assert self._cached_group_type_mapping() == {"0": "organization"}

    @patch("products.feature_flags.backend.local_evaluation.HYPERCACHE_GROUP_MAPPING_EMPTIED_COUNTER")
    def test_fails_closed_when_confirmation_read_errors(self, mock_emptied_counter):
        # Stale absent and the authoritative confirmation read fails: the guard must
        # fail closed (block the empty write) rather than risk clobbering good data.
        update_flag_caches(self.team)
        assert self._cached_group_type_mapping() == {"0": "organization"}
        self._clear_stale()

        with (
            patch(
                "products.feature_flags.backend.local_evaluation.get_group_types_for_projects",
                return_value={self.team.project_id: []},
            ),
            patch(
                "posthog.models.group_type_mapping._fetch_group_types_for_project_direct",
                side_effect=DatabaseError("persons db down"),
            ),
        ):
            with patch.object(flag_definitions_hypercache, "set_cache_value") as mock_set:
                update_flag_caches(self.team)
                mock_set.assert_not_called()

        mock_emptied_counter.labels.assert_called_once_with(namespace="feature_flags")
        assert self._cached_group_type_mapping() == {"0": "organization"}


class TestLocalEvaluationSignals(BaseTest):
    def test_team_delete_clears_definitions_cache_in_redis_and_s3(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flag_definitions_cache(self.team)
        cache_key = flag_definitions_hypercache.get_cache_key(self.team)
        assert flag_definitions_hypercache.cache_client.get(cache_key) is not None
        assert object_storage.read(cache_key, missing_ok=True) is not None

        with self.captureOnCommitCallbacks(execute=True):
            self.team.delete()

        assert flag_definitions_hypercache.cache_client.get(cache_key) is None
        assert object_storage.read(cache_key, missing_ok=True) is None

    @parameterized.expand(EXPERIMENT_CHANGES)
    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_experiment_change(self, action, mock_task):
        change = seed_experiment_change(action, team=self.team, user=self.user)
        mock_task.reset_mock()
        change()

        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_evaluation_context_association_create(self, mock_task):
        """Creating a FeatureFlagEvaluationContext fires the cache update signal."""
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
        # Create the context first (this will fire a signal for EvaluationContext.post_save)
        ctx = EvaluationContext.objects.create(team=self.team, name="production")

        mock_task.reset_mock()

        # Creating the association should fire the signal
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=ctx)

        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_evaluation_context_association_delete(self, mock_task):
        """Deleting a FeatureFlagEvaluationContext fires the cache update signal."""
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
        ctx = EvaluationContext.objects.create(team=self.team, name="production")
        eval_ctx = FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=ctx)

        mock_task.reset_mock()

        eval_ctx.delete()

        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_not_fired_on_evaluation_context_create(self, mock_task):
        """Creating an EvaluationContext does NOT fire the cache update signal.

        New contexts can't be referenced by any flags yet, so invalidation is a no-op.
        """
        from products.feature_flags.backend.models.evaluation_context import EvaluationContext

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        mock_task.reset_mock()

        EvaluationContext.objects.create(team=self.team, name="production")

        mock_task.delay.assert_not_called()

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_signal_fired_on_evaluation_context_rename(self, mock_task):
        """Renaming an EvaluationContext fires the cache update signal.

        Flags referencing the context need to pick up the new name.
        """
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
        ctx = EvaluationContext.objects.create(team=self.team, name="production")
        FeatureFlagEvaluationContext.objects.create(feature_flag=flag, evaluation_context=ctx)

        mock_task.reset_mock()

        ctx.name = "staging"
        ctx.save()

        mock_task.delay.assert_called_once_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_tag_rename_does_not_fire_signal(self, mock_task):
        """Tag renames no longer affect evaluation contexts, so no cache invalidation needed."""
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        tag = Tag.objects.create(team=self.team, name="docs-page")

        mock_task.reset_mock()

        tag.name = "landing-page"
        tag.save()

        mock_task.delay.assert_not_called()

    @parameterized.expand([("full_save", None), ("update_fields", ["timezone"])])
    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    def test_timezone_change_fires_signal(self, _name, update_fields, mock_task):
        team = Team.objects.get(pk=self.team.pk)
        team.timezone = "Europe/Oslo"

        with self.captureOnCommitCallbacks(execute=True):
            team.save(update_fields=update_fields)

        mock_task.delay.assert_called_once_with(team.id)

    @parameterized.expand(
        [
            ("same_timezone", "UTC", None),
            ("timezone_not_saved", "Europe/Oslo", ["name"]),
        ]
    )
    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    def test_save_that_keeps_the_timezone_does_not_fire_signal(self, _name, timezone, update_fields, mock_task):
        team = Team.objects.get(pk=self.team.pk)
        team.name = "Renamed"
        team.timezone = timezone

        with self.captureOnCommitCallbacks(execute=True):
            team.save(update_fields=update_fields)

        mock_task.delay.assert_not_called()

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    def test_timezone_change_is_compared_with_the_last_save(self, mock_task):
        team = Team.objects.get(pk=self.team.pk)
        team.timezone = "Europe/Oslo"
        with self.captureOnCommitCallbacks(execute=True):
            team.save()
        mock_task.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            team.save()
        mock_task.delay.assert_not_called()
        team.timezone = "UTC"
        with self.captureOnCommitCallbacks(execute=True):
            team.save()

        mock_task.delay.assert_called_once_with(team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    def test_timezone_change_on_a_team_loaded_without_it_fires_signal(self, mock_task):
        team = Team.objects.only("id").get(pk=self.team.pk)
        team.timezone = "Europe/Oslo"

        with self.captureOnCommitCallbacks(execute=True):
            team.save()

        mock_task.delay.assert_called_once_with(team.id)

    def test_save_of_a_loaded_team_does_not_query_its_timezone(self):
        team = Team.objects.get(pk=self.team.pk)
        team.timezone = "Europe/Oslo"

        with CaptureQueriesContext(connection) as queries:
            team.save()

        assert [query["sql"] for query in queries if query["sql"].startswith("SELECT")] == []


class TestSurveyFlagExclusion(BaseTest):
    """Tests for excluding survey-linked flags from local evaluation (GitHub issue #43631)."""

    def setUp(self):
        super().setUp()
        # Clear existing flags and caches to ensure test isolation
        FeatureFlag.objects.filter(team=self.team).delete()
        Survey.objects.filter(team=self.team).delete()
        clear_flag_definition_caches(self.team)

    @parameterized.expand(
        [
            ("targeting_flag", "targeting_flag"),
            ("internal_targeting_flag", "internal_targeting_flag"),
            ("internal_response_sampling_flag", "internal_response_sampling_flag"),
        ]
    )
    def test_survey_linked_flag_excluded_from_local_evaluation(self, _name: str, flag_field: str):
        regular_flag = FeatureFlag.objects.create(
            team=self.team,
            key="regular-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key=f"survey-{flag_field}-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            **{flag_field: survey_flag},
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]

        assert regular_flag.key in flag_keys
        assert survey_flag.key not in flag_keys

    def test_linked_flag_not_excluded_from_local_evaluation(self):
        """The linked_flag field is user-created and should NOT be excluded."""
        user_linked_flag = FeatureFlag.objects.create(
            team=self.team,
            key="user-linked-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            linked_flag=user_linked_flag,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]

        assert user_linked_flag.key in flag_keys

    def test_deleted_survey_does_not_affect_flag_exclusion(self):
        """Flags from deleted surveys should be included in local evaluation."""
        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key="was-survey-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=survey_flag,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        assert survey_flag.key not in [f["key"] for f in response["flags"]]

        survey.delete()

        response = _get_flags_response_for_local_evaluation(self.team)
        assert survey_flag.key in [f["key"] for f in response["flags"]]

    def test_survey_flags_excluded_from_api_response(self):
        """Verify the full API response excludes survey flags."""
        regular_flag = FeatureFlag.objects.create(
            team=self.team,
            key="regular-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key="survey-targeting-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            internal_targeting_flag=survey_flag,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        assert response is not None
        flag_keys = [f["key"] for f in response["flags"]]

        assert regular_flag.key in flag_keys
        assert survey_flag.key not in flag_keys

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_cache_invalidated_on_survey_change(self, mock_task):
        """Creating/deleting a survey should invalidate the flag cache."""
        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key="survey-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        mock_task.reset_mock()

        survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=survey_flag,
        )

        mock_task.delay.assert_called_with(self.team.id)

        mock_task.reset_mock()

        survey.delete()

        mock_task.delay.assert_called_with(self.team.id)

    @patch("products.feature_flags.backend.tasks.update_team_flags_cache")
    @patch("django.db.transaction.on_commit", lambda fn: fn())
    def test_flag_cache_invalidated_on_survey_update(self, mock_task):
        """Updating a survey should invalidate the flag cache."""
        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key="survey-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=survey_flag,
        )

        mock_task.reset_mock()

        survey.name = "Updated Survey Name"
        survey.save()

        mock_task.delay.assert_called_with(self.team.id)

    def test_archived_survey_flag_still_excluded(self):
        """Flags from archived surveys should still be excluded from local evaluation."""
        survey_flag = FeatureFlag.objects.create(
            team=self.team,
            key="archived-survey-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=survey_flag,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        assert survey_flag.key not in [f["key"] for f in response["flags"]]

        # Archive the survey (not delete)
        survey.archived = True
        survey.save()

        # Flag should still be excluded since the survey still exists
        response = _get_flags_response_for_local_evaluation(self.team)
        assert survey_flag.key not in [f["key"] for f in response["flags"]]

    def test_survey_flag_reassignment_updates_exclusions(self):
        """When a survey changes which flags it uses, both old and new flags should update correctly."""
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            filters={"groups": [{"rollout_percentage": 100}]},
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        survey = Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=flag_a,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]
        assert flag_a.key not in flag_keys
        assert flag_b.key in flag_keys

        survey.targeting_flag = flag_b
        survey.save()

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]
        assert flag_a.key in flag_keys
        assert flag_b.key not in flag_keys

    def test_multiple_surveys_sharing_same_flag(self):
        """When multiple surveys use the same flag, it should be excluded once."""
        shared_flag = FeatureFlag.objects.create(
            team=self.team,
            key="shared-targeting-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        for i in range(3):
            Survey.objects.create(
                team=self.team,
                name=f"Survey {i}",
                type="popover",
                targeting_flag=shared_flag,
            )

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]

        assert shared_flag.key not in flag_keys

    def test_survey_with_partial_flag_assignment(self):
        """Survey with some flags set and others None should only exclude the set flags."""
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="targeting-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="sampling-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )
        regular_flag = FeatureFlag.objects.create(
            team=self.team,
            key="regular-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        Survey.objects.create(
            team=self.team,
            name="Test Survey",
            type="popover",
            targeting_flag=flag_a,
            internal_targeting_flag=None,
            internal_response_sampling_flag=flag_b,
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flag_keys = [f["key"] for f in response["flags"]]

        assert flag_a.key not in flag_keys
        assert flag_b.key not in flag_keys
        assert regular_flag.key in flag_keys


class TestLocalEvaluationBatch(BaseTest):
    def _create_team_with_project(self, name: str) -> Team:
        project, team = Project.objects.create_with_team(
            initiating_user=self.user,
            organization=self.organization,
            name=name,
        )
        return team

    def test_batch_empty_team_list(self):
        result = _get_flags_response_for_local_evaluation_batch([])
        assert result == {}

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
    def test_batch_filtering_matrix_for_encrypted_payloads(self, is_remote_config, has_encrypted, should_include, desc):
        """Mirrors test_filtering_matrix_for_teams_batch in test_flags_cache.py for the local evaluation batch path.

        Any flag with has_encrypted_payloads=True is excluded — these can only be
        accessed via /remote_config. The model invariant (clean() + serializer
        validation) guarantees True implies is_remote_configuration=True, but the
        filter is intentionally strict to defend against invariant violations.
        NULL has_encrypted_payloads is preserved (legacy flags pre-dating the field).
        """
        team = self._create_team_with_project(f"Team {desc}")
        FeatureFlag.objects.create(
            team=team,
            key=f"flag-{desc}",
            created_by=self.user,
            is_remote_configuration=is_remote_config,
            has_encrypted_payloads=has_encrypted,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team])
        flag_keys = {f["key"] for f in results[team.id]["flags"]}

        if should_include:
            assert f"flag-{desc}" in flag_keys, f"Expected flag-{desc} to be included"
        else:
            assert f"flag-{desc}" not in flag_keys, f"Expected flag-{desc} to be excluded"

    @parameterized.expand(
        [
            ("no_experiment", "none", False),
            ("active_experiment", "active", True),
            ("deleted_experiment", "deleted", False),
        ]
    )
    def test_batch_has_experiment_value(self, _name: str, experiment_state: str, expected: bool) -> None:
        team = self._create_team_with_project("Experiment Team")
        flag = FeatureFlag.objects.create(team=team, key="exp-flag", filters={"groups": [{"rollout_percentage": 100}]})
        FeatureFlag.objects.create(team=team, key="other-flag", filters={"groups": [{"rollout_percentage": 100}]})
        if experiment_state != "none":
            create_experiment(
                team_id=team.id, feature_flag_id=flag.id, name="exp", deleted=experiment_state == "deleted"
            )

        results = _get_flags_response_for_local_evaluation_batch([team])

        assert {f["key"]: f["has_experiment"] for f in results[team.id]["flags"]} == {
            "exp-flag": expected,
            "other-flag": False,
        }

    def test_batch_two_teams_flags_isolated(self):
        team_a = self._create_team_with_project("Team A")
        team_b = self._create_team_with_project("Team B")

        FeatureFlag.objects.create(
            team=team_a,
            key="flag-a",
            filters={"groups": [{"rollout_percentage": 100}]},
        )
        FeatureFlag.objects.create(
            team=team_b,
            key="flag-b",
            filters={"groups": [{"rollout_percentage": 50}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team_a, team_b])

        assert team_a.id in results
        assert team_b.id in results

        keys_a = [f["key"] for f in results[team_a.id]["flags"]]
        keys_b = [f["key"] for f in results[team_b.id]["flags"]]

        assert keys_a == ["flag-a"]
        assert keys_b == ["flag-b"]

    def test_batch_team_with_no_flags(self):
        team_with_flags = self._create_team_with_project("Has Flags")
        team_without_flags = self._create_team_with_project("No Flags")

        FeatureFlag.objects.create(
            team=team_with_flags,
            key="some-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team_with_flags, team_without_flags])

        assert len(results[team_with_flags.id]["flags"]) == 1
        assert results[team_without_flags.id]["flags"] == []
        assert "group_type_mapping" in results[team_without_flags.id]
        assert "cohorts" in results[team_without_flags.id]

    def test_batch_includes_team_rollout_settings(self):
        # Local-eval SDKs never call /flags, so the blob is their only source of team rollout
        # settings. This covers configured, default, and no-flags response paths.
        gated_team = self._create_team_with_project("Gated")
        gated_team_no_flags = self._create_team_with_project("Gated no flags")
        ungated_team = self._create_team_with_project("Ungated")

        TeamFeatureFlagsConfig.objects.update_or_create(
            team=gated_team,
            defaults={
                "minimal_flag_called_events": True,
                "property_matching_version": 2,
                "null_counts_as_not_set": False,
            },
        )
        TeamFeatureFlagsConfig.objects.update_or_create(
            team=gated_team_no_flags,
            defaults={
                "minimal_flag_called_events": True,
                "property_matching_version": 2,
                "null_counts_as_not_set": True,
            },
        )
        TeamFeatureFlagsConfig.objects.filter(team=ungated_team).delete()

        FeatureFlag.objects.create(
            team=gated_team,
            key="gated-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([gated_team, gated_team_no_flags, ungated_team])

        assert results[gated_team.id]["minimal_flag_called_events"] is True
        assert results[gated_team.id]["property_matching_version"] == 2
        assert results[gated_team.id]["null_counts_as_not_set"] is False
        assert results[gated_team_no_flags.id]["flags"] == []
        assert results[gated_team_no_flags.id]["minimal_flag_called_events"] is True
        assert results[gated_team_no_flags.id]["property_matching_version"] == 2
        assert results[gated_team_no_flags.id]["null_counts_as_not_set"] is True
        assert results[ungated_team.id]["minimal_flag_called_events"] is False
        assert results[ungated_team.id]["property_matching_version"] == 1
        assert results[ungated_team.id]["null_counts_as_not_set"] is False

    def test_batch_includes_each_team_timezone(self):
        oslo_team = self._create_team_with_project("Oslo")
        new_york_team_no_flags = self._create_team_with_project("New York")
        Team.objects.filter(pk=oslo_team.pk).update(timezone="Europe/Oslo")
        Team.objects.filter(pk=new_york_team_no_flags.pk).update(timezone="America/New_York")
        oslo_team.refresh_from_db()
        new_york_team_no_flags.refresh_from_db()
        FeatureFlag.objects.create(team=oslo_team, key="oslo-flag", filters={"groups": [{"rollout_percentage": 100}]})

        results = _get_flags_response_for_local_evaluation_batch([oslo_team, new_york_team_no_flags, self.team])

        assert {team_id: response["timezone"] for team_id, response in results.items()} == {
            oslo_team.id: "Europe/Oslo",
            new_york_team_no_flags.id: "America/New_York",
            self.team.id: "UTC",
        }
        assert _get_flags_response_for_local_evaluation(oslo_team)["timezone"] == "Europe/Oslo"

    def test_refresh_loads_the_timezone_with_the_team(self):
        Team.objects.filter(pk=self.team.pk).update(timezone="Europe/Oslo")
        team = FLAG_DEFINITIONS_HYPERCACHE_MANAGEMENT_CONFIG.narrow_team_queryset(
            Team.objects.filter(pk=self.team.pk)
        ).get()

        with CaptureQueriesContext(connection) as queries:
            response = _get_flags_response_for_local_evaluation(team)

        assert response["timezone"] == "Europe/Oslo"
        assert not [query["sql"] for query in queries if 'FROM "posthog_team"' in query["sql"]]

    def test_batch_team_with_no_flags_includes_group_type_mapping(self):
        team = self._create_team_with_project("GTM Team")

        create_group_type_mapping_without_created_at(
            team=team, project_id=team.project_id, group_type="company", group_type_index=0
        )

        results = _get_flags_response_for_local_evaluation_batch([team])

        assert results[team.id]["flags"] == []
        assert results[team.id]["group_type_mapping"] == {"0": "company"}

    @parameterized.expand([("valid", False), ("malformed", True)])
    def test_batch_cohort_isolation_across_projects(self, _name: str, malformed: bool) -> None:
        team_a = self._create_team_with_project("Project A")
        team_b = self._create_team_with_project("Project B")

        cohort_a = Cohort.objects.create(
            team=team_a,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="cohort-a",
        )
        cohort_b = Cohort.objects.create(
            team=team_b,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "b@b.com", "type": "person"}]}],
                }
            },
            name="cohort-b",
        )

        if malformed:
            Cohort.objects.filter(pk=cohort_b.pk).update(filters={"properties": {"type": "AND", "values": [None]}})

        FeatureFlag.objects.create(
            team=team_a,
            key="flag-with-cohort-a",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "id", "type": "cohort", "value": cohort_a.pk},
                            {"key": "id", "type": "cohort", "value": cohort_b.pk},
                        ]
                    }
                ]
            },
        )
        FeatureFlag.objects.create(
            team=team_b,
            key="flag-with-cohort-b",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort_b.pk}]}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team_a, team_b])

        cohort_ids_a = set(results[team_a.id]["cohorts"].keys())
        cohort_ids_b = set(results[team_b.id]["cohorts"].keys())

        assert str(cohort_a.pk) in cohort_ids_a
        assert str(cohort_b.pk) not in cohort_ids_a

        assert [flag["key"] for flag in results[team_a.id]["flags"]] == ["flag-with-cohort-a"]
        assert cohort_ids_b == (set() if malformed else {str(cohort_b.pk)})
        assert [flag["key"] for flag in results[team_b.id]["flags"]] == ([] if malformed else ["flag-with-cohort-b"])

    def test_batch_only_loads_referenced_cohorts(self):
        """Cohorts not referenced by any flag filter should not appear in the response."""
        team = self._create_team_with_project("Selective Cohort Team")

        referenced_cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="referenced-cohort",
        )
        unreferenced_cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "b@b.com", "type": "person"}]}],
                }
            },
            name="unreferenced-cohort",
        )

        FeatureFlag.objects.create(
            team=team,
            key="flag-with-cohort",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": referenced_cohort.pk}]}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team])

        assert str(referenced_cohort.pk) in results[team.id]["cohorts"]
        assert str(unreferenced_cohort.pk) not in results[team.id]["cohorts"]

    def test_batch_static_cohort_excluded(self):
        """Static cohorts cannot be locally evaluated and should not appear in the response."""
        team = self._create_team_with_project("Static Cohort Team")

        static_cohort = Cohort.objects.create(
            team=team,
            name="static-cohort",
            is_static=True,
        )
        dynamic_cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="dynamic-cohort",
        )

        FeatureFlag.objects.create(
            team=team,
            key="flag-with-both",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "id", "type": "cohort", "value": static_cohort.pk},
                            {"key": "id", "type": "cohort", "value": dynamic_cohort.pk},
                        ]
                    }
                ]
            },
        )

        results = _get_flags_response_for_local_evaluation_batch([team])

        assert str(dynamic_cohort.pk) in results[team.id]["cohorts"]
        assert str(static_cohort.pk) not in results[team.id]["cohorts"]

    @parameterized.expand([(False,), (True,)])
    def test_batch_loads_nested_cohort_dependencies(self, string_reference: bool) -> None:
        """Cohorts referenced transitively through other cohorts should be loaded."""
        team = self._create_team_with_project("Nested Cohort Team")

        leaf_cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="leaf-cohort",
        )
        parent_cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [
                        {
                            "type": "OR",
                            "values": [
                                {
                                    "key": "id",
                                    "value": str(leaf_cohort.pk) if string_reference else leaf_cohort.pk,
                                    "type": "cohort",
                                }
                            ],
                        },
                    ],
                }
            },
            name="parent-cohort",
        )

        FeatureFlag.objects.create(
            team=team,
            key="flag-with-nested-cohort",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": parent_cohort.pk}]}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team])

        assert str(parent_cohort.pk) in results[team.id]["cohorts"]
        assert str(leaf_cohort.pk) in results[team.id]["cohorts"]

    def test_batch_loads_deeply_nested_cohort_chain(self):
        """Three-level cohort chain (grandparent -> parent -> leaf) exercises multiple iterations of the loading loop."""
        team = self._create_team_with_project("Deep Nesting Team")

        leaf = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="leaf",
        )
        parent = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "id", "value": leaf.pk, "type": "cohort"}]}],
                }
            },
            name="parent",
        )
        grandparent = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "id", "value": parent.pk, "type": "cohort"}]}],
                }
            },
            name="grandparent",
        )

        FeatureFlag.objects.create(
            team=team,
            key="deep-flag",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": grandparent.pk}]}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team])
        cohort_ids = set(results[team.id]["cohorts"].keys())

        assert str(grandparent.pk) in cohort_ids
        assert str(parent.pk) in cohort_ids
        assert str(leaf.pk) in cohort_ids

    def test_batch_circular_cohort_references_terminate(self):
        """Circular cohort dependencies (A -> B -> A) should not cause an infinite loop."""
        team = self._create_team_with_project("Circular Cohort Team")

        cohort_a = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="cohort-a",
        )
        cohort_b = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "id", "value": cohort_a.pk, "type": "cohort"}]}],
                }
            },
            name="cohort-b",
        )

        # Create the circular reference: A -> B -> A
        cohort_a.filters = {
            "properties": {
                "type": "OR",
                "values": [{"type": "OR", "values": [{"key": "id", "value": cohort_b.pk, "type": "cohort"}]}],
            }
        }
        cohort_a.save()

        FeatureFlag.objects.create(
            team=team,
            key="circular-flag",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort_a.pk}]}]},
        )

        results = _get_flags_response_for_local_evaluation_batch([team])
        cohort_ids = set(results[team.id]["cohorts"].keys())

        assert str(cohort_a.pk) in cohort_ids
        assert str(cohort_b.pk) in cohort_ids

    def test_batch_flags_without_dependencies_skip_cohort_and_ineligible_loading(self) -> None:
        team = self._create_team_with_project("No Cohort Team")

        Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "a@a.com", "type": "person"}]}],
                }
            },
            name="unused-cohort",
        )

        FeatureFlag.objects.create(
            team=team,
            key="simple-flag",
            filters={"groups": [{"rollout_percentage": 100}]},
        )

        with self.assertNumQueries(4):
            # Group type mappings use personhog; SQL loads team config, surveys, eligible flags and their experiments.
            results = _get_flags_response_for_local_evaluation_batch([team])

        assert results[team.id]["cohorts"] == {}
        assert len(results[team.id]["flags"]) == 1

    def test_batch_deleted_cohort_handled_gracefully(self):
        team = self._create_team_with_project("Deleted Cohort Team")

        cohort = Cohort.objects.create(
            team=team,
            filters={
                "properties": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [{"key": "email", "value": "x@x.com", "type": "person"}]}],
                }
            },
            name="soon-deleted",
        )
        cohort_id = cohort.pk

        FeatureFlag.objects.create(
            team=team,
            key="flag-ref-deleted-cohort",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort_id}]}]},
        )

        # Soft-delete the cohort
        cohort.deleted = True
        cohort.save()

        results = _get_flags_response_for_local_evaluation_batch([team])

        flag_keys = [f["key"] for f in results[team.id]["flags"]]
        assert "flag-ref-deleted-cohort" in flag_keys
        assert str(cohort_id) not in results[team.id]["cohorts"]

    def _create_cohort(self, team: Team, name: str) -> Cohort:
        return Cohort.objects.create(
            team=team,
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

    @parameterized.expand([("string", False), ("integer", True)])
    def test_batch_reads_explicit_config_version_1_like_absent(self, _name: str, integer_reference: bool) -> None:
        team = self._create_team_with_project("Explicit version 1")
        cohort = self._create_cohort(team, "referenced")
        target = FeatureFlag.objects.create(
            team=team,
            key="dependency-target",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        stored_filters = {
            "version": 1,
            "groups": [
                {
                    "properties": [
                        {"key": "id", "type": "cohort", "value": cohort.pk},
                        {
                            "key": target.pk if integer_reference else str(target.pk),
                            "type": "flag",
                            "value": True,
                            "operator": "flag_evaluates_to",
                        },
                    ],
                    "rollout_percentage": 100,
                }
            ],
        }
        flag = FeatureFlag.objects.create(team=team, key="explicit-version-1", filters=stored_filters)

        results = _get_flags_response_for_local_evaluation_batch([team])

        flags_by_key = {f["key"]: f for f in results[team.id]["flags"]}
        assert set(flags_by_key) == {"dependency-target", "explicit-version-1"}
        assert set(results[team.id]["cohorts"]) == {str(cohort.pk)}
        flag_property = flags_by_key["explicit-version-1"]["filters"]["groups"][0]["properties"][1]
        assert flag_property["key"] == "dependency-target"
        assert flag_property["dependency_chain"] == ["dependency-target"]
        flag.refresh_from_db()
        assert flag.filters == stored_filters

    @parameterized.expand(
        [
            ("v2_depends_true", 2, True, False, True),
            ("v2_float_inactive_depends_false", 2.0, False, False, False),
            ("v2_string_deleted_depends_false", "2", True, True, False),
            ("null_version_inactive_deleted_depends_true", None, False, True, True),
            ("bool_version_depends_false", True, True, False, False),
            ("v3_depends_true", 3, True, False, True),
            ("v2_encrypted_depends_false", 2, True, False, False, "encrypted"),
            ("v2_survey_depends_true", 2, True, False, True, "survey"),
            ("v1_deleted_depends_true", 1, True, True, True),
            ("v1_encrypted_depends_true", 1, True, False, True, "encrypted"),
            ("v1_survey_depends_false", 1, True, False, False, "survey"),
            ("v2_deleted_key_reference", 2, True, True, True, None, "key"),
            ("v2_deleted_integer_reference", 2, True, True, False, None, "integer"),
        ]
    )
    def test_batch_excludes_unsupported_targets_and_preserves_supported_missing_dependencies(
        self,
        _name: str,
        version: object,
        active: bool,
        deleted: bool,
        dependency_value: bool,
        exclusion: str | None = None,
        reference_kind: str = "string",
    ) -> None:
        team = self._create_team_with_project("Unsupported format")
        cohort = self._create_cohort(team, "sibling-cohort")
        FeatureFlag.objects.create(
            team=team,
            key="v1-sibling",
            filters={"groups": [{"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}]}]},
        )
        # A v2 discriminator over v1-looking groups: reading the groups as v1 would leak the
        # cohort reference and the flag itself into the legacy payload.
        unsupported_filters = {
            "version": version,
            "groups": [
                {"properties": [{"key": "id", "type": "cohort", "value": cohort.pk}], "rollout_percentage": 100}
            ],
        }
        unsupported = FeatureFlag.objects.create(
            team=team, key="unsupported-format", filters=unsupported_filters, active=active, deleted=deleted
        )
        if exclusion == "encrypted":
            FeatureFlag.objects.filter(pk=unsupported.pk).update(
                has_encrypted_payloads=True, is_remote_configuration=True
            )
        elif exclusion == "survey":
            Survey.objects.create(team=team, name="Excluded survey", type="popover", targeting_flag=unsupported)
        reference = {"string": str(unsupported.pk), "integer": unsupported.pk, "key": unsupported.key}[reference_kind]
        FeatureFlag.objects.create(
            team=team,
            key="depends-on-unsupported",
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": reference,
                                "type": "flag",
                                "value": dependency_value,
                                "operator": "flag_evaluates_to",
                            }
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        dropped_before = FLAG_PROCESSING_ERROR_COUNTER._value.get()

        results = _get_flags_response_for_local_evaluation_batch([team])

        flags_by_key = {f["key"]: f for f in results[team.id]["flags"]}
        expected = {"v1-sibling"}
        if version == 1 and not isinstance(version, bool):
            expected.add("depends-on-unsupported")
            prop = flags_by_key["depends-on-unsupported"]["filters"]["groups"][0]["properties"][0]
            assert prop["dependency_chain"] == []
        assert set(flags_by_key) == expected
        assert set(results[team.id]["cohorts"]) == {str(cohort.pk)}
        assert FLAG_PROCESSING_ERROR_COUNTER._value.get() == dropped_before
        unsupported.refresh_from_db()
        assert unsupported.filters == unsupported_filters

    @parameterized.expand(
        [
            ([], False),
            ([], True),
            ({"groups": [None]}, False),
            ({"groups": [None]}, True),
            ({"groups": [{"properties": {}}]}, False),
            ({"groups": [{"properties": {}}]}, True),
        ]
        + [
            ({"groups": [{"properties": [{"type": "cohort", "key": "id", "value": value}]}]}, deleted)
            for value in ("not-an-id", None, [7], True, False, 7.5, 7.0)
            for deleted in (False, True)
        ]
    )
    def test_batch_malformed_stored_config_keeps_other_teams(self, filters: Any, deleted: bool) -> None:
        other = self._create_team_with_project("Independent")
        bad = FeatureFlag.objects.create(team=self.team, key="malformed", filters={})
        FeatureFlag.objects.filter(pk=bad.pk).update(filters=filters, deleted=deleted)
        FeatureFlag.objects.create(
            team=self.team,
            key="depends-on-malformed",
            filters={"groups": [{"properties": [{"type": "flag", "key": bad.pk, "value": False}]}]},
        )
        FeatureFlag.objects.create(team=self.team, key="healthy", filters={"groups": []})
        # The other team's healthy flag shares the malformed flag's key, and its dependent
        # references it by key, so an exclusion leaking across teams would drop both.
        FeatureFlag.objects.create(team=other, key="malformed", filters={"groups": []})
        FeatureFlag.objects.create(
            team=other,
            key="other-dependent",
            filters={"groups": [{"properties": [{"type": "flag", "key": "malformed", "value": True}]}]},
        )
        dropped_before = FLAG_PROCESSING_ERROR_COUNTER._value.get()
        result = _get_flags_response_for_local_evaluation_batch([self.team, other])
        assert [flag["key"] for flag in result[self.team.id]["flags"]] == ["healthy"]
        assert [flag["key"] for flag in result[other.id]["flags"]] == ["malformed", "other-dependent"]
        assert FLAG_PROCESSING_ERROR_COUNTER._value.get() == dropped_before + (not deleted)

    @parameterized.expand([(False, False), (False, True), (True, False), (True, True)])
    def test_batch_exclusions_distinguish_numeric_keys_from_ids(
        self, deleted: bool, unsupported_numeric_key: bool
    ) -> None:
        healthy = FeatureFlag.objects.create(team=self.team, key="healthy", filters={"groups": []})
        unsupported = FeatureFlag.objects.create(
            team=self.team,
            key=str(healthy.pk) if unsupported_numeric_key else "unsupported",
            filters={"version": 2},
            deleted=deleted,
        )
        if not unsupported_numeric_key:
            healthy.key = str(unsupported.pk)
            healthy.save()
        for target, key in ((healthy, "healthy-dependent"), (unsupported, "unsupported-dependent")):
            FeatureFlag.objects.create(
                team=self.team,
                key=key,
                filters={"groups": [{"properties": [{"type": "flag", "key": target.pk, "value": False}]}]},
            )
        result = _get_flags_response_for_local_evaluation_batch([self.team])[self.team.id]
        assert {flag["key"] for flag in result["flags"]} == {healthy.key, "healthy-dependent"}
        dependent = next(flag for flag in result["flags"] if flag["key"] == "healthy-dependent")
        prop = dependent["filters"]["groups"][0]["properties"][0]
        assert prop["key"] == healthy.key
        assert prop["dependency_chain"] == [healthy.key]

    @parameterized.expand(
        [
            (None,),
            ([],),
            ({},),
            ({"tier": "example"},),
            ({"type": "paid"},),
            ({"values": ["paid"]},),
            ([{"type": "person", "key": "tier", "value": "example"}],),
            ({"type": "and", "values": [{"type": "person", "key": "tier", "value": "example"}]},),
            ({"type": "AND", "values": [{}]},),
        ]
    )
    def test_batch_preserves_legacy_cohort_property_forms(
        self, properties: list[dict[str, str]] | dict[str, Any] | None
    ) -> None:
        cohort = self._create_cohort(self.team, "Legacy properties")
        Cohort.objects.filter(pk=cohort.pk).update(filters={"properties": properties})
        FeatureFlag.objects.create(
            team=self.team,
            key="healthy",
            filters={"groups": [{"properties": [{"type": "cohort", "key": "id", "value": cohort.pk}]}]},
        )
        result = _get_flags_response_for_local_evaluation(self.team)
        cohort.refresh_from_db()
        assert [flag["key"] for flag in result["flags"]] == ["healthy"]
        assert result["cohorts"][str(cohort.pk)] == cohort.properties.to_dict()

    @parameterized.expand(
        [
            ("null_leaf", {"type": "AND", "values": [None]}),
            (
                "untyped_group",
                {"type": "AND", "values": [{"values": [{"type": "person", "key": "tier", "value": "example"}]}]},
            ),
            ("invalid_group_type", {"type": "XOR", "values": []}),
            ("missing_leaf_key", {"type": "AND", "values": [{"type": "person", "value": "example"}]}),
            ("missing_leaf_value", {"type": "AND", "values": [{"type": "person", "key": "tier"}]}),
            (
                "invalid_leaf_type",
                {"type": "AND", "values": [{"type": "unknown", "key": "tier", "value": "example"}]},
            ),
            (
                "mixed_group",
                {
                    "type": "AND",
                    "values": [
                        {"type": "AND", "values": []},
                        {"type": "person", "key": "tier", "value": "example"},
                    ],
                },
            ),
        ]
        + [
            (f"cohort_{value}", {"type": "AND", "values": [{"type": "cohort", "key": "id", "value": value}]})
            for value in ("not-an-id", True, False, 7.5, 7.0)
        ]
        + [("list_missing_leaf_key", [{"type": "person", "value": "example"}])]
    )
    def test_batch_malformed_nested_cohort_keeps_independent_flags(
        self, _name: str, properties: list[dict[str, Any]] | dict[str, Any]
    ) -> None:
        child = self._create_cohort(self.team, "Malformed child")
        parent = Cohort.objects.create(
            team=self.team,
            name="Parent",
            filters={"properties": {"type": "AND", "values": [{"type": "cohort", "key": "id", "value": child.pk}]}},
        )
        Cohort.objects.filter(pk=child.pk).update(filters={"properties": properties})
        affected = FeatureFlag.objects.create(
            team=self.team,
            key="affected",
            filters={"groups": [{"properties": [{"type": "cohort", "key": "id", "value": parent.pk}]}]},
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="dependent",
            filters={"groups": [{"properties": [{"type": "flag", "key": affected.pk, "value": False}]}]},
        )
        valid = self._create_cohort(self.team, "Valid")
        FeatureFlag.objects.create(
            team=self.team,
            key="healthy",
            filters={"groups": [{"properties": [{"type": "cohort", "key": "id", "value": valid.pk}]}]},
        )
        result = _get_flags_response_for_local_evaluation(self.team)
        assert [flag["key"] for flag in result["flags"]] == ["healthy"]
        assert result["cohorts"] == {str(valid.pk): valid.properties.to_dict()}

    def test_batch_team_failure_keeps_other_teams(self) -> None:
        other = self._create_team_with_project("Independent")
        FeatureFlag.objects.create(team=self.team, key="poison", filters={"groups": []})
        FeatureFlag.objects.create(team=other, key="other", filters={"groups": []})

        def transform(flags: list[dict[str, Any]], flag_id_to_key: dict[str, str]) -> list[dict[str, Any]]:
            if any(flag["key"] == "poison" for flag in flags):
                raise RuntimeError("transformation failed")
            return _transform_flag_property_dependencies(flags, flag_id_to_key)

        with patch(
            "products.feature_flags.backend.local_evaluation._transform_flag_property_dependencies",
            side_effect=transform,
        ):
            results = _get_flags_response_for_local_evaluation_batch([self.team, other])
            with self.assertRaises(RuntimeError):
                _get_flags_response_for_local_evaluation(self.team)

        # The failed team is left out rather than published empty.
        assert self.team.id not in results
        assert [flag["key"] for flag in results[other.id]["flags"]] == ["other"]


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestFlagDefinitionsCache(BaseTest):
    """Tests for flag definitions HyperCache operations."""

    def setUp(self):
        super().setUp()
        clear_flag_definition_caches(self.team, kinds=["redis", "s3"])

    def test_cache_key_format_is_stable(self):
        """
        Changing the key format would orphan existing cached data,
        causing a cold cache on deploy.
        """
        key = flag_definitions_hypercache.get_cache_key(self.team)

        assert key == f"cache/teams/{self.team.id}/feature_flags/flags_with_cohorts.json"

    def test_update_flag_definitions_cache_accepts_team_id(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = update_flag_definitions_cache(self.team.id)
        assert result is True

        data, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "redis"
        assert data is not None
        assert len(data["flags"]) == 1

    def test_update_flag_definitions_cache_returns_false_for_nonexistent_team(self):
        result = update_flag_definitions_cache(999999)
        assert result is False

    def test_cold_read_of_cross_region_sentinel_returns_none_without_querying_team(self):
        # The EU mirror sentinel has no backing Team row, so a cold read must
        # short-circuit in the load_fn instead of raising Team.DoesNotExist.
        clear_flag_definition_caches(EU_CROSS_REGION_MIRROR_CACHE_KEY, kinds=["redis", "s3"])

        with patch.object(Team.objects, "get") as mock_team_get:
            result = flag_definitions_hypercache.get_from_cache(EU_CROSS_REGION_MIRROR_CACHE_KEY)

        assert result is None
        mock_team_get.assert_not_called()

    def test_clear_flag_definition_caches(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        update_flag_definitions_cache(self.team)

        _, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "redis"

        clear_flag_definition_caches(self.team, kinds=["redis", "s3"])

        _, source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert source == "db"

    def test_hypercache_config_is_properly_configured(self):
        config = FLAG_DEFINITIONS_HYPERCACHE_MANAGEMENT_CONFIG
        assert config.cache_name == "flag_definitions"
        assert config.hypercache == flag_definitions_hypercache
        assert config.update_fn == _update_flag_definitions
        # Grace-period skip prevents the verifier from flagging caches whose
        # underlying flags were just updated and whose async rebuild is still in flight.
        assert config.get_team_ids_to_skip_fix_fn == get_team_ids_with_recently_updated_flags

    def test_hypercache_mirrors_writes_to_shared_cache_when_dedicated_alias_registered(self):
        # HyperCache.__init__ reads CACHES[alias]["LOCATION"] for its writer URL;
        # the in-memory backend ignores the stub value.
        with override_settings(
            CACHES={
                "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
                FLAGS_DEDICATED_CACHE_ALIAS: {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "redis://stub:6379/",
                },
            }
        ):
            hypercache = _build_flag_definitions_hypercache()
            assert hypercache.cache_client is caches[FLAGS_DEDICATED_CACHE_ALIAS]
            assert hypercache.secondary_cache_client is caches["default"]

            hypercache.set_cache_value_redis_only(self.team.id, {"flags": [], "v": 1})

            cache_key = hypercache.get_cache_key(self.team.id)
            etag_key = hypercache.get_etag_key(self.team.id)
            dedicated_value = caches[FLAGS_DEDICATED_CACHE_ALIAS].get(cache_key)
            assert dedicated_value is not None
            assert caches["default"].get(cache_key) == dedicated_value
            dedicated_etag = caches[FLAGS_DEDICATED_CACHE_ALIAS].get(etag_key)
            assert dedicated_etag is not None
            assert caches["default"].get(etag_key) == dedicated_etag

    def test_hypercache_uses_default_cache_without_mirror_when_alias_absent(self):
        with override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}):
            hypercache = _build_flag_definitions_hypercache()
            assert hypercache.cache_client is cache
            assert hypercache.secondary_cache_client is None

    def test_update_flag_definitions_cache_returns_false_on_failure(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        with patch.object(flag_definitions_hypercache, "update_cache", return_value=False):
            result = update_flag_definitions_cache(self.team)

        assert result is False

    def test_update_flag_definitions_cache_keeps_previous_entry_when_transformation_fails(self) -> None:
        FeatureFlag.objects.create(team=self.team, key="first", created_by=self.user, filters={"groups": []})
        assert update_flag_definitions_cache(self.team) is True
        previous = flag_definitions_hypercache.get_from_cache(self.team)
        FeatureFlag.objects.create(team=self.team, key="second", created_by=self.user, filters={"groups": []})

        with patch(
            "products.feature_flags.backend.local_evaluation._transform_flag_property_dependencies",
            side_effect=RuntimeError("transformation failed"),
        ):
            assert update_flag_definitions_cache(self.team) is False

        assert flag_definitions_hypercache.get_from_cache(self.team) == previous

    def test_update_flag_definitions_cache_passes_custom_ttl(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        with patch.object(flag_definitions_hypercache, "update_cache", return_value=True) as mock_update:
            update_flag_definitions_cache(self.team, ttl=3600)

        mock_update.assert_called_once_with(self.team, ttl=3600)


@override_settings(FLAGS_REDIS_URL="redis://test")
class TestVerifyFlagDefinitions(BaseTest):
    """Tests for flag definitions cache verification."""

    def setUp(self):
        super().setUp()
        clear_flag_definition_caches(self.team, kinds=["redis", "s3"])

    def test_verify_returns_miss_when_cache_empty(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = verify_team_flag_definitions(self.team)

        assert result["status"] == "miss"
        assert result["issue"] == "CACHE_MISS"

    def test_verify_returns_match_when_cache_matches(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        update_flag_definitions_cache(self.team)

        result = verify_team_flag_definitions(self.team)

        assert result["status"] == "match"
        assert result["issue"] == ""

    @parameterized.expand(
        [
            ("minimal_flag_called_events", True, "MINIMAL_FLAG_CALLED_EVENTS_MISMATCH"),
            ("property_matching_version", 2, "PROPERTY_MATCHING_VERSION_MISMATCH"),
            ("null_counts_as_not_set", True, "NULL_COUNTS_AS_NOT_SET_MISMATCH"),
        ]
    )
    def test_verify_detects_a_stale_team_setting(self, setting, new_value, mismatch_type):
        # A team whose blob was cached before a setting changed must report drift, so that
        # verify-and-fix rewrites the blob. Otherwise local-eval SDKs keep the stale setting
        # until TTL expiry if the staff endpoint's rebuild task was lost.
        TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()
        update_flag_definitions_cache(self.team)

        TeamFeatureFlagsConfig.objects.update_or_create(team=self.team, defaults={setting: new_value})

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert f"{setting} mismatch" in result["details"]
        assert {"type": mismatch_type, "flag_key": setting} in result["diffs"]

    @parameterized.expand(
        [("minimal_flag_called_events",), ("property_matching_version",), ("null_counts_as_not_set",)]
    )
    def test_verify_treats_absent_setting_key_as_legacy_default(self, setting):
        # Pre-existing blobs written before the key existed must not report drift for
        # teams on the legacy value. SDKs assume the legacy value when the key is absent.
        # Without this, the first verification after deploy rewrites every team's blob.
        TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()
        update_flag_definitions_cache(self.team)
        cached, _ = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert cached is not None
        legacy_blob = {k: v for k, v in cached.items() if k != setting}
        flag_definitions_hypercache.set_cache_value(self.team, legacy_blob)

        result = verify_team_flag_definitions(self.team)

        assert result["status"] == "match"

    def test_verify_detects_a_stale_timezone(self):
        update_flag_definitions_cache(self.team)
        Team.objects.filter(pk=self.team.pk).update(timezone="Europe/Oslo")
        self.team.refresh_from_db()

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert "timezone mismatch" in result["details"]
        assert {"type": "TIMEZONE_MISMATCH", "flag_key": "timezone"} in result["diffs"]
        assert result["db_data"]["timezone"] == "Europe/Oslo"

    @parameterized.expand([("UTC", "match"), ("Europe/Oslo", "mismatch")])
    def test_verify_reads_a_blob_without_timezone_as_utc(self, timezone, expected_status):
        Team.objects.filter(pk=self.team.pk).update(timezone=timezone)
        self.team.refresh_from_db()
        update_flag_definitions_cache(self.team)
        cached, _ = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert cached is not None
        flag_definitions_hypercache.set_cache_value(self.team, {k: v for k, v in cached.items() if k != "timezone"})

        result = verify_team_flag_definitions(self.team)

        assert result["status"] == expected_status

    def test_verify_returns_mismatch_when_flag_key_renamed(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        update_flag_definitions_cache(self.team)

        flag.key = "modified-flag"
        flag.save()

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert result["issue"] == "DATA_MISMATCH"
        assert "1 missing, 1 stale" in result["details"]
        missing_diffs = [d for d in result["diffs"] if d["type"] == "MISSING_IN_CACHE"]
        stale_diffs = [d for d in result["diffs"] if d["type"] == "STALE_IN_CACHE"]
        assert len(missing_diffs) == 1
        assert missing_diffs[0]["flag_key"] == "modified-flag"
        assert len(stale_diffs) == 1
        assert stale_diffs[0]["flag_key"] == "test-flag"

    def test_verify_returns_field_mismatch_when_flag_filters_changed(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        update_flag_definitions_cache(self.team)

        flag.filters = {"groups": [{"properties": [], "rollout_percentage": 50}]}
        flag.save()

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert result["issue"] == "DATA_MISMATCH"
        assert "1 mismatched" in result["details"]
        field_mismatch_diffs = [d for d in result["diffs"] if d["type"] == "FIELD_MISMATCH"]
        assert len(field_mismatch_diffs) == 1
        assert field_mismatch_diffs[0]["flag_key"] == "test-flag"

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
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        update_flag_definitions_cache(self.team)

        cached_data, _source = flag_definitions_hypercache.get_from_cache_with_source(self.team)
        assert cached_data is not None
        assert len(cached_data["flags"]) == 1
        mutate_cached_flag(cached_data["flags"][0])
        flag_definitions_hypercache.set_cache_value(self.team, cached_data)

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == expected_status
        if expected_diff_field is not None:
            field_mismatch_diffs = [d for d in result["diffs"] if d["type"] == "FIELD_MISMATCH"]
            assert len(field_mismatch_diffs) == 1
            assert field_mismatch_diffs[0]["flag_key"] == "test-flag"
            assert expected_diff_field in field_mismatch_diffs[0]["diff_fields"]

    def test_verify_returns_mismatch_when_cohort_changed(self):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test Cohort",
            groups=[{"properties": [{"key": "email", "value": "test@example.com", "type": "person"}]}],
        )

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={
                "groups": [
                    {
                        "properties": [{"key": "id", "value": cohort.pk, "type": "cohort"}],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        update_flag_definitions_cache(self.team)

        cohort.groups = [{"properties": [{"key": "email", "value": "changed@example.com", "type": "person"}]}]
        cohort.save()

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert result["issue"] == "DATA_MISMATCH"
        assert "cohorts mismatch" in result["details"]
        assert "diffs" in result
        cohorts_diff = [d for d in result["diffs"] if d.get("type") == "COHORTS_MISMATCH"]
        assert len(cohorts_diff) == 1

    def test_verify_returns_mismatch_when_group_type_mapping_changed(self):
        mapping = create_group_type_mapping(
            team=self.team,
            project_id=self.team.project_id,
            group_type="company",
            group_type_index=0,
        )

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={
                "aggregation_group_type_index": 0,
                "groups": [{"properties": [], "rollout_percentage": 100}],
            },
        )

        update_flag_definitions_cache(self.team)

        mapping.group_type = "organization"
        _seed_group_type_mapping_into_fake(mapping)

        result = verify_team_flag_definitions(self.team, verbose=True)

        assert result["status"] == "mismatch"
        assert result["issue"] == "DATA_MISMATCH"
        assert "group_type_mapping mismatch" in result["details"]
        assert "diffs" in result
        mapping_diff = [d for d in result["diffs"] if d.get("type") == "GROUP_TYPE_MAPPING_MISMATCH"]
        assert len(mapping_diff) == 1


@override_settings(
    FLAGS_REDIS_URL="redis://test",
    CACHES={
        **settings.CACHES,
        "flags_dedicated": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "flags-definitions-test",
        },
    },
)
class TestFlagDefinitionsManagementCommands(BaseTest):
    """Tests for flag definitions cache management commands."""

    def setUp(self):
        super().setUp()
        clear_flag_definition_caches(self.team, kinds=["redis", "s3"])

    def test_verify_command_reports_results(self):
        from io import StringIO

        from django.core.management import call_command

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        out = StringIO()
        call_command("verify_flag_definitions_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        assert output.count("Verification Results") == 1

    def test_warm_command_processes_teams(self):
        from io import StringIO

        from django.core.management import call_command

        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        out = StringIO()
        call_command("warm_flag_definitions_cache", f"--team-ids={self.team.id}", stdout=out)

        output = out.getvalue()
        assert "Successful: 1" in output


@override_settings(FLAGS_REDIS_URL=None)
class TestFlagDefinitionsCacheWithoutRedis(BaseTest):
    def test_update_flag_definitions_cache_returns_true_without_redis(self):
        FeatureFlag.objects.create(
            team=self.team,
            key="test-flag",
            created_by=self.user,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

        result = update_flag_definitions_cache(self.team)
        assert result is True


class TestFlagDependencyChainTransformation(BaseTest):
    """`dependency_chain` transformation in the local evaluation payload.

    Ported from the removed Django-endpoint tests; exercises `_build_all_dependency_chains`
    via the response builder directly, now that the HTTP endpoint is served by Rust.
    """

    def setUp(self):
        super().setUp()
        FeatureFlag.objects.filter(team=self.team).delete()
        clear_flag_definition_caches(self.team)

    def _find_flag(self, flags: list[dict], key: str) -> dict:
        return next(flag for flag in flags if flag["key"] == key)

    def test_complex_chain(self):
        """Dependency transformation with a chain C -> B -> A (topologically sorted)."""
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            name="Flag A",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "email", "type": "person", "value": "test@example.com", "operator": "exact"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            name="Flag B",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_a.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-c",
            name="Flag C",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_b.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        flag_c_data = self._find_flag(flags, "flag-c")
        properties = flag_c_data["filters"]["groups"][0]["properties"]
        flag_property = next(prop for prop in properties if prop["type"] == "flag")
        # ID should be converted to key, with the full chain (topologically sorted)
        self.assertEqual(flag_property["key"], "flag-b")
        self.assertIn("dependency_chain", flag_property)
        self.assertEqual(flag_property["dependency_chain"], ["flag-a", "flag-b"])

        flag_b_data = self._find_flag(flags, "flag-b")
        properties_b = flag_b_data["filters"]["groups"][0]["properties"]
        flag_property_b = next(prop for prop in properties_b if prop["type"] == "flag")
        self.assertEqual(flag_property_b["dependency_chain"], ["flag-a"])

    def test_circular_dependency(self):
        """A <-> B cycle yields empty dependency chains."""
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            name="Flag A",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "email", "type": "person", "value": "test@example.com", "operator": "exact"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            name="Flag B",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_a.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        flag_a.filters = {
            "groups": [
                {
                    "properties": [
                        {"key": str(flag_b.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                    ],
                    "rollout_percentage": 100,
                }
            ]
        }
        flag_a.save()

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]
        self.assertEqual(len(flags), 2)

        flag_a_data = self._find_flag(flags, "flag-a")
        flag_b_data = self._find_flag(flags, "flag-b")

        properties_a = flag_a_data["filters"]["groups"][0]["properties"]
        flag_properties_a = [prop for prop in properties_a if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties_a), 1)
        self.assertEqual(flag_properties_a[0]["dependency_chain"], [])

        properties_b = flag_b_data["filters"]["groups"][0]["properties"]
        flag_properties_b = [prop for prop in properties_b if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties_b), 1)
        self.assertEqual(flag_properties_b[0]["dependency_chain"], [])

    def test_multiple_and_transitive_dependencies(self):
        """C depends on A and B; D depends on C (transitive chain A,B,C)."""
        flag_a = FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            name="Flag A",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            name="Flag B",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        flag_c = FeatureFlag.objects.create(
            team=self.team,
            key="flag-c",
            name="Flag C",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_a.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                            {"key": str(flag_b.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                            {"key": "email", "type": "person", "value": "test@example.com", "operator": "exact"},
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-d",
            name="Flag D",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_c.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                            {"key": "country", "type": "person", "value": "US", "operator": "exact"},
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        flag_c_data = self._find_flag(flags, "flag-c")
        properties = flag_c_data["filters"]["groups"][0]["properties"]
        flag_properties = [prop for prop in properties if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties), 2)
        self.assertEqual({prop["key"] for prop in flag_properties}, {"flag-a", "flag-b"})
        for prop in flag_properties:
            self.assertIn("dependency_chain", prop)
            if prop["key"] == "flag-a":
                self.assertEqual(prop["dependency_chain"], ["flag-a"])
            elif prop["key"] == "flag-b":
                self.assertEqual(prop["dependency_chain"], ["flag-b"])

        flag_d_data = self._find_flag(flags, "flag-d")
        properties_d = flag_d_data["filters"]["groups"][0]["properties"]
        flag_properties_d = [prop for prop in properties_d if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties_d), 1)
        self.assertEqual(flag_properties_d[0]["key"], "flag-c")
        self.assertEqual(flag_properties_d[0]["dependency_chain"], ["flag-a", "flag-b", "flag-c"])

    def test_self_dependency(self):
        """A flag referencing itself yields an empty dependency chain."""
        FeatureFlag.objects.create(
            team=self.team,
            key="self-flag",
            name="Self Flag",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "self-flag", "type": "flag", "value": True, "operator": "flag_evaluates_to"},
                            {"key": "email", "type": "person", "value": "test@example.com", "operator": "exact"},
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        self_flag_data = self._find_flag(flags, "self-flag")
        properties = self_flag_data["filters"]["groups"][0]["properties"]
        flag_properties = [prop for prop in properties if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties), 1)
        self.assertEqual(flag_properties[0]["key"], "self-flag")
        self.assertEqual(flag_properties[0]["dependency_chain"], [])

    def test_self_referencing_circular_dependency(self):
        """A -> B where B references itself: both chains empty."""
        flag_b = FeatureFlag.objects.create(
            team=self.team,
            key="flag-b",
            name="Flag B",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": "flag-b", "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            name="Flag A",
            filters={
                "groups": [
                    {
                        "properties": [
                            {"key": str(flag_b.id), "type": "flag", "value": True, "operator": "flag_evaluates_to"}
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        flag_b_data = self._find_flag(flags, "flag-b")
        properties_b = flag_b_data["filters"]["groups"][0]["properties"]
        flag_properties_b = [prop for prop in properties_b if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties_b), 1)
        self.assertEqual(flag_properties_b[0]["key"], "flag-b")
        self.assertEqual(flag_properties_b[0]["dependency_chain"], [])

        flag_a_data = self._find_flag(flags, "flag-a")
        properties_a = flag_a_data["filters"]["groups"][0]["properties"]
        flag_properties_a = [prop for prop in properties_a if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties_a), 1)
        self.assertEqual(flag_properties_a[0]["key"], "flag-b")
        self.assertEqual(flag_properties_a[0]["dependency_chain"], [])

    def test_missing_dependency(self):
        """A reference to a non-existent flag id keeps the id and yields an empty chain."""
        non_existent_flag_id = "999999"
        FeatureFlag.objects.create(
            team=self.team,
            key="flag-a",
            name="Flag A",
            filters={
                "groups": [
                    {
                        "properties": [
                            {
                                "key": non_existent_flag_id,
                                "type": "flag",
                                "value": True,
                                "operator": "flag_evaluates_to",
                            },
                            {"key": "email", "type": "person", "value": "test@example.com", "operator": "exact"},
                        ],
                        "rollout_percentage": 100,
                    }
                ]
            },
        )

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        flag_a_data = self._find_flag(flags, "flag-a")
        properties = flag_a_data["filters"]["groups"][0]["properties"]
        flag_properties = [prop for prop in properties if prop["type"] == "flag"]
        self.assertEqual(len(flag_properties), 1)
        self.assertEqual(flag_properties[0]["key"], non_existent_flag_id)
        self.assertEqual(flag_properties[0]["dependency_chain"], [])

    def test_shared_dependencies(self):
        """Multiple flags depending on the same shared flag each get the same chain."""
        shared_flag = FeatureFlag.objects.create(
            team=self.team,
            key="shared-dependency",
            name="Shared Dependency",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        dependent_flags = []
        for i in range(5):
            flag = FeatureFlag.objects.create(
                team=self.team,
                key=f"dependent-flag-{i}",
                name=f"Dependent Flag {i}",
                filters={
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": str(shared_flag.id),
                                    "type": "flag",
                                    "value": True,
                                    "operator": "flag_evaluates_to",
                                }
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
            )
            dependent_flags.append(flag)

        response = _get_flags_response_for_local_evaluation(self.team)
        flags = response["flags"]

        for i, _flag in enumerate(dependent_flags):
            flag_data = self._find_flag(flags, f"dependent-flag-{i}")
            properties = flag_data["filters"]["groups"][0]["properties"]
            flag_properties = [prop for prop in properties if prop["type"] == "flag"]
            self.assertEqual(len(flag_properties), 1)
            self.assertEqual(flag_properties[0]["key"], "shared-dependency")
            self.assertEqual(flag_properties[0]["dependency_chain"], ["shared-dependency"])
