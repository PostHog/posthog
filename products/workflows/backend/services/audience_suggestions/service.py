import uuid
import threading
import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.core.cache import cache

import structlog

from posthog.cloud_utils import is_cloud
from posthog.errors import CH_TRANSIENT_ERRORS, InternalCHQueryError
from posthog.exceptions import ClickHouseQueryMemoryLimitExceeded, ClickHouseQueryTimeOut
from posthog.hogql_queries.utils.caller_context import map_in_caller_context
from posthog.models import Team, User
from posthog.ph_client import get_client
from posthog.utils import get_instance_region

from products.workflows.backend.facade.contracts import (
    AudienceSuggestion,
    AudienceSuggestionsResult,
    DataSuggestionNotFound,
)
from products.workflows.backend.services.audience_suggestions.audience import (
    activity_counts,
    cohort_filters,
    reachable_counts,
    sample_denominator,
)
from products.workflows.backend.services.audience_suggestions.planner import AudienceIdea, suggest_audiences
from products.workflows.backend.services.data_suggestions.builder import clean_copy
from products.workflows.backend.services.data_suggestions.event_volume import weekly_counts
from products.workflows.backend.services.data_suggestions.ranking import MIN_WEEKLY_COUNT, guess_stage

from ee.hogai.utils.feature_flags import is_privacy_mode_enabled

logger = structlog.get_logger(__name__)

CACHE_TTL_SECONDS = 24 * 60 * 60
FAILURE_CACHE_TTL_SECONDS = 5 * 60
_GENERATION_LOCK_SECONDS = 15 * 60
MAX_SUGGESTIONS = 3
_MAX_IDEAS = 4
MIN_REACHABLE = 10
_PROMPT_EVENTS_LIMIT = 300
_LIFECYCLE_EVENTS_LIMIT = 60
_COUNT_ERRORS = (InternalCHQueryError, ClickHouseQueryTimeOut, ClickHouseQueryMemoryLimitExceeded, *CH_TRANSIENT_ERRORS)

_GENERATING = AudienceSuggestionsResult(status="generating", suggestions=())
_UNAVAILABLE = AudienceSuggestionsResult(status="unavailable", suggestions=())


def get_audience_suggestions(*, team: Team) -> AudienceSuggestionsResult:
    """The cards as they are now. This never runs a query or a model."""
    unavailable = _unavailable_reason(team)
    if unavailable is not None:
        return unavailable
    if cache.get(_lock_key(team.id)) is not None:
        return _in_progress(team.id)
    return _read_cache(team.id) or _UNAVAILABLE


def needs_new_generation(*, team: Team, refresh: bool) -> bool:
    return refresh or (_read_cache(team.id) is None and cache.get(_lock_key(team.id)) is None)


def start_audience_suggestions(
    *, team: Team, refresh: bool, enqueue: Callable[[str], None]
) -> AudienceSuggestionsResult:
    unavailable = _unavailable_reason(team)
    if unavailable is not None:
        return unavailable
    cached = _read_cache(team.id)
    if cached is not None and not refresh:
        return cached
    lock_token = str(uuid.uuid4())
    if not cache.add(_lock_key(team.id), lock_token, _GENERATION_LOCK_SECONDS):
        return _in_progress(team.id)
    try:
        enqueue(lock_token)
    except Exception:
        _release(team.id, lock_token)
        logger.exception("workflows.audience_suggestions.enqueue_failed", team_id=team.id)
        return _UNAVAILABLE
    return _GENERATING


def run_audience_suggestions(*, team_id: int, user_id: int, lock_token: str) -> None:
    try:
        if cache.get(_lock_key(team_id)) != lock_token:
            return
        team = Team.objects.select_related("organization").get(id=team_id)
        user = User.objects.get(id=user_id)
        if _unavailable_reason(team) is not None:
            return
        previous = _read_cache(team_id)
        try:
            with _analytics_client() as analytics_client:
                result = _suggest(team=team, user=user, lock_token=lock_token, analytics_client=analytics_client)
        except _COUNT_ERRORS:
            logger.warning("workflows.audience_suggestions.query_failed", team_id=team_id, exc_info=True)
            result = _UNAVAILABLE
        except Exception:
            logger.exception("workflows.audience_suggestions.generation_failed", team_id=team_id)
            result = _UNAVAILABLE
        complete = result.status == "ready" and all(item.reachable_count is not None for item in result.suggestions)
        if not complete and previous is not None and previous.status == "ready":
            return
        ttl = CACHE_TTL_SECONDS if complete and result.suggestions else FAILURE_CACHE_TTL_SECONDS
        if cache.get(_lock_key(team_id)) != lock_token:
            return
        cache.set(_cache_key(team_id), _to_cache(result), ttl)
    finally:
        _release(team_id, lock_token)


def get_audience_suggestion(*, team: Team, suggestion_id: str) -> AudienceSuggestion:
    cached = _read_cache(team.id)
    match = next((item for item in cached.suggestions if item.id == suggestion_id), None) if cached else None
    if match is None:
        raise DataSuggestionNotFound()
    return match


def _suggest(*, team: Team, user: User, lock_token: str, analytics_client: Any) -> AudienceSuggestionsResult:
    project_counts, activity = map_in_caller_context(
        lambda count: count(), [lambda: weekly_counts(team), lambda: _activity_counts_or_empty(team, user)]
    )
    counts = {**project_counts, **activity}
    events = prompt_events(counts)
    if not events:
        return AudienceSuggestionsResult(status="ready", suggestions=())
    ideas = suggest_audiences(team=team, user=user, events=events, analytics_client=analytics_client)
    if not ideas:
        return _UNAVAILABLE
    drafts = [draft for idea in ideas if (draft := _draft(idea, counts)) is not None][:_MAX_IDEAS]
    if not drafts:
        return AudienceSuggestionsResult(status="ready", suggestions=())
    if cache.get(_lock_key(team.id)) == lock_token:
        cache.set(
            _in_progress_key(team.id),
            _to_cache(AudienceSuggestionsResult(status="generating", suggestions=_pick(drafts))),
            _GENERATION_LOCK_SECONDS,
        )
    try:
        sizes = reachable_counts(team, drafts, denominator=sample_denominator(drafts, counts), user=user)
    except _COUNT_ERRORS:
        logger.warning("workflows.audience_suggestions.count_failed", team_id=team.id, exc_info=True)
        return AudienceSuggestionsResult(status="ready", suggestions=_pick(drafts))
    sized = [
        dataclasses.replace(draft, reachable_count=size) for draft, size in zip(drafts, sizes) if size >= MIN_REACHABLE
    ]
    return AudienceSuggestionsResult(status="ready", suggestions=_pick(sized))


def _activity_counts_or_empty(team: Team, user: User) -> dict[str, int]:
    try:
        return activity_counts(team, user)
    except _COUNT_ERRORS:
        logger.warning("workflows.audience_suggestions.activity_count_failed", team_id=team.id, exc_info=True)
        return {}


def prompt_events(counts: dict[str, int]) -> tuple[tuple[str, int], ...]:
    """Lifecycle-looking events first, so a quiet sign-up is not cut, then the rest by volume. Failure events are left
    out: a broadcast to people who hit an error belongs to the error, not to a suggestion."""
    eligible = sorted(
        (
            (name, count)
            for name, count in counts.items()
            if count >= MIN_WEEKLY_COUNT and guess_stage(name) != "failure"
        ),
        key=lambda item: item[1],
        reverse=True,
    )
    lifecycle = [item for item in eligible if guess_stage(item[0]) != "other"][:_LIFECYCLE_EVENTS_LIMIT]
    chosen = {name for name, _ in lifecycle}
    return tuple([*lifecycle, *(item for item in eligible if item[0] not in chosen)][:_PROMPT_EVENTS_LIMIT])


def _draft(idea: AudienceIdea, counts: dict[str, int]) -> AudienceSuggestion | None:
    if idea.event not in counts:
        return None
    missing_event = idea.missing_event if idea.kind == "not_yet" else None
    if idea.kind == "not_yet" and (missing_event not in counts or missing_event == idea.event):
        return None
    min_count = (idea.min_count or 3) if idea.kind == "regulars" else None
    shape: dict[str, Any] = {
        "kind": idea.kind,
        "event": idea.event,
        "missing_event": missing_event,
        "window_days": idea.window_days,
        "min_count": min_count,
    }
    return AudienceSuggestion(
        id=str(uuid.uuid4()),
        name=clean_copy(idea.name)[:50],
        description=clean_copy(idea.description)[:300],
        reason=clean_copy(idea.reason)[:200],
        reachable_count=None,
        cohort_filters=cohort_filters(**shape),
        **shape,
    )


def _pick(suggestions: list[AudienceSuggestion]) -> tuple[AudienceSuggestion, ...]:
    picked: list[AudienceSuggestion] = []
    for suggestion in suggestions:
        if suggestion.kind not in {item.kind for item in picked}:
            picked.append(suggestion)
    for suggestion in suggestions:
        if len(picked) >= MAX_SUGGESTIONS:
            break
        if suggestion not in picked:
            picked.append(suggestion)
    return tuple(picked[:MAX_SUGGESTIONS])


def _unavailable_reason(team: Team) -> AudienceSuggestionsResult | None:
    if team.organization.is_ai_data_processing_approved is not True:
        return AudienceSuggestionsResult(status="ai_not_approved", suggestions=())
    if is_privacy_mode_enabled(team):
        return _UNAVAILABLE
    return None


@contextmanager
def _analytics_client() -> Iterator[Any]:
    client = get_client(get_instance_region() or "US") if is_cloud() else None
    try:
        yield client
    finally:
        if client is not None:
            threading.Thread(target=client.shutdown, daemon=True).start()


def _cache_key(team_id: int) -> str:
    return f"workflows:audience_suggestions:v1:{team_id}"


def _lock_key(team_id: int) -> str:
    return f"workflows:audience_suggestions:lock:{team_id}"


def _in_progress_key(team_id: int) -> str:
    return f"workflows:audience_suggestions:in_progress:{team_id}"


def _in_progress(team_id: int) -> AudienceSuggestionsResult:
    return _parse(cache.get(_in_progress_key(team_id))) or _GENERATING


def _release(team_id: int, lock_token: str) -> None:
    if cache.get(_lock_key(team_id)) == lock_token:
        cache.delete(_in_progress_key(team_id))
        cache.delete(_lock_key(team_id))


def _to_cache(result: AudienceSuggestionsResult) -> dict[str, Any]:
    return dataclasses.asdict(result)


def _read_cache(team_id: int) -> AudienceSuggestionsResult | None:
    return _parse(cache.get(_cache_key(team_id)))


def _parse(raw: Any) -> AudienceSuggestionsResult | None:
    if not isinstance(raw, dict):
        return None
    try:
        return AudienceSuggestionsResult(
            status=raw["status"], suggestions=tuple(AudienceSuggestion(**item) for item in raw["suggestions"])
        )
    except (KeyError, TypeError):
        return None
