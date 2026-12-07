"""Run the competitor models the live read did not use, and capture each model's picks as one `$ai_generation`
in the team's project under the read's trace id. A person's later kind or status edit is captured against that
trace, so LLM analytics can score each model against what people decided.
"""

from __future__ import annotations

import time
import uuid
import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from django.conf import settings
from django.core.cache import caches

import structlog

from posthog.api.capture import capture_internal
from posthog.llm.gateway_client import build_anthropic_client, team_distinct_id
from posthog.temporal.ai_observability.team_capture import capture_ai_internal_for_team, get_team_api_token

from products.aeo.backend import jev
from products.aeo.backend.cache_aliases import SUGGESTION_CACHE_ALIAS
from products.aeo.backend.llm import answer_items
from products.aeo.backend.models import AEOBrand
from products.ml_inference.backend.facade.contracts import DEFAULT_DECISION_MODEL

logger = structlog.get_logger(__name__)

EVENT_SOURCE = "aeo_shadow"
HEURISTIC = "heuristic"
# One shadow run per team per hour: the suggestions page reloads often and the answer barely moves.
DEBOUNCE_SECONDS = 60 * 60
TRACE_TTL_SECONDS = 30 * 24 * 60 * 60

_CLAUDE_INSTRUCTIONS = """A team tracks how AI assistants talk about {site}. Below are companies the assistants' \
answers name. For each one, say whether it is a competitor of {site}: a company that sells a product or service a \
buyer of what {site} sells would consider instead. Publishers, communities, review sites, cloud or tooling vendors \
the site builds on, partners, integrations and unrelated companies are not competitors.

Companies:
{brands}

Answer with only a JSON array, one object per company, with the keys "domain" (string, as given) and \
"competitor" (true or false)."""

# A model's yes/no per domain, its probability per domain, and the token counts to put on the event.
type Picks = tuple[Mapping[str, bool], Mapping[str, float], Mapping[str, int]]
type BrandReview = dict[str, str | bool | None]


def queue(
    team_id: int, site: Mapping[str, str], brands: Sequence[jev.BrandInput], live_model: str, live: Mapping[str, bool]
) -> None:
    """Start a shadow run for this read unless one ran for the team within the debounce window. Never raises."""
    from products.aeo.backend.tasks.tasks import shadow_aeo_competitors_task  # noqa: PLC0415 -- import cycle

    cache = caches[SUGGESTION_CACHE_ALIAS]
    queued_key = f"aeo_shadow_queued:{team_id}"
    trace_id = str(uuid.uuid4())
    brand_rows = [{"name": b.name, "domain": b.domain} for b in brands]
    payload = {"trace_id": trace_id, "site": dict(site), "brands": brand_rows, "live_model": live_model, "live": live}
    try:
        if not brands or not cache.add(queued_key, 1, timeout=DEBOUNCE_SECONDS):
            return
        # Per brand, so a review is scored against the run that asked about that brand.
        cache.set_many({_trace_key(team_id, b.domain): trace_id for b in brands}, timeout=TRACE_TTL_SECONDS)
        shadow_aeo_competitors_task.delay(team_id, payload)
    except Exception:
        logger.warning("aeo_shadow_enqueue_failed", team_id=team_id, exc_info=True)
        try:
            cache.delete(queued_key)
        except Exception:
            pass


def _trace_key(team_id: int, domain: str) -> str:
    return f"aeo_shadow_trace:{team_id}:{domain}"


def run(team_id: int, payload: dict[str, Any]) -> None:
    """Capture one event per model, the live decision included. A model that fails is an error event."""
    trace_id, site, live_model = payload["trace_id"], payload["site"], payload["live_model"]
    brands = [jev.BrandInput(name=b["name"], domain=b["domain"]) for b in payload["brands"]]

    def jev_picks() -> Picks:
        found = jev.competitor_probabilities(team_id, site, brands, trace_id=trace_id, role="shadow")
        p = {b.domain: round(probability, 4) for b, probability in zip(brands, found)}
        return {domain: value >= jev.COMPETITOR_PROBABILITY for domain, value in p.items()}, p, {}

    def claude_picks() -> Picks:
        # The prompt holds the team's site and brands; the shadow events carry what analysis needs.
        client = build_anthropic_client(
            ai_product=jev.AI_PRODUCT, trace_id=trace_id, team_id=team_id, privacy_mode=True
        )
        listed = "\n".join(f"- {b.name} ({b.domain})" for b in brands)
        message = client.messages.create(
            model=settings.AEO_ANTHROPIC_MODEL,
            max_tokens=6000,
            messages=[{"role": "user", "content": _CLAUDE_INSTRUCTIONS.format(site=site["site"], brands=listed)}],
        )
        text = "".join(block.text for block in message.content if block.type == "text")
        said = {str(i.get("domain")): i.get("competitor") is True for i in answer_items(text) if isinstance(i, dict)}
        tokens = {"$ai_input_tokens": message.usage.input_tokens, "$ai_output_tokens": message.usage.output_tokens}
        return {b.domain: said.get(b.domain, False) for b in brands}, {}, tokens

    models: list[tuple[str, str, str, Callable[[], Picks]]] = [
        (live_model, "posthog", "live", lambda: (payload["live"], {}, {}))
    ]
    if live_model != DEFAULT_DECISION_MODEL:
        models.append((DEFAULT_DECISION_MODEL, "posthog", "shadow", jev_picks))
    models.append((settings.AEO_ANTHROPIC_MODEL, "anthropic", "shadow", claude_picks))
    for model, provider, role, picks in models:
        started = time.monotonic()
        extra: Mapping[str, Any]
        try:
            decisions, probabilities, extra = picks()
        except Exception as error:
            decisions, probabilities, extra = {}, {}, {"$ai_error": type(error).__name__}
        choices = [
            {"domain": b.domain, "competitor": decisions.get(b.domain), "p": probabilities.get(b.domain)}
            for b in brands
        ]
        properties = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": str(uuid.uuid5(uuid.UUID(trace_id), f"{model}:{role}")),
            "$ai_span_name": "aeo competitor confirmation",
            "$ai_model": model,
            "$ai_provider": provider,
            "$ai_latency": round(time.monotonic() - started, 3),
            "$ai_input": [{"role": "user", "content": {"site": site, "brands": payload["brands"]}}],
            # Per brand in `$ai_output_choices` for the LLM analytics UI, and in `aeo_decisions` for HogQL.
            "$ai_output_choices": [{"role": "assistant", "content": choices}],
            "$ai_is_error": "$ai_error" in extra,
            "aeo_feature": jev.COMPETITOR_FEATURE,
            "aeo_role": role,
            "aeo_live_model": live_model,
            "aeo_decisions": dict(decisions),
            "aeo_brand_count": len(brands),
            "aeo_site": site.get("site", ""),
            **extra,
        }
        try:
            capture_ai_internal_for_team(
                team_id=team_id,
                event_name="$ai_generation",
                event_source=EVENT_SOURCE,
                distinct_id=team_distinct_id(team_id),
                timestamp=dt.datetime.now(dt.UTC),
                properties=properties,
                process_person_profile=False,
            )
        except Exception:
            logger.warning("aeo_shadow_capture_failed", team_id=team_id, model=model, exc_info=True)


def brand_review(team_id: int, brand: AEOBrand, *, previous_kind: str, previous_status: str) -> BrandReview:
    """The person's verdict on `brand` as saved, with the shadow trace that asked about it."""
    return {
        "aeo_brand_domain": brand.domain,
        "aeo_brand_name": brand.name,
        "aeo_brand_kind": brand.kind,
        "aeo_brand_status": brand.status,
        "aeo_is_competitor": brand.kind == "competitor" and brand.status != "ignored",
        "aeo_previous_kind": previous_kind,
        "aeo_previous_status": previous_status,
        "aeo_shadow_trace_id": caches[SUGGESTION_CACHE_ALIAS].get(_trace_key(team_id, brand.domain)),
    }


def capture_brand_reviewed(team_id: int, review: BrandReview) -> None:
    """A person's verdict on a brand, so each model's call on that trace can be scored. Never raises."""
    try:
        capture_internal(
            token=get_team_api_token(team_id),
            event_name="aeo brand reviewed",
            event_source=EVENT_SOURCE,
            distinct_id=team_distinct_id(team_id),
            properties={**review, "$process_person_profile": False},
        ).raise_for_status()
    except Exception:
        logger.warning("aeo_brand_reviewed_capture_failed", team_id=team_id, exc_info=True)
