"""API for historical backfills: estimate, create, monitor, cancel, resume."""

import uuid
import datetime as dt
from datetime import datetime
from typing import Any, cast

from django.db import IntegrityError
from django.db.models import Count, Q, QuerySet
from django.utils import timezone

import structlog
from asgiref.sync import async_to_sync
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.permissions import is_scout_sandbox_request
from posthog.rate_limit import PersonalApiKeyOrUserRateThrottle

from products.replay_vision.backend.api.access import require_recording_access
from products.replay_vision.backend.api.cloud_only import ReplayVisionCloudOnly
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.consent import require_ai_consent
from products.replay_vision.backend.models.replay_observation import IN_FLIGHT_STATUSES, ObservationStatus
from products.replay_vision.backend.models.replay_scanner import SETTLE_INTERVAL, ReplayScanner
from products.replay_vision.backend.models.replay_scanner_backfill import (
    ACTIVE_BACKFILL_STATUSES,
    BackfillStatus,
    ReplayScannerBackfill,
)
from products.replay_vision.backend.queries.scanner_candidate_query import (
    BACKFILL_CANDIDATE_QUERY_TYPE,
    BACKFILL_COUNT_QUERY_TYPE,
    WindowedCandidateQuery,
)
from products.replay_vision.backend.queries.variant_sampling import variant_sampling_plan_for_scope
from products.replay_vision.backend.quota import quota_state
from products.replay_vision.backend.scanner_access import can_read_targeted_experiment
from products.replay_vision.backend.scope.load import experiment_id_of, scope_for
from products.replay_vision.backend.scout_writes import refuse_scout_scanner_scan
from products.replay_vision.backend.temporal.snapshots import BackfillScannerSnapshot

logger = structlog.get_logger(__name__)

# The enumeration runs inside the request; a pathological filter must fail the request, not hang it.
ENUMERATION_MAX_EXECUTION_SECONDS = 30

# Beyond a year a backfill is asking for recordings almost every team has already aged out, while the
# enumeration pays for the whole partition range. Bounds the per-request ClickHouse cost.
MAX_BACKFILL_WINDOW_DAYS = 365


def _experiment_end_date(scanner: ReplayScanner) -> datetime | None:
    """When an experiment scanner's experiment ended, or None while it runs or for other types.

    Ending an experiment leaves its flag on, so exposed users keep producing sessions that would
    still match. A backfill covers the experiment's own run, and stopping at the end is what keeps
    it from paying for that afterlife.
    """
    # Judged on the scope, so a backfill of a scanner narrowed only by the `scope` column stops at
    # the experiment's end too, rather than paying for the afterlife this docstring describes.
    experiment_id = experiment_id_of(scanner)
    if experiment_id is None:
        return None
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import experiment_status  # noqa: PLC0415

    status = experiment_status(scanner.team, experiment_id=experiment_id)
    return status.end_date if status is not None else None


class BackfillEnumerationThrottle(PersonalApiKeyOrUserRateThrottle):
    """Covers session-authenticated callers, which the global burst/sustained throttles skip.

    `estimate` and `create` each run a synchronous ClickHouse enumeration, so an ordinary UI session
    could otherwise saturate the Replay Vision query pool by resubmitting wide windows.
    """

    scope = "replay_vision_backfill_enumeration"
    rate = "20/minute"


class BackfillWindowSerializer(serializers.Serializer):
    window_start = serializers.DateTimeField(help_text="Inclusive lower bound of the historical window to scan.")
    window_end = serializers.DateTimeField(
        help_text=(
            "Exclusive upper bound of the window; clamped server-side to now, and for an experiment scanner to "
            "the experiment's end date."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["window_start"] >= attrs["window_end"]:
            raise ValidationError("window_start must be before window_end.")
        if attrs["window_end"] - attrs["window_start"] > dt.timedelta(days=MAX_BACKFILL_WINDOW_DAYS):
            raise ValidationError(
                f"Backfill windows are limited to {MAX_BACKFILL_WINDOW_DAYS} days. Pick a shorter range."
            )
        return attrs


class BackfillCreateSerializer(BackfillWindowSerializer):
    max_total_credits = serializers.IntegerField(
        min_value=0,
        help_text="The most this backfill may cost, in credits (1 credit = $0.01): pass the `total_credits` from "
        "the estimate the person agreed to. The create is rejected if the window now costs more.",
    )


class BackfillEstimateResponseSerializer(serializers.Serializer):
    total_sessions = serializers.IntegerField(
        help_text="Upper bound on the sessions the backfill would scan, after sampling and quality "
        "filters and excluding sessions this scanner already reported an observation for."
    )
    total_credits = serializers.IntegerField(
        help_text="Cost ceiling in credits (1 credit = $0.01): total_sessions x credits_per_observation. "
        "Actual spend lands under it: sessions already tried, expired recordings, and failures are not billed."
    )
    credits_per_observation = serializers.IntegerField(
        help_text="Per-observation credit price at the scanner's current model."
    )
    credits_remaining = serializers.IntegerField(
        allow_null=True, help_text="Credits left in the org's monthly quota; null when the org is uncapped."
    )
    window_start = serializers.DateTimeField(help_text="The window lower bound the estimate covered.")
    window_end = serializers.DateTimeField(
        help_text=(
            "The window upper bound after clamping to now and, for an experiment scanner, to the experiment's end date."
        ),
    )


class ReplayScannerBackfillSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True, allow_null=True)
    succeeded_count = serializers.IntegerField(
        read_only=True, help_text="Observations from this backfill that succeeded."
    )
    failed_count = serializers.IntegerField(read_only=True, help_text="Observations from this backfill that failed.")
    ineligible_count = serializers.IntegerField(
        read_only=True, help_text="Sessions that turned out ineligible (too short, expired recording, ...)."
    )
    in_flight_count = serializers.IntegerField(
        read_only=True, help_text="Observations from this backfill still pending or running."
    )

    class Meta:
        model = ReplayScannerBackfill
        fields = [
            "id",
            "status",
            "window_start",
            "window_end",
            "total_count",
            "dispatched_count",
            "skipped_count",
            "credits_per_observation",
            "succeeded_count",
            "failed_count",
            "ineligible_count",
            "in_flight_count",
            "created_by",
            "created_at",
            "finished_at",
        ]
        read_only_fields = fields


class ReplayScannerBackfillViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Historical backfills of a scanner over a closed time window (nested under a scanner)."""

    scope_object = "replay_scanner"
    permission_classes = [ReplayVisionCloudOnly]
    scope_object_read_actions = ["list", "retrieve"]
    scope_object_write_actions = ["create", "estimate", "cancel", "resume"]
    serializer_class = ReplayScannerBackfillSerializer
    # `objects` is fail-closed; `safely_get_queryset` re-scopes to the request team and scanner.
    queryset = ReplayScannerBackfill.objects.unscoped()
    # Rows save under the project's main environment, so the URL environment is matched against the scanner's team.
    filter_rewrite_rules = {"team_id": "scanner__team_id"}

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if self.action in {"create", "resume"}:
            refuse_scout_scanner_scan(is_scout_sandbox_request(request))

    def get_throttles(self) -> list[Any]:
        # Append, never replace: returning only this throttle would drop the global burst and
        # sustained limits from the two actions that run the heaviest query.
        if self.action in ("estimate", "create"):
            return [*super().get_throttles(), BackfillEnumerationThrottle()]
        return super().get_throttles()

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        # Same authorization as /observe/: a backfill dispatches scans, which exposes recording contents.
        if self.action in self.scope_object_write_actions:
            return ["replay_scanner:write", "session_recording:read"]
        return ["replay_scanner:read", "session_recording:read"]

    def _scanner_for_url(self) -> ReplayScanner:
        cached = getattr(self, "_scanner_for_url_cache", None)
        if cached is not None:
            return cached
        try:
            scanner_id = uuid.UUID(self.kwargs["parent_lookup_scanner_id"])
        except (KeyError, ValueError):
            raise NotFound()
        # `objects` is configured-only: an inline scan is a throwaway keyed to one question, so it has
        # no schedule to backfill and must not be addressable here (unlike the observation read paths,
        # which opt into `all_origins` to show inline results).
        scanner = ReplayScanner.objects.filter(team_id=self.team_id, pk=scanner_id).first()
        if scanner is None:
            raise NotFound()
        # Backfills expose and dispatch recording-derived scans, so they inherit the scanner's RBAC
        # and also require session_recording read (mirrors scanner_for_recording_derived_read).
        self.check_object_permissions(self.request, scanner)
        require_recording_access(self, "Running a Replay Vision backfill")
        # Before any window handling: the window clamp reads the experiment's end date, so a denied
        # caller who reached it could binary-search that date from which error comes back.
        # Not-found, not 403, matching the observations endpoint.
        if not can_read_targeted_experiment(self.user_access_control, self.team_id, scanner):
            raise NotFound()
        self._scanner_for_url_cache = scanner
        return scanner

    def safely_get_queryset(self, queryset: QuerySet[ReplayScannerBackfill]) -> QuerySet[ReplayScannerBackfill]:
        return (
            queryset.filter(team_id=resolve_effective_team_id(self.team_id), scanner=self._scanner_for_url())
            .select_related("created_by")
            .annotate(
                succeeded_count=Count("observations", filter=Q(observations__status=ObservationStatus.SUCCEEDED)),
                failed_count=Count("observations", filter=Q(observations__status=ObservationStatus.FAILED)),
                ineligible_count=Count("observations", filter=Q(observations__status=ObservationStatus.INELIGIBLE)),
                in_flight_count=Count("observations", filter=Q(observations__status__in=IN_FLIGHT_STATUSES)),
            )
            .order_by("-created_at", "id")
        )

    def _clamped_window(self, data: dict[str, Any]) -> tuple[datetime, datetime]:
        """The requested window, bounded above by the settle horizon the live sweep also waits for,
        and for an experiment scanner by the experiment's end (see `_experiment_end_date`).

        Not `now`: a session inside the settle window is still recording or still merging, so scanning it
        yields a truncated observation, and the unique (scanner, session) constraint makes that the only
        observation the session will ever get. The live sweep could never replace it once the recording
        finished. Clamping here rather than in the query keeps the quoted count and the walk in agreement,
        so nobody is quoted for sessions the walk will skip.

        Deliberately not clamped to the scanner's sweep watermark. Overlapping the live sweep is safe:
        both paths mint the same deterministic workflow id and the unique (scanner, session) constraint
        means a session can only ever produce one observation, so nothing is scanned or billed twice.
        Whether a backfill is worth running is decided by how many *unobserved* recordings it would
        find, which `_enumerate` answers directly.
        """
        window_end = min(data["window_end"], timezone.now() - SETTLE_INTERVAL)
        experiment_end = _experiment_end_date(self._scanner_for_url())
        if experiment_end is not None:
            window_end = min(window_end, experiment_end)
        window_start = data["window_start"]
        if window_start >= window_end:
            if experiment_end is not None and window_start >= experiment_end:
                raise ValidationError(
                    "This experiment ended before the start of the range. Pick a range from while it ran."
                )
            raise ValidationError("The end of the range must be in the past. Pick an earlier range.")
        return window_start, window_end

    def _enumerate(
        self,
        scanner: ReplayScanner,
        window_start: datetime,
        window_end: datetime,
        *,
        snapshot: BackfillScannerSnapshot,
        variant_sampling_rates: dict[str, float] | None,
        exclude_observed: bool = False,
    ) -> int:
        return WindowedCandidateQuery(
            team=self.team,
            query=scanner.targeted_recordings_query(),
            # The exposure filter runs as the requesting user, so previewing or launching a
            # backfill of an experiment scanner requires the same experiment access as viewing it.
            user=cast(Any, self.request.user),
            window_start=window_start,
            window_end=window_end,
            query_type=BACKFILL_CANDIDATE_QUERY_TYPE,
            sampling_rate=snapshot.sampling_rate,
            sampling_salt=str(scanner.id),
            scanner_id=str(scanner.id),
            exclude_observed_by_scanner=str(scanner.id) if exclude_observed else None,
            max_execution_time_seconds=ENUMERATION_MAX_EXECUTION_SECONDS,
            variant_sampling_rates=variant_sampling_rates,
        ).count(query_type=BACKFILL_COUNT_QUERY_TYPE)

    def _unobserved_count(self, scanner: ReplayScanner, window_start: datetime, window_end: datetime) -> int:
        """Upper bound on what a backfill over this window would scan, rejecting when it is zero.

        An upper bound rather than exact: the exclusion reads `$recording_observed`, which only exists
        for observations that succeeded and managed to publish, so sessions already tried and found
        ineligible or failed still count here. They cannot produce a second observation, so the real
        spend lands under the quote.

        Distinguishes "nothing here matches the scanner" from "everything here is already done"; the
        second count only runs on the rejection path, so the happy path stays at one ClickHouse query.
        """
        snapshot = BackfillScannerSnapshot.from_scanner(scanner)
        # The same per-variant rates the tick samples with, or the quote counts a different set of sessions.
        # At full sampling every rate is 1, so the exposure count behind the plan would change nothing.
        variant_plan = (
            variant_sampling_plan_for_scope(
                self.team,
                scope=scope_for(snapshot),
                scanner_config=snapshot.scanner_config,
                sampling_rate=snapshot.sampling_rate,
                user=cast(Any, self.request.user),
                scanner_id=str(scanner.id),
                max_execution_time_seconds=ENUMERATION_MAX_EXECUTION_SECONDS,
            )
            if snapshot.sampling_rate < 1
            else None
        )
        rates = variant_plan.rates if variant_plan is not None else None
        unobserved = self._enumerate(
            scanner, window_start, window_end, snapshot=snapshot, variant_sampling_rates=rates, exclude_observed=True
        )
        if unobserved > 0:
            return unobserved
        if self._enumerate(scanner, window_start, window_end, snapshot=snapshot, variant_sampling_rates=rates) > 0:
            raise ValidationError("All recordings in this range have already been scanned. Pick a different range.")
        # Naming sampling matters: a heavily sampled scanner finds nothing in a short range even
        # though its filters match plenty, and "filters" alone sends people to edit the wrong setting.
        if scanner.sampling_rate < 1:
            raise ValidationError(
                f"No recordings in this range match this scanner. It samples {scanner.sampling_rate:.1%} of "
                "sessions, so try a wider range."
            )
        raise ValidationError("No recordings in this range match this scanner's filters. Try a wider range.")

    @extend_schema(request=BackfillWindowSerializer, responses={200: BackfillEstimateResponseSerializer})
    @action(detail=False, methods=["post"], pagination_class=None)
    def estimate(self, request: Request, **kwargs: Any) -> Response:
        """Exactly enumerate what a backfill over the given window would dispatch and cost."""
        scanner = self._scanner_for_url()
        window = BackfillWindowSerializer(data=request.data)
        window.is_valid(raise_exception=True)
        window_start, window_end = self._clamped_window(window.validated_data)
        total = self._unobserved_count(scanner, window_start, window_end)
        price = observation_credits_for_model(scanner.model)
        quota = quota_state(self.team.organization_id)
        response = BackfillEstimateResponseSerializer(
            {
                "total_sessions": total,
                "total_credits": total * price,
                "credits_per_observation": price,
                "credits_remaining": quota.remaining,
                "window_start": window_start,
                "window_end": window_end,
            }
        )
        return Response(response.data)

    @extend_schema(request=BackfillCreateSerializer, responses={201: ReplayScannerBackfillSerializer})
    def create(self, request: Request, **kwargs: Any) -> Response:
        """Create a backfill: freeze the scanner config, enumerate the exact candidate set, start the tick schedule.

        The enumeration reruns here rather than trusting the client-confirmed estimate: the count is
        billing-relevant, so the authoritative value is computed server-side at creation time. New
        settled sessions between estimate and confirm can nudge total_count slightly.
        """
        scanner = self._scanner_for_url()
        # Each tick skips dispatch without consent, so a backfill accepted here would sit running and scan nothing.
        require_ai_consent(self.team.id, "run a Replay Vision backfill")
        window = BackfillCreateSerializer(data=request.data)
        window.is_valid(raise_exception=True)
        window_start, window_end = self._clamped_window(window.validated_data)
        if ReplayScannerBackfill.objects.filter(scanner=scanner, status__in=ACTIVE_BACKFILL_STATUSES).exists():
            raise ValidationError("This scanner already has an active backfill.")

        snapshot = BackfillScannerSnapshot.from_scanner(scanner)
        total = self._unobserved_count(scanner, window_start, window_end)
        credits_per_observation = observation_credits_for_model(snapshot.model)
        max_total_credits = window.validated_data["max_total_credits"]
        cost = total * credits_per_observation
        if cost > max_total_credits:
            raise ValidationError(
                {
                    "max_total_credits": f"This backfill now costs up to {cost} credits, "
                    f"more than the {max_total_credits} agreed. Estimate it again."
                }
            )
        try:
            backfill = ReplayScannerBackfill.objects.create(
                scanner=scanner,
                team=self.team,
                window_start=window_start,
                window_end=window_end,
                scanner_snapshot=snapshot.model_dump(mode="json"),
                credits_per_observation=credits_per_observation,
                total_count=total,
                created_by=cast(Any, request.user),
            )
        except IntegrityError:
            # Concurrent create lost the one-active-per-scanner race.
            raise ValidationError("This scanner already has an active backfill.")

        # noqa below: keeps the temporalio client stack off the API module-load path.
        from products.replay_vision.backend.temporal.schedule import a_upsert_backfill_schedule  # noqa: PLC0415

        try:
            async_to_sync(a_upsert_backfill_schedule)(backfill.id, scanner.team_id, scanner.id)
        except Exception:
            # The reconciler recreates missing schedules for running backfills, so don't fail the request.
            logger.exception("replay_vision.backfill_schedule_create_failed", backfill_id=str(backfill.id))

        # A just-created backfill has no observations; skip the aggregate re-query.
        for count_attr in ("succeeded_count", "failed_count", "ineligible_count", "in_flight_count"):
            setattr(backfill, count_attr, 0)
        return Response(self.get_serializer(backfill).data, status=status.HTTP_201_CREATED)

    @extend_schema(responses={200: ReplayScannerBackfillSerializer})
    @action(detail=True, methods=["post"], pagination_class=None)
    def cancel(self, request: Request, **kwargs: Any) -> Response:
        """Stop an active backfill; already-dispatched observations finish, nothing new dispatches."""
        backfill = self.get_object()
        updated = ReplayScannerBackfill.objects.filter(pk=backfill.pk, status__in=ACTIVE_BACKFILL_STATUSES).update(
            status=BackfillStatus.CANCELLED, finished_at=timezone.now()
        )
        if updated:
            from products.replay_vision.backend.temporal.schedule import a_delete_backfill_schedule  # noqa: PLC0415

            try:
                async_to_sync(a_delete_backfill_schedule)(backfill.pk)
            except Exception:
                # The tick workflow and the reconciler both delete schedules of terminal rows.
                logger.exception("replay_vision.backfill_schedule_delete_failed", backfill_id=str(backfill.pk))
            backfill.status = BackfillStatus.CANCELLED
            backfill.finished_at = timezone.now()
        return Response(self.get_serializer(backfill).data)

    @extend_schema(responses={200: ReplayScannerBackfillSerializer})
    @action(detail=True, methods=["post"], pagination_class=None)
    def resume(self, request: Request, **kwargs: Any) -> Response:
        """Restart a backfill that paused when the monthly quota ran out."""
        backfill = self.get_object()
        require_ai_consent(self.team.id, "run a Replay Vision backfill")
        updated = ReplayScannerBackfill.objects.filter(pk=backfill.pk, status=BackfillStatus.PAUSED_QUOTA).update(
            status=BackfillStatus.RUNNING
        )
        if not updated:
            raise ValidationError("Only a backfill paused on quota can be resumed.")
        from products.replay_vision.backend.temporal.schedule import a_resume_backfill_schedule  # noqa: PLC0415

        try:
            async_to_sync(a_resume_backfill_schedule)(backfill.pk, self._scanner_for_url().team_id, backfill.scanner_id)
        except Exception:
            # A RUNNING row with a paused schedule would never tick again and nothing repairs it,
            # so roll the status back and surface the failure for a retry.
            logger.exception("replay_vision.backfill_schedule_resume_failed", backfill_id=str(backfill.pk))
            ReplayScannerBackfill.objects.filter(pk=backfill.pk, status=BackfillStatus.RUNNING).update(
                status=BackfillStatus.PAUSED_QUOTA
            )
            raise APIException("Couldn't resume the backfill. Try again.")
        backfill.status = BackfillStatus.RUNNING
        return Response(self.get_serializer(backfill).data)
