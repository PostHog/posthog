"""The observe, bulk observe and inline scan actions of the scanner viewset."""

from typing import Any, cast

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import ProductIntentContext

from posthog.event_usage import report_user_action
from posthog.exceptions import QuotaLimitExceeded
from posthog.models.user import User

from products.authorization.backend.facade.enums import Action, ResourceType
from products.replay_vision.backend.api.errors import ReplayVisionErrorSerializer
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.metrics import record_scanner_limit_reached
from products.replay_vision.backend.models.replay_observation import ObservationTrigger, ReplayObservation
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.scan_outcomes import ScanOutcome, scan_outcome_counts
from products.replay_vision.backend.scan_trigger import (
    WorkflowStartOutcome,
    check_observation_quota,
    check_scanner_quota,
    check_team_in_flight_capacity,
    start_apply_scanner_workflow,
)
from products.replay_vision.backend.scanning import run_inline_scan, scan_existing_scanner

from . import action_schemas, lifecycle, viewset_base


class ScanActionsMixin(viewset_base.ScannerViewSetBase):
    """On-demand scan actions of the scanners viewset."""

    @extend_schema(
        request=action_schemas.ObserveRequestSerializer,
        responses={
            200: action_schemas.ObserveAlreadyScannedSerializer,
            202: action_schemas.ObserveResponseSerializer,
            503: OpenApiResponse(
                response=ReplayVisionErrorSerializer, description="The observation workflow couldn't be started."
            ),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="observe",
        required_scopes=["replay_scanner:write", "session_recording:read"],
    )
    def observe(self, request: Request, **kwargs: Any) -> Response:
        """Apply this scanner to one specific session, on demand. Returns 202 with the workflow handle."""
        scanner = self.get_object()
        user = cast(User, request.user)
        # Observation output exposes recording contents, so observe requires session_recording read.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Triggering an on-demand observation requires session_recording read access.")
        # Every scan entrypoint gates this: create_observation fails closed on consent once the workflow
        # is already running, so without the check the caller gets a 202 for a scan that never happens.
        if not self.team.organization.is_ai_data_processing_approved:
            raise ValidationError(
                "Your organization needs to allow AI analysis before you can run a Replay Vision scan."
            )

        try:
            org_state = check_observation_quota(self.team.organization_id, observation_credits_for_model(scanner.model))
        except QuotaLimitExceeded:
            self._report_quota_exhausted(scanner, "on_demand")
            raise
        # Deliberately outside the analytics wrapper above: that event means "the org ran out of
        # credits", and firing it for a self-imposed per-scanner cap would corrupt that metric.
        check_scanner_quota(scanner, org_state)
        check_team_in_flight_capacity(self.team.id)

        body = action_schemas.ObserveRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        session_id: str = body.validated_data["session_id"]

        workflow_id, outcome = start_apply_scanner_workflow(
            scanner, session_id, triggered_by_user_id=user.id, trigger=ObservationTrigger.ON_DEMAND
        )
        if outcome is WorkflowStartOutcome.ALREADY_SCANNED:
            existing = ReplayObservation.objects.filter(scanner_id=scanner.id, session_id=session_id).only("id").first()
            if existing is not None:
                # 200, not 202: nothing was accepted for processing, so hand back what already exists.
                return Response(
                    action_schemas.ObserveAlreadyScannedSerializer({"observation_id": existing.id}).data,
                    status=status.HTTP_200_OK,
                )
            # A concurrent retry deleted the row between the check and here, so there is neither a
            # started workflow nor a result to return. Falls through to the same retryable 503.
            outcome = WorkflowStartOutcome.FAILED
        if outcome is WorkflowStartOutcome.CAPPED:
            # The pre-check above passed on a snapshot; the atomic claim is the authoritative gate.
            raise Throttled(detail="This team is at its in-flight observation limit. Try again in a few minutes.")
        if outcome is WorkflowStartOutcome.FAILED:
            return Response(
                # `detail` (not `error`) so ApiError carries the message into the frontend toast.
                ReplayVisionErrorSerializer({"detail": "Failed to start the observation. Try again in a moment."}).data,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        report_user_action(
            user,
            "replay_vision_scan_requested_on_demand",
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "model": scanner.model,
            },
            team=self.team,
            request=request,
        )
        lifecycle._register_replay_vision_intent(
            request,
            self.team,
            ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED,
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "scan_shape": "single",
            },
        )
        return Response(
            action_schemas.ObserveResponseSerializer({"workflow_id": workflow_id}).data,
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        request=action_schemas.BulkObserveRequestSerializer,
        responses={202: action_schemas.BulkObserveResponseSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="bulk_observe",
        required_scopes=["replay_scanner:write", "session_recording:read"],
    )
    def bulk_observe(self, request: Request, **kwargs: Any) -> Response:
        """Apply this scanner to many sessions on demand. Starts as many as fit under the in-flight
        caps and monthly credit quota, reporting the rest as skipped rather than failing the batch."""
        scanner = self.get_object()
        # Observation output exposes recording contents, so this requires session_recording read.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Triggering on-demand observations requires session_recording read access.")
        # The scan sends recordings to an LLM, the same reason observe, inline_scan and retry gate on
        # this. Without it a batch was accepted and then silently scanned nothing, because
        # create_observation fails closed on consent once the workflow is already running.
        if not self.team.organization.is_ai_data_processing_approved:
            raise ValidationError(
                "Your organization needs to allow AI analysis before you can run a Replay Vision scan."
            )

        body = action_schemas.BulkObserveRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # Dedup preserving order — the same session twice in one batch would just be a wasted no-op.
        session_ids = list(dict.fromkeys(body.validated_data["session_ids"]))
        user = cast(User, request.user)

        started, results = scan_existing_scanner(scanner=scanner, session_ids=session_ids, user=user)
        if any(r.scan_outcome is ScanOutcome.SKIPPED_SCANNER_LIMIT for r in results):
            record_scanner_limit_reached("bulk")

        report_user_action(
            user,
            "replay_vision_bulk_scan_started",
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "requested": len(session_ids),
                "started": started,
                **scan_outcome_counts(results),
            },
            team=self.team,
            request=request,
        )
        # Once for the batch, not once per session: `register()` writes the row on every call and
        # `session_ids` can be in the hundreds. Registered even when everything was skipped, because
        # asking for a scan you didn't get the quota for is still intent.
        lifecycle._register_replay_vision_intent(
            request,
            self.team,
            ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED,
            {
                "scanner_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "scan_shape": "bulk",
                "requested": len(session_ids),
                "started": started,
            },
        )
        # Key off the outcomes, not skip_reason: skip_reason only names the limit that would bind
        # first, and a batch that never reached the cap must not report exhaustion.
        if any(result.scan_outcome is ScanOutcome.SKIPPED_QUOTA for result in results):
            self._report_quota_exhausted(scanner, "bulk")
        return Response(
            action_schemas.BulkObserveResponseSerializer({"started": started, "results": results}).data,
            status=status.HTTP_202_ACCEPTED,
        )

    @extend_schema(
        request=action_schemas.InlineScanRequestSerializer,
        responses={202: action_schemas.InlineScanResponseSerializer},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="inline_scan",
        required_scopes=["replay_scanner:write", "session_recording:read"],
    )
    def inline_scan(self, request: Request, **kwargs: Any) -> Response:
        """Scan named sessions against a prompt without saving a scanner first, for one-off questions.

        The config resolves to a scanner minted on first use, so asking the same question twice reuses
        the observations it already has, while a different question about the same session gets its own.

        With `scanner_type` set to `summarizer`, this is how you get PostHog's own AI summary for a
        recording ID. It resolves to the Summarize button's own scanner only when the prompt and
        `scanner_config` match what the button sends, since the config is what the key fingerprints.
        """
        # This action is `detail=False`, so the generic gate settles for editor access to any one
        # scanner and there is no object afterwards to narrow that against. An inline scan mints a
        # scanner and spends credits exactly as `create` does, so hold it to `create`'s bar.
        if not viewset_base.can_access_resource(self, ResourceType.REPLAY_SCANNER, Action.EDIT):
            raise PermissionDenied("Running an inline scan requires edit access to this project's scanners.")
        # Observation output exposes recording contents, so this requires session_recording read.
        if not viewset_base.can_access_resource(self, ResourceType.SESSION_RECORDING, Action.VIEW):
            raise PermissionDenied("Running an inline scan requires session_recording read access.")
        # The scan sends recordings to an LLM, the same reason saving a scanner gates on this.
        if not self.team.organization.is_ai_data_processing_approved:
            raise ValidationError(
                "Your organization needs to allow AI analysis before you can run a Replay Vision scan."
            )

        body = action_schemas.InlineScanRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # Dedup preserving order — the same session twice in one batch would just be a wasted no-op.
        session_ids = list(dict.fromkeys(body.validated_data["session_ids"]))
        user = cast(User, request.user)
        scanner_type = ScannerType(body.validated_data["scanner_type"])
        scanner_config = body.validated_data["scanner_config"]
        model = body.validated_data["model"]

        scan = run_inline_scan(
            team=self.team,
            user=user,
            session_ids=session_ids,
            scanner_type=scanner_type,
            scanner_config=scanner_config,
            model=model,
        )
        if scan.scanner is None:
            # Nothing started and nothing already existed, so there is no id to read results through.
            # The request still happened, and reporting it only when something started would drop the
            # fully-refused batches from the request count and bias every rate built on it.
            report_user_action(
                user,
                "replay_vision_inline_scan_requested",
                {
                    "scan_id": None,
                    "scanner_type": scanner_type,
                    "model": model,
                    "requested": len(session_ids),
                    "started": 0,
                    **scan_outcome_counts(scan.results),
                },
                team=self.team,
                request=request,
            )
            # Key off the outcomes: the in-flight cap can bind here too, and that is not exhaustion.
            if any(result.scan_outcome is ScanOutcome.SKIPPED_QUOTA for result in scan.results):
                self._report_quota_exhausted(None, "inline")
            return Response(
                action_schemas.InlineScanResponseSerializer(
                    {"scan_id": None, "started": 0, "results": scan.results}
                ).data,
                status=status.HTTP_202_ACCEPTED,
            )
        scanner, started, results = scan.scanner, scan.started, scan.results

        report_user_action(
            user,
            "replay_vision_inline_scan_requested",
            {
                "scan_id": str(scanner.id),
                "scanner_type": scanner.scanner_type,
                "model": scanner.model,
                "requested": len(session_ids),
                "started": started,
                **scan_outcome_counts(results),
            },
            team=self.team,
            request=request,
        )
        if any(result.scan_outcome is ScanOutcome.SKIPPED_QUOTA for result in results):
            self._report_quota_exhausted(scanner, "inline")
        return Response(
            action_schemas.InlineScanResponseSerializer(
                {"scan_id": scanner.id, "started": started, "results": results}
            ).data,
            status=status.HTTP_202_ACCEPTED,
        )

    def _report_quota_exhausted(self, scanner: ReplayScanner | None, trigger: str) -> None:
        """A scan was blocked or capped by the org's monthly Replay vision credit limit.

        `scanner` is None when an inline scan was refused before it minted one.
        """
        report_user_action(
            cast(User, self.request.user),
            "replay_vision_quota_exhausted",
            {
                "scanner_id": str(scanner.id) if scanner is not None else None,
                "scanner_type": scanner.scanner_type if scanner is not None else None,
                "trigger": trigger,
            },
            team=self.team,
            request=self.request,
        )
