"""Persisting a scanner's projected monthly volume. The estimate query itself lives in `queries/` and stores no
scanner state."""

from typing import Any

from django.utils import timezone

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import tags_context

from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.models.replay_scanner_sweep_state import (
    ReplayScannerSweepState,
    update_sweep_state_if_scanners_match,
)
from products.replay_vision.backend.queries.scanner_volume_estimate import (
    BATCH_ESTIMATE_BUDGET,
    EstimateBudget,
    estimate_scanner_session_volume,
    project_monthly_observations,
)
from products.replay_vision.backend.scope.load import scope_for


def refresh_scanner_estimate(
    scanner: ReplayScanner,
    *,
    budget: EstimateBudget = BATCH_ESTIMATE_BUDGET,
    ch_user: ClickHouseUser = ClickHouseUser.APP,
) -> None:
    """Recompute and persist the scanner's projected monthly volume. Raises on failure; callers decide severity."""
    # An attempt is the query starting, not how it ends: a worker killed mid-query must still back off.
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(estimate_attempted_at=timezone.now())
    # Scoped, not tag_queries: a bare tag on the worker thread would leak onto later queries and
    # charge other scanners' reads to this one in the meter. Previews stay untagged (no scanner yet).
    with tags_context(scanner_id=str(scanner.pk)):
        estimate = estimate_scanner_session_volume(
            team=scanner.team,
            query=scanner.targeted_recordings_query(),
            # The refresher has no request; the creator is the same principal the sweep scans as.
            user=scanner.created_by,
            budget=budget,
            ch_user=ch_user,
        )
    # Balanced sampling redistributes rather than shrinks the budget (VariantSamplingPlan.
    # effective_rate always equals the configured rate), so the projection is the same with
    # balancing on or off and needs no plan here.
    projection = project_monthly_observations(estimate, scanner.sampling_rate)
    estimated_at = timezone.now()
    # Filtered write so a config edit racing the (slow) estimate query can't get stamped fresh with stale numbers.
    # JSONField quirk: `field=None` filters for JSON null, not SQL NULL, so the no-targeting case needs isnull.
    guard_fields: dict[str, Any] = (
        {"experiment_targeting__isnull": True}
        if scanner.experiment_targeting is None
        else {"experiment_targeting": scanner.experiment_targeting}
    )
    if scanner.scanner_type == ScannerType.EXPERIMENT:
        # The experiment type keeps its scope in scanner_config, so a racing config edit must
        # invalidate the stamp the way an experiment_targeting edit does for the other types.
        guard_fields["scanner_config"] = scanner.scanner_config
    updated = update_sweep_state_if_scanners_match(
        ReplayScanner.objects.filter(
            pk=scanner.pk,
            query=scanner.query,
            sampling_rate=scanner.sampling_rate,
            **guard_fields,
        ),
        estimated_monthly_observations=projection,
        estimated_at=estimated_at,
    )
    if updated:
        scanner.sweep_state.estimated_monthly_observations = projection
        scanner.sweep_state.estimated_at = estimated_at


def is_experiment_linkage_unresolved(scanner: ReplayScanner, error: Exception) -> bool:
    """True when an estimate failure means the scanner's experiment targeting cannot resolve an
    exposed population: a draft that has not launched, a deleted or group-aggregated experiment,
    no variants, a renamed variant, exposures still computing, or lost creator access. False when
    the scanner's own query is what fails to build, for example a deleted action or a bad cohort
    reference; no launch heals that, so callers keep it on their error path. Both groups raise
    the same DRF ValidationError type inside the recordings query, so this re-resolves the
    linkage to tell them apart. The extra resolution runs on the failure path only."""
    scope = scope_for(scanner)
    if scope is None:
        return False
    experiment_id = scope.settings.experiment_id
    if isinstance(error, PermissionDenied):
        # Only the exposure access check raises PermissionDenied inside the recordings query.
        return True
    # Deferred: the experiments facade imports posthog.api on init, which circles back into the
    # recordings query modules this package loads.
    from products.experiments.backend.facade.replay import resolve_exposure_linkage  # noqa: PLC0415

    try:
        resolve_exposure_linkage(
            scanner.team,
            experiment_id=experiment_id,
            # `scope_for` folds a legacy singular `variant` into the plural list.
            variant=None,
            variants=scope.settings.variants,
        )
    except ValidationError:
        return True
    except Exception:
        # The re-resolution failed on infrastructure. Callers treat that as the loud path.
        return False
    return False
