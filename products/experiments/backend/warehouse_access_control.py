import json
from typing import Any

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.hogql.database.database import Database

from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team
from posthog.models.user import User

from products.experiments.backend.health.metric_compiles import (
    MetricCompileOutcome,
    MetricCompileProblem,
    MetricCompiler,
)
from products.experiments.backend.metric_calculation.config import analytical_definition
from products.experiments.backend.metric_resolution import is_scheduled_metric, metric_dict_uses_warehouse_native_source
from products.experiments.backend.metric_utils import collect_metric_warehouse_tables
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.warehouse_timestamp_validation import enforce_warehouse_metric_timestamp_types


def validate_warehouse_metrics(metrics: list[dict[str, Any]], *, team: Team, user: Any) -> None:
    """Check the warehouse tables a metric uses before it is saved: access first, then column types.

    Raise PermissionDenied if a metric uses an ExperimentDataWarehouseNode whose warehouse table
    or view the user can't access. Background recomputes bypass warehouse access control (they
    run without a request user), so access must be enforced when the metric is created or
    updated — otherwise an inaccessible table would be saved and only fail later, during
    recalculation. The access decision is delegated to the HogQL database build (the same code
    that enforces warehouse access at query time) rather than re-derived here.

    Raise ValidationError if a metric's timestamp_field is not a date or datetime column, so the
    metric does not save and then fail on every recalculation.
    """
    table_names = collect_metric_warehouse_tables(metrics)
    if not table_names:
        # No warehouse nodes in the metric — skip the database build.
        return

    # Synthetic principals (project secret API keys) and anonymous/userless callers bypass warehouse
    # access control at query time, so there's nothing to enforce against for them.
    is_user = isinstance(user, User)
    database = Database.create_for(
        team=team, user=user if is_user else None, bypass_warehouse_access_control=not is_user
    )
    if is_user:
        blocked = sorted(name for name in table_names if database.is_table_access_denied(name))
        if blocked:
            raise PermissionDenied("You don't have access to data warehouse table(s): " + ", ".join(blocked))

    enforce_warehouse_metric_timestamp_types(metrics, database)


def changed_metric_definitions(
    previous: list[dict[str, Any]], current: list[dict[str, Any]], *, exposure_changed: bool
) -> list[dict[str, Any]]:
    """The metrics in `current` whose query can read a table that `previous` didn't read."""
    if exposure_changed:
        return current
    known = {_query_fingerprint(definition) for definition in previous}
    return [definition for definition in current if _query_fingerprint(definition) not in known]


def _query_fingerprint(definition: dict[str, Any]) -> str:
    return json.dumps(analytical_definition(definition), sort_keys=True, default=str)


def enforce_metrics_compile(experiment: Experiment, definitions: list[dict[str, Any]], *, user: Any) -> None:
    """Compile each metric that recalculation runs as `user`, because recalculation bypasses warehouse access control.

    Raise PermissionDenied when the user can't read a table the query reads, and ValidationError for any other
    compile error.
    """
    team_config = get_or_create_team_extension(experiment.team, TeamExperimentsConfig)
    compiler = (
        MetricCompiler(experiment, team_config=team_config, user=user)
        if isinstance(user, User)
        else MetricCompiler.without_reader(experiment, team_config=team_config)
    )
    for definition in definitions:
        if not is_scheduled_metric(definition) or metric_dict_uses_warehouse_native_source(definition):
            continue
        match compiler.compile(definition):
            case MetricCompileOutcome.COMPILES:
                continue
            case MetricCompileOutcome.NO_ACCESS:
                raise PermissionDenied("You don't have access to a data warehouse table that this metric reads.")
            case MetricCompileOutcome.EXPOSURE_QUERY_FAILS:
                raise ValidationError(
                    "The exposure criteria or the project's test account filters can't be calculated."
                )
            case MetricCompileProblem(message=message):
                name = definition.get("name")
                subject = f'The metric "{name}"' if name else "A metric"
                raise ValidationError(f"{subject} can't be calculated: {message}")
