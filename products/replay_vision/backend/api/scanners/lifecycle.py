"""Best-effort side effects around a scanner's create and save through the API."""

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

from products.replay_vision.backend.core.metrics import record_estimate_outcome
from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.queries import SAVE_ESTIMATE_BUDGET
from products.replay_vision.backend.queries.filter_errors import filter_error_message
from products.replay_vision.backend.scanner_estimates import is_experiment_linkage_unresolved, refresh_scanner_estimate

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
