import uuid
import asyncio
from datetime import datetime, timedelta
from typing import Any, Protocol, cast

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.db.models import QuerySet
from django.utils import timezone

import structlog
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.property import property_to_expr

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_action
from posthog.models.team import Team
from posthog.models.user import User
from posthog.permissions import AccessControlPermission, APIScopePermission, TeamMemberAccessPermission
from posthog.rate_limit import (
    AIObservabilityBackfillCreateSustainedThrottle,
    AIObservabilityBackfillCreateThrottle,
    AIObservabilityBackfillEstimateSustainedThrottle,
    AIObservabilityBackfillEstimateThrottle,
)
from posthog.temporal.ai_observability.evaluation_backfill import (
    BACKFILL_WORKFLOW_NAME,
    EvaluationBackfillInputs,
    backfill_workflow_id,
    cancel_backfill,
    interrupt_backfill,
    report_backfill_finished,
    settle_horizon,
)
from posthog.temporal.common.client import async_connect

from products.access_control.backend.property_access_control import get_restricted_properties_for_team
from products.ai_observability.backend.api.evaluations import EvaluationConditionSerializer
from products.ai_observability.backend.backfill_candidates import BackfillScope, count_backfill_candidates
from products.ai_observability.backend.logic.ai_events_retention import ai_events_retention_days
from products.ai_observability.backend.logic.evaluations.settle import INGESTION_LAG_MARGIN_SECONDS
from products.ai_observability.backend.models.evaluation_backfill import ACTIVE_BACKFILL_STATUSES, EvaluationBackfill
from products.ai_observability.backend.models.evaluations import Evaluation, EvaluationTarget

logger = structlog.get_logger(__name__)


WRITE_ACTIONS = ["create", "cancel"]

# The walk pages newest-first, so the oldest units are stamped last, hours or days after the
# window was clamped. Without headroom their verdicts age past the team's drop threshold while
# the backfill is still running, and ingestion throws them away.
BACKFILL_RETENTION_MARGIN = timedelta(days=1)

# A row this young may belong to a create that has not reached `start_workflow` yet, so Temporal
# answers NOT_FOUND for a backfill that is about to be valid. Probing it would let a concurrent
# create cancel a live run and start a second walk over the same units.
BACKFILL_START_GRACE = timedelta(minutes=2)

# The tab polls the list every ten seconds while a backfill runs, and a session-authenticated
# request passes the default throttles, so probing on every request would let one open tab, or one
# caller in a loop, set the rate of a synchronous Temporal call. A live answer stays good for a
# tick, and the release of a dead row waits at most this long. An answer Temporal could not give
# is held for the same tick, because that probe is the expensive one: it opens a connection with
# no timeout, and the list still answers 200, so nothing upstream slows the polling down.
BACKFILL_ALIVE_CACHE_SECONDS = 60

# Candidates come from `events`, but each generation is read back from `ai_events`, which a
# separate pipeline fills later, and a small share of generations take longer than the shared
# ingestion margin to land there.
BACKFILL_AI_EVENTS_LAG = timedelta(seconds=30)


@frozen
class BackfillWindow:
    """The span a backfill covers once every bound has been applied."""

    start: datetime
    end: datetime


def _duration_label(duration: timedelta) -> str:
    minutes = duration.total_seconds() / 60
    if minutes < 60:
        value, unit = minutes, "minute"
    elif minutes < 24 * 60:
        value, unit = minutes / 60, "hour"
    else:
        value, unit = minutes / (24 * 60), "day"
    rounded = round(value, 1)
    shown = str(int(rounded)) if rounded == int(rounded) else str(rounded)
    label = f"{shown} {unit}" if shown == "1" else f"{shown} {unit}s"
    # "about" whenever the duration is not a whole number of its unit, so the message never
    # reads as an exact figure the project does not actually use.
    return label if value == int(value) else f"about {label}"


def clamp_backfill_window(
    team: Team, target: str, target_config: dict[str, Any], window_start: datetime, window_end: datetime
) -> BackfillWindow:
    """The requested window, bounded to the span whose verdicts can be read back."""
    now = timezone.now()
    # A generation that has not reached `ai_events` yet fails its run, so the window stops short
    # of the newest events.
    window_end = min(window_end, now - BACKFILL_AI_EVENTS_LAG)
    settle_hold = settle_horizon(target, target_config)
    if settle_hold:
        # A trace or session is graded over `settle_hold` from its first event, so a unit any
        # younger is still filling up. Grading it now would freeze a partial verdict, and the
        # shared workflow id would then keep the live path from ever grading it properly.
        window_end = min(window_end, now - settle_hold)
        if window_start >= window_end:
            raise ValidationError(
                f"This evaluation grades a {target} over "
                f"{_duration_label(settle_hold - timedelta(seconds=INGESTION_LAG_MARGIN_SECONDS))}, so a "
                "backfill has to end before that. Try a range that ends earlier."
            )
    # ai_events expires at toDate(timestamp) + retention_days, so exclude the whole expired day.
    retention_days = ai_events_retention_days(team.pk)
    retention_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=retention_days - 1)
    window_start = max(window_start, retention_start)
    if window_start >= window_end:
        raise ValidationError(f"The range must end in the past and start within the last {retention_days} days.")
    # A backfilled verdict is stamped at its unit's own timestamp, so ingestion applies the
    # team's drop threshold to it like any other late event. Reaching further back would run
    # the evaluations, pay for them, and have every verdict dropped before it lands.
    drop_events_older_than: timedelta | None = team.drop_events_older_than
    if drop_events_older_than:
        # The label rounds to the nearest hour, so anything shorter would render as "0 hours".
        # A reach that short is not worth backfilling either way.
        reach = drop_events_older_than - BACKFILL_RETENTION_MARGIN
        if reach < timedelta(hours=1):
            raise ValidationError(
                "Backfills are not available for this project because it drops events older than "
                f"{_duration_label(drop_events_older_than)}."
            )
        window_start = max(window_start, now - reach)
        if window_start >= window_end:
            raise ValidationError(
                f"Backfills on this project can only reach back {_duration_label(reach)}, "
                "because older events are dropped. Try a more recent range."
            )
    return BackfillWindow(start=window_start, end=window_end)


# Requests wait for these calls, so a stalled Temporal must not hold the web worker.
TEMPORAL_REQUEST_TIMEOUT = timedelta(seconds=5)


def connect_with_deadline() -> Client:
    return asyncio.run(asyncio.wait_for(async_connect(), TEMPORAL_REQUEST_TIMEOUT.total_seconds()))


def start_backfill(
    *,
    team: Team,
    evaluation: Evaluation,
    window: BackfillWindow,
    conditions: list[dict[str, Any]],
    rerun_existing: bool,
    total_count: int,
    user: User,
    max_units: int | None = None,
) -> EvaluationBackfill:
    """Create the backfill row and start its walk. Raises a ValidationError when one already runs."""
    try:
        backfill = EvaluationBackfill.objects.for_team(team.pk).create(
            evaluation=evaluation,
            team=team,
            window_start=window.start,
            window_end=window.end,
            target=evaluation.target,
            conditions=conditions,
            rerun_existing=rerun_existing,
            total_count=total_count,
            max_units=max_units,
            created_by=user,
        )
    except IntegrityError:
        # Concurrent create lost the one-active-per-evaluation race.
        raise ValidationError("This evaluation already has a running backfill.")

    try:
        client = connect_with_deadline()
    except Exception:
        # Connecting failed, so no start request reached Temporal and no workflow can exist for
        # this row. Removing it lets the user retry at once.
        EvaluationBackfill.objects.for_team(team.pk).filter(pk=backfill.pk).delete()
        logger.exception("llma.evaluation_backfill_connect_failed", backfill_id=str(backfill.pk))
        raise APIException("Couldn't start the backfill. Try again.")

    try:
        asyncio.run(
            client.start_workflow(
                BACKFILL_WORKFLOW_NAME,
                EvaluationBackfillInputs(backfill_id=str(backfill.id), team_id=team.pk),
                id=backfill_workflow_id(str(backfill.id)),
                task_queue=settings.LLMA_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                rpc_timeout=TEMPORAL_REQUEST_TIMEOUT,
            )
        )
    except Exception:
        # The call can fail after Temporal accepted the start, and the row is what controls the
        # walk: the first tick ends the run when the row is not active, and cancel needs it to
        # exist. Deleting it on an unknown outcome would leave a walk that dispatches judge runs
        # against the team's own provider key with nothing recording them and no way to stop
        # them. The row therefore stays, and `_workflow_is_alive` releases it on the next read
        # once the start grace has passed and Temporal answers NOT_FOUND for the workflow.
        logger.exception("llma.evaluation_backfill_start_failed", backfill_id=str(backfill.pk))
        raise APIException("Couldn't confirm the backfill started. Check the list before starting another one.")
    return backfill


class _BackfillPermissionView(Protocol):
    action: str
    team_id: int
    kwargs: dict[str, str]


class EvaluationBackfillAccessControlPermission(AccessControlPermission):
    """Authorize writes against the parent evaluation, not the `evaluation` resource as a whole.

    The generic resource check runs before the viewset can look at the parent, so a user who was
    granted editor on this one evaluation but is a viewer on the resource would be refused before
    the object-level grant is ever read. Same shape as `EvaluationReportAccessControlPermission`.
    """

    def has_permission(self, request: Request, view: APIView) -> bool:
        backfill_view = cast(_BackfillPermissionView, view)
        if backfill_view.action not in WRITE_ACTIONS:
            return super().has_permission(request, view)

        # The parent check runs for every credential, scoped tokens included. `APIScopePermission`
        # already enforced the token's scopes and `TeamMemberAccessPermission` its project
        # membership, so gating this on session auth only refused a personal API key held by a
        # user whom the resource check rejects but the object-level grant allows.
        try:
            evaluation_id = uuid.UUID(str(backfill_view.kwargs.get("parent_lookup_evaluation_id")))
        except (TypeError, ValueError):
            return False
        evaluation = Evaluation.objects.filter(team_id=backfill_view.team_id, id=evaluation_id).first()
        return evaluation is not None and self.has_object_permission(request, view, evaluation)

    def has_object_permission(self, request: Request, view: APIView, obj: object) -> bool:
        if not isinstance(obj, EvaluationBackfill | Evaluation):
            return False
        evaluation = obj.evaluation if isinstance(obj, EvaluationBackfill) else obj
        return super().has_object_permission(request, view, evaluation)


class EvaluationBackfillRequestSerializer(serializers.Serializer):
    window_start = serializers.DateTimeField(help_text="Inclusive start of the window, by unit timestamp.")
    window_end = serializers.DateTimeField(
        help_text="Exclusive end of the window. Values in the future are clamped to now."
    )
    conditions = EvaluationConditionSerializer(
        many=True,
        required=False,
        help_text="Condition sets to match. Defaults to the evaluation's own condition sets.",
    )
    rerun_existing = serializers.BooleanField(
        default=False,
        help_text="Evaluate units again even when this evaluation already has a result for them.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # No span check here: the clamp bounds the window to the retention period, so a caller who
        # asks for a wider range gets it narrowed instead of rejected.
        if attrs["window_start"] >= attrs["window_end"]:
            raise ValidationError("The start of the range must be before the end.")
        return attrs


class EvaluationBackfillEstimateSerializer(serializers.Serializer):
    total_units = serializers.IntegerField(help_text="Units that would be evaluated.")
    already_evaluated_units = serializers.IntegerField(
        help_text=(
            "Units in the range this evaluation has already judged. They are excluded from "
            "total_units unless rerun_existing is set."
        )
    )
    unit_ids_missing = serializers.BooleanField(
        help_text=(
            "True when the window has generations but none carries the id a session evaluation groups by, "
            "$ai_session_id, so total_units is 0 because there are no sessions to evaluate. "
            "Always false for generation and trace evaluations."
        )
    )
    unit = serializers.ChoiceField(
        choices=EvaluationTarget.choices,
        help_text="What one unit is: a generation, a trace, or a session.",
    )
    window_start = serializers.DateTimeField(help_text="Window start after clamping.")
    window_end = serializers.DateTimeField(help_text="Window end after clamping.")


class EvaluationBackfillConditionSerializer(serializers.Serializer):
    """One condition set as it was frozen onto the backfill: no id, no compiled bytecode."""

    properties = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
        help_text="Property filters (event or person) that scope which units match this condition set.",
    )
    rollout_percentage = serializers.FloatField(
        required=False,
        default=100,
        help_text="Percentage (0-100) of matching units sampled for this condition set.",
    )


class EvaluationBackfillSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True, allow_null=True, help_text="User who started the backfill.")
    target = serializers.ChoiceField(
        choices=EvaluationTarget.choices,
        read_only=True,
        help_text="What one unit is, frozen at creation: a generation, a trace, or a session.",
    )
    conditions = EvaluationBackfillConditionSerializer(
        many=True,
        read_only=True,
        help_text="Condition sets frozen at creation, so an edit to the evaluation does not change this run.",
    )

    class Meta:
        model = EvaluationBackfill
        fields = [
            "id",
            "status",
            "status_reason",
            "target",
            "window_start",
            "window_end",
            "conditions",
            "rerun_existing",
            "max_units",
            "total_count",
            "dispatched_count",
            "completed_count",
            "evaluation_skipped_count",
            "skipped_count",
            "failed_count",
            "remaining_count",
            "created_by",
            "created_at",
            "finished_at",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "id": {"help_text": "Backfill identifier."},
            "status": {"help_text": "Running, completed, interrupted by an error, or cancelled by a user."},
            "status_reason": {"help_text": "Reason an interrupted backfill stopped; empty otherwise."},
            "window_start": {"help_text": "Inclusive start of the window, by unit timestamp."},
            "window_end": {"help_text": "Exclusive end of the window."},
            "rerun_existing": {"help_text": "Whether units with an existing result are evaluated again."},
            "max_units": {
                "help_text": "Most units this backfill evaluates, for a capped preview such as an accepted eval suggestion. Null means no cap."
            },
            "total_count": {
                "help_text": "Units matched at creation. Units that land in the window later can take dispatched_count and skipped_count past it."
            },
            "dispatched_count": {"help_text": "Units the backfill has started an evaluation for so far."},
            "skipped_count": {"help_text": "Units the live path had already covered, so nothing was dispatched."},
            "failed_count": {
                "help_text": "Units whose evaluation failed to start or finish. Legacy runs only counted start failures."
            },
            "remaining_count": {
                "help_text": (
                    "Units left to retry after completion. Legacy runs estimated this before evaluations finished."
                )
            },
            "created_at": {"help_text": "When the backfill was created."},
            "finished_at": {"help_text": "When the backfill reached a terminal status; null while it runs."},
        }


class EvaluationBackfillViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Historical runs of one evaluation over a closed time window (nested under an evaluation)."""

    scope_object = "evaluation"
    scope_object_read_actions = ["list", "retrieve", "estimate"]
    scope_object_write_actions = WRITE_ACTIONS
    serializer_class = EvaluationBackfillSerializer
    # `objects` is fail-closed; `safely_get_queryset` re-scopes to the request team and evaluation.
    queryset = EvaluationBackfill.objects.unscoped()
    _evaluation_for_url_cache: Evaluation | None = None

    def dangerously_get_permissions(self) -> list[BasePermission]:
        return [
            IsAuthenticated(),
            APIScopePermission(),
            EvaluationBackfillAccessControlPermission(),
            TeamMemberAccessPermission(),
        ]

    def get_throttles(self) -> list[BaseThrottle]:
        # Append, never replace: returning only these throttles would drop the global burst and
        # sustained limits from the two actions that run a ClickHouse count.
        if self.action == "estimate":
            return [
                *super().get_throttles(),
                AIObservabilityBackfillEstimateThrottle(),
                AIObservabilityBackfillEstimateSustainedThrottle(),
            ]
        if self.action == "create":
            return [
                *super().get_throttles(),
                AIObservabilityBackfillCreateThrottle(),
                AIObservabilityBackfillCreateSustainedThrottle(),
            ]
        return super().get_throttles()

    def _evaluation_for_url(self) -> Evaluation:
        if self._evaluation_for_url_cache is not None:
            return self._evaluation_for_url_cache
        try:
            evaluation_id = uuid.UUID(self.kwargs["parent_lookup_evaluation_id"])
        except (KeyError, ValueError):
            raise NotFound()
        evaluation = Evaluation.objects.filter(team_id=self.team_id, pk=evaluation_id, deleted=False).first()
        if evaluation is None:
            raise NotFound()
        self.check_object_permissions(self.request, evaluation)
        self._evaluation_for_url_cache = evaluation
        return evaluation

    def safely_get_queryset(self, queryset: QuerySet[EvaluationBackfill]) -> QuerySet[EvaluationBackfill]:
        return (
            queryset.filter(team_id=self.team_id, evaluation=self._evaluation_for_url())
            .select_related("created_by")
            .order_by("-created_at", "id")
        )

    def _validated_request(self, request: Request) -> dict[str, Any]:
        serializer = EvaluationBackfillRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return cast(dict[str, Any], serializer.validated_data)

    def _clamped_window(self, evaluation: Evaluation, data: dict[str, Any]) -> BackfillWindow:
        return clamp_backfill_window(
            self.team, evaluation.target, evaluation.target_config, data["window_start"], data["window_end"]
        )

    def _require_enabled(self, evaluation: Evaluation) -> None:
        # The workflow cancels a backfill whose evaluation is disabled, so starting one here would
        # burn a ClickHouse count and a workflow for a run that stops on its first tick.
        if not evaluation.enabled:
            raise ValidationError("Enable the evaluation before backfilling it.")

    def _conditions(self, evaluation: Evaluation, data: dict[str, Any]) -> list[dict[str, Any]]:
        """The condition sets to freeze, reduced to what the walk reads.

        An empty list is refused rather than passed on: the candidate query treats no conditions
        as no filter and would match every generation in the window, while the live scheduler
        evaluates nothing at all for an evaluation with no condition sets.
        """
        submitted = data.get("conditions")
        source = submitted if submitted is not None else (evaluation.conditions or [])
        if not source:
            raise ValidationError("Add at least one condition set to this backfill.")
        conditions = [
            {
                "properties": condition.get("properties", []),
                "rollout_percentage": condition.get("rollout_percentage", 100),
            }
            for condition in source
        ]
        self._require_applicable_filters(evaluation, conditions)
        self._reject_restricted_properties(conditions)
        return conditions

    def _require_applicable_filters(self, evaluation: Evaluation, conditions: list[dict[str, Any]]) -> None:
        """Refuse a property filter the candidate query would compile away instead of apply.

        `property_to_expr` drops a filter it cannot read, such as a row that carries a key but no
        value yet, and the condition set then matches every unit in the window. On the live path
        that only mistimes some traffic. Here it would run and pay for an evaluation on every unit
        in the range, with the count in the estimate as the only signal. Strict mode raises for
        the filters it would otherwise drop, so the request is rejected instead.
        """
        for condition in conditions:
            try:
                property_to_expr(condition["properties"], self.team, strict=True)
            except (BaseHogQLError, ValueError, TypeError) as error:
                raise self._condition_rejected(evaluation, error)

    def _condition_rejected(self, evaluation: Evaluation, error: Exception) -> ValidationError:
        """A condition the query cannot apply is a bad request, not a server fault."""
        # The message is logged rather than returned, because it names query internals.
        logger.warning(
            "llma.evaluation_backfill_condition_rejected",
            evaluation_id=str(evaluation.id),
            error=str(error),
        )
        return ValidationError("A condition could not be applied. Check the filters and try again.")

    def _reject_restricted_properties(self, conditions: list[dict[str, Any]]) -> None:
        """Refuse a filter on a property this user cannot read.

        The count runs as the team, not as the caller, so a filter on a hidden property would
        answer how many units carry a given value. Names match across property classes, because
        a filter type that resolves to no class must not become a way past the check.
        """
        user = self.request.user if self.request.user.is_authenticated else None
        restricted = {
            name for name, _ in get_restricted_properties_for_team(user=cast(User | None, user), team=self.team)
        }
        if not restricted:
            return
        for condition in conditions:
            for property_filter in condition["properties"]:
                if property_filter.get("key") in restricted:
                    raise ValidationError("A condition filters on a property you cannot access.")

    def _count(
        self,
        evaluation: Evaluation,
        conditions: list[dict[str, Any]],
        window_start: datetime,
        window_end: datetime,
        rerun_existing: bool,
    ) -> BackfillScope:
        try:
            return count_backfill_candidates(
                team=self.team,
                evaluation_id=str(evaluation.id),
                target=evaluation.target,
                settle_horizon=settle_horizon(evaluation.target, evaluation.target_config),
                conditions=conditions,
                window_start=window_start,
                window_end=window_end,
                rerun_existing=rerun_existing,
                report_unit_ids_missing=True,
            )
        except BaseHogQLError as error:
            raise self._condition_rejected(evaluation, error)

    def _report(self, event: str, properties: dict[str, Any]) -> None:
        try:
            report_user_action(self.request.user, event, properties, team=self.team, request=self.request)
        except Exception:
            logger.exception("llma.evaluation_backfill_capture_failed", analytics_event=event)

    def _scope_properties(
        self, evaluation: Evaluation, window: BackfillWindow, rerun_existing: bool, scope: BackfillScope
    ) -> dict[str, Any]:
        return {
            "evaluation_id": str(evaluation.id),
            "target": evaluation.target,
            "evaluation_type": evaluation.evaluation_type,
            "units_to_evaluate": scope.to_evaluate,
            "units_already_evaluated": scope.already_judged,
            "window_days": round((window.end - window.start).total_seconds() / 86400, 2),
            "rerun_existing": rerun_existing,
        }

    @extend_schema(
        request=EvaluationBackfillRequestSerializer,
        responses={200: EvaluationBackfillEstimateSerializer},
    )
    @action(detail=False, methods=["post"], pagination_class=None)
    def estimate(self, request: Request, **kwargs: Any) -> Response:
        """Count what a backfill over the given window would evaluate, without creating one."""
        evaluation = self._evaluation_for_url()
        data = self._validated_request(request)
        window = self._clamped_window(evaluation, data)
        conditions = self._conditions(evaluation, data)
        scope = self._count(evaluation, conditions, window.start, window.end, data["rerun_existing"])
        response = EvaluationBackfillEstimateSerializer(
            {
                "total_units": scope.to_evaluate,
                "already_evaluated_units": scope.already_judged,
                "unit_ids_missing": scope.unit_ids_missing,
                "unit": evaluation.target,
                "window_start": window.start,
                "window_end": window.end,
            }
        )
        self._report(
            "llma evaluation backfill estimated",
            self._scope_properties(evaluation, window, data["rerun_existing"], scope),
        )
        return Response(response.data)

    def _workflow_is_alive(self, backfill: EvaluationBackfill) -> bool:
        """Whether the row's workflow still runs, releasing the row when it does not.

        A failed workflow (an exhausted retry, a worker that never picked the run up) leaves the
        row at RUNNING, and the one-active-per-evaluation constraint then refuses every later
        backfill for that evaluation. Temporal is the authority on whether the run is really live.
        """
        if timezone.now() - backfill.created_at < BACKFILL_START_GRACE:
            return True
        cache_key = f"llma/evaluation_backfill_alive/{backfill.pk}"
        if cache.get(cache_key):
            return True
        workflow_id = backfill_workflow_id(str(backfill.pk))
        if self._probe_reads_alive(backfill, workflow_id):
            # One write for every alive answer, so an answer Temporal could not give costs the
            # same one probe per tick that a live answer does.
            cache.set(cache_key, True, BACKFILL_ALIVE_CACHE_SECONDS)
            return True

        # Says which read ended someone's backfill, because nothing else records it.
        logger.warning(
            "llma.evaluation_backfill_released",
            backfill_id=str(backfill.pk),
            team_id=self.team_id,
            workflow_id=workflow_id,
        )
        if interrupt_backfill(self.team_id, backfill.pk, "workflow_not_running"):
            report_backfill_finished(
                self.team_id, str(backfill.pk), status="failed", stop_reason="workflow_not_running"
            )
        return False

    def _probe_reads_alive(self, backfill: EvaluationBackfill, workflow_id: str) -> bool:
        """Ask Temporal whether the workflow runs, and read no answer at all as a yes."""
        try:
            client = connect_with_deadline()
            description = asyncio.run(client.get_workflow_handle(workflow_id).describe())
            return description.status == WorkflowExecutionStatus.RUNNING
        except RPCError as error:
            # Treat an unreachable Temporal as "still running": refusing a second backfill is
            # recoverable, starting one against a live walk doubles every evaluation it runs. A
            # namespace that does not resolve answers NOT_FOUND for every workflow alike, so
            # reading that as "this run is gone" would cancel every backfill at once.
            if error.status != RPCStatusCode.NOT_FOUND or "namespace" in error.message.lower():
                logger.exception("llma.evaluation_backfill_describe_failed", backfill_id=str(backfill.pk))
                return True
            return False
        except Exception:
            logger.exception("llma.evaluation_backfill_describe_failed", backfill_id=str(backfill.pk))
            return True

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # The UI blocks Start while a row reads as running, so a dead workflow would hold the
        # evaluation shut until someone created another backfill. At most one row per evaluation
        # is active, so this costs one Temporal probe.
        active = self.get_queryset().filter(status__in=ACTIVE_BACKFILL_STATUSES).first()
        if active is not None:
            self._workflow_is_alive(active)
        return super().list(request, *args, **kwargs)

    @extend_schema(
        request=EvaluationBackfillRequestSerializer,
        responses={201: EvaluationBackfillSerializer},
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        """Create a backfill: freeze the conditions, count the units, start the walk."""
        evaluation = self._evaluation_for_url()
        self._require_enabled(evaluation)
        data = self._validated_request(request)
        window = self._clamped_window(evaluation, data)
        active = (
            EvaluationBackfill.objects.for_team(self.team_id)
            .filter(evaluation=evaluation, status__in=ACTIVE_BACKFILL_STATUSES)
            .first()
        )
        if active is not None and self._workflow_is_alive(active):
            raise ValidationError("This evaluation already has a running backfill.")

        conditions = self._conditions(evaluation, data)
        rerun_existing = data["rerun_existing"]
        scope = self._count(evaluation, conditions, window.start, window.end, rerun_existing)
        if scope.unit_ids_missing:
            raise ValidationError(
                "No generations in this range have an $ai_session_id, so there are no sessions to evaluate. "
                "Send $ai_session_id with each generation to use a session evaluation."
            )
        if scope.to_evaluate == 0:
            raise ValidationError(
                f"Every {evaluation.target} in this range already has a result."
                if scope.already_judged
                else f"No {evaluation.target}s in this range match these conditions. Try a wider range."
            )

        backfill = start_backfill(
            team=self.team,
            evaluation=evaluation,
            window=window,
            conditions=conditions,
            rerun_existing=rerun_existing,
            total_count=scope.to_evaluate,
            user=cast(User, request.user),
        )

        self._report(
            "llma evaluation backfill started",
            {
                **self._scope_properties(evaluation, window, rerun_existing, scope),
                "backfill_id": str(backfill.id),
                "total_count": backfill.total_count,
            },
        )
        return Response(self.get_serializer(backfill).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=None, responses={200: EvaluationBackfillSerializer})
    @action(detail=True, methods=["post"], pagination_class=None)
    def cancel(self, request: Request, **kwargs: Any) -> Response:
        """Stop a running backfill. Evaluations already dispatched still finish."""
        backfill = self.get_object()
        if cancel_backfill(self.team_id, backfill.pk):
            try:
                client = connect_with_deadline()
                asyncio.run(client.get_workflow_handle(backfill_workflow_id(str(backfill.pk))).cancel())
            except Exception as error:
                # The workflow reads the row's status at every tick and stops on a terminal one, so
                # a failed handle only lets the current page finish and does not need a stack trace.
                logger.warning("llma.evaluation_backfill_cancel_failed", backfill_id=str(backfill.pk), error=str(error))
            # The status and finished_at were written by the update, not on this instance.
            backfill.refresh_from_db()
            self._report(
                "llma evaluation backfill cancelled",
                {
                    "backfill_id": str(backfill.pk),
                    "evaluation_id": str(backfill.evaluation_id),
                    "target": backfill.target,
                    "dispatched_count": backfill.dispatched_count,
                    "skipped_count": backfill.skipped_count,
                    "total_count": backfill.total_count,
                },
            )
        return Response(self.get_serializer(backfill).data)
