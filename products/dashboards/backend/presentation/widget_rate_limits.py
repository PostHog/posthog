"""Rate limits that a product puts on running its own widget type, on top of the dashboard widget throttles."""

from collections.abc import Callable, Mapping
from functools import cache

from rest_framework.request import Request
from rest_framework.views import APIView

from posthog.products import load_product_modules

from products.dashboards.backend.facade.widgets import widget_catalog

WidgetRateLimit = Callable[[Request, APIView], str | None]

RATE_LIMITS_MODULE = "widget_rate_limits"
RATE_LIMITS_ATTRIBUTE = "WIDGET_RATE_LIMITS"


class WidgetRateLimitRegistryError(Exception):
    pass


@cache
def _load_rate_limits() -> Mapping[str, WidgetRateLimit]:
    """Every rate limit a product declares in `backend/widget_rate_limits.py`, keyed by widget type.

    Dashboards imports no product by name, so a product's throttles stay out of its facade.
    A product may only limit the widget types it owns, so one product can't throttle another's widgets.
    A broken declaration raises instead of letting the widget run unthrottled.
    """
    owners = {entry.widget_type: entry.group_id for entry in widget_catalog()}
    rate_limits: dict[str, WidgetRateLimit] = {}
    for module in load_product_modules(RATE_LIMITS_MODULE):
        product = module.__name__.split(".")[1]
        declared = getattr(module, RATE_LIMITS_ATTRIBUTE, None)
        if not isinstance(declared, Mapping):
            raise WidgetRateLimitRegistryError(f"{module.__name__}.{RATE_LIMITS_ATTRIBUTE} must map widget types")
        for widget_type, rate_limit in declared.items():
            if owners.get(widget_type) != product or not callable(rate_limit):
                raise WidgetRateLimitRegistryError(
                    f"{module.__name__} declares {widget_type!r}, which is not a widget type {product} owns, with a callable"
                )
            if widget_type in rate_limits:
                raise WidgetRateLimitRegistryError(
                    f"{module.__name__} declares a second rate limit for {widget_type!r}"
                )
            rate_limits[widget_type] = rate_limit
    return rate_limits


def get_widget_rate_limit_error(widget_type: str, request: Request, view: APIView) -> str | None:
    """Why the product that owns this widget type refuses the run, or None when no product limits it."""
    rate_limit = _load_rate_limits().get(widget_type)
    return rate_limit(request, view) if rate_limit is not None else None
