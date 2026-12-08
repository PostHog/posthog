"""
Facade API for experiments product.

This module provides the public interface for creating and managing experiments
using framework-free DTOs, wrapping the existing ExperimentService.
"""

import dataclasses
from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.core.exceptions import (
    PermissionDenied as DjangoPermissionDenied,
    ValidationError as DjangoValidationError,
)

import pydantic
import structlog

from posthog.schema import ExperimentEventExposureConfig

from posthog.models.team import Team
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import DEPRECATED_ATTRS
from posthog.models.user import User
from posthog.resource_references.contracts import EventMatch, ReferencingResource

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.actions.backend.facade.api import get_actions
from products.experiments.backend.experiment_service import ExperimentService
from products.experiments.backend.flag_enrollment import enrolled_people_by_flag
from products.experiments.backend.health.loader import evaluate_experiment_health
from products.experiments.backend.hogql_queries.exposure_query_logic import (
    DEFAULT_EXPOSURE_EVENT,
    exposure_nodes_without_copies,
    is_default_exposure_config,
    normalize_to_exposure_criteria,
)
from products.experiments.backend.hogql_queries.utils import get_experiment_stats_method
from products.experiments.backend.logic import event_references
from products.experiments.backend.metric_calculation.config import (
    build_primary_calculation_configs,
    calculation_metric_name,
)
from products.experiments.backend.metric_calculation.results import MetricResultStore
from products.experiments.backend.metric_utils import collect_metric_events_and_action_ids
from products.experiments.backend.models.experiment import (
    Experiment as ExperimentModel,
    ExperimentMetricsRecalculation,
    experiment_variants,
    flag_has_live_experiment as _flag_has_live_experiment,
)
from products.experiments.backend.models.team_experiments_config import (
    TeamExperimentsConfig,
    validate_recalculation_times as _validate_stored_recalculation_times,
)
from products.experiments.backend.running_time_target import load_running_time_target
from products.experiments.backend.warehouse_native_sources import (
    user_may_read_warehouse_native_results,
    validate_warehouse_native_connection_access,
)
from products.experiments.stats.shared.enums import DifferenceType
from products.feature_flags.backend.facade.rules import ExperimentRuleError

from .contracts import (
    ActiveRecalculationRun,
    CreateExperimentInput,
    DigestCompletedExperiment,
    DigestLaunchedExperiment,
    EndedExperiment,
    Experiment,
    ExperimentAssistantContext,
    ExperimentDefinition,
    ExperimentDetectableEffectCheckpoint,
    ExperimentFlagVariantSplit,
    ExperimentHealth,
    ExperimentHealthReaderAccess,
    ExperimentRunningTimeOutlook,
    ExperimentRunningTimeTarget,
    ExperimentValidationError,
    LatestRecalculation,
    LinkedExperiment,
    MetricRecalculationResult,
    RecalculationRun,
    RequestedRecalculation,
    RunningExperiment,
    RunningTimeMode,
    StoredArmResult,
    StoredPrimaryResult,
    TeamExperimentsSettings,
    TeamExperimentsSettingsUpdate,
    Unset,
    WarehouseNativeResultAccessDenied,
)
from .enums import LEGACY_METRIC_KINDS, MAX_DEFAULT_CONFIDENCE_LEVEL, MIN_DEFAULT_CONFIDENCE_LEVEL
from .warehouse_native_access import warehouse_native_connection_id

logger = structlog.get_logger(__name__)


def create_experiment(*, team: Team, user: User, input_dto: CreateExperimentInput) -> Experiment:
    """
    Create a new experiment.

    Transactional safety is provided by ExperimentService.create_experiment.

    Args:
        team: Team creating the experiment
        user: User creating the experiment
        input_dto: Experiment creation input with all configuration

    Returns:
        Experiment DTO

    Raises:
        ExperimentValidationError: If the holdout does not exist for this team
        rest_framework.exceptions.ValidationError: If validation fails in service layer
    """

    # Load holdout if ID provided
    from products.experiments.backend.models.experiment import ExperimentHoldout

    holdout = None
    if input_dto.holdout_id is not None:
        try:
            holdout = ExperimentHoldout.objects.get(id=input_dto.holdout_id, team_id=team.id)
        except ExperimentHoldout.DoesNotExist:
            raise ExperimentValidationError(f"Holdout with id {input_dto.holdout_id} does not exist for this team")

    # Convert tuple to list for ordering fields (DTO uses tuple for immutability)
    primary_metrics_ordered_uuids = list(input_dto.metrics_ordering) if input_dto.metrics_ordering else None
    secondary_metrics_ordered_uuids = (
        list(input_dto.secondary_metrics_ordering) if input_dto.secondary_metrics_ordering else None
    )

    # Call existing service (already @transaction.atomic)
    service = ExperimentService(team=team, user=user)
    experiment_model = service.create_experiment(
        name=input_dto.name,
        feature_flag_key=input_dto.feature_flag_key,
        description=input_dto.description,
        type=input_dto.type,
        parameters=input_dto.parameters,
        feature_flag_config=input_dto.feature_flag_config,
        running_time_calculation=input_dto.running_time_calculation,
        excluded_variants=input_dto.excluded_variants,
        metrics=input_dto.metrics,
        metrics_secondary=input_dto.metrics_secondary,
        secondary_metrics=input_dto.secondary_metrics,
        stats_config=input_dto.stats_config,
        exposure_criteria=input_dto.exposure_criteria,
        holdout=holdout,
        saved_metrics_ids=input_dto.saved_metrics_ids,
        start_date=input_dto.start_date,
        end_date=input_dto.end_date,
        primary_metrics_ordered_uuids=primary_metrics_ordered_uuids,
        secondary_metrics_ordered_uuids=secondary_metrics_ordered_uuids,
        create_in_folder=input_dto.create_in_folder,
        filters=input_dto.filters,
        scheduling_config=input_dto.scheduling_config,
        only_count_matured_users=input_dto.only_count_matured_users,
        archived=input_dto.archived,
        deleted=input_dto.deleted,
        conclusion=input_dto.conclusion,
        conclusion_comment=input_dto.conclusion_comment,
        repository=input_dto.repository,
        serializer_context=input_dto.serializer_context,
        allow_unknown_events=input_dto.allow_unknown_events,
        feature_flag_rule_id=input_dto.feature_flag_rule_id,
    )

    # Convert model to DTO
    return _experiment_model_to_dto(experiment_model)


def count_running_experiments_needing_flag_calls_in_events(organization_id: UUID) -> int:
    """Count the organization's running experiments that read $feature_flag_called from events without its
    $experiment_exposure copy: through an exposure action, an activation, or a primary, secondary or shared metric.

    Ingestion stops writing $feature_flag_called to events on FLAG_EVALUATIONS_ONLY, so those reads find no new
    calls. A default exposure on $feature_flag_called does not count, because it also reads the copy. That relies on
    ingestion copying every team's multivariate flag calls, as EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS="*" does on
    PostHog Cloud. Legacy metrics do not count, because nothing computes them.
    """
    experiments = (
        ExperimentModel.objects.in_organization(organization_id)
        .not_deleted()
        .filter(start_date__isnull=False, end_date__isnull=True, archived=False)
        .select_related("team")
        .prefetch_related("experimenttosavedmetric_set__saved_metric")
    )
    reads_by_project: dict[int, list[tuple[set[str], set[int]]]] = defaultdict(list)
    for experiment in experiments:
        reads_by_project[experiment.team.project_id].append(
            collect_metric_events_and_action_ids(_nodes_read_without_exposure_copy(experiment))
        )
    count = 0
    for project_id, reads in reads_by_project.items():
        # The queries resolve actions by project and keep reading deleted ones, so this lookup does the same.
        action_ids = set().union(*(ids for _, ids in reads))
        flag_call_action_ids = {
            action.id
            for action in get_actions(action_ids=action_ids, project_id=project_id, include_deleted=True)
            if DEFAULT_EXPOSURE_EVENT in action.get_step_events()
        }
        count += sum(DEFAULT_EXPOSURE_EVENT in events or bool(ids & flag_call_action_ids) for events, ids in reads)
    return count


def _nodes_read_without_exposure_copy(experiment: ExperimentModel) -> list[dict[str, Any]]:
    metrics = [
        *(experiment.metrics or []),
        *(experiment.metrics_secondary or []),
        *(link.saved_metric.query for link in experiment.experimenttosavedmetric_set.all() if link.saved_metric.query),
    ]
    nodes = [metric for metric in metrics if metric.get("kind") not in LEGACY_METRIC_KINDS]
    try:
        criteria = normalize_to_exposure_criteria(experiment.exposure_criteria)
    except pydantic.ValidationError:
        logger.warning("experiment_exposure_criteria_invalid", experiment_id=experiment.id, exc_info=True)
        return nodes
    return [*nodes, *exposure_nodes_without_copies(criteria)]


def get_experiment_health(
    *,
    team_id: int,
    experiment_id: int,
    reader_access: ExperimentHealthReaderAccess,
    user: User | None,
    at_launch: bool = False,
) -> ExperimentHealth:
    """The findings and the result of each health check that reads the experiment, its flag, its linked metrics,
    and the changes of the flag since launch and the flag's recent calls, as far as `reader_access` allows, and the
    flag's settings that decide the variant. The metric queries compile with `user`'s warehouse access. With
    `at_launch`, a draft's checks that run only after launch run as if it launched now."""
    return evaluate_experiment_health(
        team_id=team_id, experiment_id=experiment_id, reader_access=reader_access, user=user, at_launch=at_launch
    )


def get_stored_primary_result(*, team_id: int, experiment_id: int, user_id: int | None) -> StoredPrimaryResult | None:
    """The current stored result of the experiment's primary metric, for the user who reads it. It reads Postgres
    only, not ClickHouse.

    None for an experiment that reports absolute differences: the calculation key leaves out the difference type,
    so the stored interval can be in either unit. None for a warehouse-native experiment whose connection the reader
    cannot read, because the stored totals came from that connection."""
    experiment = ExperimentModel.objects.for_team(team_id).not_deleted().filter(pk=experiment_id).first()
    config = next(iter(build_primary_calculation_configs(experiment)), None) if experiment else None
    if experiment is None or config is None or config.settings.stats.difference_type == DifferenceType.ABSOLUTE:
        return None
    if not user_may_read_warehouse_native_results(experiment.team, experiment.exposure_criteria, user_id):
        return None
    stats = MetricResultStore(experiment_id=experiment_id).current_result(config)
    if stats is None:
        return None
    base = stats.baseline.mean
    definition = config.definition
    return StoredPrimaryResult(
        metric_name=calculation_metric_name(experiment, config),
        metric_type=definition.get("metric_type"),
        proportion=definition.get("metric_type") == "funnel" or definition.get("threshold") is not None,
        goal=definition.get("goal"),
        baseline=StoredArmResult(key=stats.baseline.key, number_of_samples=stats.baseline.number_of_samples, mean=base),
        variants=tuple(
            StoredArmResult(
                key=variant.key,
                number_of_samples=variant.number_of_samples,
                mean=variant.mean,
                change=variant.interval.midpoint if variant.interval and base and base > 0 else None,
                significant=variant.significant,
            )
            for variant in stats.variants
        ),
    )


def get_running_time_target(
    *, team_id: int, experiment_id: int, mode: RunningTimeMode | None = None
) -> ExperimentRunningTimeTarget:
    """The target sample of the experiment's running time estimate, with what the experiment can detect over time.
    `mode` replaces the saved one, so that the page can show the automatic target while the user switches to it."""
    experiment = ExperimentModel.objects.for_team(team_id).select_related("feature_flag").get(id=experiment_id)
    target = load_running_time_target(experiment, mode=mode)
    outlook = target.outlook
    return ExperimentRunningTimeTarget(
        minimum_detectable_effect=target.minimum_detectable_effect,
        recommended_sample_size=target.recommended_sample_size,
        current_sample_size=target.current_sample_size,
        outlook=ExperimentRunningTimeOutlook(
            days_since_launch=outlook.days_since_launch,
            exposures_per_day=outlook.exposures_per_day,
            detectable_effect_now=outlook.detectable_effect_now,
            upcoming_checkpoints=tuple(
                ExperimentDetectableEffectCheckpoint(
                    weeks_since_launch=checkpoint.weeks_since_launch,
                    detectable_effect=checkpoint.detectable_effect,
                )
                for checkpoint in outlook.upcoming_checkpoints
            ),
            reachable_effect=outlook.reachable_effect,
        )
        if outlook
        else None,
    )


def list_ended_experiments_without_conclusion(
    *, team_id: int, user_id: int, since: datetime, limit: int
) -> list[EndedExperiment]:
    rows = (
        ExperimentModel.objects.for_team(team_id)
        .not_deleted()
        .filter(created_by_id=user_id, end_date__gte=since, conclusion__isnull=True, archived=False)
        .order_by("-end_date")
        .values_list("id", "name", "end_date")[:limit]
    )
    return [EndedExperiment(id=id, name=name, ended_at=ended_at) for id, name, ended_at in rows]


def _exposes_on_flag_calls(experiment_id: int, exposure_criteria: dict | None) -> bool:
    try:
        criteria = normalize_to_exposure_criteria(exposure_criteria)
    except pydantic.ValidationError:
        logger.warning("experiment_exposure_criteria_invalid", experiment_id=experiment_id, exc_info=True)
        return False
    return criteria is None or (
        criteria.activation_config is None
        and is_default_exposure_config(criteria.exposure_config)
        and not (
            isinstance(criteria.exposure_config, ExperimentEventExposureConfig) and criteria.exposure_config.properties
        )
    )


def list_running_experiments(
    *, team_id: int, user_id: int, started_after: datetime | None, started_before: datetime, limit: int
) -> list[RunningExperiment]:
    experiments = (
        ExperimentModel.objects.for_team(team_id)
        .not_deleted()
        .filter(
            created_by_id=user_id,
            start_date__lte=started_before,
            end_date__isnull=True,
            archived=False,
            # The caller counts flag calls, and a rule-linked experiment enrolls on $experiment_exposure.
            feature_flag_rule_id__isnull=True,
        )
    )
    if started_after is not None:
        experiments = experiments.filter(start_date__gt=started_after)
    rows = experiments.order_by("-start_date").values_list(
        "id", "name", "start_date", "feature_flag__key", "exposure_criteria"
    )[:limit]
    return [
        RunningExperiment(id=id, name=name, started_at=started_at, flag_key=flag_key)
        for id, name, started_at, flag_key, exposure_criteria in rows
        if _exposes_on_flag_calls(id, exposure_criteria)
    ]


def list_own_running_experiments(*, team_id: int, user_id: int, limit: int) -> list[RunningExperiment]:
    rows = (
        ExperimentModel.objects.for_team(team_id)
        .not_deleted()
        .filter(created_by_id=user_id, start_date__isnull=False, end_date__isnull=True, archived=False)
        .order_by("-start_date")
        .values_list("id", "name", "start_date", "feature_flag__key")[:limit]
    )
    return [
        RunningExperiment(id=id, name=name, started_at=started_at, flag_key=flag_key)
        for id, name, started_at, flag_key in rows
    ]


def viewable_experiment_names(*, team: Team, user: User, experiment_ids: Collection[int]) -> dict[int, str]:
    rows = list(
        ExperimentModel.objects.for_team(team.id)
        .not_deleted()
        .filter(id__in=experiment_ids)
        .values_list("id", "name", "team_id", "created_by_id")
    )
    denied = set(
        UserAccessControl(user=user, team=team, organization_id=str(team.organization_id)).denied_object_ids(
            "experiment",
            ((str(id), team_id, created_by_id) for id, _name, team_id, created_by_id in rows),
            "viewer",
        )
    )
    return {id: name for id, name, _team_id, _created_by_id in rows if str(id) not in denied}


def count_enrolled_people(*, team: Team, user: User, flag_keys: list[str]) -> dict[str, int]:
    return enrolled_people_by_flag(team, user, flag_keys)


def _to_assistant_context(experiment: ExperimentModel) -> ExperimentAssistantContext:
    flag = experiment.feature_flag
    try:
        variants = experiment_variants(experiment)
    except ExperimentRuleError:
        variants = []
    return ExperimentAssistantContext(
        id=experiment.id,
        team_id=experiment.team_id,
        created_by_id=experiment.created_by_id,
        name=experiment.name,
        description=experiment.description,
        type=experiment.type,
        start_date=experiment.start_date,
        end_date=experiment.end_date,
        created_at=experiment.created_at,
        conclusion=experiment.conclusion,
        conclusion_comment=experiment.conclusion_comment,
        stats_method=get_experiment_stats_method(experiment),
        variant_names={key: variant.get("name", key) for key, variant in (experiment.variants or {}).items()},
        feature_flag_key=flag.key,
        feature_flag_variants=tuple(
            ExperimentFlagVariantSplit(key=variant.get("key"), rollout_percentage=variant.get("rollout_percentage", 0))
            for variant in variants
        ),
    )


async def aget_experiment_assistant_context(
    team_id: int, *, experiment_id: int | None = None, feature_flag_key: str | None = None
) -> ExperimentAssistantContext | None:
    """The experiment with `experiment_id`, or else the experiment on the flag with `feature_flag_key`. None when
    neither is given, or when no experiment of the team matches. A deleted experiment does not match."""
    # The result's `team_id` must be `team_id`, because an object access check of the caller's team requires it. So
    # this reads the exact team, and `for_team` would resolve an environment to the project's root team.
    experiments = ExperimentModel.objects.on_exact_team(team_id).not_deleted().select_related("feature_flag")
    try:
        if experiment_id is not None:
            experiment = await experiments.aget(id=experiment_id)
        elif feature_flag_key is not None:
            experiment = await experiments.aget(feature_flag__key=feature_flag_key)
        else:
            return None
    except ExperimentModel.DoesNotExist:
        return None
    return _to_assistant_context(experiment)


def get_experiment_definition(*, team_id: int, experiment_id: int) -> ExperimentDefinition | None:
    """The split and primary metric of this team's experiment. None when the team has no such experiment."""
    experiment = (
        ExperimentModel.objects.filter(team_id=team_id, pk=experiment_id, deleted=False)
        .select_related("feature_flag")
        .first()
    )
    if experiment is None:
        return None
    return ExperimentDefinition(
        variant_rollouts={
            variant["key"]: variant.get("rollout_percentage", 0) for variant in experiment_variants(experiment)
        },
        primary_metric=(experiment.metrics or [None])[0],
        created_by_id=experiment.created_by_id,
    )


def get_experiment_team_id(experiment_id: int) -> int | None:
    """The team of the experiment with this id, deleted experiments included. None when no experiment has the id.

    The lookup is not scoped to a team, so the caller must check that the user may see the returned team."""
    # The Vercel SSO redirect has no team yet. It checks the user's membership in the returned team.
    # nosemgrep: idor-lookup-without-team
    experiments = ExperimentModel.objects.filter(pk=experiment_id)
    return experiments.values_list("team_id", flat=True).first()


def experiment_ids_created_by(*, team_id: int, user_id: int, experiment_ids: Collection[str] | None) -> frozenset[str]:
    """Ids of the team's experiments that the user created, deleted experiments included, among `experiment_ids`
    (or among all of them when it is None)."""
    experiments = ExperimentModel.objects.for_team(team_id).filter(created_by_id=user_id)
    if experiment_ids is not None:
        experiments = experiments.filter(id__in=[int(id) for id in experiment_ids if id.isdigit()])
    return frozenset(str(id) for id in experiments.values_list("id", flat=True))


def team_has_launched_experiments(team_id: int) -> bool:
    """Whether the team has a running or stopped experiment, deleted and archived ones included. Experiments are saved
    on the project's root team, so pass that team's id."""
    return (
        ExperimentModel.objects.on_exact_team(team_id)
        .filter(status__in=[ExperimentModel.Status.RUNNING, ExperimentModel.Status.STOPPED])
        .exists()
    )


def experiment_flag_ids(team_ids: Collection[int], *, include_deleted: bool) -> set[int]:
    """Ids of the flags that the teams' experiments use, archived experiments included."""
    experiments = ExperimentModel.objects.on_exact_teams(team_ids)
    if not include_deleted:
        experiments = experiments.not_deleted()
    return set(experiments.values_list("feature_flag_id", flat=True))


def list_launched_experiments_for_digest(
    *, period_start: datetime, period_end: datetime, team_ids: range
) -> list[DigestLaunchedExperiment]:
    """Experiments of the teams in `team_ids` that started after `period_start` and by `period_end`, and did not also
    end in that period. Deleted and archived experiments are included, in no set order."""
    rows = (
        ExperimentModel.objects.filter(
            team_id__gte=team_ids.start,
            team_id__lt=team_ids.stop,
            start_date__gt=period_start,
            start_date__lte=period_end,
        )
        .exclude(end_date__gt=period_start, end_date__lte=period_end)
        .values_list("team_id", "id", "name", "start_date")
    )
    # The filter on start_date already excludes NULL. The check tells the type checker so.
    return [
        DigestLaunchedExperiment(team_id=team_id, id=id, name=name, start_date=start_date)
        for team_id, id, name, start_date in rows
        if start_date is not None
    ]


def list_completed_experiments_for_digest(
    *, period_start: datetime, period_end: datetime, team_ids: range
) -> list[DigestCompletedExperiment]:
    """Experiments of the teams in `team_ids` that ended after `period_start` and by `period_end`. Deleted and
    archived experiments are included, in no set order."""
    rows = ExperimentModel.objects.filter(
        team_id__gte=team_ids.start,
        team_id__lt=team_ids.stop,
        end_date__gt=period_start,
        end_date__lte=period_end,
    ).values_list("team_id", "id", "name", "start_date", "end_date")
    # The filter on end_date already excludes NULL. The check tells the type checker so.
    return [
        DigestCompletedExperiment(team_id=team_id, id=id, name=name, start_date=start_date, end_date=end_date)
        for team_id, id, name, start_date, end_date in rows
        if end_date is not None
    ]


def list_precomputation_enabled_team_ids(team_ids: Collection[int] | None = None) -> set[int]:
    """Ids of the teams that have experiment precomputation enabled, among `team_ids` when it is given."""
    configs = TeamExperimentsConfig.objects.filter(experiment_precomputation_enabled=True)
    if team_ids is not None:
        configs = configs.filter(team_id__in=team_ids)
    return set(configs.values_list("team_id", flat=True))


def _team_experiments_config(team_id: int) -> TeamExperimentsConfig:
    try:
        # Join the team because the activity log on every save and the repository check read `config.team`.
        # `select_related` builds the team columns from the model rather than through `TeamManager`, so re-apply
        # its defer. Without it every settings read and update loads the deprecated taxonomy columns, which TOAST
        # out to megabytes per team.
        return (
            TeamExperimentsConfig.objects.select_related("team")
            .defer(*(f"team__{attr}" for attr in DEPRECATED_ATTRS))
            .get(team_id=team_id)
        )
    except TeamExperimentsConfig.DoesNotExist:
        return get_or_create_team_extension(Team.objects.get(id=team_id), TeamExperimentsConfig)


def set_precomputation_enabled(*, team_id: int, enabled: bool) -> None:
    config = _team_experiments_config(team_id)
    config.experiment_precomputation_enabled = enabled
    # A human toggling precomputation must stick: the auto-enrollment job only
    # writes when precomputation_enabled_set_by is null or "auto".
    config.precomputation_enabled_set_by = TeamExperimentsConfig.PrecomputationEnabledSetBy.MANUAL
    config.save(update_fields=["experiment_precomputation_enabled", "precomputation_enabled_set_by"])


def _to_team_experiments_settings(config: TeamExperimentsConfig) -> TeamExperimentsSettings:
    times = config.experiment_recalculation_times
    return TeamExperimentsSettings(
        experiment_recalculation_times=None if times is None else tuple(times),
        default_experiment_confidence_level=config.default_experiment_confidence_level,
        default_experiment_stats_method=config.default_experiment_stats_method,
        experiment_precomputation_enabled=config.experiment_precomputation_enabled,
        default_only_count_matured_users=config.default_only_count_matured_users,
        default_cuped_enabled=config.default_cuped_enabled,
        default_cuped_lookback_days=config.default_cuped_lookback_days,
        default_minimum_detectable_effect=config.default_minimum_detectable_effect,
        default_sequential_testing_enabled=config.default_sequential_testing_enabled,
        default_sequential_tuning_parameter=config.default_sequential_tuning_parameter,
        flag_cleanup_repository=config.flag_cleanup_repository,
    )


def get_team_experiments_settings(team_id: int) -> TeamExperimentsSettings:
    """The first read creates the team's settings row with the defaults."""
    return _to_team_experiments_settings(_team_experiments_config(team_id))


def start_timeseries_recalculation_workflow(recalculation_id: str, *, team_id: int) -> None:
    """Start the timeseries backfill workflow for a row that ``request_timeseries_recalculation`` created.

    When the start fails, the row is marked failed, and the exception propagates.
    """
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        admission,
    )

    admission.start_timeseries_recalculation_workflow(recalculation_id, team_id=team_id)


# drf-spectacular names a choice field's enum by its (value, label) pairs, so these keep the model's enum names.
RECALCULATION_STATUS_CHOICES: list[tuple[str, str]] = [
    (value, str(label)) for value, label in ExperimentMetricsRecalculation.Status.choices
]
RECALCULATION_REQUEST_TRIGGER_CHOICES: list[tuple[str, str]] = [
    (value, str(label)) for value, label in ExperimentMetricsRecalculation.RequestTrigger.choices
]
RECALCULATION_TRIGGER_AGENT_MCP: str = ExperimentMetricsRecalculation.Trigger.AGENT_MCP.value


def api_client_recalculation_trigger(requested_trigger: str) -> str:
    """The trigger to record for a recalculation request that does not use a web session."""
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        admission,
    )

    return admission.api_client_trigger(requested_trigger)


def start_metrics_recalculation(
    *, team_id: int, experiment_id: int, user_id: int, trigger: str
) -> RequestedRecalculation:
    """Request a run, and start its workflow when the run is new and pending.

    When the start fails, the run is marked failed if no workflow took it yet, and the dispatch error propagates.
    """
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        admission,
    )

    experiment = ExperimentModel.objects.for_team(team_id).select_related("team").get(id=experiment_id)
    user = User.objects.get(id=user_id)
    try:
        started = admission.start_metrics_recalculation(experiment, user, trigger)
    except admission.RecalculationWorkflowNotStarted as error:
        dispatch_error = error.cause
    else:
        return RequestedRecalculation(
            **_run_summary_fields(started.job),
            is_existing=started.outcome == admission.MetricsRecalculationStartOutcome.REUSED,
        )
    # Raised outside the except block, so the API reports the dispatch error's type with its own exception chain.
    raise dispatch_error


def get_latest_recalculation(*, team_id: int, experiment_id: int, user_id: int | None) -> LatestRecalculation | None:
    """None when the experiment has no run and no timeseries data to show.

    Raises WarehouseNativeResultAccessDenied when the reader may not read the stored results.
    """
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        admission,
        payloads,
        runs,
    )

    experiment = ExperimentModel.objects.for_team(team_id).select_related("team").get(id=experiment_id)
    _check_warehouse_native_result_access(experiment, user_id)
    active = runs.get_active_recalculation(experiment)
    latest = runs.get_latest_recalculation(experiment)
    payload: dict[str, Any] | None
    if latest is not None:
        payload = _recalculation_run_payload(latest)
    else:
        # Cold start: no terminal run worth showing. Fall back to the latest timeseries data as a read-only
        # placeholder so the user sees results immediately, even while a first run is active (its pending
        # payload would blank them out); an active run still rides along for polling. Pure read, no
        # workflow start.
        payload = payloads.build_timeseries_cold_start_payload(experiment)
        if payload is None and active is not None:
            payload = _recalculation_run_payload(active)

    if payload is None:
        return None
    run = _recalculation_run(payload)
    return LatestRecalculation(
        **{field.name: getattr(run, field.name) for field in dataclasses.fields(run)},
        active_run=ActiveRecalculationRun(id=str(active.id), status=active.status) if active is not None else None,
        result_source=payload.get("result_source", "recalculation"),
        exceeds_recalculation_age_limit=admission.exceeds_recalculation_age_limit(experiment),
    )


def get_recalculation_run(
    *, team_id: int, experiment_id: int, recalculation_id: str, user_id: int | None
) -> RecalculationRun | None:
    """Raises WarehouseNativeResultAccessDenied when the reader may not read the stored results."""
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        runs,
    )

    experiment = ExperimentModel.objects.for_team(team_id).select_related("team").get(id=experiment_id)
    _check_warehouse_native_result_access(experiment, user_id)
    recalc = runs.get_recalculation_by_id(experiment, recalculation_id)
    return None if recalc is None else _recalculation_run(_recalculation_run_payload(recalc))


def _check_warehouse_native_result_access(experiment: ExperimentModel, user_id: int | None) -> None:
    # A stored run holds totals read from the customer's warehouse. The check runs on the instance that the reads use,
    # so a change to the exposure criteria after the check cannot serve totals of a connection the reader may not read.
    connection_id = warehouse_native_connection_id(experiment.exposure_criteria)
    if connection_id is None:
        return
    user = User.objects.filter(id=user_id).first() if user_id is not None else None
    try:
        validate_warehouse_native_connection_access(experiment.team, user, connection_id)
    except DjangoPermissionDenied as error:
        raise WarehouseNativeResultAccessDenied(str(error)) from error


def _recalculation_run_payload(recalc: ExperimentMetricsRecalculation) -> dict[str, Any]:
    from products.experiments.backend.recalculation import (  # noqa: PLC0415, these modules load temporalio, which must stay off the django.setup() path
        payloads,
    )

    return payloads.build_job_payload(recalc, include_results=True, include_live_progress=True)


def _run_summary_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(payload["id"]),
        "experiment_id": payload["experiment_id"],
        "status": payload["status"],
        "total_metrics": payload["total_metrics"],
        "completed_metrics": payload["completed_metrics"],
        "failed_metrics": payload["failed_metrics"],
        "metric_errors": payload["metric_errors"],
        "created_at": payload["created_at"],
        "started_at": payload["started_at"],
        "completed_at": payload["completed_at"],
        "query_to": payload["query_to"],
    }


def _recalculation_run(payload: dict[str, Any]) -> RecalculationRun:
    return RecalculationRun(
        **_run_summary_fields(payload),
        metric_retries=payload["metric_retries"],
        results=tuple(
            MetricRecalculationResult(
                metric_uuid=item["metric_uuid"],
                status=item["status"],
                result=item["result"],
                error_message=item["error_message"],
                configuration_status=item["configuration_status"],
            )
            for item in payload["results"]
        ),
        rows_read=payload.get("rows_read"),
        estimated_rows_total=payload.get("estimated_rows_total"),
    )


def validate_recalculation_times(times: Sequence[str] | None) -> None:
    try:
        _validate_stored_recalculation_times(None if times is None else list(times))
    except DjangoValidationError as error:
        raise ExperimentValidationError(error.messages[0], field="experiment_recalculation_times") from error


def _connected_cleanup_repository(team: Team, repository: str | None) -> str | None:
    # Keeps the sandbox/LLM runtime the repo-selection module pulls in off the
    # request import path.
    from products.tasks.backend.facade import repo_selection as tasks_repo_selection  # noqa: PLC0415

    if not repository:
        return None
    parts = repository.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ExperimentValidationError(
            "Repository must be in the format organization/repository", field="flag_cleanup_repository"
        )
    repository = repository.lower()
    # Reject repos outside the team's GitHub installation now rather than storing a
    # default the cleanup resolution would silently ignore.
    if repository not in (tasks_repo_selection.team_repository_names(team.id, team=team) or {}):
        raise ExperimentValidationError(
            "This repository is not connected to the project's GitHub integration.", field="flag_cleanup_repository"
        )
    return repository


def update_team_experiments_settings(*, team_id: int, update: TeamExperimentsSettingsUpdate) -> TeamExperimentsSettings:
    """Applies the settings that `update` sets, with the checks of the project settings endpoint. Raises
    ExperimentValidationError for the first setting that fails, with the setting's name in `field`."""
    config = _team_experiments_config(team_id)
    changes: dict[str, object] = {
        setting.name: getattr(update, setting.name)
        for setting in dataclasses.fields(update)
        if not isinstance(getattr(update, setting.name), Unset)
    }
    if not isinstance(times := update.experiment_recalculation_times, Unset):
        validate_recalculation_times(times)
        # The JSON column holds a list. A tuple never equals the stored list, so the activity log would report an
        # unchanged schedule as a change.
        changes["experiment_recalculation_times"] = None if times is None else list(times)
    if isinstance(level := update.default_experiment_confidence_level, Decimal):
        if level < MIN_DEFAULT_CONFIDENCE_LEVEL:
            raise ExperimentValidationError(
                f"Ensure this value is greater than or equal to {MIN_DEFAULT_CONFIDENCE_LEVEL}.",
                field="default_experiment_confidence_level",
            )
        if level > MAX_DEFAULT_CONFIDENCE_LEVEL:
            raise ExperimentValidationError(
                f"Ensure this value is less than or equal to {MAX_DEFAULT_CONFIDENCE_LEVEL}.",
                field="default_experiment_confidence_level",
            )
    for name, value in changes.items():
        setattr(config, name, value)
    try:
        config.clean_fields(exclude={field.name for field in TeamExperimentsConfig._meta.fields} - changes.keys())
    except DjangoValidationError as error:
        name, messages = next(iter(error.message_dict.items()))
        raise ExperimentValidationError(messages[0], field=name) from error
    if not isinstance(repository := update.flag_cleanup_repository, Unset):
        config.flag_cleanup_repository = _connected_cleanup_repository(config.team, repository)
    config.save()
    return _to_team_experiments_settings(config)


def _experiment_model_to_dto(experiment: ExperimentModel) -> Experiment:
    """Convert Django model to DTO."""
    return Experiment(
        id=experiment.id,
        name=experiment.name,
        description=experiment.description or None,
        feature_flag_id=experiment.feature_flag_id,
        feature_flag_key=experiment.feature_flag.key,
        is_draft=experiment.start_date is None,
        start_date=experiment.start_date,
        end_date=experiment.end_date,
        created_at=experiment.created_at,
        updated_at=experiment.updated_at,
    )


def flag_has_live_experiment(feature_flag_id: int) -> bool:
    """Whether an experiment that is not deleted uses the flag. Flag ids are unique across teams, so the id scopes
    the read."""
    return _flag_has_live_experiment(feature_flag_id)


def live_experiments_by_flag(feature_flag_ids: Collection[int]) -> dict[int, tuple[LinkedExperiment, ...]]:
    """The experiments that are not deleted on each of the flags, archived ones included, keyed by flag id, in no set
    order. A flag without one has no key. Flag ids are unique across teams, so pass ids from a team-scoped read."""
    experiments: defaultdict[int, list[LinkedExperiment]] = defaultdict(list)
    for experiment in (
        ExperimentModel.objects.for_feature_flags(feature_flag_ids)
        .not_deleted()
        .only("id", "name", "feature_flag_id", "feature_flag_rule_id", "start_date", "end_date")
    ):
        experiments[experiment.feature_flag_id].append(
            LinkedExperiment(
                id=experiment.id,
                name=experiment.name,
                is_running=experiment.is_running,
                feature_flag_rule_id=str(experiment.feature_flag_rule_id) if experiment.feature_flag_rule_id else None,
            )
        )
    return {flag_id: tuple(linked) for flag_id, linked in experiments.items()}


def experiments_referencing_event(*, project_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    """Up to `limit` experiments of the project, neither deleted nor archived, that use the event, newest first.

    An experiment uses the event in an inline, secondary or shared metric, or as its custom exposure event.
    """
    return event_references.experiments_referencing_event(project_id=project_id, match=match, limit=limit)


def shared_metrics_referencing_event(*, project_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    """Up to `limit` shared metrics of the project whose query uses the event, newest first."""
    return event_references.shared_metrics_referencing_event(project_id=project_id, match=match, limit=limit)
