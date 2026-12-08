from datetime import UTC, datetime
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status
from structlog.testing import capture_logs

from posthog.models.organization import Organization
from posthog.models.team import Team
from posthog.models.team.extensions import get_or_create_team_extension

from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend import flag_evaluations_mode
from products.feature_flags.backend.api.staff_team_config import (
    MAX_IDS_PER_MODE_WRITE,
    MAX_TEAM_IDS_PER_QUERY,
    StaffFlagEvaluationsModeMutationSerializer,
    StaffTeamConfigMutationSerializer,
)
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.flags import get_organization_flag_evaluations_mode
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.feature_flags.backend.models.team_feature_flags_config import (
    MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING,
    MAX_FEATURE_FLAGS_OVERRIDE_CEILING,
    PropertyMatchingVersion,
    TeamFeatureFlagsConfig,
)

LIST_URL = "/api/feature_flags_staff_team_config/"
SET_URL = "/api/feature_flags_staff_team_config/set/"
SET_FLAG_EVALUATIONS_MODE_URL = "/api/feature_flags_staff_team_config/set_flag_evaluations_mode/"
FLAG_CALL_METRIC = {
    "kind": "ExperimentMetric",
    "metric_type": "mean",
    "source": {"kind": "EventsNode", "event": "$feature_flag_called"},
}


def _list_url(team_ids: list[int]) -> str:
    query = "&".join(f"team_ids={team_id}" for team_id in team_ids)
    return f"{LIST_URL}?{query}"


class TestFeatureFlagsStaffTeamConfigAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.user.is_staff = True
        self.user.save()

    def _stored_modes(self, *organizations: Organization) -> list[int | None]:
        stored: dict[UUID, int] = dict(
            OrganizationFeatureFlagsConfig.objects.filter(organization__in=organizations).values_list(
                "organization_id", "flag_evaluations_mode"
            )
        )
        return [stored.get(organization.id) for organization in organizations]

    def _store_mode(self, organization: Organization, mode: FlagEvaluationsMode) -> None:
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=organization, defaults={"flag_evaluations_mode": mode}
        )

    def test_non_staff_user_gets_403_on_every_endpoint(self):
        self.user.is_staff = False
        self.user.save()

        list_response = self.client.get(_list_url([self.team.id]))
        self.assertEqual(list_response.status_code, status.HTTP_403_FORBIDDEN)

        set_response = self.client.post(
            SET_URL, {"team_id": self.team.id, "minimal_flag_called_events": True}, format="json"
        )
        self.assertEqual(set_response.status_code, status.HTTP_403_FORBIDDEN)

        mode_response = self.client.post(
            SET_FLAG_EVALUATIONS_MODE_URL,
            {"flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS, "team_ids": [self.team.id]},
            format="json",
        )
        self.assertEqual(mode_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(get_organization_flag_evaluations_mode(self.organization.id), FlagEvaluationsMode.EVENTS)

    def test_list_returns_config_for_existing_teams_and_skips_unknown_ids(self):
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        config = get_or_create_team_extension(other_team, TeamFeatureFlagsConfig)
        config.minimal_flag_called_events = True
        config.property_matching_version = PropertyMatchingVersion.EXPLICIT
        config.null_counts_as_not_set = True
        config.max_feature_flags_override = 5000
        config.max_archived_feature_flags_override = 300
        config.save(
            update_fields=[
                "minimal_flag_called_events",
                "property_matching_version",
                "null_counts_as_not_set",
                "max_feature_flags_override",
                "max_archived_feature_flags_override",
            ]
        )
        FeatureFlag.objects.create(team=other_team, created_by=self.user, key="other-1", filters={"groups": []})
        FeatureFlag.objects.create(team=other_team, created_by=self.user, key="other-2", filters={"groups": []})
        FeatureFlag.objects.create(
            team=other_team,
            created_by=self.user,
            key="other-archived",
            filters={"groups": []},
            active=False,
            archived=True,
        )
        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).update(
            flag_evaluations_mode=FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY, keep_writing_flag_calls_to_events=True
        )

        missing_id = other_team.id + 9999
        response = self.client.get(_list_url([self.team.id, other_team.id, missing_id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = {
            row["team_id"]: (
                row["minimal_flag_called_events"],
                row["property_matching_version"],
                row["null_counts_as_not_set"],
                row["max_feature_flags_override"],
                row["effective_max_feature_flags"],
                row["flag_evaluations_mode"],
                row["keep_writing_flag_calls_to_events"],
                row["feature_flag_count"],
                row["max_archived_feature_flags_override"],
                row["effective_max_archived_feature_flags"],
                row["archived_feature_flag_count"],
            )
            for row in response.json()["results"]
        }
        # self.team's row was auto-created (still False, no override) by the team-creation
        # signal; missing_id doesn't correspond to a real team and must not appear at all.
        # other_team's count of 2 (not 0) proves feature_flag_count reflects the real count
        # rather than a hardcoded placeholder. Its archived flag is counted only against the archived limit.
        self.assertEqual(
            results,
            {
                self.team.id: (False, 1, False, None, 2000, 2, True, 0, None, 5000, 0),
                other_team.id: (True, 2, True, 5000, 5000, 2, True, 2, 300, 300, 1),
            },
        )

    def test_list_defaults_to_false_when_config_row_is_missing(self):
        # Models a legacy team and organization that predate these extensions (no auto-created rows).
        # list() must fall back to defaults rather than 500ing on the missing rows.
        TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()
        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).delete()

        response = self.client.get(_list_url([self.team.id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json()["results"],
            [
                {
                    "team_id": self.team.id,
                    "minimal_flag_called_events": False,
                    "property_matching_version": 1,
                    "null_counts_as_not_set": False,
                    "max_feature_flags_override": None,
                    "effective_max_feature_flags": 2000,
                    "flag_evaluations_mode": 0,
                    "keep_writing_flag_calls_to_events": False,
                    "feature_flag_count": 0,
                    "max_archived_feature_flags_override": None,
                    "effective_max_archived_feature_flags": 5000,
                    "archived_feature_flag_count": 0,
                }
            ],
        )

    def test_list_dedupes_repeated_team_ids(self):
        response = self.client.get(_list_url([self.team.id, self.team.id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_list_over_max_team_ids_returns_400(self):
        team_ids = list(range(1, MAX_TEAM_IDS_PER_QUERY + 2))
        response = self.client.get(_list_url(team_ids))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("minimal_flag_called_events", True),
            ("minimal_flag_called_events", False),
            ("property_matching_version", 2),
            ("null_counts_as_not_set", True),
        ]
    )
    def test_set_updates_db_value_and_enqueues_cache_refresh_tasks(self, setting, new_value):
        FeatureFlag.objects.create(team=self.team, created_by=self.user, key="counted", filters={"groups": []})
        FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="archived", filters={"groups": []}, active=False, archived=True
        )
        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).update(
            flag_evaluations_mode=FlagEvaluationsMode.READ_FLAG_EVALUATIONS
        )

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task") as mock_metadata_task,
            patch("products.feature_flags.backend.tasks.update_team_flags_cache") as mock_flags_task,
        ):
            response = self.client.post(SET_URL, {"team_id": self.team.id, setting: new_value}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "team_id": self.team.id,
                "minimal_flag_called_events": False,
                "property_matching_version": 1,
                "null_counts_as_not_set": False,
                "max_feature_flags_override": None,
                "effective_max_feature_flags": 2000,
                "flag_evaluations_mode": 1,
                "keep_writing_flag_calls_to_events": False,
                "feature_flag_count": 1,
                "max_archived_feature_flags_override": None,
                "effective_max_archived_feature_flags": 5000,
                "archived_feature_flag_count": 1,
                setting: new_value,
            },
        )

        config = TeamFeatureFlagsConfig.objects.get(team=self.team)
        self.assertEqual(getattr(config, setting), new_value)
        # /flags and /decide read this value out of team_metadata_hypercache, and local-eval
        # SDKs read it out of the flag-definitions blob — a bare DB write has no effect until
        # both caches are rebuilt.
        mock_metadata_task.delay.assert_called_once_with(self.team.id)
        mock_flags_task.delay.assert_called_once_with(self.team.id)

    @parameterized.expand(
        [
            ("minimal_flag_called_events", False, True, "old_value", "new_value"),
            ("property_matching_version", 1, 2, "old_property_matching_version", "new_property_matching_version"),
            ("null_counts_as_not_set", False, True, "old_null_counts_as_not_set", "new_null_counts_as_not_set"),
        ]
    )
    def test_set_logs_the_old_and_new_value(self, setting, old_value, new_value, old_key, new_key):
        TeamFeatureFlagsConfig.objects.filter(team=self.team).update(**{setting: old_value})

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task"),
            patch("products.feature_flags.backend.tasks.update_team_flags_cache"),
            capture_logs() as log_events,
        ):
            response = self.client.post(SET_URL, {"team_id": self.team.id, setting: new_value}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [log_event] = [e for e in log_events if e["event"] == "flags_staff_team_config_updated"]
        self.assertEqual((log_event[old_key], log_event[new_key]), (old_value, new_value))

    def test_set_returns_404_for_unknown_team(self):
        missing_id = self.team.id + 9999
        response = self.client.post(SET_URL, {"team_id": missing_id, "minimal_flag_called_events": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_set_creates_config_row_if_missing(self):
        # Exercises the get_or_create_team_extension create branch: don't rely on the
        # auto-created row from the team-creation signal.
        TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task"),
            patch("products.feature_flags.backend.tasks.update_team_flags_cache"),
        ):
            response = self.client.post(
                SET_URL, {"team_id": self.team.id, "minimal_flag_called_events": True}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        config = TeamFeatureFlagsConfig.objects.get(team=self.team)
        self.assertTrue(config.minimal_flag_called_events)

    @parameterized.expand(
        [
            (
                "override_only_leaves_minimal_flag_called_events_untouched",
                {"max_feature_flags_override": 5000},
                5000,
                False,
            ),
            (
                "minimal_flag_called_events_only_leaves_override_untouched",
                {"minimal_flag_called_events": True},
                1234,
                True,
            ),
        ]
    )
    def test_set_partial_update_leaves_the_other_setting_untouched(
        self, _name, body, expected_override, expected_minimal_flag_called_events
    ):
        # A naive
        # `config.max_feature_flags_override = validated.get("max_feature_flags_override")` would
        # clear the override to None on every minimal_flag_called_events toggle (and vice versa),
        # since a key absent from the request becomes None under .get(). set() must build
        # update_fields from only the keys actually present in validated_data.
        config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        config.minimal_flag_called_events = False
        config.max_feature_flags_override = 1234
        config.save(update_fields=["minimal_flag_called_events", "max_feature_flags_override"])

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task"),
            patch("products.feature_flags.backend.tasks.update_team_flags_cache"),
        ):
            response = self.client.post(SET_URL, {"team_id": self.team.id, **body}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The staff table renders this response directly, so returning the pre-save value (the
        # `old_*` local sits in the same scope with a near-identical name) would show a stale
        # limit until reload.
        self.assertEqual(response.json()["max_feature_flags_override"], expected_override)
        self.assertEqual(response.json()["effective_max_feature_flags"], expected_override)
        config.refresh_from_db()
        self.assertEqual(config.max_feature_flags_override, expected_override)
        self.assertEqual(config.minimal_flag_called_events, expected_minimal_flag_called_events)

    @parameterized.expand(
        [("flag_limit", "max_feature_flags_override"), ("archived_flag_limit", "max_archived_feature_flags_override")]
    )
    def test_set_clears_the_override_when_sent_null(self, _name, field):
        # DRF gives absent-vs-null three-way semantics for free (required=False, allow_null=True),
        # but only if the view actually distinguishes them. A regression that treats a present
        # `None` the same as an absent key would make the override permanently un-clearable from
        # the UI: the empty-input dialog submits an explicit null to mean "remove the override".
        config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        setattr(config, field, 5000)
        config.save(update_fields=[field])

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task"),
            patch("products.feature_flags.backend.tasks.update_team_flags_cache"),
        ):
            response = self.client.post(SET_URL, {"team_id": self.team.id, field: None}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        config.refresh_from_db()
        self.assertIsNone(getattr(config, field))

    def test_set_does_not_enqueue_cache_tasks_for_an_override_only_write(self):
        # Nothing outside Django reads max_feature_flags_override (the limit is read straight
        # from Postgres on flag create), unlike minimal_flag_called_events which /flags and
        # local-eval SDKs read out of caches. A regression that enqueues the fan-out
        # unconditionally would silently make this write look cache-dependent when it isn't.
        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task") as mock_metadata_task,
            patch("products.feature_flags.backend.tasks.update_team_flags_cache") as mock_flags_task,
        ):
            response = self.client.post(
                SET_URL, {"team_id": self.team.id, "max_feature_flags_override": 5000}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_metadata_task.delay.assert_not_called()
        mock_flags_task.delay.assert_not_called()

    def test_set_rejects_a_form_encoded_body(self):
        # parser_classes = [JSONParser] is the only thing stopping DRF's default_empty_html from
        # reading an absent minimal_flag_called_events as False on a limit-only write. Every other
        # test here posts JSON, so deleting that line would leave them all green while a real
        # form-encoded request silently switched the setting off.
        config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        config.minimal_flag_called_events = True
        config.save(update_fields=["minimal_flag_called_events"])

        response = self.client.post(
            SET_URL, {"team_id": self.team.id, "max_feature_flags_override": 5000}, format="multipart"
        )

        # JSONParser refuses the form body before the serializer runs. The unchanged setting below
        # pins the harm that the 415 guards against.
        self.assertEqual(response.status_code, status.HTTP_415_UNSUPPORTED_MEDIA_TYPE)
        config.refresh_from_db()
        self.assertTrue(config.minimal_flag_called_events)

    @parameterized.expand(
        [
            (f"{field}_{case}", field, override)
            for field in ("max_feature_flags_override", "max_archived_feature_flags_override")
            for case, override in (("a_value", 5000), ("an_explicit_null", None))
        ]
    )
    def test_set_refuses_an_override_on_an_environment_team(self, _name, field, override):
        # Flags are project-scoped, so get_max_feature_flags_for_team reads the override off the
        # project root. A row written on an environment team would never be read, leaving staff
        # believing they had granted capacity that was silently inert.
        #
        # The null case is refused too, since the guard keys on the field being present rather than
        # on its value. Clearing an override that was never writable here is a no-op, so refusing
        # it costs nothing and keeps one answer for "can this team hold an override?". Pinned so a
        # later `validated.get(...) is not None` refactor can't flip it silently.
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Environment"
        )

        response = self.client.post(SET_URL, {"team_id": environment.id, field: override}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(str(self.team.id), str(response.json()))
        self.assertIsNone(getattr(TeamFeatureFlagsConfig.objects.get(team=environment), field))

    def test_list_shows_an_environment_team_its_project_roots_override(self):
        # The override is enforced against the project root, so displaying the environment team's
        # own row (which has none) would show Default while the validator enforces the root's
        # override. list() must resolve the override to the root.
        root_config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        root_config.max_feature_flags_override = 5000
        root_config.max_archived_feature_flags_override = 300
        root_config.save(update_fields=["max_feature_flags_override", "max_archived_feature_flags_override"])
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Environment"
        )

        response = self.client.get(_list_url([environment.id]))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = response.json()["results"][0]
        self.assertEqual(row["max_feature_flags_override"], 5000)
        self.assertEqual(row["effective_max_feature_flags"], 5000)
        self.assertEqual(row["max_archived_feature_flags_override"], 300)
        self.assertEqual(row["effective_max_archived_feature_flags"], 300)

    def test_set_response_shows_an_environment_team_its_project_roots_override(self):
        # An environment team reaches set() only on a minimal_flag_called_events-only edit, and its
        # response row still has to show the root's override rather than its own empty one, or the
        # staff table renders Default right after an edit.
        root_config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        root_config.max_feature_flags_override = 5000
        root_config.max_archived_feature_flags_override = 300
        root_config.save(update_fields=["max_feature_flags_override", "max_archived_feature_flags_override"])
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Environment"
        )

        with (
            patch("posthog.tasks.team_metadata.update_team_metadata_cache_task"),
            patch("products.feature_flags.backend.tasks.update_team_flags_cache"),
        ):
            response = self.client.post(
                SET_URL, {"team_id": environment.id, "minimal_flag_called_events": True}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["max_feature_flags_override"], 5000)
        self.assertEqual(response.json()["effective_max_feature_flags"], 5000)
        self.assertEqual(response.json()["max_archived_feature_flags_override"], 300)

    @parameterized.expand(
        [
            ("raises_the_organization_below_the_mode", False, False, [1, 2], (True, False), (False, True)),
            ("dry_run_writes_nothing", True, False, [None, 2], (True, False), (False, True)),
            ("allow_downgrade_lowers_the_organization_above", False, True, [1, 1], (True, True), (False, False)),
        ]
    )
    def test_set_flag_evaluations_mode_moves_the_organizations_of_the_teams(
        self, _name, dry_run, allow_downgrade, expected_modes, expected_changed, expected_left_above_mode
    ):
        # The staff UI previews every change with dry_run, so a view that dropped dry_run on the way to
        # the helper would write on every preview. A view that dropped allow_downgrade would never
        # lower the organization on mode 2.
        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).delete()
        sibling = Team.objects.create(organization=self.organization, name="Sibling")
        Team.objects.create(organization=self.organization, name="Not requested")
        above_organization = Organization.objects.create(name="Above")
        above_team = Team.objects.create(organization=above_organization, name="Above team")
        self._store_mode(above_organization, FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY)
        create_experiment(
            team_id=sibling.id,
            feature_flag_id=FeatureFlag.objects.create(team=sibling, key="experiment-flag", created_by=self.user).id,
            name="Metric on flag calls",
            start_date=datetime(2026, 8, 1, tzinfo=UTC),
            metrics=[FLAG_CALL_METRIC],
        )

        response = self.client.post(
            SET_FLAG_EVALUATIONS_MODE_URL,
            {
                "flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                "team_ids": [above_team.id, self.team.id, sibling.id],
                "dry_run": dry_run,
                "allow_downgrade": allow_downgrade,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._stored_modes(self.organization, above_organization), expected_modes)
        self.assertEqual(
            response.json(),
            {
                "flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                "dry_run": dry_run,
                "organizations": [
                    {
                        "organization_id": str(self.organization.id),
                        "organization_name": self.organization.name,
                        "team_count": 3,
                        "running_experiments_needing_flag_calls_in_events": 1,
                        "current_mode": FlagEvaluationsMode.EVENTS,
                        "target_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                        "current_keeps_events_writes": False,
                        "target_keeps_events_writes": False,
                        "changed": expected_changed[0],
                        "left_above_mode": expected_left_above_mode[0],
                    },
                    {
                        "organization_id": str(above_organization.id),
                        "organization_name": above_organization.name,
                        "team_count": 1,
                        "running_experiments_needing_flag_calls_in_events": 0,
                        "current_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                        "target_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                        "current_keeps_events_writes": False,
                        "target_keeps_events_writes": False,
                        "changed": expected_changed[1],
                        "left_above_mode": expected_left_above_mode[1],
                    },
                ],
            },
        )

    def test_set_flag_evaluations_mode_passes_keep_writing_flag_calls_to_events_to_the_setter(self):
        response = self.client.post(
            SET_FLAG_EVALUATIONS_MODE_URL,
            {
                "flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
                "team_ids": [self.team.id],
                "keep_writing_flag_calls_to_events": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [change] = response.json()["organizations"]
        self.assertEqual((change["current_keeps_events_writes"], change["target_keeps_events_writes"]), (False, True))
        self.assertTrue(
            OrganizationFeatureFlagsConfig.objects.get(organization=self.organization).keep_writing_flag_calls_to_events
        )

    def test_set_flag_evaluations_mode_writes_no_organization_when_a_later_one_fails(self):
        # The helper opens no transaction and counts experiments after its write, so only the view's
        # transaction undoes the write when a later count fails.
        OrganizationFeatureFlagsConfig.objects.filter(organization=self.organization).delete()
        newer_organization = Organization.objects.create(name="Newer organization")
        newer_team = Team.objects.create(organization=newer_organization, name="Newer team")
        OrganizationFeatureFlagsConfig.objects.filter(organization=newer_organization).delete()
        original_count = flag_evaluations_mode.count_running_experiments_needing_flag_calls_in_events
        counts = 0

        # Organizations are reported oldest first, so the second count belongs to the newer one.
        def fail_on_second_count(*args, **kwargs) -> int:
            nonlocal counts
            counts += 1
            if counts == 2:
                raise RuntimeError("count failed")
            return original_count(*args, **kwargs)

        with patch.object(
            flag_evaluations_mode,
            "count_running_experiments_needing_flag_calls_in_events",
            side_effect=fail_on_second_count,
        ):
            response = self.client.post(
                SET_FLAG_EVALUATIONS_MODE_URL,
                {
                    "flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                    "team_ids": [self.team.id, newer_team.id],
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(counts, 2)
        self.assertEqual(self._stored_modes(self.organization, newer_organization), [None, None])

    def test_set_flag_evaluations_mode_rejects_an_unknown_id_before_writing(self):
        missing_team_id = self.team.id + 9999

        response = self.client.post(
            SET_FLAG_EVALUATIONS_MODE_URL,
            {
                "flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
                "team_ids": [self.team.id, missing_team_id],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn(str(missing_team_id), response.json()["detail"])
        self.assertEqual(get_organization_flag_evaluations_mode(self.organization.id), FlagEvaluationsMode.EVENTS)


class TestStaffFlagEvaluationsModeMutationSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("missing", {}),
            ("too_many", {"team_ids": list(range(1, MAX_IDS_PER_MODE_WRITE + 2))}),
        ]
    )
    def test_rejects_invalid_team_ids(self, _name, body):
        serializer = StaffFlagEvaluationsModeMutationSerializer(
            data={"flag_evaluations_mode": FlagEvaluationsMode.READ_FLAG_EVALUATIONS, **body}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("team_ids", serializer.errors)


class TestStaffTeamConfigMutationSerializerBounds(SimpleTestCase):
    # Field-level validation only, no DB, because validating a body never reaches the object-level
    # validate() or the viewset. A regression that drops min_value/max_value from the
    # serializer field (or the neither-field validate() check) would still pass every
    # DB-backed test above, since those all send a body with at least one valid setting.
    @parameterized.expand(
        [
            ("zero_rejected", {"team_id": 1, "max_feature_flags_override": 0}, "max_feature_flags_override"),
            (
                "unknown_matching_version_rejected",
                {"team_id": 1, "property_matching_version": 3},
                "property_matching_version",
            ),
            (
                "above_ceiling_rejected",
                {"team_id": 1, "max_feature_flags_override": MAX_FEATURE_FLAGS_OVERRIDE_CEILING + 1},
                "max_feature_flags_override",
            ),
            (
                "archived_zero_rejected",
                {"team_id": 1, "max_archived_feature_flags_override": 0},
                "max_archived_feature_flags_override",
            ),
            (
                "archived_above_ceiling_rejected",
                {"team_id": 1, "max_archived_feature_flags_override": MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING + 1},
                "max_archived_feature_flags_override",
            ),
            ("neither_setting_present_rejected", {"team_id": 1}, "non_field_errors"),
        ]
    )
    def test_rejects_invalid_bodies(self, _name, data, expected_error_key):
        serializer = StaffTeamConfigMutationSerializer(data=data)
        self.assertFalse(serializer.is_valid())
        # Asserting the key, not just that validation failed: a bare assertFalse would stay green
        # if the bounds disappeared and some unrelated required field started rejecting these.
        self.assertIn(expected_error_key, serializer.errors)

    def test_accepts_the_ceiling_itself(self):
        # Pins the ceiling as inclusive. Narrowing max_value by one would keep every rejection
        # case above green while refusing the largest grant the constant advertises.
        serializer = StaffTeamConfigMutationSerializer(
            data={"team_id": 1, "max_feature_flags_override": MAX_FEATURE_FLAGS_OVERRIDE_CEILING}
        )
        self.assertTrue(serializer.is_valid())
