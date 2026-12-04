from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from django.core.cache import cache

import structlog
from prometheus_client import Counter

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.llm.gateway_client import Product

logger = structlog.get_logger(__name__)

GATEWAY_MODEL_LISTING_FETCHES = Counter(
    "posthog_tasks_gateway_model_listing_fetches_total",
    "Fetches of the AI gateway model listing by outcome (ok/empty/failed)",
    labelnames=["outcome"],
)

_CACHE_KEY_PREFIX = "tasks:llm_gateway_models:v3"
_LAST_GOOD_CACHE_KEY_PREFIX = "tasks:llm_gateway_models:v3:last_good"
_REFRESH_CLAIM_KEY_PREFIX = "tasks:llm_gateway_models:refreshing"
_CACHE_TTL_SECONDS = 30 * 60
_NEGATIVE_CACHE_TTL_SECONDS = 30
_LAST_GOOD_TTL_SECONDS = 24 * 60 * 60
_REFRESH_CLAIM_SECONDS = 10
_FETCH_TIMEOUT_SECONDS = 3.0
_TOKENS_PER_MTOK = 1_000_000


@frozen
class GatewayModel:
    id: str
    owned_by: str
    context_window: int
    name: str = ""
    family: str = ""
    release_date: str = ""
    reasoning_efforts: tuple[str, ...] | None = None
    api_shapes: tuple[str, ...] = ()
    input_per_mtok: float | None = None
    output_per_mtok: float | None = None


def _text(row: Any, field: str) -> str:
    value = getattr(row, field, None)
    return value if isinstance(value, str) else ""


def _texts(values: Any) -> tuple[str, ...]:
    return tuple(value for value in values if isinstance(value, str)) if isinstance(values, list) else ()


_NOT_DESCRIBED: Any = object()


def _reasoning_efforts(row: Any) -> tuple[str, ...] | None:
    reasoning = getattr(row, "reasoning", _NOT_DESCRIBED)
    if reasoning is _NOT_DESCRIBED:
        return None
    return _texts(reasoning.get("efforts")) if isinstance(reasoning, dict) else ()


def _per_mtok(row: Any, field: str) -> float | None:
    pricing = getattr(row, "pricing", None)
    per_token = pricing.get(field) if isinstance(pricing, dict) else None
    if not isinstance(per_token, str | int | float) or isinstance(per_token, bool):
        return None
    try:
        return float(Decimal(str(per_token)) * _TOKENS_PER_MTOK)
    except InvalidOperation:
        return None


def _gateway_model(row: Any) -> GatewayModel:
    context_window = getattr(row, "context_window", 0)
    return GatewayModel(
        id=row.id,
        owned_by=_text(row, "owned_by"),
        context_window=context_window if isinstance(context_window, int) else 0,
        name=_text(row, "name"),
        family=_text(row, "family"),
        release_date=_text(row, "release_date"),
        reasoning_efforts=_reasoning_efforts(row),
        api_shapes=_texts(getattr(row, "api_shapes", None)),
        input_per_mtok=_per_mtok(row, "prompt"),
        output_per_mtok=_per_mtok(row, "completion"),
    )


def _cache_quietly(key: str, value: tuple[GatewayModel, ...], timeout: int) -> None:
    try:
        cache.set(key, value, timeout=timeout)
    except Exception:
        logger.exception("tasks_llm_gateway_models_cache_write_failed", cache_key=key)


def _last_good(product: Product) -> tuple[GatewayModel, ...]:
    try:
        return cache.get(f"{_LAST_GOOD_CACHE_KEY_PREFIX}:{product}") or ()
    except Exception:
        return ()


def _cached(cache_key: str) -> tuple[GatewayModel, ...] | None:
    try:
        return cache.get(cache_key)
    except Exception:
        logger.exception("tasks_llm_gateway_models_cache_read_failed", cache_key=cache_key)
        return None


def cached_gateway_models(product: Product) -> tuple[GatewayModel, ...]:
    cached = _cached(f"{_CACHE_KEY_PREFIX}:{product}")
    return cached if cached is not None else _last_good(product)


def known_gateway_models(product: Product) -> tuple[GatewayModel, ...]:
    return cached_gateway_models(product) or list_gateway_models(product)


def _fetch(product: Product) -> tuple[GatewayModel, ...]:
    from posthog.llm.gateway_client import build_openai_client  # noqa: PLC0415 — keeps the LLM SDKs off startup paths

    # The SDK's own retry sleeps for as long as a `Retry-After` header asks, up to a minute.
    models = build_openai_client(ai_product=product).with_options(timeout=_FETCH_TIMEOUT_SECONDS, max_retries=0).models
    try:
        page = models.list()
    except Exception:
        page = models.list()
    return tuple(_gateway_model(row) for row in page.data if getattr(row, "allowed", None) is not False)


def _can_fetch() -> bool:
    from posthog.llm.gateway_client import openai_gateway_configured  # noqa: PLC0415

    return openai_gateway_configured()


def _claims_refresh(product: Product) -> bool:
    try:
        return cache.add(f"{_REFRESH_CLAIM_KEY_PREFIX}:{product}", True, timeout=_REFRESH_CLAIM_SECONDS)
    except Exception:
        return True


def list_gateway_models(product: Product) -> tuple[GatewayModel, ...]:
    cache_key = f"{_CACHE_KEY_PREFIX}:{product}"
    cached = _cached(cache_key)
    if cached is not None:
        return cached

    last_good = _last_good(product)
    if not _can_fetch():
        return last_good
    if last_good and not _claims_refresh(product):
        return last_good

    try:
        models = _fetch(product)
    except Exception:
        GATEWAY_MODEL_LISTING_FETCHES.labels(outcome="failed").inc()
        logger.exception("tasks_llm_gateway_models_fetch_failed", gateway_product=product)
        models = ()
    else:
        GATEWAY_MODEL_LISTING_FETCHES.labels(outcome="ok" if models else "empty").inc()

    if not models:
        _cache_quietly(cache_key, last_good, _NEGATIVE_CACHE_TTL_SECONDS)
        return last_good

    _cache_quietly(cache_key, models, _CACHE_TTL_SECONDS)
    _cache_quietly(f"{_LAST_GOOD_CACHE_KEY_PREFIX}:{product}", models, _LAST_GOOD_TTL_SECONDS)
    return models
