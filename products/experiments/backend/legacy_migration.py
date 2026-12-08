import copy
from uuid import uuid4

from django.db import transaction

from rest_framework.exceptions import ValidationError

from posthog.dataclasses import frozen
from posthog.models.team.team import Team
from posthog.models.utils import convert_legacy_metric, convert_legacy_metrics

from products.access_control.backend.facade.api import (
    InvalidObjectAccessControlError,
    can_write_access_rules,
    copy_object_access_rules,
    object_has_access_rules,
)
from products.experiments.backend.experiment_saved_metric_service import ExperimentSavedMetricService
from products.experiments.backend.facade.contracts import LegacyMigrationError
from products.experiments.backend.metric_calculation.config import ExperimentCalculationSettings, stamp_calculation_keys
from products.experiments.backend.metric_resolution import MetricRole
from products.experiments.backend.models.experiment import (
    Experiment,
    ExperimentSavedMetric,
    ExperimentToSavedMetric,
    saved_metric_has_legacy_query,
)

# The copy carries everything except identity and creation time, so the new experiment keeps the
# original's feature flag, name, dates and results window. The rules v2 link and its snapshot
# belong to the source flag's rule, and the rule id is globally unique, so a copy starts unlinked.
_NOT_COPIED_FIELDS = ("id", "created_at", "key", "feature_flag_rule_id", "feature_flag_rule_snapshot")


@frozen
class ExperimentMigration:
    experiment: Experiment
    already_migrated: bool
    migrated_saved_metric_ids: list[int]


def _validation_reason(error: ValidationError) -> str:
    """The message of a metric validation error, as the clause that ends a migration error. The
    migrate endpoint adds its own closing sentence, so the reason carries no final period."""
    detail = error.detail
    messages = detail if isinstance(detail, list) else [detail]
    reason = " ".join(str(message) for message in messages)
    return reason.removeprefix("Invalid metric: ").rstrip(".")


def migrate_saved_metric(saved_metric_id: int, team_id: int, *, acting_user_id: int | None) -> ExperimentSavedMetric:
    """Create a new-engine copy of a legacy shared metric, or return the copy made earlier.

    ``acting_user_id`` is the user the Terraform lock on access rules applies to; None skips the lock.
    """
    with transaction.atomic():
        original = ExperimentSavedMetric.objects.select_for_update().get(pk=saved_metric_id, team_id=team_id)

        if existing := _migrated_target(original, team_id):
            _reconcile_access_rules(
                team_id, "experiment_saved_metric", original.id, existing.id, acting_user_id=acting_user_id
            )
            return existing

        try:
            # Through the service, so the new query gets the uuid every new-engine metric needs.
            query = ExperimentSavedMetricService.normalize_query_for_write(convert_legacy_metric(original.query))
        except ValidationError as e:
            raise LegacyMigrationError(
                f'The shared metric "{original.name}" (id {original.id}) is not valid: {_validation_reason(e)}'
            ) from e

        new_metric = ExperimentSavedMetric.objects.create(
            name=original.name,
            team=original.team,
            created_by=original.created_by,
            query=query,
            metadata={"migrated_from": original.id},
        )

        _copy_access_rules(
            team_id, "experiment_saved_metric", original.id, new_metric.id, acting_user_id=acting_user_id
        )

        original.metadata = {**(original.metadata or {}), "migrated_to": new_metric.id}
        original.save(update_fields=["metadata"])

        return new_metric


def migrate_experiment(
    experiment_id: int, team_id: int, *, acting_user_id: int | None, migrate_shared_metrics: bool = False
) -> ExperimentMigration:
    """Create a new-engine copy of a legacy experiment, or return the copy made earlier.

    The original is left untouched. Both experiments point at the same
    feature flag, so the copy needs no new rollout.

    Legacy shared metrics have to be migrated too. With migrate_shared_metrics they are migrated
    as part of this call; without it, an unmigrated one raises LegacyMigrationError.

    ``acting_user_id`` is the user the Terraform lock on access rules applies to; None skips the lock.
    """
    with transaction.atomic():
        experiments = Experiment.objects.for_team(team_id)
        original = experiments.select_for_update().get(pk=experiment_id)

        migrated_to = (original.stats_config or {}).get("migrated_to")
        existing = experiments.filter(pk=migrated_to).first() if migrated_to else None
        if existing:
            _reconcile_access_rules(team_id, "experiment", original.id, existing.id, acting_user_id=acting_user_id)
            for link in ExperimentToSavedMetric.objects.filter(experiment=existing).select_related("saved_metric"):
                if source_id := (link.saved_metric.metadata or {}).get("migrated_from"):
                    _reconcile_access_rules(
                        team_id,
                        "experiment_saved_metric",
                        source_id,
                        link.saved_metric_id,
                        acting_user_id=acting_user_id,
                    )
            return ExperimentMigration(
                experiment=existing,
                already_migrated=True,
                migrated_saved_metric_ids=[],
            )

        saved_metric_targets, migrated_saved_metric_ids = _get_effective_saved_metrics(
            original, team_id, migrate_shared_metrics=migrate_shared_metrics, acting_user_id=acting_user_id
        )

        new_experiment = Experiment()
        for field in original._meta.fields:
            if field.name in _NOT_COPIED_FIELDS:
                continue
            value = getattr(original, field.name)
            # Deep copy dicts to avoid shared references
            if isinstance(value, dict):
                value = copy.deepcopy(value)
            setattr(new_experiment, field.name, value)

        new_experiment.stats_config = {**(new_experiment.stats_config or {}), "migrated_from": original.id}
        calculation_settings = ExperimentCalculationSettings.from_experiment(new_experiment)
        new_experiment.metrics = _prepare_metrics(
            convert_legacy_metrics(original.metrics), "primary", calculation_settings
        )
        new_experiment.metrics_secondary = _prepare_metrics(
            convert_legacy_metrics(original.metrics_secondary), "secondary", calculation_settings
        )
        new_experiment.save()
        _copy_access_rules(team_id, "experiment", original.id, new_experiment.id, acting_user_id=acting_user_id)

        for link, target in saved_metric_targets:
            # The through row carries metadata, so the link is created by hand rather than
            # through experiment.saved_metrics.add.
            ExperimentToSavedMetric.objects.create(
                experiment=new_experiment,
                saved_metric=target,
                metadata=copy.deepcopy(link.metadata),
            )

        original.stats_config = {**(original.stats_config or {}), "migrated_to": new_experiment.id}
        original.save(update_fields=["stats_config"])

        return ExperimentMigration(
            experiment=new_experiment,
            already_migrated=False,
            migrated_saved_metric_ids=migrated_saved_metric_ids,
        )


def _copy_access_rules(team_id: int, resource: str, from_id: int, to_id: int, *, acting_user_id: int | None) -> None:
    """Give the copy the object access rules of its source, so a member the source hides from can't read the copy.

    Rules are kept per environment, and a project's objects are read from all of its environments.
    """
    for environment_id in _project_environment_ids(team_id):
        if not object_has_access_rules(team_id=environment_id, resource=resource, resource_id=str(from_id)):
            continue
        if acting_user_id is not None and not can_write_access_rules(team_id=environment_id, user_id=acting_user_id):
            raise LegacyMigrationError(
                "Terraform manages the access rules of this project, so the copy can't get the access rules "
                f"of {resource} {from_id}"
            )
        try:
            copy_object_access_rules(
                team_id=environment_id, resource=resource, from_resource_id=str(from_id), to_resource_id=str(to_id)
            )
        except InvalidObjectAccessControlError as e:
            raise LegacyMigrationError(f"The access rules of {resource} {from_id} can't be copied: {e}") from e


def _reconcile_access_rules(
    team_id: int, resource: str, from_id: int, to_id: int, *, acting_user_id: int | None
) -> None:
    """Copy the source's rules to a copy made before migration copied them. Rules set on the copy stay."""
    if any(
        object_has_access_rules(team_id=environment_id, resource=resource, resource_id=str(to_id))
        for environment_id in _project_environment_ids(team_id)
    ):
        return
    _copy_access_rules(team_id, resource, from_id, to_id, acting_user_id=acting_user_id)


def _project_environment_ids(team_id: int) -> list[int]:
    project_id = Team.objects.values_list("project_id", flat=True).get(id=team_id)
    return list(Team.objects.filter(project_id=project_id).order_by("id").values_list("id", flat=True))


def _get_effective_saved_metrics(
    original: Experiment, team_id: int, *, migrate_shared_metrics: bool, acting_user_id: int | None
) -> tuple[list[tuple[ExperimentToSavedMetric, ExperimentSavedMetric]], list[int]]:
    """Pick the shared metric each link should point at, migrating legacy ones when allowed."""
    # Ordered, because the links are what puts the shared metrics in order on the experiment.
    links = list(
        ExperimentToSavedMetric.objects.filter(experiment=original).select_related("saved_metric").order_by("id")
    )
    already_migrated: dict[int, ExperimentSavedMetric] = {}
    blocked_by_id: dict[int, ExperimentSavedMetric] = {}
    for link in links:
        metric = link.saved_metric
        if not saved_metric_has_legacy_query(metric):
            continue
        if target := _migrated_target(metric, team_id):
            _reconcile_access_rules(
                team_id, "experiment_saved_metric", metric.id, target.id, acting_user_id=acting_user_id
            )
            already_migrated[metric.id] = target
        else:
            blocked_by_id[metric.id] = metric
    blocked = list(blocked_by_id.values())

    if blocked and not migrate_shared_metrics:
        names = ", ".join(f'"{metric.name}" (id {metric.id})' for metric in blocked)
        raise LegacyMigrationError(f"Migrate these shared metrics first, then migrate the experiment: {names}")

    # In id order, so two experiments sharing these metrics can't migrate into a deadlock.
    replacements = {
        metric.id: migrate_saved_metric(metric.id, team_id, acting_user_id=acting_user_id)
        for metric in sorted(blocked, key=lambda metric: metric.id)
    }
    migrated_ids = [metric.id for metric in replacements.values()]

    targets = [(link, _target_metric(link.saved_metric, {**already_migrated, **replacements})) for link in links]
    return targets, migrated_ids


def _target_metric(metric: ExperimentSavedMetric, targets: dict[int, ExperimentSavedMetric]) -> ExperimentSavedMetric:
    if not saved_metric_has_legacy_query(metric):
        return metric
    return targets[metric.id]


def _migrated_target(metric: ExperimentSavedMetric, team_id: int) -> ExperimentSavedMetric | None:
    """The new-engine copy this legacy shared metric already has, if it still exists.

    The pointer outlives a hard delete of its target, so a stale one counts as unmigrated and the
    metric is migrated again. Reading it as a live id instead blocks every later migration.
    """
    migrated_to = (metric.metadata or {}).get("migrated_to")
    if not migrated_to:
        return None
    return ExperimentSavedMetric.objects.filter(pk=migrated_to, team_id=team_id).first()


def _prepare_metrics(
    metrics: list[dict], role: MetricRole, calculation_settings: ExperimentCalculationSettings
) -> list[dict]:
    """Give each converted metric the uuid and fingerprint the new engine writes on create.

    The conversion drops the legacy uuid and never had a fingerprint. Results, reorders and the
    activity log all key on the uuid, so a metric without one has no identity in the new engine.
    """
    for metric in metrics:
        metric["uuid"] = str(uuid4())
    return stamp_calculation_keys(metrics, role, calculation_settings)
