from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest
import time_machine
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from prometheus_client import REGISTRY
from structlog.testing import capture_logs
from temporalio.testing import ActivityEnvironment

from posthog.kafka_client.topics import KAFKA_APP_METRICS2

from products.alerts_platform.backend.delivery.dispatch import deliver
from products.alerts_platform.backend.delivery.message import AlertMessage
from products.alerts_platform.backend.delivery.telemetry import record_delivery
from products.alerts_platform.backend.delivery.thread_store import NullThreadStore, ThreadClaim, ThreadKey
from products.alerts_platform.backend.delivery.transport import (
    DeliveryAmbiguous,
    DeliveryError,
    DestinationMisconfigured,
    DestinationRefused,
    MessageHandle,
)
from products.alerts_platform.backend.facade.contracts import (
    AlertDestinationData,
    AlertEventKind,
    AnnouncedTransition,
    EvaluationAnnouncement,
    PlatformAlertSnapshot,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertState
from products.alerts_platform.backend.tests.recorded_metrics import recorded_metrics

TARGET = cast(AlertDestinationData, {"type": "slack", "slack_workspace_id": 1, "slack_channel_id": "C-ENG"})
FIRST_FIRING = datetime(2026, 9, 30, 9, tzinfo=UTC)
SECOND_FIRING = datetime(2026, 9, 30, 17, tzinfo=UTC)


def _transition(
    kind: AlertEventKind = AlertEventKind.FIRING,
    episode_started_at: datetime | None = FIRST_FIRING,
    grouping_key: str = "",
) -> AnnouncedTransition:
    return AnnouncedTransition(
        grouping_key=grouping_key,
        kind=kind,
        episode_started_at=episode_started_at,
        value=300.0,
        labels={},
        condition={"threshold_count": 100, "threshold_operator": "above"},
        source_config={},
        error_message=None,
        occurred_at=FIRST_FIRING,
    )


def _announcement(
    kind: AlertEventKind = AlertEventKind.FIRING,
    episode_started_at: datetime | None = FIRST_FIRING,
    *,
    source: SourceKind = SourceKind.LOGS,
    grouping_key: str = "",
) -> EvaluationAnnouncement:
    return EvaluationAnnouncement(
        source=source,
        configuration_id="cfg-1",
        alert_name="API errors",
        consecutive_failures=0,
        transitions=(_transition(kind, episode_started_at, grouping_key),),
    )


class FakeTransport:
    provider = "fake"

    def __init__(
        self,
        handle: MessageHandle | None = None,
        error: Exception | None = None,
        errors: list[Exception | None] | None = None,
    ) -> None:
        self.handle = handle or MessageHandle(external_ref={"ts": "1"})
        self.error = error
        # One outcome per send in order, for a test where only some sends fail.
        self.errors = errors
        self.sends: list[tuple[AlertMessage, MessageHandle | None]] = []

    def channel_target(self, target: AlertDestinationData) -> str:
        return "C-ENG"

    def deliver(
        self, *, team_id: int, target: AlertDestinationData, message: AlertMessage, in_reply_to: Any = None
    ) -> MessageHandle | None:
        self.sends.append((message, in_reply_to))
        error = self.errors[len(self.sends) - 1] if self.errors is not None else self.error
        if error:
            raise error
        return self.handle


class EditingTransport(FakeTransport):
    """A transport that can edit its opening message, like Slack."""

    def __init__(
        self,
        handle: MessageHandle | None = None,
        edit_error: Exception | None = None,
        store: "RecordingThreadStore | None" = None,
        errors: list[Exception | None] | None = None,
    ) -> None:
        super().__init__(handle=handle, errors=errors)
        self.edit_error = edit_error
        self.store = store
        self.edits: list[tuple[MessageHandle, str]] = []
        # What the store had recorded as delivered at the moment of each edit.
        self.delivered_at_edit: list[list[str]] = []

    def edit_root(self, *, team_id: int, target: AlertDestinationData, root: MessageHandle, state_line: str) -> None:
        self.edits.append((root, state_line))
        if self.store is not None:
            self.delivered_at_edit.append([k for keys in self.store.delivered_keys.values() for k in keys])
        if self.edit_error:
            raise self.edit_error


OPENING = MessageHandle(external_ref={"ts": "morning"}, root_content={"blocks": [], "text": "API errors is firing"})


class RecordingThreadStore(NullThreadStore):
    """Keeps what a real store would keep, so the key dispatch builds is observable."""

    def __init__(self) -> None:
        self.threads: dict[ThreadKey, MessageHandle] = {}
        self.delivered_keys: dict[ThreadKey, list[str]] = {}
        self.released: list[str] = []
        self._claimed: dict[str, ThreadKey] = {}

    def claim(self, key: ThreadKey, evaluation_key: str) -> ThreadClaim | None:
        if evaluation_key in self.delivered_keys.get(key, []):
            return None
        return self._hold(key, evaluation_key)

    def claim_root_edit(self, key: ThreadKey, evaluation_key: str, *, root_evaluation_key: str) -> ThreadClaim | None:
        if self.delivered_keys.get(key, [None])[0] != root_evaluation_key:
            return None
        return self._hold(key, evaluation_key)

    def _hold(self, key: ThreadKey, evaluation_key: str) -> ThreadClaim:
        thread_id = str(len(self._claimed))
        self._claimed[thread_id] = key
        return ThreadClaim(
            thread_id=thread_id,
            evaluation_key=evaluation_key,
            handle=self.threads.get(key),
            claimed_at=timezone.now(),
        )

    def delivered(self, claim: ThreadClaim, handle: MessageHandle | None, *, confirmed: bool = True) -> None:
        key = self._claimed[claim.thread_id]
        self.delivered_keys.setdefault(key, []).append(claim.evaluation_key)
        if handle is not None and key not in self.threads:
            self.threads[key] = handle

    def release(self, claim: ThreadClaim, *, root_content: dict[str, Any] | None = None) -> None:
        self.released.append(claim.evaluation_key)

    @property
    def remembered(self) -> list[MessageHandle]:
        return list(self.threads.values())


class TestDeliveryDispatch(SimpleTestCase):
    def _deliver(
        self, transport: FakeTransport, store: Any, announcement: Any = None, evaluation_key: str = "eval-1"
    ) -> Any:
        with patch("products.alerts_platform.backend.delivery.dispatch.record_delivery") as recorded:
            deliver(
                transport=transport,
                thread_store=store,
                team_id=2,
                configuration_id="cfg-1",
                evaluation_key=evaluation_key,
                target=TARGET,
                destination_id="destination-1",
                announcement=announcement or _announcement(),
            )
        return recorded

    def test_a_first_message_is_remembered_so_a_resolve_can_reply_to_it(self) -> None:
        store = RecordingThreadStore()
        transport = FakeTransport()

        self._deliver(transport, store)

        assert [handle.external_ref for handle in store.remembered] == [{"ts": "1"}]

    def test_a_refused_send_is_counted_rather_than_passed_over(self) -> None:
        transport = FakeTransport(error=DeliveryError("nope"))

        with patch("products.alerts_platform.backend.delivery.dispatch.record_delivery") as recorded:
            with pytest.raises(DeliveryError):
                deliver(
                    transport=transport,
                    thread_store=NullThreadStore(),
                    team_id=2,
                    configuration_id="cfg-1",
                    evaluation_key="eval-1",
                    target=TARGET,
                    destination_id="destination-1",
                    announcement=_announcement(),
                )

        assert recorded.call_args.kwargs["succeeded"] is False
        assert recorded.call_args.kwargs["error"] == "nope"

    @parameterized.expand(
        [
            ("episode", SourceKind.LOGS, "checkout", False),
            ("per_issue", SourceKind.ERROR_TRACKING, "issue-a", True),
            ("ungrouped_opt_in", SourceKind.ERROR_TRACKING, "", True),
        ]
    )
    def test_thread_reuse_follows_the_sources_conversation_policy(
        self, _name: str, source: SourceKind, grouping_key: str, reuses: bool
    ) -> None:
        store = RecordingThreadStore()
        first = FakeTransport(handle=MessageHandle(external_ref={"ts": "morning"}))
        self._deliver(first, store, _announcement(source=source, grouping_key=grouping_key), "eval-1")

        resolve = FakeTransport(handle=MessageHandle(external_ref={"ts": "resolve"}))
        self._deliver(
            resolve,
            store,
            _announcement(AlertEventKind.RESOLVED, FIRST_FIRING, source=source, grouping_key=grouping_key),
            "eval-2",
        )

        second = FakeTransport(handle=MessageHandle(external_ref={"ts": "evening"}))
        self._deliver(
            second,
            store,
            _announcement(AlertEventKind.FIRING, SECOND_FIRING, source=source, grouping_key=grouping_key),
            "eval-3",
        )

        assert [handle for _, handle in resolve.sends] == [MessageHandle(external_ref={"ts": "morning"})]
        assert [handle for _, handle in second.sends] == [
            MessageHandle(external_ref={"ts": "morning"}) if reuses else None
        ]

    @time_machine.travel(SECOND_FIRING, tick=False)
    def test_a_shared_root_keeps_the_latest_group_state_when_an_old_episode_arrives(self) -> None:
        store = RecordingThreadStore()
        transport = EditingTransport(handle=OPENING)
        current = PlatformAlertSnapshot(
            id=UUID(int=1),
            grouping_key="issue-a",
            state=PlatformAlertState.FIRING,
            firing_started_at=SECOND_FIRING,
            last_notified_at=SECOND_FIRING,
            snooze_until=None,
        )
        with patch("products.alerts_platform.backend.delivery.dispatch.alert_snapshot", return_value=current):
            for evaluation_key, kind, episode in [
                ("eval-1", AlertEventKind.FIRING, FIRST_FIRING),
                ("eval-2", AlertEventKind.FIRING, SECOND_FIRING),
                ("eval-3", AlertEventKind.RESOLVED, FIRST_FIRING),
            ]:
                self._deliver(
                    transport,
                    store,
                    _announcement(kind, episode, source=SourceKind.ERROR_TRACKING, grouping_key="issue-a"),
                    evaluation_key,
                )

        assert [handle for _, handle in transport.sends] == [None, OPENING, OPENING]
        assert transport.edits == [(OPENING, "🔴 Still firing as of 17:00 UTC")] * 2

    @parameterized.expand([("pagerduty",), ("incident_io",)])
    def test_incident_destinations_keep_episode_identity_for_an_opted_in_source(self, provider: str) -> None:
        store = RecordingThreadStore()
        transport = FakeTransport()
        transport.provider = provider
        for evaluation_key, episode in [("eval-1", FIRST_FIRING), ("eval-2", SECOND_FIRING)]:
            self._deliver(
                transport,
                store,
                _announcement(episode_started_at=episode, source=SourceKind.ERROR_TRACKING, grouping_key="issue-a"),
                evaluation_key,
            )

        assert [handle for _, handle in transport.sends] == [None, None]

    @parameterized.expand([("sent", None), ("answer_lost", DeliveryAmbiguous("Read timed out"))])
    def test_a_reply_brings_the_opening_message_up_to_the_current_state(
        self, _name: str, reply_error: Exception | None
    ) -> None:
        store = RecordingThreadStore()
        transport = EditingTransport(handle=OPENING, store=store, errors=[None, reply_error])

        with (
            patch("products.alerts_platform.backend.delivery.dispatch.alert_snapshot", return_value=None),
            patch("products.alerts_platform.backend.delivery.dispatch.state_line", return_value="Resolved") as state,
        ):
            self._deliver(transport, store, _announcement(AlertEventKind.FIRING, FIRST_FIRING), "eval-1")
            assert transport.edits == []
            self._deliver(transport, store, _announcement(AlertEventKind.RESOLVED, FIRST_FIRING), "eval-2")

        assert transport.edits == [(OPENING, "Resolved")]
        assert state.call_args.kwargs["episode_started_at"] == FIRST_FIRING
        # The edit runs while the reply's claim is held, so a later send cannot overtake it.
        assert transport.delivered_at_edit == [["eval-1"]]

    def test_a_failed_edit_does_not_fail_the_reply_that_landed(self) -> None:
        store = RecordingThreadStore()
        transport = EditingTransport(handle=OPENING, edit_error=DeliveryError("message_not_found"))

        with (
            patch("products.alerts_platform.backend.delivery.dispatch.alert_snapshot", return_value=None),
            patch("products.alerts_platform.backend.delivery.dispatch.state_line", return_value="Resolved"),
        ):
            self._deliver(transport, store, _announcement(AlertEventKind.FIRING, FIRST_FIRING), "eval-1")
            self._deliver(transport, store, _announcement(AlertEventKind.RESOLVED, FIRST_FIRING), "eval-2")

        assert len(transport.sends) == 2
        assert len(transport.edits) == 1
        assert list(store.delivered_keys.values()) == [["eval-1", "eval-2"]]

    @parameterized.expand([(SourceKind.LOGS,), (SourceKind.ERROR_TRACKING,)])
    def test_two_groups_firing_together_do_not_share_a_thread(self, source: SourceKind) -> None:
        store = RecordingThreadStore()
        transport = FakeTransport()
        announcement = EvaluationAnnouncement(
            source=source,
            configuration_id="cfg-1",
            alert_name="API errors",
            consecutive_failures=0,
            transitions=(_transition(grouping_key="checkout"), _transition(grouping_key="search")),
            overflowed=3,
        )

        self._deliver(transport, store, announcement)

        assert [handle for _, handle in transport.sends] == [None, None]
        assert len(store.threads) == 2
        assert [
            [detail.value for detail in message.details if detail.label == "Untracked groups"]
            for message, _ in transport.sends
        ] == [["3 more groups not tracked because this alert is at its group limit"], []]

    def test_a_retried_evaluation_does_not_send_a_second_copy(self) -> None:
        store = RecordingThreadStore()
        retry = FakeTransport()

        with recorded_metrics() as metrics:
            self._deliver(FakeTransport(), store, evaluation_key="eval-1")
            self._deliver(retry, store, evaluation_key="eval-1")

        assert retry.sends == []
        assert [(m.attributes, m.value) for m in metrics if m.name == "alerts_platform_deliveries_total"] == [
            ({"source": "logs", "provider": "fake", "path": "native", "outcome": "sent"}, 1),
            ({"source": "logs", "provider": "fake", "path": "native", "outcome": "already_delivered"}, 1),
        ]
        (lag,) = (m for m in metrics if m.name == "alerts_platform_delivery_lag_ms")
        assert lag.attributes == {"source": "logs", "provider": "fake"} and lag.value > 0

    @parameterized.expand(
        [
            ("failed_check", AlertEventKind.ERRORED, SourceKind.LOGS),
            ("resolve_of_a_firing_taken_over_from_the_source", AlertEventKind.RESOLVED, SourceKind.LOGS),
            ("opted_in_failed_check", AlertEventKind.ERRORED, SourceKind.ERROR_TRACKING),
            ("opted_in_unknown_resolve", AlertEventKind.RESOLVED, SourceKind.ERROR_TRACKING),
        ]
    )
    def test_a_message_about_no_known_firing_joins_no_conversation_and_is_sent_once(
        self, _name: str, kind: AlertEventKind, source: SourceKind
    ) -> None:
        store = RecordingThreadStore()
        first, retry, later = FakeTransport(), FakeTransport(), FakeTransport()

        self._deliver(first, store, _announcement(kind, None, source=source), evaluation_key="eval-1")
        self._deliver(retry, store, _announcement(kind, None, source=source), evaluation_key="eval-1")
        later_transition = replace(_transition(kind, None), occurred_at=FIRST_FIRING + timedelta(minutes=5))
        self._deliver(
            later,
            store,
            replace(_announcement(kind, None, source=source), transitions=(later_transition,)),
            evaluation_key="eval-2",
        )

        assert [handle for _, handle in first.sends] == [None]
        assert retry.sends == []
        assert [handle for _, handle in later.sends] == [None]

    def test_a_send_outside_a_worker_is_counted_in_the_process_registry(self) -> None:
        labels = {"source": "logs", "provider": "fake", "path": "native", "outcome": "sent"}
        before = REGISTRY.get_sample_value("alerts_platform_deliveries_total", labels) or 0
        lag_before = (
            REGISTRY.get_sample_value("alerts_platform_delivery_lag_ms_count", {"source": "logs", "provider": "fake"})
            or 0
        )

        self._deliver(FakeTransport(), RecordingThreadStore())

        assert REGISTRY.get_sample_value("alerts_platform_deliveries_total", labels) == before + 1
        assert (
            REGISTRY.get_sample_value("alerts_platform_delivery_lag_ms_count", {"source": "logs", "provider": "fake"})
            == lag_before + 1
        )

    @parameterized.expand(
        [
            ("outage", ConnectionError("slack unreachable"), "ConnectionError", "failed"),
            ("misconfigured", DestinationMisconfigured("not_in_channel"), "not_in_channel", "misconfigured"),
        ]
    )
    def test_a_failed_send_is_counted_by_whose_fix_it_is(
        self, _name: str, error: Exception, logged: str, outcome: str
    ) -> None:
        transport = FakeTransport(error=error)

        with (
            patch("products.alerts_platform.backend.delivery.dispatch.record_delivery") as recorded,
            recorded_metrics() as metrics,
        ):
            with pytest.raises(type(error)):
                deliver(
                    transport=transport,
                    thread_store=NullThreadStore(),
                    team_id=2,
                    configuration_id="cfg-1",
                    evaluation_key="eval-1",
                    target=TARGET,
                    destination_id="destination-1",
                    announcement=_announcement(),
                )

        assert recorded.call_args.kwargs["succeeded"] is False
        # An outage's text can carry a credential URL, so only its class reaches the person's log.
        assert recorded.call_args.kwargs["error"] == logged
        assert [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"] == [outcome]

    def test_a_refusal_is_noticed_and_counted_as_the_destination_owners_fix(self) -> None:
        refusal = DestinationRefused("The webhook destination refused the message with status 400.")

        with (
            patch("products.alerts_platform.backend.delivery.dispatch.record_delivery"),
            patch("products.alerts_platform.backend.delivery.dispatch.notify_refused") as notified,
            recorded_metrics() as metrics,
        ):
            with pytest.raises(DestinationRefused):
                deliver(
                    transport=FakeTransport(error=refusal),
                    thread_store=NullThreadStore(),
                    team_id=2,
                    configuration_id="cfg-1",
                    evaluation_key="eval-1",
                    target=TARGET,
                    destination_id="destination-1",
                    announcement=_announcement(),
                )

        assert notified.call_args.kwargs["refusal"] is refusal
        assert [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"] == [
            "misconfigured"
        ]

    def test_read_timeout_marks_delivered_ambiguous(self) -> None:
        store = RecordingThreadStore()
        retry = FakeTransport()

        with recorded_metrics() as metrics:
            self._deliver(FakeTransport(error=DeliveryAmbiguous("Read timed out")), store, evaluation_key="eval-1")
            self._deliver(retry, store, evaluation_key="eval-1")

        assert list(store.delivered_keys.values()) == [["eval-1"]]
        assert store.released == []
        assert retry.sends == []
        outcomes = [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"]
        assert outcomes == ["ambiguous", "already_delivered"]
        assert "failed" not in outcomes
        # No confirmed message, so nothing for a later reply to thread under.
        assert store.remembered == []

    def test_ambiguous_first_transition_still_sends_the_rest(self) -> None:
        store = RecordingThreadStore()
        transport = FakeTransport(errors=[DeliveryAmbiguous("Read timed out"), None, None])
        announcement = EvaluationAnnouncement(
            source=SourceKind.LOGS,
            configuration_id="cfg-1",
            alert_name="API errors",
            consecutive_failures=0,
            transitions=tuple(_transition(grouping_key=group) for group in ("checkout", "search", "billing")),
        )

        with recorded_metrics() as metrics:
            self._deliver(transport, store, announcement)

        assert len(transport.sends) == 3
        assert list(store.delivered_keys.values()) == [["eval-1"], ["eval-1"], ["eval-1"]]
        outcomes = [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"]
        assert sorted(outcomes) == ["ambiguous", "sent", "sent"]

    @parameterized.expand([("pagerduty",), ("incident_io",)])
    def test_an_incident_manager_read_timeout_still_releases(self, provider: str) -> None:
        store = RecordingThreadStore()
        transport = FakeTransport(error=DeliveryAmbiguous("Read timed out"))
        transport.provider = provider

        with recorded_metrics() as metrics, pytest.raises(DeliveryAmbiguous):
            self._deliver(transport, store)

        # The deduplication key makes the retry idempotent, so the claim is freed for it.
        assert store.released == ["eval-1"]
        assert store.delivered_keys == {}
        assert [m.attributes["outcome"] for m in metrics if m.name == "alerts_platform_deliveries_total"] == ["failed"]

    def test_a_store_that_remembers_nothing_still_delivers(self) -> None:
        transport = FakeTransport()

        self._deliver(transport, NullThreadStore())

        assert [handle for _, handle in transport.sends] == [None]


SEND_OUTCOMES = [
    ("sent", True, None, "INFO", "Sent"),
    ("refused", False, "channel_not_found", "ERROR", "channel_not_found"),
]


class TestDeliveryTelemetry(SimpleTestCase):
    def test_an_outcome_is_keyed_to_alerts_rather_than_to_hog_functions(self) -> None:
        with patch("products.alerts_platform.backend.delivery.telemetry.get_producer") as producer:
            record_delivery(team_id=2, configuration_id="cfg-1", provider="slack", destination_id=None, succeeded=True)

        [metrics] = [c.kwargs["data"] for c in producer.return_value.produce.call_args_list]
        assert metrics["app_source"] == "alert"
        assert metrics["app_source_id"] == "cfg-1"
        assert metrics["instance_id"] == "slack"
        assert (metrics["metric_kind"], metrics["metric_name"]) == ("success", "succeeded")

    @staticmethod
    def _send_twice(succeeded: bool, error: str | None) -> None:
        for _ in range(2):
            record_delivery(
                team_id=2,
                configuration_id="cfg-1",
                provider="slack",
                destination_id="fn-1",
                succeeded=succeeded,
                error=error,
            )

    @parameterized.expand(SEND_OUTCOMES)
    def test_a_send_with_a_destination_is_counted_and_logged_under_it(
        self, _name: str, succeeded: bool, error: str | None, level: str, message: str
    ) -> None:
        with patch("products.alerts_platform.backend.delivery.telemetry.get_producer") as producer:
            self._send_twice(succeeded, error)

        metrics, log, _, second_log = [c.kwargs["data"] for c in producer.return_value.produce.call_args_list]
        assert metrics["instance_id"] == "fn-1"
        assert (log["log_source"], log["log_source_id"]) == ("alert_destination", "fn-1")
        assert (log["level"], log["message"]) == (level, message)
        # Two sends in the same microsecond would otherwise share a sorting key and merge into one row.
        assert log["instance_id"] != second_log["instance_id"]

    @parameterized.expand(SEND_OUTCOMES)
    def test_a_send_inside_an_activity_is_logged_through_the_temporal_logger(
        self, _name: str, succeeded: bool, error: str | None, level: str, message: str
    ) -> None:
        with (
            patch("products.alerts_platform.backend.delivery.telemetry.get_producer") as producer,
            capture_logs() as logs,
        ):
            ActivityEnvironment().run(self._send_twice, succeeded, error)

        assert [c.kwargs["topic"] for c in producer.return_value.produce.call_args_list] == [KAFKA_APP_METRICS2] * 2
        assert [(log["log_source"], log["log_source_id"], log["log_level"], log["event"]) for log in logs] == [
            ("alert_destination", "fn-1", level.lower(), message)
        ] * 2
        assert logs[0]["instance_id"] != logs[1]["instance_id"]

    def test_a_broken_producer_does_not_fail_a_send_that_already_happened(self) -> None:
        with patch(
            "products.alerts_platform.backend.delivery.telemetry.get_producer", side_effect=RuntimeError("down")
        ):
            record_delivery(team_id=2, configuration_id="cfg-1", provider="slack", destination_id=None, succeeded=True)
