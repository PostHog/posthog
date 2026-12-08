import json
import uuid
import datetime as dt
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

import responses
import posthoganalytics
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from posthog.usage_ingestion.client import UsageRecord

from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput
from products.replay_vision.backend.core.scanners.scorer import ScorerOutput
from products.replay_vision.backend.models.replay_observation import ObservationStatus, ReplayObservation
from products.replay_vision.backend.models.replay_observation_usage import ReplayObservationUsage
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.temporal.activities.emit_observation_event import _emit_event
from products.replay_vision.backend.temporal.activities.observation_state import (
    attempt_can_publish,
    mark_observation_failed_activity,
    mark_observation_ineligible_activity,
    mark_observation_running,
    mark_observation_succeeded,
)
from products.replay_vision.backend.temporal.types import (
    EmitObservationEventInputs,
    MarkObservationFailedInputs,
    MarkObservationIneligibleInputs,
    MarkObservationRunningInputs,
    MarkObservationSucceededInputs,
    ScannerResult,
)
from products.replay_vision.backend.tests.helpers import (
    _make_observation,
    make_scanner,
    snapshot_for as _snapshot_for,
)


@pytest.mark.django_db(transaction=True)
class TestObservationStateActivities:
    def test_mark_running_stamps_started_at(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, workflow_id="wf-1")
        assert observation.status == ObservationStatus.PENDING

        mark_observation_running(MarkObservationRunningInputs(observation_id=observation.id))

        observation.refresh_from_db()
        assert observation.status == ObservationStatus.RUNNING
        assert observation.workflow_id == "wf-1"
        assert observation.started_at is not None

    @pytest.mark.parametrize(
        "activity, inputs_class, error_reason, expected_status",
        [
            pytest.param(
                mark_observation_failed_activity,
                MarkObservationFailedInputs,
                "provider_rejected:nope",
                ObservationStatus.FAILED,
                id="failed",
            ),
            pytest.param(
                mark_observation_ineligible_activity,
                MarkObservationIneligibleInputs,
                "too_short:only 5s long",
                ObservationStatus.INELIGIBLE,
                id="ineligible",
            ),
        ],
    )
    def test_an_unsuccessful_end_records_its_reason_and_charges_nothing(
        self, activity: Any, inputs_class: Any, error_reason: str, expected_status: ObservationStatus
    ) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())

        activity(
            inputs_class(observation_id=observation.id, error_reason=error_reason, scanner_type=ScannerType.MONITOR)
        )

        observation.refresh_from_db()
        assert observation.status == expected_status
        assert observation.error_reason == error_reason
        assert observation.completed_at is not None
        assert not ReplayObservationUsage.objects.filter(observation_id=observation.id).exists()

    @pytest.mark.parametrize(
        "terminal_status",
        [ObservationStatus.SUCCEEDED, ObservationStatus.FAILED, ObservationStatus.INELIGIBLE],
    )
    def test_terminal_status_is_not_overwritten_by_state_activities(self, terminal_status: str) -> None:
        # Bounded UPDATE protects against retries that race past a settled row.
        scanner = make_scanner()
        observation = _make_observation(scanner)
        observation.status = terminal_status
        observation.completed_at = timezone.now()
        observation.error_reason = "original"
        observation.save(update_fields=["status", "completed_at", "error_reason"])

        mark_observation_running(MarkObservationRunningInputs(observation_id=observation.id))
        mark_observation_failed_activity(
            MarkObservationFailedInputs(
                observation_id=observation.id, error_reason="late failure", scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.status == terminal_status
        assert observation.error_reason == "original"

    def test_mark_running_is_idempotent_against_already_running_rows(self) -> None:
        # `started_at` must survive at-least-once retries; duration metrics depend on it.
        scanner = make_scanner()
        observation = _make_observation(scanner)
        mark_observation_running(MarkObservationRunningInputs(observation_id=observation.id))
        observation.refresh_from_db()
        first_started_at = observation.started_at
        assert first_started_at is not None

        mark_observation_running(MarkObservationRunningInputs(observation_id=observation.id))
        observation.refresh_from_db()
        assert observation.started_at == first_started_at

    def test_mark_succeeded_stamps_lifecycle_metadata_and_persists_result(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9))

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.status == ObservationStatus.SUCCEEDED
        assert observation.completed_at is not None
        assert observation.scanner_result == result.model_dump(mode="json")

    def test_mark_succeeded_labels_the_row_with_the_group_it_fell_in(self) -> None:
        """The indexed column the per-group readout reads, written with the result it labels."""
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9), experiment_variant="control"
        )

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.group_key == "control"

    def test_mark_succeeded_keeps_a_scan_whose_variant_key_is_too_long_to_store(self) -> None:
        """Variant keys come from a flag's JSONB filters, where nothing bounds their length.

        An oversized one must not roll back the result and the usage receipt of a scan the model
        was already paid for. The result keeps the full key, so the readout still reads it.
        """
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        oversized = "v" * 401
        result = ScannerResult(
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9), experiment_variant=oversized
        )

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.status == ObservationStatus.SUCCEEDED
        assert observation.group_key is None
        assert observation.scanner_result["experiment_variant"] == oversized

    def test_mark_succeeded_leaves_the_group_null_when_the_scope_gave_no_label(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9))

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.group_key is None

    def test_mark_succeeded_does_not_overwrite_terminal_status(self) -> None:
        # Bounded UPDATE: failed/succeeded rows are sticky.
        scanner = make_scanner()
        observation = _make_observation(
            scanner, status=ObservationStatus.FAILED, error_reason="prior", completed_at=timezone.now()
        )
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="late", confidence=0.9))

        # A finalize its workflow abandoned must not go on to publish under keys the retry shares.
        assert not mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        observation.refresh_from_db()
        assert observation.status == ObservationStatus.FAILED
        assert observation.completed_at is not None
        assert observation.scanner_result == {}  # not overwritten
        # Its finalize must not emit signals either, which run before the result write.
        assert not attempt_can_publish(observation.id, None)

    def test_a_late_write_from_an_earlier_attempt_cannot_settle_the_retry(self) -> None:
        # A retry reuses the row, so an earlier attempt's activity that outlived its workflow would
        # otherwise publish the old result on the re-run.
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        earlier_attempt = observation.created_at - dt.timedelta(minutes=5)
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="stale", confidence=0.9))

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id,
                scanner_result=result,
                scanner_type=ScannerType.MONITOR,
                attempt_created_at=earlier_attempt,
            )
        )
        mark_observation_failed_activity(
            MarkObservationFailedInputs(
                observation_id=observation.id,
                error_reason="provider_transient:stale",
                scanner_type=ScannerType.MONITOR,
                attempt_created_at=earlier_attempt,
            )
        )
        observation.refresh_from_db()
        assert observation.status == ObservationStatus.RUNNING
        assert observation.scanner_result == {}
        assert not attempt_can_publish(observation.id, earlier_attempt)
        assert attempt_can_publish(observation.id, observation.created_at)

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id,
                scanner_result=result,
                scanner_type=ScannerType.MONITOR,
                attempt_created_at=observation.created_at,
            )
        )
        observation.refresh_from_db()
        assert observation.status == ObservationStatus.SUCCEEDED

    def test_mark_succeeded_writes_usage_receipt(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9))

        mark_observation_succeeded(
            MarkObservationSucceededInputs(
                observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
            )
        )

        receipts = ReplayObservationUsage.objects.filter(observation_id=observation.id)
        assert receipts.count() == 1
        receipt = receipts.get()
        assert receipt.organization_id == observation.team.organization_id
        assert receipt.team_id == observation.team_id  # billing usage report groups on this
        assert receipt.observation_created_at == observation.created_at
        assert receipt.model == observation.scanner_snapshot["model"]
        assert receipt.credits == observation_credits_for_model(observation.scanner_snapshot["model"])
        assert receipt.scanner_id == scanner.id

    def test_mark_succeeded_usage_receipt_is_idempotent(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9))
        inputs = MarkObservationSucceededInputs(
            observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
        )

        mark_observation_succeeded(inputs)
        mark_observation_succeeded(inputs)  # retry: the transition is sticky, so no second receipt

        assert ReplayObservationUsage.objects.filter(observation_id=observation.id).count() == 1

    def test_a_retry_after_losing_the_usage_report_resends_the_same_record(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9))
        inputs = MarkObservationSucceededInputs(
            observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
        )

        sent: list[list[UsageRecord]] = []

        def lose_the_first_send(records: list[UsageRecord], *, site: str) -> None:
            sent.append(records)
            if len(sent) == 1:
                raise RuntimeError("worker lost")

        with patch(
            "products.replay_vision.backend.temporal.activities.observation_state.report_usage",
            side_effect=lose_the_first_send,
        ):
            with pytest.raises(RuntimeError):
                mark_observation_succeeded(inputs)
            mark_observation_succeeded(inputs)

        lost, resent = sent
        assert resent == lost
        assert [r.record_id for r in resent] == [str(observation.id)]

    @pytest.mark.parametrize(
        "model_output,subject_email,expected_verdict,expected_has_email",
        [
            (MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9), "rene@customer.example", "yes", True),
            (MonitorOutput(verdict="inconclusive", reasoning="ok", confidence=0.4), None, "inconclusive", False),
            (ScorerOutput(score=3.0, reasoning="ok", confidence=0.9), "", None, False),
            (ScorerOutput(score=3.0, reasoning="ok", confidence=0.9), "rene@customer.example", None, True),
        ],
    )
    def test_mark_succeeded_captures_scan_completed_telemetry_once(
        self,
        model_output: MonitorOutput | ScorerOutput,
        subject_email: str | None,
        expected_verdict: str | None,
        expected_has_email: bool,
    ) -> None:
        # Cross-customer dashboards count this event; a retry after the sticky transition must not double-count.
        scanner = make_scanner(scanner_type=model_output.scanner_type)
        observation = _make_observation(
            scanner,
            status=ObservationStatus.RUNNING,
            started_at=timezone.now(),
            recording_subject_email=subject_email,
        )
        result = ScannerResult(model_output=model_output)
        inputs = MarkObservationSucceededInputs(
            observation_id=observation.id, scanner_result=result, scanner_type=model_output.scanner_type
        )

        sdk = posthoganalytics.Client(
            "phc_test",
            host="https://capture.example.com",
            sync_mode=True,
            capture_compression="none",
            max_retries=0,
        )
        with responses.RequestsMock() as capture, patch.multiple(posthoganalytics, default_client=sdk, disabled=False):
            capture.add(
                responses.POST,
                "https://capture.example.com/i/v1/analytics/events",
                json={"results": {str(observation.id): {"result": "ok"}}},
            )
            mark_observation_succeeded(inputs)
            mark_observation_succeeded(inputs)  # retry: the transition is sticky, so no second event
            requests_sent = [call.request for call in capture.calls]

        assert len(requests_sent) == 1
        payload = json.loads(requests_sent[0].body)
        assert not subject_email or subject_email not in repr(payload)
        [event] = payload["batch"]
        assert event["event"] == "replay_vision_scan_completed"
        assert event["distinct_id"] == f"replay-vision:{observation.team_id}"
        assert event["uuid"] == str(uuid.uuid5(observation.id, observation.created_at.isoformat()))
        properties = event["properties"]
        assert properties["scanner_id"] == str(scanner.id)
        assert properties["scanner_type"] == model_output.scanner_type.value
        assert properties["credits"] == observation_credits_for_model(observation.scanner_snapshot["model"])
        assert properties["organization_id"] == str(observation.team.organization_id)
        assert properties.get("scanner_output_verdict") == expected_verdict
        assert ("scanner_output_verdict" in properties) == (expected_verdict is not None)
        assert properties["has_subject_email"] is expected_has_email
        assert properties["$groups"]["organization"] == str(observation.team.organization_id)

    @pytest.mark.parametrize(
        "activity_fn,inputs_cls,error_reason,expected_event,expected_kind",
        [
            (
                mark_observation_failed_activity,
                MarkObservationFailedInputs,
                "provider_rejected:nope",
                "replay_vision_scan_failed",
                "provider_rejected",
            ),
            (
                mark_observation_ineligible_activity,
                MarkObservationIneligibleInputs,
                "too_short:only 5s long",
                "replay_vision_scan_ineligible",
                "too_short",
            ),
            (
                mark_observation_ineligible_activity,
                MarkObservationIneligibleInputs,
                "no_ai_consent:consent withdrawn",
                "replay_vision_scan_ineligible",
                "no_ai_consent",
            ),
        ],
    )
    def test_terminal_scan_telemetry_carries_kind_and_fires_once(
        self, activity_fn, inputs_cls, error_reason: str, expected_event: str, expected_kind: str
    ) -> None:
        # Without these events `replay_vision_scan_completed` is a numerator with no denominator, so no
        # failure rate exists. A retry must not inflate the denominator either.
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        inputs = inputs_cls(observation_id=observation.id, error_reason=error_reason, scanner_type=ScannerType.MONITOR)

        with patch(
            "products.replay_vision.backend.temporal.activities.observation_state.posthoganalytics.capture"
        ) as capture:
            activity_fn(inputs)
            activity_fn(inputs)  # retry: the transition is sticky, so no second event
            first_attempt_call = capture.call_args
            # A person's retry re-runs the same row, and its terminal event must not dedup into the first one.
            ReplayObservation.objects.filter(pk=observation.id).update(
                status=ObservationStatus.RUNNING, completed_at=None, created_at=timezone.now() + dt.timedelta(seconds=1)
            )
            activity_fn(inputs)

        assert capture.call_count == 2
        kwargs = first_attempt_call.kwargs
        assert kwargs["event"] == expected_event
        assert kwargs["distinct_id"] == f"replay-vision:{observation.team_id}"
        # Shared with the success event, so one attempt can never count as both.
        assert kwargs["uuid"] == str(uuid.uuid5(observation.id, observation.created_at.isoformat()))
        assert capture.call_args.kwargs["uuid"] != kwargs["uuid"]
        properties = kwargs["properties"]
        assert properties["kind"] == expected_kind
        assert properties["scanner_type"] == "monitor"
        assert properties["scanner_id"] == str(scanner.id)
        assert properties["scanner_version"] == observation.scanner_snapshot["scanner_version"]
        assert properties["organization_id"] == str(observation.team.organization_id)
        # The message half of `error_reason` can quote session content, so it must not ride along.
        assert error_reason.split(":", 1)[1] not in str(properties)
        assert kwargs["groups"]["project"] == str(observation.team.uuid)

    @pytest.mark.parametrize("status", [ObservationStatus.SUCCEEDED, ObservationStatus.FAILED])
    def test_scan_telemetry_reports_the_version_that_produced_it(self, status: str) -> None:
        # Reading the live scanner instead of the snapshot would retro-attribute every past scan to
        # whatever config replaced it, which inverts the before/after comparison a prompt edit is
        # judged on. The scanner here sits at version 1 while the snapshot says 7.
        scanner = make_scanner()
        snapshot = {**_snapshot_for(scanner), "scanner_version": 7}
        observation = _make_observation(
            scanner, status=ObservationStatus.RUNNING, started_at=timezone.now(), scanner_snapshot=snapshot
        )
        assert scanner.scanner_version != 7

        with patch(
            "products.replay_vision.backend.temporal.activities.observation_state.posthoganalytics.capture"
        ) as capture:
            if status == ObservationStatus.SUCCEEDED:
                mark_observation_succeeded(
                    MarkObservationSucceededInputs(
                        observation_id=observation.id,
                        scanner_result=ScannerResult(
                            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9)
                        ),
                        scanner_type=ScannerType.MONITOR,
                    )
                )
            else:
                mark_observation_failed_activity(
                    MarkObservationFailedInputs(
                        observation_id=observation.id,
                        error_reason="internal_error:boom",
                        scanner_type=ScannerType.MONITOR,
                    )
                )

        assert capture.call_args.kwargs["properties"]["scanner_version"] == 7

    def test_terminal_scan_settles_even_when_telemetry_raises(self) -> None:
        # The row is already settled when the capture runs, and the transition is sticky, so a telemetry
        # outage must not fail the activity into a retry that can no longer do anything.
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())

        with patch(
            "products.replay_vision.backend.temporal.activities.observation_state.posthoganalytics.capture",
            side_effect=RuntimeError("analytics down"),
        ):
            mark_observation_failed_activity(
                MarkObservationFailedInputs(
                    observation_id=observation.id,
                    error_reason="internal_error:boom",
                    scanner_type=ScannerType.MONITOR,
                )
            )

        observation.refresh_from_db()
        assert observation.status == ObservationStatus.FAILED


@pytest.mark.django_db(transaction=True)
class TestEmitObservationEventActivity:
    def test_experiment_scanner_event_carries_experiment_and_variant(self) -> None:
        # HogQL readouts group `$recording_observed` by these two properties instead of joining
        # the exposure data; dropping either silently empties every per-variant chart.
        from products.replay_vision.backend.core.scanners.experiment import ExperimentOutput

        scanner = make_scanner(scanner_type=ScannerType.EXPERIMENT, scanner_config={"prompt": "p", "experiment_id": 42})
        observation = _make_observation(scanner, scanner_result={"experiment_variant": "test"})
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=ExperimentOutput(title="t", summary="s", confidence=0.9),
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
        ) as capture:
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert properties["experiment_id"] == 42
        assert properties["experiment_variant"] == "test"

    def test_event_prices_credits_from_the_frozen_snapshot(self) -> None:
        # The spend chart sums this property; dropping or mispricing it silently flatlines the chart.
        scanner = make_scanner()
        observation = _make_observation(scanner)
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9),
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
        ) as capture:
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert properties["credits"] == observation_credits_for_model(observation.scanner_snapshot["model"])

    def test_event_carries_indexed_and_named_group_keys(self) -> None:
        # `$group_N` is what group analytics filters and breaks down on; `$groups` is what a webhook or alert
        # consumer reads. Ingestion derives one from the other only when it processes a person profile, which
        # this event doesn't, so both have to be written here.
        scanner = make_scanner()
        observation = _make_observation(scanner, session_group_keys={"0": "acme-inc", "2": "proj-9"})
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9),
        )

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
            ) as capture,
            patch(
                "products.replay_vision.backend.temporal.activities.emit_observation_event.get_group_types_for_project",
                return_value=[
                    {"group_type_index": 0, "group_type": "organization"},
                    {"group_type_index": 2, "group_type": "project"},
                ],
            ),
        ):
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert properties["$group_0"] == "acme-inc"
        assert properties["$group_2"] == "proj-9"
        assert properties["$groups"] == {"organization": "acme-inc", "project": "proj-9"}

    @pytest.mark.parametrize(
        "session_geoip",
        [{"$geoip_country_code": "US", "$geoip_subdivision_1_code": "CA"}, None],
    )
    def test_event_carries_the_session_location_with_geoip_disabled(self, session_geoip) -> None:
        # Without `$geoip_disable` the GeoIP transformation geolocates the worker, not the recorded user.
        scanner = make_scanner()
        observation = _make_observation(scanner, session_geoip=session_geoip)
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9),
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
        ) as capture:
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert properties["$geoip_disable"] is True
        for key, value in (session_geoip or {}).items():
            assert properties[key] == value
        if not session_geoip:
            assert not any(key.startswith("$geoip_") for key in properties if key != "$geoip_disable")

    def test_event_omits_group_properties_when_the_session_carried_none(self) -> None:
        # Observations scanned before group keys were resolved leave the column null; they must still emit.
        scanner = make_scanner()
        observation = _make_observation(scanner, session_group_keys=None)
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9),
        )

        with patch(
            "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
        ) as capture:
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert "$groups" not in properties
        assert not [key for key in properties if key.startswith("$group_")]

    def test_event_keeps_indexed_group_keys_when_group_types_are_unavailable(self) -> None:
        # Losing the names costs a nicety; losing `$group_N` would cost the group attribution entirely.
        scanner = make_scanner()
        observation = _make_observation(scanner, session_group_keys={"0": "acme-inc"})
        inputs = EmitObservationEventInputs(
            observation_id=observation.id,
            model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.9),
        )

        with (
            patch(
                "products.replay_vision.backend.temporal.activities.emit_observation_event.capture_internal"
            ) as capture,
            patch(
                "products.replay_vision.backend.temporal.activities.emit_observation_event.get_group_types_for_project",
                side_effect=RuntimeError("personhog down"),
            ),
        ):
            _emit_event(inputs)

        properties = capture.call_args.kwargs["properties"]
        assert properties["$group_0"] == "acme-inc"
        assert "$groups" not in properties


def _counter_value(metric_name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(metric_name, labels) or 0.0


@pytest.mark.django_db(transaction=True)
class TestObservationStateMetricsAndLogs:
    def test_mark_succeeded_increments_observations_counter_and_logs(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        result = ScannerResult(model_output=MonitorOutput(verdict="yes", reasoning="ok", confidence=0.8))
        before = _counter_value("replay_vision_observations_total", status="succeeded", scanner_type="monitor")

        with capture_logs() as logs:
            mark_observation_succeeded(
                MarkObservationSucceededInputs(
                    observation_id=observation.id, scanner_result=result, scanner_type=ScannerType.MONITOR
                )
            )

        after = _counter_value("replay_vision_observations_total", status="succeeded", scanner_type="monitor")
        assert after == before + 1
        events = [r for r in logs if r.get("event") == "replay_vision.observation.succeeded"]
        assert len(events) == 1
        assert events[0]["scanner_type"] == "monitor"
        assert events[0]["observation_id"] == str(observation.id)

    def test_mark_failed_increments_observations_and_failure_kinds(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        before_obs = _counter_value("replay_vision_observations_total", status="failed", scanner_type="monitor")
        before_kind = _counter_value(
            "replay_vision_failure_kinds_total", kind="provider_rejected", scanner_type="monitor"
        )

        with capture_logs() as logs:
            mark_observation_failed_activity(
                MarkObservationFailedInputs(
                    observation_id=observation.id,
                    error_reason="provider_rejected:Gemini said no",
                    scanner_type=ScannerType.MONITOR,
                )
            )

        assert _counter_value("replay_vision_observations_total", status="failed", scanner_type="monitor") == (
            before_obs + 1
        )
        assert _counter_value(
            "replay_vision_failure_kinds_total", kind="provider_rejected", scanner_type="monitor"
        ) == (before_kind + 1)
        events = [r for r in logs if r.get("event") == "replay_vision.observation.failed"]
        assert len(events) == 1
        assert events[0]["kind"] == "provider_rejected"
        assert events[0]["scanner_type"] == "monitor"

    def test_mark_ineligible_increments_observations_and_ineligible_kinds(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        before_obs = _counter_value("replay_vision_observations_total", status="ineligible", scanner_type="monitor")
        before_kind = _counter_value("replay_vision_ineligible_kinds_total", kind="too_short")

        with capture_logs() as logs:
            mark_observation_ineligible_activity(
                MarkObservationIneligibleInputs(
                    observation_id=observation.id,
                    error_reason="too_short:only 5s long",
                    scanner_type=ScannerType.MONITOR,
                )
            )

        assert _counter_value("replay_vision_observations_total", status="ineligible", scanner_type="monitor") == (
            before_obs + 1
        )
        assert _counter_value("replay_vision_ineligible_kinds_total", kind="too_short") == before_kind + 1
        events = [r for r in logs if r.get("event") == "replay_vision.observation.ineligible"]
        assert len(events) == 1
        assert events[0]["kind"] == "too_short"

    def test_activity_duration_histogram_records_success_observation(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        labels = {"activity": "mark_observation_failed_activity", "status": "succeeded"}
        before = _counter_value("replay_vision_activity_duration_seconds_count", **labels)

        mark_observation_failed_activity(
            MarkObservationFailedInputs(
                observation_id=observation.id, scanner_type=ScannerType.MONITOR, error_reason="internal_error:boom"
            )
        )

        assert _counter_value("replay_vision_activity_duration_seconds_count", **labels) == before + 1

    @pytest.mark.parametrize(
        "error_reason, expected_kind",
        [
            ("provider_rejected:bad video", "provider_rejected"),
            ("internal_error:", "internal_error"),  # empty message still parses kind
            ("not a kind:something", "unknown"),  # leading text isn't an enum value
            ("no colon here", "unknown"),
            (":message", "unknown"),  # leading colon
            ("", "unknown"),
            ("provider_rejected:has:more:colons", "provider_rejected"),  # only first colon splits
        ],
    )
    def test_failure_kind_parser_validates_against_enum(self, error_reason: str, expected_kind: str) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.RUNNING, started_at=timezone.now())
        before = _counter_value("replay_vision_failure_kinds_total", kind=expected_kind, scanner_type="monitor")

        mark_observation_failed_activity(
            MarkObservationFailedInputs(
                observation_id=observation.id, error_reason=error_reason, scanner_type=ScannerType.MONITOR
            )
        )

        assert _counter_value("replay_vision_failure_kinds_total", kind=expected_kind, scanner_type="monitor") == (
            before + 1
        )

    @pytest.mark.parametrize(
        "observation_status, metric_status, log_event, run_activity",
        [
            (
                ObservationStatus.FAILED,
                "failed",
                "replay_vision.observation.failed",
                lambda obs_id: mark_observation_failed_activity(
                    MarkObservationFailedInputs(
                        observation_id=obs_id,
                        error_reason="internal_error:late retry",
                        scanner_type=ScannerType.MONITOR,
                    )
                ),
            ),
            (
                ObservationStatus.INELIGIBLE,
                "ineligible",
                "replay_vision.observation.ineligible",
                lambda obs_id: mark_observation_ineligible_activity(
                    MarkObservationIneligibleInputs(
                        observation_id=obs_id,
                        error_reason="too_short:late retry",
                        scanner_type=ScannerType.MONITOR,
                    )
                ),
            ),
            (
                ObservationStatus.SUCCEEDED,
                "succeeded",
                "replay_vision.observation.succeeded",
                lambda obs_id: mark_observation_succeeded(
                    MarkObservationSucceededInputs(
                        observation_id=obs_id,
                        scanner_result=ScannerResult(
                            model_output=MonitorOutput(verdict="yes", reasoning="late", confidence=0.8)
                        ),
                        scanner_type=ScannerType.MONITOR,
                    )
                ),
            ),
        ],
        ids=["failed", "ineligible", "succeeded"],
    )
    def test_no_counter_or_log_when_update_affects_zero_rows(
        self,
        observation_status: ObservationStatus,
        metric_status: str,
        log_event: str,
        run_activity,
    ) -> None:
        # Idempotent retry against an already-terminal row must not double-count or re-log.
        scanner = make_scanner()
        observation = _make_observation(
            scanner, status=observation_status, completed_at=timezone.now(), error_reason="original"
        )
        before_obs = _counter_value("replay_vision_observations_total", status=metric_status, scanner_type="monitor")

        with capture_logs() as logs:
            run_activity(observation.id)

        assert (
            _counter_value("replay_vision_observations_total", status=metric_status, scanner_type="monitor")
            == before_obs
        )
        assert [r for r in logs if r.get("event") == log_event] == []

    def test_activity_duration_histogram_records_failure_observation(self) -> None:
        scanner = make_scanner()
        observation = _make_observation(scanner, status=ObservationStatus.PENDING)
        labels = {"activity": "mark_observation_failed_activity", "status": "failed"}
        before = _counter_value("replay_vision_activity_duration_seconds_count", **labels)

        with patch(
            "products.replay_vision.backend.temporal.activities.observation_state.ReplayObservation.objects",
            new_callable=MagicMock,
        ) as mock_objects:
            mock_objects.filter.return_value.update.side_effect = RuntimeError("db blew up")
            with pytest.raises(RuntimeError):
                mark_observation_failed_activity(
                    MarkObservationFailedInputs(
                        observation_id=observation.id,
                        scanner_type=ScannerType.MONITOR,
                        error_reason="internal_error:boom",
                    )
                )

        assert _counter_value("replay_vision_activity_duration_seconds_count", **labels) == before + 1
