"""Analytics properties and best-effort side effects around a scanner's create, save and delete."""

from typing import Any, cast

import structlog
from loginas.utils import is_impersonated_session
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.schema import ProductIntentContext, ProductKey

from posthog.event_usage import get_request_analytics_properties
from posthog.exceptions_capture import capture_exception
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.models.team import Team
from posthog.models.user import User

from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.core.metrics import record_estimate_outcome
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.queries import (
    SAVE_ESTIMATE_BUDGET,
    is_experiment_linkage_unresolved,
    refresh_scanner_estimate,
)
from products.replay_vision.backend.queries.filter_errors import filter_error_message
from products.replay_vision.backend.scanner_query import SCANNER_QUERY_FILTER_KEYS

logger = structlog.get_logger(__name__)


def _register_replay_vision_intent(
    request: Request,
    team: Team,
    context: ProductIntentContext,
    metadata: dict[str, Any],
) -> None:
    # Call at most once per request: register() writes a row every time, and a bulk scan can carry
    # hundreds of session ids.
    # Staff impersonating a customer is not the team's intent, so skip rather than fail the request.
    if is_impersonated_session(request):
        return
    # Best-effort: the scan or create already happened, so a failure must not 500 and invite a retry.
    try:
        ProductIntent.register(
            team=team,
            product_type=ProductKey.REPLAY_VISION,
            context=context,
            user=cast(User, request.user),
            metadata={**get_request_analytics_properties(request), **metadata},
        )
    except Exception as e:
        capture_exception(e)


def scanner_lifecycle_properties(scanner: ReplayScanner) -> dict[str, Any]:
    """Config choices at save time, so launch dashboards can see whether the defaults get changed.
    Filter *values* stay out: they can carry customer data (URLs, emails)."""
    query = scanner.query if isinstance(scanner.query, dict) else {}
    estimate = scanner.estimated_monthly_observations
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


SCANNER_DELETED_EVENT = "replay_vision_scanner_deleted"


def delete_scanner(scanner: ReplayScanner) -> dict[str, Any]:
    """Delete the scanner with its observations, and return the properties of the event the caller reports."""
    # Read before the delete, which clears the fields the properties come from.
    properties = scanner_lifecycle_properties(scanner)
    scanner.delete()
    return properties


def _refresh_estimate_fail_soft(scanner: ReplayScanner) -> None:
    # The estimate is advisory — never fail a scanner save over it, and keep the save's latency tail short.
    try:
        refresh_scanner_estimate(scanner, budget=SAVE_ESTIMATE_BUDGET)
    except (ValidationError, PermissionDenied) as error:
        if is_experiment_linkage_unresolved(scanner, error):
            # The experiment targeting cannot resolve an exposed population, most often the draft
            # a wizard creates next to the scanner. The hourly refresher retries, and the outcome
            # counter keeps the skip visible from the first save. `reason` takes `detail` because
            # a DRF ValidationError stringifies as an ErrorDetail list.
            record_estimate_outcome("experiment_linkage_unresolved")
            logger.info(
                "replay_vision.estimate_linkage_unresolved",
                scanner_id=str(scanner.id),
                reason=error.detail,
            )
        else:
            # The scanner's own query no longer builds, for example a deleted action or a bad
            # cohort reference. No launch heals that, so keep it in error tracking.
            logger.exception("replay_vision.estimate_refresh_failed", scanner_id=str(scanner.id))
    except Exception as error:
        message = filter_error_message(error)
        if message is None:
            logger.exception("replay_vision.estimate_refresh_failed", scanner_id=str(scanner.id))
        else:
            # The first sweep records it on the scanner, since the estimate's wider query can fail
            # where the sweep's does not.
            record_estimate_outcome("filter_error")
            logger.warning("replay_vision.estimate_filter_error", scanner_id=str(scanner.id), reason=message)
    else:
        record_estimate_outcome("refreshed")
