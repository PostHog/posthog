import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest.mock import patch

from parameterized import parameterized

from posthog.schema import (
    DashboardFilter,
    FilterLogicalOperator,
    PersonPropertyFilter,
    PropertyOperator,
    RecordingsQuery,
    RecordingsQueryScope,
    SessionRecordingType,
    SnapshotSource,
)

from posthog.clickhouse.client import sync_execute
from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, User

from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.session_replay.backend.facade.api import validate_recordings_result_access
from products.session_replay.backend.facade.contracts import (
    REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_EMAILS_QUERY_STATUS_LABEL,
    REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX,
    REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX,
)
from products.session_replay.backend.facade.testing import produce_replay_summary
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_playlist import SessionRecordingPlaylist
from products.session_replay.backend.models.session_recording_playlist_item import SessionRecordingPlaylistItem
from products.session_replay.backend.queries.recordings_query_runner import RecordingsQueryRunner
from products.session_replay.backend.sql.session_replay_event_sql import TRUNCATE_SESSION_REPLAY_EVENTS_TABLE_SQL


@time_machine.travel("2021-01-01T13:46:23", tick=False)
class TestRecordingsQueryRunner(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        sync_execute(TRUNCATE_SESSION_REPLAY_EVENTS_TABLE_SQL())

    def _produce_replay(self, session_id: str, **kwargs):
        produce_replay_summary(
            team_id=self.team.pk,
            session_id=session_id,
            distinct_id=kwargs.get("distinct_id", "user1"),
            first_timestamp=kwargs.get("first_timestamp", "2021-01-01T12:00:00"),
            last_timestamp=kwargs.get("last_timestamp", "2021-01-01T12:10:00"),
            first_url=kwargs.get("first_url", "https://example.com"),
            click_count=kwargs.get("click_count", 5),
            keypress_count=kwargs.get("keypress_count", 3),
            mouse_activity_count=kwargs.get("mouse_activity_count", 10),
            active_milliseconds=kwargs.get("active_milliseconds", 300000),
            console_log_count=kwargs.get("console_log_count", 1),
            console_warn_count=kwargs.get("console_warn_count", 0),
            console_error_count=kwargs.get("console_error_count", 2),
        )

    def test_returns_recordings(self):
        self._produce_replay("session-1")
        self._produce_replay("session-2", distinct_id="user2")

        runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team)
        response = runner.calculate()

        assert len(response.results) == 2
        assert response.has_next is False

    @parameterized.expand([("v2",), ("v3",), ("unrecognized_V3",)])
    def test_returns_recordings_for_a_team_with_a_stored_sessions_table_version(self, stored_version: str):
        self.team.modifiers = {"sessionTableVersion": stored_version}
        self.team.save()
        self._produce_replay("session-1")

        response = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team).calculate()

        assert [recording.id for recording in response.results] == ["session-1"]

    def test_dashboard_filters_apply_to_the_query(self):
        self._produce_replay("recent")
        self._produce_replay("old", first_timestamp="2020-12-20T12:00:00", last_timestamp="2020-12-20T12:10:00")
        email_filter = PersonPropertyFilter(key="email", value=["ada@example.com"], operator=PropertyOperator.EXACT)

        runner = RecordingsQueryRunner(query=RecordingsQuery(date_from="-30d"), team=self.team)
        runner.apply_dashboard_filters(DashboardFilter(date_from="-3d"))
        assert [recording.id for recording in runner.calculate().results] == ["recent"]

        runner.apply_dashboard_filters(DashboardFilter(properties=[email_filter]))
        assert runner.calculate().results == []

    def test_a_dashboard_end_alone_keeps_the_query_start(self):
        runner = RecordingsQueryRunner(query=RecordingsQuery(date_from="-3d"), team=self.team)
        runner.apply_dashboard_filters(DashboardFilter(date_to="-1d"))

        assert (runner.query.date_from, runner.query.date_to) == ("-3d", "-1d")

    def test_names_each_recording_by_its_person_email(self):
        self._produce_replay("with-email")
        self._produce_replay("without-email", distinct_id="user2")
        self._produce_replay("no-person", distinct_id="user3")
        _create_person(team_id=self.team.pk, distinct_ids=["user1"], properties={"email": "ada@example.com"})
        _create_person(team_id=self.team.pk, distinct_ids=["user2"], properties={"email": 42})
        flush_persons_and_events()

        response = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team, user=self.user).calculate()

        assert {recording.id: recording.email for recording in response.results} == {
            "with-email": "ada@example.com",
            "without-email": None,
            "no-person": None,
        }

    def test_leaves_emails_out_for_a_user_restricted_from_the_email_property(self):
        self._produce_replay("with-email")
        _create_person(team_id=self.team.pk, distinct_ids=["user1"], properties={"email": "ada@example.com"})
        open_key = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team, user=self.user).get_cache_key()

        with patch(
            "products.session_replay.backend.logic.recordings.restricted_property_names",
            return_value={"email"},
        ):
            runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team, user=self.user)
            assert [recording.email for recording in runner.calculate().results] == [None]
            assert runner.get_cache_key() != open_key
            # Polling the stored result by id only rechecks email access when the run names people by email.
            assert REPLAY_EMAILS_QUERY_STATUS_LABEL not in (runner.query_status_labels() or [])
        labels = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team, user=self.user).query_status_labels()
        assert REPLAY_EMAILS_QUERY_STATUS_LABEL in (labels or [])

    def _scope(self, kind: str) -> RecordingsQueryScope:
        if kind == "empty":
            return RecordingsQueryScope()
        if kind in ("saved_filter", "unreachable_saved_filter"):
            saved = SessionRecordingPlaylist.objects.create(
                team=self.team,
                name="Recent",
                type="filters",
                filters={"date_from": "-3d"},
                deleted=kind == "unreachable_saved_filter",
            )
            return RecordingsQueryScope(saved_filter=saved.short_id)
        collection = SessionRecordingPlaylist.objects.create(team=self.team, name="Pinned", type="collection")
        if kind == "collection":
            SessionRecordingPlaylistItem.objects.create(
                playlist=collection, recording=SessionRecording.objects.create(team=self.team, session_id="old")
            )
        else:
            collection.deleted = True
            collection.save()
        return RecordingsQueryScope(collection=collection.short_id)

    @parameterized.expand(
        [
            ("saved_filter", ["recent"]),
            ("collection", ["old"]),
            ("unreachable_collection", []),
            ("unreachable_saved_filter", []),
            ("empty", []),
        ]
    )
    def test_scope_narrows_the_list(self, kind: str, expected: list[str]):
        self._produce_replay("recent")
        self._produce_replay("old", first_timestamp="2020-12-20T12:00:00", last_timestamp="2020-12-20T12:10:00")

        # The caller's own criteria never replace a saved filter's.
        session_ids = ["old"] if kind == "saved_filter" else None
        query = RecordingsQuery(session_ids=session_ids, scope=self._scope(kind))
        response = RecordingsQueryRunner(query=query, team=self.team, user=self.user).calculate()

        assert sorted(recording.id for recording in response.results) == expected

    @parameterized.expand([("saved_filter",), ("inline",), ("inline_unset_operand",)])
    def test_dashboard_properties_narrow_a_match_any_filter(self, kind: str):
        self._produce_replay("ada-session", distinct_id="ada")
        self._produce_replay("grace-session", distinct_id="grace")
        _create_person(team_id=self.team.pk, distinct_ids=["ada"], properties={"email": "ada@example.com"})
        _create_person(team_id=self.team.pk, distinct_ids=["grace"], properties={"email": "grace@example.com"})
        for person in ("ada", "grace"):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=person,
                timestamp="2021-01-01T12:01:00",
                properties={"$session_id": f"{person}-session"},
            )
        flush_persons_and_events()

        def email_is(email: str) -> dict:
            return {"type": "person", "key": "email", "value": [email], "operator": "exact"}

        saved = SessionRecordingPlaylist.objects.create(
            team=self.team,
            type="filters",
            filters={
                "date_from": "-3d",
                "filter_group": {
                    "type": "OR",
                    "values": [{"type": "OR", "values": [email_is("ada@example.com"), email_is("grace@example.com")]}],
                },
            },
        )
        query = (
            RecordingsQuery(scope=RecordingsQueryScope(saved_filter=saved.short_id))
            if kind == "saved_filter"
            else RecordingsQuery(
                operand=FilterLogicalOperator.OR_ if kind == "inline" else None,
                properties=[
                    PersonPropertyFilter(key="email", value=[email], operator=PropertyOperator.EXACT)
                    for email in ("ada@example.com", "grace@example.com")
                ],
            )
        )
        runner = RecordingsQueryRunner(query=query, team=self.team, user=self.user)
        runner.apply_dashboard_filters(
            DashboardFilter(
                date_from="-30d",
                properties=[
                    PersonPropertyFilter(key="email", value=["grace@example.com"], operator=PropertyOperator.EXACT)
                ],
            )
        )

        # A background refresh rebuilds the runner from the serialized query alone.
        rebuilt = RecordingsQueryRunner(
            query=RecordingsQuery.model_validate(runner.query.model_dump()), team=self.team, user=self.user
        )
        assert [recording.id for recording in rebuilt.calculate().results] == ["grace-session"]

    def test_a_scoped_query_is_cached_by_what_its_scope_resolves_to(self):
        scope = self._scope("collection")
        query = RecordingsQuery(scope=scope)
        playlist = SessionRecordingPlaylist.objects.get(short_id=scope.collection)

        def cache_key() -> str:
            return RecordingsQueryRunner(query=query, team=self.team, user=self.user).get_cache_key()

        before = cache_key()
        SessionRecordingPlaylistItem.objects.create(
            playlist=playlist, recording=SessionRecording.objects.create(team=self.team, session_id="newly-pinned")
        )

        assert cache_key() != before
        assert RecordingsQueryRunner(query=query, team=self.team, user=None).get_cache_key() != cache_key()

    def test_needs_replay_access(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "password")
        OrganizationMembership.objects.filter(user=member).update(level=OrganizationMembership.Level.MEMBER)
        create_access_control(team_id=self.team.pk, resource="session_recording", access_level="none")
        runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team)

        with self.assertRaises(UserAccessControlError):
            runner.validate_query_runner_access(member)
        admin = User.objects.create_and_join(self.organization, "admin@posthog.com", "password")
        OrganizationMembership.objects.filter(user=admin).update(level=OrganizationMembership.Level.ADMIN)
        assert runner.validate_query_runner_access(admin)

    @parameterized.expand([("collection",), ("saved_filter",), ("recording",)])
    def test_a_stored_scoped_result_rechecks_the_reader(self, hidden: str):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "password")
        OrganizationMembership.objects.filter(user=member).update(level=OrganizationMembership.Level.MEMBER)
        collection = SessionRecordingPlaylist.objects.create(
            team=self.team, name="Pinned", type="collection", created_by=self.user
        )
        saved = SessionRecordingPlaylist.objects.create(
            team=self.team, name="Saved", type="filters", created_by=self.user
        )
        recording = SessionRecording.objects.create(team=self.team, session_id="s1")
        labels = [
            f"{REPLAY_COLLECTION_QUERY_STATUS_LABEL_PREFIX}{collection.short_id}",
            f"{REPLAY_SAVED_FILTER_QUERY_STATUS_LABEL_PREFIX}{saved.short_id}",
        ]

        validate_recordings_result_access(self.team, member, labels, ["s1"])
        resource, hidden_pk = {
            "collection": ("session_recording_playlist", collection.pk),
            "saved_filter": ("session_recording_playlist", saved.pk),
            "recording": ("session_recording", recording.pk),
        }[hidden]
        create_access_control(team_id=self.team.pk, resource=resource, resource_id=str(hidden_pk), access_level="none")
        with self.assertRaises(UserAccessControlError):
            validate_recordings_result_access(self.team, member, labels, ["s1"])

    def test_a_stored_experiment_result_rechecks_the_experiment(self):
        with patch(
            "products.experiments.backend.facade.replay.validate_experiment_exposure_access",
            side_effect=UserAccessControlError("experiment", "viewer"),
        ) as check:
            with self.assertRaises(UserAccessControlError):
                validate_recordings_result_access(
                    self.team, self.user, [f"{REPLAY_EXPERIMENT_QUERY_STATUS_LABEL_PREFIX}7"], []
                )
        check.assert_called_once_with(self.team, self.user, 7)

    def test_result_field_mapping(self):
        self._produce_replay("session-1", first_url="https://posthog.com")

        runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team)
        response = runner.calculate()

        assert len(response.results) == 1
        recording = response.results[0]

        assert isinstance(recording, SessionRecordingType)
        assert recording.id == "session-1"
        assert recording.distinct_id == "user1"
        assert recording.start_url == "https://posthog.com"
        assert recording.click_count == 5
        assert recording.keypress_count == 3
        assert recording.mouse_activity_count == 10
        assert recording.console_log_count == 1
        assert recording.console_warn_count == 0
        assert recording.console_error_count == 2
        assert recording.recording_duration > 0
        assert recording.viewed is False
        assert recording.viewers == []
        assert recording.snapshot_source == SnapshotSource.WEB

    def test_respects_limit(self):
        for i in range(5):
            self._produce_replay(f"session-{i}")

        runner = RecordingsQueryRunner(query=RecordingsQuery(limit=2), team=self.team)
        response = runner.calculate()

        assert len(response.results) == 2
        assert response.has_next is True

    def test_respects_date_from(self):
        self._produce_replay("session-old", first_timestamp="2020-12-01T12:00:00", last_timestamp="2020-12-01T12:10:00")
        self._produce_replay("session-new", first_timestamp="2021-01-01T12:00:00", last_timestamp="2021-01-01T12:10:00")

        runner = RecordingsQueryRunner(query=RecordingsQuery(date_from="-1d"), team=self.team)
        response = runner.calculate()

        session_ids = [r.id for r in response.results]
        assert "session-new" in session_ids
        assert "session-old" not in session_ids

    @parameterized.expand(
        [
            ("narrow_window_excludes", "-1d", []),
            ("covering_window_includes", "-10d", ["session-old"]),
        ]
    )
    def test_session_ids_respect_date_window(self, _name: str, date_from: str, expected: list[str]):
        # within the 30d retention, so only the date window can exclude it
        self._produce_replay("session-old", first_timestamp="2020-12-25T12:00:00", last_timestamp="2020-12-25T12:10:00")

        runner = RecordingsQueryRunner(
            query=RecordingsQuery(session_ids=["session-old"], date_from=date_from), team=self.team
        )
        response = runner.calculate()

        assert [r.id for r in response.results] == expected

    @snapshot_clickhouse_queries
    def test_generates_valid_hogql(self):
        self._produce_replay("session-1")

        runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team)
        response = runner.calculate()

        assert len(response.results) >= 0

    def test_empty_results(self):
        runner = RecordingsQueryRunner(query=RecordingsQuery(), team=self.team)
        response = runner.calculate()

        assert response.results == []
        assert response.has_next is False
