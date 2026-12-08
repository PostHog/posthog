"""The comparisons with stored values that an insight check asks for in its `source_detail`, run after its record.

A comparison can spend a minute building stored values, and it decides nothing, so a check that ran it
would hold back its own notification. The check only attaches what to compare. The evaluation workflow
takes that off before the record, and once the check's deliveries have started, it starts the
comparisons in a workflow of their own. This module has no Django imports, so the workflow can call it.
"""

from dataclasses import asdict, replace
from datetime import timedelta
from typing import Any, Final

from temporalio.converter import value_to_type

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.contracts import PlatformAlertOutcome

PRECOMPUTE_COMPARISON_WORKFLOW: Final = "insight-alert-series-values-shadow"
# Never recorded: the evaluation workflow takes it off every outcome before the record.
SHADOW_REQUESTS_KEY: Final = "series_values_shadow_requests"

SHADOW_BUILD_BUDGET_SECONDS: Final = 60
# The comparison reads only stored rows, after the build. The cap keeps a slow read inside the margin below.
SHADOW_READ_MAX_SECONDS: Final = 10
# The build can pass its budget by the time it takes to print one INSERT, and the read follows it, so the
# attempt needs more than the budget left.
SHADOW_ATTEMPT_MARGIN_SECONDS: Final = 30
SHADOW_ATTEMPT_SECONDS: Final = SHADOW_BUILD_BUDGET_SECONDS + SHADOW_READ_MAX_SECONDS + SHADOW_ATTEMPT_MARGIN_SECONDS
# A comparison that waits this long for a worker starts without the time it needs and records that, rather
# than holding a query slot past its attempt.
SHADOW_QUEUE_TOLERANCE: Final = timedelta(minutes=1)
SHADOW_START_TO_CLOSE: Final = timedelta(seconds=SHADOW_ATTEMPT_SECONDS) + SHADOW_QUEUE_TOLERANCE
SHADOW_EXECUTION_TIMEOUT: Final = SHADOW_START_TO_CLOSE + timedelta(minutes=1)
# A request rides in its check's own evaluation result, which Temporal rejects above about 2 MiB. A long
# live series past this size would fail the check itself, so its comparison is skipped instead.
SHADOW_REQUEST_MAX_BYTES: Final = 256 * 1024


@frozen
class PrecomputeComparisonThreshold:
    config: dict[str, Any]
    condition: dict[str, Any]
    configuration: dict[str, Any]
    evaluation_delay_intervals: int


@frozen
class PrecomputeComparisonRequest:
    """One comparison a check asked for, with the live values the check decided on."""

    alert_id: str
    calculation_interval: str | None
    created_by_id: int | None
    alert_kind: str
    query: dict[str, Any]
    filters_override: dict[str, Any] | None
    live_days: tuple[str, ...]
    live_values: tuple[float, ...]
    live_cached: bool | None
    live_duration_ms: int | None
    not_served_reason: str | None = None
    partly_served: bool = False
    threshold: PrecomputeComparisonThreshold | None = None


@frozen
class PrecomputeComparisonInputs:
    """The comparisons of one recorded check."""

    team_id: int
    configuration_id: str
    evaluation_key: str
    requests: tuple[PrecomputeComparisonRequest, ...]


def with_shadow_requests(
    outcome: PlatformAlertOutcome, requests: tuple[PrecomputeComparisonRequest, ...]
) -> PlatformAlertOutcome:
    """The outcome with the comparisons on its first group. An outcome with no group cannot carry them."""
    if not requests or not outcome.groups:
        return outcome
    first, *rest = outcome.groups
    detail = {**first.source_detail, SHADOW_REQUESTS_KEY: [asdict(request) for request in requests]}
    return replace(outcome, groups=(replace(first, source_detail=detail), *rest))


def without_shadow_requests(
    team_id: int, outcomes: tuple[PlatformAlertOutcome, ...]
) -> tuple[tuple[PlatformAlertOutcome, ...], tuple[PrecomputeComparisonInputs, ...]]:
    """The outcomes without their comparisons, and the comparisons to start once the outcomes are recorded."""
    stripped: list[PlatformAlertOutcome] = []
    shadows: list[PrecomputeComparisonInputs] = []
    for outcome in outcomes:
        requests: list[PrecomputeComparisonRequest] = []
        groups = []
        for group in outcome.groups:
            if SHADOW_REQUESTS_KEY not in group.source_detail:
                groups.append(group)
                continue
            requests.extend(
                value_to_type(PrecomputeComparisonRequest, raw) for raw in group.source_detail[SHADOW_REQUESTS_KEY]
            )
            detail = {key: value for key, value in group.source_detail.items() if key != SHADOW_REQUESTS_KEY}
            groups.append(replace(group, source_detail=detail))
        if not requests:
            stripped.append(outcome)
            continue
        stripped.append(replace(outcome, groups=tuple(groups)))
        shadows.append(
            PrecomputeComparisonInputs(
                team_id=team_id,
                configuration_id=str(outcome.configuration_id),
                evaluation_key=outcome.evaluation_key,
                requests=tuple(requests),
            )
        )
    return tuple(stripped), tuple(shadows)
