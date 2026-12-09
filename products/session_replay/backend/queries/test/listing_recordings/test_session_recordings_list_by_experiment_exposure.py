import json
from datetime import UTC, datetime, timedelta
from typing import cast

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from parameterized import parameterized
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.schema import RecordingsQuery

from posthog.hogql.constants import HogQLGlobalSettings

from posthog.clickhouse.client import sync_execute
from posthog.constants import AvailableFeature
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded
from posthog.hogql_queries.paginators import HogQLCursorPaginator
from posthog.models import User
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.test.persons import add_distinct_id, create_person

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.cohorts.backend.facade.testing import create_cohort
from products.event_definitions.backend.facade.testing import create_event_property
from products.experiments.backend.facade.replay import (
    ACTIVATION_LIVE_SCAN_MAX_MEMORY_BYTES,
    IN_SESSION_EVIDENCE_SCAN_MAX_MEMORY_BYTES,
)
from products.experiments.backend.facade.testing import (
    create_experiment,
    patch_live_exposure_scan,
    patch_replay_precompute,
    set_team_experiments_config,
)
from products.feature_flags.backend.facade import api as feature_flags_api
from products.session_replay.backend.facade.testing import produce_replay_summary
from products.session_replay.backend.models.session_recording_playlist import SessionRecordingPlaylist
from products.session_replay.backend.queries.recordings_query_runner import RecordingsQueryRunner
from products.session_replay.backend.queries.session_recording_list_from_query import SessionRecordingListFromQuery
from products.session_replay.backend.queries.test.listing_recordings.test_utils import (
    assert_query_matches_session_ids,
    filter_recordings_by,
)
from products.session_replay.backend.sql.session_replay_event_sql import TRUNCATE_SESSION_REPLAY_EVENTS_TABLE_SQL

FROZEN_NOW = "2021-08-21T20:00:00Z"
BASE_TIME = datetime(2021, 8, 21, 10, 0, tzinfo=UTC)


@time_machine.travel(FROZEN_NOW, tick=False)
class TestSessionRecordingsListByExperimentExposure(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_execute(TRUNCATE_SESSION_REPLAY_EVENTS_TABLE_SQL())

    def _create_experiment(
        self,
        exposure_criteria: dict | None = None,
        flag_filters: dict | None = None,
        start_date: datetime | None = BASE_TIME - timedelta(days=1),
        key: str = "recordings-linkage-flag",
        excluded_variants: list[str] | None = None,
    ) -> int:
        flag_id = feature_flags_api.create_flag(
            {
                "key": key,
                "filters": flag_filters
                or {
                    "groups": [{"properties": [], "rollout_percentage": 100}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                },
            },
            team=self.team,
            user=self.user,
        ).id
        return create_experiment(
            team_id=self.team.id,
            name=f"experiment for {key}",
            feature_flag_id=flag_id,
            created_by_id=self.user.id,
            start_date=start_date,
            exposure_criteria=exposure_criteria or {},
            excluded_variants=excluded_variants,
            metrics=[],
        )

    def _create_exposure_event(
        self,
        distinct_id: str,
        timestamp: datetime,
        variant: str,
        flag_key: str = "recordings-linkage-flag",
        person_uuid: str | None = None,
        event: str = "$feature_flag_called",
        properties: dict | None = None,
    ) -> None:
        _create_event(
            team=self.team,
            event=event,
            distinct_id=distinct_id,
            timestamp=timestamp,
            properties={
                "$feature_flag": flag_key,
                "$feature_flag_response": variant,
                **(properties or {}),
            },
            **({"person_id": person_uuid} if person_uuid else {}),
        )

    def _produce_recording(self, distinct_id: str, session_id: str, start: datetime, end: datetime) -> None:
        produce_replay_summary(
            team_id=self.team.id,
            session_id=session_id,
            distinct_id=distinct_id,
            first_timestamp=start,
            last_timestamp=end,
        )

    def _assert_query_matches_session_ids(self, query: dict, expected: list[str]) -> None:
        assert_query_matches_session_ids(team=self.team, query=query, expected=expected, user=self.user)

    def _enable_precomputation(self) -> None:
        set_team_experiments_config(team_id=self.team.id, experiment_precomputation_enabled=True)

    def test_filters_to_sessions_of_exposed_persons_ending_at_or_after_first_exposure(self) -> None:
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["exposed-user"])
        create_person(team=self.team, distinct_ids=["other-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event("exposed-user", exposure_time, "test")
        flush_persons_and_events()

        self._produce_recording(
            "exposed-user",
            "session-after",
            exposure_time + timedelta(hours=1),
            exposure_time + timedelta(hours=1, minutes=10),
        )
        self._produce_recording(
            "exposed-user",
            "session-spanning",
            exposure_time - timedelta(minutes=10),
            exposure_time + timedelta(minutes=30),
        )
        self._produce_recording("exposed-user", "session-ended-before", BASE_TIME, BASE_TIME + timedelta(minutes=30))
        self._produce_recording(
            "other-user",
            "session-of-unexposed",
            exposure_time + timedelta(hours=1),
            exposure_time + timedelta(hours=1, minutes=10),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-after", "session-spanning"],
        )

    def test_filters_by_variant(self) -> None:
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["control-user"])
        create_person(team=self.team, distinct_ids=["test-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event("control-user", exposure_time, "control")
        self._create_exposure_event("test-user", exposure_time, "test")
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording("control-user", "session-control", session_start, session_start + timedelta(minutes=10))
        self._produce_recording("test-user", "session-test", session_start, session_start + timedelta(minutes=10))

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id, "variant": "test"}},
            ["session-test"],
        )
        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-control", "session-test"],
        )

    def test_test_accounts_stay_excluded_through_exposure_criteria_alone(self) -> None:
        self.team.test_account_filters = [
            {"key": "$host", "type": "event", "value": ["localhost"], "operator": "is_not"}
        ]
        self.team.save()
        experiment_id = self._create_experiment(exposure_criteria={"filterTestAccounts": True})
        create_person(team=self.team, distinct_ids=["real-user"])
        create_person(team=self.team, distinct_ids=["test-account-user"])
        exposure_time = BASE_TIME + timedelta(hours=1)
        self._create_exposure_event("real-user", exposure_time, "test", properties={"$host": "example.com"})
        self._create_exposure_event("test-account-user", exposure_time, "test", properties={"$host": "localhost"})
        flush_persons_and_events()

        self._produce_recording("real-user", "real-user-session", exposure_time, exposure_time + timedelta(hours=1))
        self._produce_recording(
            "test-account-user", "test-account-session", exposure_time, exposure_time + timedelta(hours=1)
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}, "filter_test_accounts": True},
            ["real-user-session"],
        )

    @parameterized.expand(
        [
            ("criteria_filter_test_accounts", True, ["exposed-user-session"]),
            ("criteria_allow_test_accounts", False, []),
        ]
    )
    def test_recordings_side_test_filter_defers_to_exposure_criteria(
        self, _name: str, criteria_filter_test_accounts: bool, expected_sessions: list[str]
    ) -> None:
        self.team.test_account_filters = [
            {"key": "$host", "type": "event", "value": ["localhost"], "operator": "is_not"}
        ]
        self.team.save()
        experiment_id = self._create_experiment(exposure_criteria={"filterTestAccounts": criteria_filter_test_accounts})
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=1)
        self._create_exposure_event("exposed-user", exposure_time, "test", properties={"$host": "example.com"})
        # An in-session event matching the test-account filters. When the criteria filter test
        # accounts, the person already passed at exposure and their session must stay; when the
        # criteria allow test accounts, the query's own filter_test_accounts must still drop it.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="exposed-user",
            timestamp=exposure_time + timedelta(minutes=10),
            properties={"$host": "localhost", "$session_id": "exposed-user-session"},
        )
        flush_persons_and_events()

        self._produce_recording(
            "exposed-user", "exposed-user-session", exposure_time, exposure_time + timedelta(hours=1)
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}, "filter_test_accounts": True},
            expected_sessions,
        )

    @parameterized.expand(
        [
            ("unpinned", None),
            ("pinned", ["session-on-browser"]),
        ]
    )
    def test_links_server_side_exposures_through_the_person(self, _name: str, session_ids: list[str] | None) -> None:
        # The case the person-scoped linkage exists for: the exposure event is captured
        # server-side under a backend distinct id and without a usable $session_id, while the
        # recording belongs to the same person's browser distinct id. A pinned list nominates its
        # candidate distinct ids from the pinned sessions' rows, and must still expand them
        # through the person to the server-side id the exposure was captured under.
        experiment_id = self._create_experiment()
        person = create_person(team=self.team, distinct_ids=["server-side-id", "browser-id"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event("server-side-id", exposure_time, "test", person_uuid=str(person.uuid))
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording(
            "browser-id", "session-on-browser", session_start, session_start + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {"session_ids": session_ids, "experiment_exposure": {"experiment_id": experiment_id}},
            ["session-on-browser"],
        )

    @parameterized.expand(
        [
            ("unpinned", None),
            ("pinned", ["session-of-exposed", "session-of-reassigned"]),
        ]
    )
    def test_distinct_id_reassigned_away_from_an_exposed_person_stays_excluded(
        self, _name: str, session_ids: list[str] | None
    ) -> None:
        # The linkage narrows its distinct-id scan to candidate ids (the ids that ever mapped to
        # an exposed person, or the pinned sessions' ids), then resolves each id's latest mapping
        # over all its version rows. Resolving from only the exposed person's rows instead would
        # resurrect the stale mapping here and leak the reassigned id's sessions into the exposed
        # list.
        experiment_id = self._create_experiment()
        exposed = create_person(team=self.team, distinct_ids=["exposed-id", "reassigned-id"])
        unexposed = create_person(team=self.team, distinct_ids=["unexposed-id"])
        add_distinct_id(person=unexposed, distinct_id="reassigned-id", version=1)
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event("exposed-id", exposure_time, "test", person_uuid=str(exposed.uuid))
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording(
            "exposed-id", "session-of-exposed", session_start, session_start + timedelta(minutes=10)
        )
        self._produce_recording(
            "reassigned-id", "session-of-reassigned", session_start, session_start + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {"session_ids": session_ids, "experiment_exposure": {"experiment_id": experiment_id}},
            ["session-of-exposed"],
        )

    def test_excludes_persons_exposed_to_multiple_variants(self) -> None:
        # Default multiple-variant handling is "exclude": the analysis counts these persons in
        # no variant, so their sessions must not appear as exposed either.
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["contaminated-user"])
        self._create_exposure_event("contaminated-user", BASE_TIME + timedelta(hours=1), "control")
        self._create_exposure_event("contaminated-user", BASE_TIME + timedelta(hours=2), "test")
        flush_persons_and_events()

        session_start = BASE_TIME + timedelta(hours=3)
        self._produce_recording(
            "contaminated-user", "session-contaminated", session_start, session_start + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            [],
        )

    def test_excluded_variants_are_invisible_to_the_linkage(self) -> None:
        experiment_id = self._create_experiment(
            flag_filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 25},
                        {"key": "beta", "rollout_percentage": 25},
                    ]
                },
            },
            excluded_variants=["beta"],
        )
        create_person(team=self.team, distinct_ids=["beta-only-user"])
        create_person(team=self.team, distinct_ids=["control-and-beta-user"])
        exposure_time = BASE_TIME + timedelta(hours=1)
        self._create_exposure_event("beta-only-user", exposure_time, "beta")
        # Exposures to an excluded variant are invisible to the analysis, so this person
        # attributes cleanly to control rather than counting as multiple-variant.
        self._create_exposure_event("control-and-beta-user", exposure_time, "control")
        self._create_exposure_event("control-and-beta-user", exposure_time + timedelta(minutes=5), "beta")
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording(
            "beta-only-user", "session-of-beta-only", session_start, session_start + timedelta(minutes=10)
        )
        self._produce_recording(
            "control-and-beta-user", "session-of-control", session_start, session_start + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-of-control"],
        )
        with self.assertRaises(ValidationError):
            filter_recordings_by(
                team=self.team,
                recordings_filter={"experiment_exposure": {"experiment_id": experiment_id, "variant": "beta"}},
                user=self.user,
            )

    def test_activation_mode_counts_exposure_from_the_activation_event(self) -> None:
        experiment_id = self._create_experiment(
            exposure_criteria={
                "activation_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "task_completed",
                    "properties": [],
                }
            }
        )
        create_person(team=self.team, distinct_ids=["activated-user"])
        flag_exposure_time = BASE_TIME + timedelta(minutes=30)
        activation_time = BASE_TIME + timedelta(hours=3)
        self._create_exposure_event("activated-user", flag_exposure_time, "test")
        _create_event(
            team=self.team,
            event="task_completed",
            distinct_id="activated-user",
            timestamp=activation_time,
            properties={},
        )
        flush_persons_and_events()

        self._produce_recording(
            "activated-user",
            "session-before-activation",
            BASE_TIME + timedelta(hours=1),
            BASE_TIME + timedelta(hours=1, minutes=30),
        )
        self._produce_recording(
            "activated-user",
            "session-after-activation",
            activation_time + timedelta(minutes=30),
            activation_time + timedelta(minutes=45),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-after-activation"],
        )

    def test_custom_exposure_event_defines_the_exposure_moment(self) -> None:
        experiment_id = self._create_experiment(
            exposure_criteria={
                "exposure_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "checkout_started",
                    "properties": [],
                }
            }
        )
        create_person(team=self.team, distinct_ids=["custom-exposed-user"])
        flag_call_time = BASE_TIME + timedelta(minutes=30)
        custom_exposure_time = BASE_TIME + timedelta(hours=3)
        # The flag-called event must not count as exposure for custom criteria.
        self._create_exposure_event("custom-exposed-user", flag_call_time, "test")
        # Custom exposure events carry the variant in the stamped flag property.
        _create_event(
            team=self.team,
            event="checkout_started",
            distinct_id="custom-exposed-user",
            timestamp=custom_exposure_time,
            properties={"$feature/recordings-linkage-flag": "test"},
        )
        flush_persons_and_events()

        self._produce_recording(
            "custom-exposed-user",
            "session-before-custom",
            BASE_TIME + timedelta(hours=1),
            BASE_TIME + timedelta(hours=1, minutes=30),
        )
        self._produce_recording(
            "custom-exposed-user",
            "session-after-custom",
            custom_exposure_time + timedelta(minutes=30),
            custom_exposure_time + timedelta(minutes=45),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-after-custom"],
        )

    def test_in_session_narrows_to_sessions_containing_the_exposure_event(self) -> None:
        experiment_id = self._create_experiment()
        # Marks the exposure event as session-linkable, so the narrowing reads the event itself
        # rather than the stamped-property fallback.
        create_event_property(team_id=self.team.id, event="$feature_flag_called", property="$session_id")
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event(
            "exposed-user",
            exposure_time,
            "test",
            properties={"$session_id": "session-with-exposure"},
        )
        flush_persons_and_events()

        self._produce_recording(
            "exposed-user", "session-with-exposure", exposure_time, exposure_time + timedelta(minutes=10)
        )
        self._produce_recording(
            "exposed-user",
            "session-without-exposure",
            exposure_time + timedelta(hours=1),
            exposure_time + timedelta(hours=1, minutes=10),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            ["session-with-exposure", "session-without-exposure"],
        )
        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
            ["session-with-exposure"],
        )

    def test_in_session_evidence_is_narrowed_to_the_requested_variant(self) -> None:
        experiment_id = self._create_experiment(exposure_criteria={"multiple_variant_handling": "first_seen"})
        create_event_property(team_id=self.team.id, event="$feature_flag_called", property="$session_id")
        create_person(team=self.team, distinct_ids=["rebucketed-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event(
            "rebucketed-user", exposure_time, "test", properties={"$session_id": "session-test-evidence"}
        )
        # The same person later reads the flag as control; first-seen handling keeps them
        # attributed to test, so only the evidence narrowing can tell the two sessions apart.
        self._create_exposure_event(
            "rebucketed-user",
            exposure_time + timedelta(hours=1),
            "control",
            properties={"$session_id": "session-control-evidence"},
        )
        flush_persons_and_events()

        self._produce_recording(
            "rebucketed-user", "session-test-evidence", exposure_time, exposure_time + timedelta(minutes=10)
        )
        self._produce_recording(
            "rebucketed-user",
            "session-control-evidence",
            exposure_time + timedelta(hours=1),
            exposure_time + timedelta(hours=1, minutes=10),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id, "variant": "test", "in_session": True}},
            ["session-test-evidence"],
        )

    def test_in_session_reads_the_stamped_flag_property_when_the_exposure_event_was_never_session_linked(self) -> None:
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["backend-exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        # Server-fired exposure: no $session_id on the event, and no EventProperty row marks the
        # exposure event as ever carrying one, so the stamped flag property stands in as evidence.
        self._create_exposure_event("backend-exposed-user", exposure_time, "test")
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="backend-exposed-user",
            timestamp=exposure_time + timedelta(minutes=5),
            properties={"$session_id": "session-with-stamp", "$feature/recordings-linkage-flag": "test"},
        )
        flush_persons_and_events()

        self._produce_recording(
            "backend-exposed-user", "session-with-stamp", exposure_time, exposure_time + timedelta(minutes=10)
        )
        self._produce_recording(
            "backend-exposed-user",
            "session-without-stamp",
            exposure_time + timedelta(hours=1),
            exposure_time + timedelta(hours=1, minutes=10),
        )

        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
            ["session-with-stamp"],
        )

    def test_in_session_with_a_never_session_linked_custom_exposure_refuses(self) -> None:
        experiment_id = self._create_experiment(
            exposure_criteria={
                "exposure_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "backend_exposure",
                    "properties": [],
                }
            }
        )

        with self.assertRaises(ValidationError):
            filter_recordings_by(
                team=self.team,
                recordings_filter={"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
                user=self.user,
            )

    def test_in_session_with_activation_criteria_refuses(self) -> None:
        # Activation mode counts exposure from the activation event, which lands at or after the
        # flag call and often in a later session, while the in-session evidence matches the flag
        # event. The two can't agree inside one session, so in_session is refused rather than
        # listing the wrong session or nothing.
        experiment_id = self._create_experiment(
            exposure_criteria={
                "activation_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "task_completed",
                    "properties": [],
                }
            }
        )

        with self.assertRaises(ValidationError):
            filter_recordings_by(
                team=self.team,
                recordings_filter={"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
                user=self.user,
            )

    def test_in_session_stamped_fallback_is_refused_on_precomputing_teams(self) -> None:
        # The stamped-property fallback scan has no event name to prune on, so it reads every event
        # in the window. On teams where precomputation marks full-window live scans as a real cost,
        # that scan times out rather than answering, so in_session over the fallback is refused the
        # same way the population scan refuses, instead of being left to time out. The non-
        # precomputing case is covered by test_in_session_reads_the_stamped_flag_property_*.
        self._enable_precomputation()
        experiment_id = self._create_experiment()
        # No EventProperty row marks the default event as session-linked, so evidence falls back to
        # the stamped flag property.
        create_person(team=self.team, distinct_ids=["backend-exposed-user"])
        self._create_exposure_event("backend-exposed-user", BASE_TIME + timedelta(hours=2), "test")
        flush_persons_and_events()

        with self.assertRaises(ValidationError):
            filter_recordings_by(
                team=self.team,
                recordings_filter={"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
                user=self.user,
            )

    def test_in_session_evidence_scan_is_memory_bounded_and_times_out_by_throwing(self) -> None:
        # The evidence scan and its GLOBAL IN set always run live, so the listing query must carry
        # the ceiling, and its timeout must throw rather than return a partial session set that
        # silently drops in-session recordings.
        experiment_id = self._create_experiment()
        create_event_property(team_id=self.team.id, event="$feature_flag_called", property="$session_id")

        executed_settings: list[HogQLGlobalSettings] = []

        def record_settings_and_hit_the_ceiling(*args: object, **kwargs: object) -> None:
            executed_settings.append(cast(HogQLGlobalSettings, kwargs["settings"]))
            raise ClickHouseQueryMemoryLimitExceeded()

        with patch.object(HogQLCursorPaginator, "execute_hogql_query", side_effect=record_settings_and_hit_the_ceiling):
            with self.assertRaises(ClickHouseQueryMemoryLimitExceeded):
                filter_recordings_by(
                    team=self.team,
                    recordings_filter={"experiment_exposure": {"experiment_id": experiment_id, "in_session": True}},
                    user=self.user,
                )
        self.assertEqual(executed_settings[0].max_memory_usage, IN_SESSION_EVIDENCE_SCAN_MAX_MEMORY_BYTES)
        self.assertEqual(executed_settings[0].timeout_overflow_mode, "throw")

    def test_in_session_narrowing_survives_a_query_date_range_covering_the_evidence(self) -> None:
        # The evidence scan clamps to the query's own date range (plus a session-length buffer). A
        # range covering the exposure must keep the in-session session, proving the clamp narrows
        # the scan without dropping evidence the listed window still holds.
        experiment_id = self._create_experiment()
        create_event_property(team_id=self.team.id, event="$feature_flag_called", property="$session_id")
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event(
            "exposed-user", exposure_time, "test", properties={"$session_id": "session-with-exposure"}
        )
        flush_persons_and_events()
        self._produce_recording(
            "exposed-user", "session-with-exposure", exposure_time, exposure_time + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {
                "date_from": (exposure_time - timedelta(hours=1)).isoformat(),
                "date_to": (exposure_time + timedelta(hours=1)).isoformat(),
                "experiment_exposure": {"experiment_id": experiment_id, "in_session": True},
            },
            ["session-with-exposure"],
        )

    def test_in_session_scan_is_unclamped_for_pinned_sessions_that_bypass_the_date_window(self) -> None:
        # The list endpoint pins explicitly selected session ids past the date window
        # (bypass_date_window_for_session_ids), so the evidence scan must widen with it: clamped to
        # the query range, a pinned session with older exposure evidence would list under
        # all-exposed but silently vanish under in-session.
        experiment_id = self._create_experiment(start_date=BASE_TIME - timedelta(days=10))
        create_event_property(team_id=self.team.id, event="$feature_flag_called", property="$session_id")
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME - timedelta(days=5)
        self._create_exposure_event(
            "exposed-user", exposure_time, "test", properties={"$session_id": "session-pinned-old"}
        )
        flush_persons_and_events()
        self._produce_recording(
            "exposed-user", "session-pinned-old", exposure_time, exposure_time + timedelta(minutes=10)
        )

        query = RecordingsQuery(
            session_ids=["session-pinned-old"],
            date_from=(BASE_TIME - timedelta(days=1)).isoformat(),
            experiment_exposure={"experiment_id": experiment_id, "in_session": True},
        )
        results = (
            SessionRecordingListFromQuery(
                team=self.team,
                query=query,
                hogql_query_modifiers=None,
                bypass_date_window_for_session_ids=True,
                user=self.user,
            )
            .run()
            .results
        )
        assert [recording["session_id"] for recording in results] == ["session-pinned-old"]

    @parameterized.expand(
        [
            ("unknown_experiment", None, None),
            ("draft_experiment", {"start_date": None, "key": "draft-flag"}, None),
            (
                "group_aggregated_experiment",
                {
                    "key": "group-flag",
                    "flag_filters": {
                        "groups": [{"properties": [], "rollout_percentage": 100}],
                        "aggregation_group_type_index": 0,
                        "multivariate": {
                            "variants": [
                                {"key": "control", "rollout_percentage": 50},
                                {"key": "test", "rollout_percentage": 50},
                            ]
                        },
                    },
                },
                None,
            ),
            ("unknown_variant", {"key": "variant-check-flag"}, "nope"),
        ]
    )
    def test_rejects_experiments_the_linkage_cannot_answer_for(
        self, _name: str, experiment_kwargs: dict | None, variant: str | None
    ) -> None:
        experiment_id = self._create_experiment(**experiment_kwargs) if experiment_kwargs is not None else 999999
        exposure_filter: dict = {"experiment_id": experiment_id}
        if variant is not None:
            exposure_filter["variant"] = variant

        with self.assertRaises(ValidationError):
            filter_recordings_by(
                team=self.team, recordings_filter={"experiment_exposure": exposure_filter}, user=self.user
            )

    def test_composes_with_event_filters(self) -> None:
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=1)
        self._create_exposure_event("exposed-user", exposure_time, "test")

        with_event_session = "session-with-purchase"
        without_event_session = "session-without-purchase"
        first_session_start = exposure_time + timedelta(hours=1)
        second_session_start = exposure_time + timedelta(hours=2)
        _create_event(
            team=self.team,
            event="purchase_completed",
            distinct_id="exposed-user",
            timestamp=first_session_start + timedelta(minutes=1),
            properties={"$session_id": with_event_session},
        )
        flush_persons_and_events()

        self._produce_recording(
            "exposed-user", with_event_session, first_session_start, first_session_start + timedelta(minutes=10)
        )
        self._produce_recording(
            "exposed-user", without_event_session, second_session_start, second_session_start + timedelta(minutes=10)
        )

        self._assert_query_matches_session_ids(
            {
                "experiment_exposure": {"experiment_id": experiment_id},
                "events": [{"id": "purchase_completed", "type": "events", "name": "purchase_completed"}],
            },
            [with_event_session],
        )
        self._assert_query_matches_session_ids(
            {"experiment_exposure": {"experiment_id": experiment_id}},
            [with_event_session, without_event_session],
        )

    def test_an_empty_pinned_set_answers_without_reaching_clickhouse(self) -> None:
        # The recordings tab pins an empty id set for an empty metric bucket. The list can only
        # be empty, but ClickHouse would still build the exposure join's GLOBAL side before it
        # finds that out, and a precomputing team would first run the linkage's synchronous
        # precompute inserts.
        self._enable_precomputation()
        experiment_id = self._create_experiment()

        with (
            patch_replay_precompute() as ensure_mock,
            patch.object(
                HogQLCursorPaginator,
                "execute_hogql_query",
                side_effect=AssertionError("an empty session set reached ClickHouse"),
            ),
        ):
            result = filter_recordings_by(
                team=self.team,
                recordings_filter={"session_ids": [], "experiment_exposure": {"experiment_id": experiment_id}},
                user=self.user,
            )

        assert result.results == []
        assert result.has_more_recording is False
        ensure_mock.assert_not_called()

    def test_precomputing_teams_read_exposures_from_the_preaggregated_table(self) -> None:
        # The default start_date is 34 hours before the frozen now, past the minimum
        # precompute runtime, so the preaggregated read is the required path here.
        self._enable_precomputation()
        experiment_id = self._create_experiment()
        create_person(team=self.team, distinct_ids=["exposed-user"])
        create_person(team=self.team, distinct_ids=["other-user"])
        exposure_time = BASE_TIME + timedelta(hours=2)
        self._create_exposure_event("exposed-user", exposure_time, "test")
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording(
            "exposed-user", "session-of-exposed", session_start, session_start + timedelta(minutes=10)
        )
        self._produce_recording("exposed-user", "session-ended-before", BASE_TIME, BASE_TIME + timedelta(minutes=30))
        self._produce_recording(
            "other-user", "session-of-unexposed", session_start, session_start + timedelta(minutes=10)
        )

        # The live scan raising proves the population came from the preaggregated table; the
        # ensure-side insert builds from its own query template, so it is unaffected. Broken
        # job-id threading would silently fall back to the events scan precomputation exists
        # to avoid, which is exactly what this catches.
        with patch_live_exposure_scan(side_effect=AssertionError("live exposure scan used despite precomputation")):
            self._assert_query_matches_session_ids(
                {"experiment_exposure": {"experiment_id": experiment_id}},
                ["session-of-exposed"],
            )

    def test_rejects_instead_of_scanning_live_when_the_preaggregated_read_is_unavailable(self) -> None:
        self._enable_precomputation()
        experiment_id = self._create_experiment()

        # On precomputing teams the live scan is the query that cannot complete, so an
        # unavailable preaggregated read must refuse rather than fall back to it.
        with patch_replay_precompute(return_value=LazyComputationResult(ready=False, job_ids=[])):
            with self.assertRaises(ValidationError) as error_context:
                filter_recordings_by(
                    team=self.team,
                    recordings_filter={"experiment_exposure": {"experiment_id": experiment_id}},
                    user=self.user,
                )
        self.assertIn("still being computed", str(error_context.exception.detail))

    def test_activation_mode_scans_live_even_on_precomputing_teams(self) -> None:
        # Activation exposures have no preaggregated form, so on precomputing teams they must
        # scan live rather than refuse, and must not reach ensure_precomputed: a cache built
        # from the flag predicate alone would ignore the activation ordering and include the
        # session between flag exposure and activation.
        self._enable_precomputation()
        experiment_id = self._create_experiment(
            exposure_criteria={
                "activation_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "task_completed",
                    "properties": [],
                }
            }
        )
        create_person(team=self.team, distinct_ids=["activated-user"])
        flag_exposure_time = BASE_TIME + timedelta(minutes=30)
        activation_time = BASE_TIME + timedelta(hours=3)
        self._create_exposure_event("activated-user", flag_exposure_time, "test")
        _create_event(
            team=self.team,
            event="task_completed",
            distinct_id="activated-user",
            timestamp=activation_time,
            properties={},
        )
        flush_persons_and_events()

        self._produce_recording(
            "activated-user",
            "session-before-activation",
            flag_exposure_time + timedelta(minutes=30),
            flag_exposure_time + timedelta(minutes=45),
        )
        self._produce_recording(
            "activated-user",
            "session-after-activation",
            activation_time + timedelta(minutes=30),
            activation_time + timedelta(minutes=45),
        )

        with patch_replay_precompute() as ensure_mock:
            self._assert_query_matches_session_ids(
                {"experiment_exposure": {"experiment_id": experiment_id}},
                ["session-after-activation"],
            )
        ensure_mock.assert_not_called()

    def test_activation_mode_with_uncalculated_cohort_asks_to_retry(self) -> None:
        # An uncalculated cohort's membership rows are only partially inserted, so a live
        # activation scan filtered by it would silently undercount the exposed population;
        # the linkage must refuse with the retryable cohort error instead.
        self._enable_precomputation()
        cohort = create_cohort(team_id=self.team.id, name="mid first calculation", is_static=False)
        experiment_id = self._create_experiment(
            exposure_criteria={
                "activation_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "task_completed",
                    "properties": [{"key": "id", "type": "cohort", "value": cohort}],
                }
            }
        )

        with self.assertRaises(ValidationError) as error_context:
            filter_recordings_by(
                team=self.team,
                recordings_filter={"experiment_exposure": {"experiment_id": experiment_id}},
                user=self.user,
            )
        self.assertIn("hasn't finished calculating", str(error_context.exception.detail))

    def test_activation_live_scan_is_memory_bounded_and_memory_kills_keep_their_rendering(self) -> None:
        # Precomputing teams get no unbounded live path: the listing query must carry the
        # activation memory ceiling. A kill under it must propagate as the platform's
        # standard memory-limit error, never an exposure-specific translation: the ceiling
        # bounds the whole listing query, so the runner can't attribute a kill to the
        # exposure scan.
        self._enable_precomputation()
        experiment_id = self._create_experiment(
            exposure_criteria={
                "activation_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": "task_completed",
                    "properties": [],
                }
            }
        )

        executed_settings: list[HogQLGlobalSettings] = []

        def record_settings_and_hit_the_ceiling(*args: object, **kwargs: object) -> None:
            executed_settings.append(cast(HogQLGlobalSettings, kwargs["settings"]))
            raise ClickHouseQueryMemoryLimitExceeded()

        with patch.object(HogQLCursorPaginator, "execute_hogql_query", side_effect=record_settings_and_hit_the_ceiling):
            with self.assertRaises(ClickHouseQueryMemoryLimitExceeded):
                filter_recordings_by(
                    team=self.team,
                    recordings_filter={"experiment_exposure": {"experiment_id": experiment_id}},
                    user=self.user,
                )
        self.assertEqual(executed_settings[0].max_memory_usage, ACTIVATION_LIVE_SCAN_MAX_MEMORY_BYTES)

    def test_young_experiments_scan_live_even_on_precomputing_teams(self) -> None:
        # Started 6 hours before the frozen now, under the 12-hour precompute minimum. The
        # fail-fast guard must not reach these: their scan window is hours wide, and the
        # current-day cache TTL would hide fresh exposures right when users watch the tab.
        self._enable_precomputation()
        experiment_id = self._create_experiment(start_date=BASE_TIME + timedelta(hours=4))
        create_person(team=self.team, distinct_ids=["exposed-user"])
        exposure_time = BASE_TIME + timedelta(hours=5)
        self._create_exposure_event("exposed-user", exposure_time, "test")
        flush_persons_and_events()

        session_start = exposure_time + timedelta(hours=1)
        self._produce_recording(
            "exposed-user", "session-of-exposed", session_start, session_start + timedelta(minutes=10)
        )

        with patch_replay_precompute() as ensure_mock:
            self._assert_query_matches_session_ids(
                {"experiment_exposure": {"experiment_id": experiment_id}},
                ["session-of-exposed"],
            )
        ensure_mock.assert_not_called()

    def _create_denied_experiment_and_viewer(self) -> tuple[int, User]:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        experiment_id = self._create_experiment()
        create_access_control(
            team_id=self.team.id, resource="experiment", resource_id=str(experiment_id), access_level="none"
        )
        return experiment_id, self._create_user("denied-viewer@posthog.com")

    @parameterized.expand(
        [
            ("unpinned", None),
            ("empty_pinned_set", []),
        ]
    )
    def test_denies_viewers_the_experiment_denies(self, _name: str, session_ids: list[str] | None) -> None:
        # The filter reveals which recordings belong to an experiment's exposed persons, so a
        # viewer barred from the experiment must not be able to list them. An empty pinned set
        # answers before the linkage resolves, and must refuse the same viewer on that path too.
        experiment_id, denied_viewer = self._create_denied_experiment_and_viewer()
        query = RecordingsQuery.model_validate(
            {"session_ids": session_ids, "experiment_exposure": {"experiment_id": experiment_id}}
        )

        with self.assertRaises(PermissionDenied):
            SessionRecordingListFromQuery(
                team=self.team, query=query, hogql_query_modifiers=None, user=denied_viewer
            ).run()

        # The creator keeps access despite the team-wide "none".
        result = SessionRecordingListFromQuery(
            team=self.team, query=query, hogql_query_modifiers=None, user=self.user
        ).run()
        assert result.results == []

    @parameterized.expand(
        [
            ("unpinned", None),
            ("empty_pinned_set", []),
        ]
    )
    def test_refuses_userless_callers(self, _name: str, session_ids: list[str] | None) -> None:
        # Userless background jobs (the playlist counting task, scanner sweeps) cache or surface
        # their output to viewers this check never evaluated, so the filter fails closed without
        # a viewer, regardless of the experiment's access controls, and on the empty-set
        # short-circuit as much as on a full run.
        experiment_id = self._create_experiment()
        query = RecordingsQuery.model_validate(
            {"session_ids": session_ids, "experiment_exposure": {"experiment_id": experiment_id}}
        )

        with self.assertRaises(PermissionDenied):
            SessionRecordingListFromQuery(team=self.team, query=query, hogql_query_modifiers=None, user=None).run()

    def test_query_runner_refuses_denied_viewers_before_running(self) -> None:
        # The generic query endpoint serves cached responses without rebuilding the query, so
        # only the runner-level hook keeps a denied viewer from reading a cached list.
        experiment_id, denied_viewer = self._create_denied_experiment_and_viewer()
        runner = RecordingsQueryRunner(
            query=RecordingsQuery.model_validate({"experiment_exposure": {"experiment_id": experiment_id}}),
            team=self.team,
        )

        with self.assertRaises(UserAccessControlError):
            runner.validate_query_runner_access(denied_viewer)

        # Without the filter there is no experiment to protect; the same viewer passes.
        unfiltered = RecordingsQueryRunner(query=RecordingsQuery.model_validate({}), team=self.team)
        assert unfiltered.validate_query_runner_access(denied_viewer) is True

    @parameterized.expand(
        [
            ("query_scope_only", ["query:read", "session_recording:read"], True, 403),
            ("with_experiment_scope", ["query:read", "session_recording:read", "experiment:read"], True, 200),
            ("no_filter_needs_no_experiment_scope", ["query:read", "session_recording:read"], False, 200),
            ("no_filter_still_needs_replay_scope", ["query:read"], False, 403),
        ]
    )
    def test_query_endpoint_scope_parity_for_api_keys(
        self, _name: str, scopes: list[str], with_filter: bool, expected_status: int
    ) -> None:
        experiment_id = self._create_experiment()
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="test", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        query: dict = {"kind": "RecordingsQuery"}
        if with_filter:
            query["experiment_exposure"] = {"experiment_id": experiment_id}

        response = self.client.post(
            f"/api/projects/{self.team.pk}/query/",
            {"query": query},
            HTTP_AUTHORIZATION=f"Bearer {value}",
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("replay_scope_only", ["session_recording:read"], True, 403),
            ("with_experiment_scope", ["session_recording:read", "experiment:read"], True, 200),
            ("no_filter_needs_no_experiment_scope", ["session_recording:read"], False, 200),
        ]
    )
    def test_list_endpoint_scope_parity_for_api_keys(
        self, _name: str, scopes: list[str], with_filter: bool, expected_status: int
    ) -> None:
        experiment_id = self._create_experiment()
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="test", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        params = {"experiment_exposure": json.dumps({"experiment_id": experiment_id})} if with_filter else {}

        response = self.client.get(
            f"/api/projects/{self.team.pk}/session_recordings/",
            params,
            HTTP_AUTHORIZATION=f"Bearer {value}",
        )

        assert response.status_code == expected_status, response.content

    @parameterized.expand(
        [
            ("playlist_scope_only", ["session_recording_playlist:read"], True, 403),
            ("with_experiment_scope", ["session_recording_playlist:read", "experiment:read"], True, 200),
            ("no_filter_needs_no_experiment_scope", ["session_recording_playlist:read"], False, 200),
        ]
    )
    def test_playlist_recordings_endpoint_scope_parity_for_api_keys(
        self, _name: str, scopes: list[str], with_filter: bool, expected_status: int
    ) -> None:
        # A filters playlist's recordings action parses the same query params into a
        # RecordingsQuery as the recordings list, so without the conditional scope a
        # playlist-read token could read which recordings belong to an experiment's
        # exposed population, per variant.
        experiment_id = self._create_experiment()
        playlist = SessionRecordingPlaylist.objects.create(
            team=self.team, created_by=self.user, type=SessionRecordingPlaylist.PlaylistType.FILTERS
        )
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="test", user=self.user, secure_value=hash_key_value(value), scopes=scopes)
        params = {"experiment_exposure": json.dumps({"experiment_id": experiment_id})} if with_filter else {}

        response = self.client.get(
            f"/api/projects/{self.team.pk}/session_recording_playlists/{playlist.short_id}/recordings",
            params,
            HTTP_AUTHORIZATION=f"Bearer {value}",
        )

        assert response.status_code == expected_status, response.content
