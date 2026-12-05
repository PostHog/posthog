"""A scanner's lifecycle events and its delete, shared by the API, the assistant tools and experiment launch."""

from typing import Any

from django.db import transaction

from products.alerts.backend.facade.destinations import soft_delete_alert_destinations_for_alerts
from products.replay_vision.backend.alert_destinations import VISION_ALERT_EVENT_IDS
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.models.replay_scanner_sweep_state import load_sweep_state_or_default
from products.replay_vision.backend.models.vision_alert import VisionAlertConfiguration
from products.replay_vision.backend.scanner_query import SCANNER_QUERY_FILTER_KEYS
from products.replay_vision.backend.scout_source import SCOUT_SOURCE_PRODUCT
from products.signals.backend.facade import api as signals_facade

SCANNER_DELETED_EVENT = "replay_vision_scanner_deleted"


def scanner_lifecycle_properties(scanner: ReplayScanner) -> dict[str, Any]:
    """Config choices at save time, so launch dashboards can see whether the defaults get changed.
    Filter *values* stay out: they can carry customer data (URLs, emails)."""
    query = scanner.query if isinstance(scanner.query, dict) else {}
    load_sweep_state_or_default(scanner)
    estimate = scanner.sweep_state.estimated_monthly_observations
    experiment_scope = scanner.experiment_scope()
    return {
        "scanner_id": str(scanner.id),
        "scanner_type": scanner.scanner_type,
        "model": scanner.model,
        # The model's price, so experiments on the model picker can compare spend without joining a price table.
        "credits_per_observation": observation_credits_for_model(scanner.model),
        "sampling_rate": scanner.sampling_rate,
        "enabled": scanner.enabled,
        # An experiment scope narrows the population server-side, so it counts as filtered; the
        # separate flag keeps experiment-scoped scanners countable apart from hand-filtered ones.
        "has_filters": any(query.get(key) for key in SCANNER_QUERY_FILTER_KEYS) or bool(experiment_scope),
        "has_experiment_targeting": bool(experiment_scope),
        # True when the prompt is a stock template's word for word, so a creation-flow experiment can
        # tell a scanner tailored to the team from a template saved with its defaults.
        # Spend choices, so analytics can count free-only scanners and capped ones.
        "free_only": scanner.free_only,
        "has_credit_limit": scanner.credit_limit is not None,
        "estimated_monthly_observations": estimate,
        "estimated_monthly_credits": (
            estimate * observation_credits_for_model(scanner.model) if estimate is not None else None
        ),
        "team_id": scanner.team_id,
        "organization_id": str(scanner.team.organization_id),
    }


def delete_scanner(scanner: ReplayScanner) -> dict[str, Any]:
    """Delete the scanner with its observations, alerts and scouts, and return the properties of the event the caller reports."""
    # Read before the delete, which clears the fields the properties come from.
    properties = scanner_lifecycle_properties(scanner)
    with transaction.atomic():
        delete_scanner_alert_destinations(scanner)
        delete_scanner_scouts(scanner)
        scanner.delete()
    return properties


def delete_scanner_alert_destinations(scanner: ReplayScanner) -> None:
    """Soft-delete the HogFunction destinations of the scanner's alerts, which the alert cascade cannot reach."""
    # Alerts and their destinations live on the canonical team.
    team_id = scanner.team.parent_team_id or scanner.team_id
    # Scanner first, as the delete receiver locks it; NO KEY UPDATE lets child inserts' foreign-key checks through, so a cascade cannot deadlock with them.
    list(ReplayScanner.all_origins.select_for_update(no_key=True).filter(pk=scanner.pk).values_list("pk", flat=True))
    # Locked against an alert's own delete and destination adds, in the id order the alert dispatch uses; an alert created after this query is not covered.
    alert_ids = [
        str(alert_id)
        for alert_id in VisionAlertConfiguration.objects.for_team(team_id, canonical=True)
        .filter(scanner_id=scanner.pk)
        .order_by("id")
        .select_for_update(no_key=True)
        .values_list("id", flat=True)
    ]
    if alert_ids:
        soft_delete_alert_destinations_for_alerts(
            team_id=team_id, alert_ids=alert_ids, allowed_event_ids=VISION_ALERT_EVENT_IDS
        )


def delete_scanner_scouts(scanner: ReplayScanner) -> None:
    """Retire every scout recorded against the scanner.

    Signals runs a scout on schedule whether or not its source still exists, so a scout left behind
    keeps spending credits on a scanner nobody can see.
    """
    # Scouts live on the canonical team, so their skills are archived there too.
    team = scanner.team.parent_team or scanner.team
    for scout in signals_facade.scouts_for_source(scanner.team_id, SCOUT_SOURCE_PRODUCT, str(scanner.id)):
        signals_facade.delete_scout_for_source(
            team=team, source_product=SCOUT_SOURCE_PRODUCT, config_id=scout.config_id
        )
