from collections.abc import Callable
from dataclasses import replace
from datetime import date
from functools import partial
from time import monotonic

from pydantic import TypeAdapter

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.models import Team, User

from products.customer_analytics.backend.facade.api import get_key_metrics
from products.highlights.backend.facade import contracts as highlight_contracts

from ..temporal.inputs import PinnedNumber, ResolvePinsInputs, ResolvePinsResult
from .highlight_types import Context
from .pulse_pins import INSIGHT_PREFIX, required_scopes
from .today_highlights.key_metrics import tile
from .today_highlights.routine import dashboard_tile_metric, insight_metric

PINNED_METRICS = TypeAdapter(list[highlight_contracts.HighlightMetric])
PIN_SECONDS = 150


def resolve_pins(
    inputs: ResolvePinsInputs, publish: Callable[[highlight_contracts.HighlightMetric], None] | None = None
) -> ResolvePinsResult:
    context = Context(
        Team.objects.get(id=inputs.team_id),
        User.objects.get(id=inputs.user_id),
        date.fromisoformat(inputs.local_day),
        None if inputs.scopes is None else frozenset(inputs.scopes),
    )
    metrics: list[highlight_contracts.HighlightMetric] = []
    deadline = monotonic() + PIN_SECONDS
    with tags_context(product=Product.TODAY, feature=Feature.QUERY, team_id=context.team.id):
        for pin in inputs.pins:
            if not pin.key.startswith(INSIGHT_PREFIX) or not context.allows(
                *required_scopes(pin.key, pin.dashboard_id)
            ):
                continue
            if monotonic() >= deadline:
                context.failures.append(pin.key)
                continue
            metric = context.guard(f"pinned {pin.key}", partial(_insight, context, pin, deadline), None)
            if metric is not None:
                metrics.append(replace(metric, reason=None))
                if publish is not None:
                    publish(metrics[-1])
        key_metrics = [pin.key for pin in inputs.pins if not pin.key.startswith(INSIGHT_PREFIX)]
        if key_metrics and context.allows("customer_analytics:read"):
            found = context.guard(
                "pinned key metrics", partial(get_key_metrics, team=context.team, user=context.user), None
            )
            if found is None:
                context.failures.append("pinned key metrics")
            by_key = {metric.key: metric for metric in found or []}
            for key in key_metrics:
                if key in by_key:
                    metrics.append(replace(tile(by_key[key]), reason=None))
                    if publish is not None:
                        publish(metrics[-1])
    return ResolvePinsResult(
        found=PINNED_METRICS.dump_json(metrics).decode(),
        failed=bool(context.failures) or monotonic() >= deadline,
    )


def _insight(context: Context, pin: PinnedNumber, deadline: float) -> highlight_contracts.HighlightMetric | None:
    short_id = pin.key.removeprefix(INSIGHT_PREFIX)
    if pin.dashboard_id is not None:
        return dashboard_tile_metric(context, pin.dashboard_id, short_id, blocking=True, wait_until=deadline)
    return insight_metric(context, short_id, blocking=True, wait_until=deadline)
