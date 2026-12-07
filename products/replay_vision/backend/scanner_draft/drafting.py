"""Drafting a scanner from a goal: the model call, the background work and the entry point."""

import time
import uuid
import functools
import threading
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from typing import Any, Literal, TypeVar

from django.conf import settings
from django.db import connections

import structlog
from google.genai.types import GenerateContentResponse, ThinkingConfig

from posthog.schema import RecordingsQuery

from posthog.clickhouse.query_tagging import get_query_tags, query_tags
from posthog.hogql_queries.utils.parallel import run_in_parallel_threads
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.experiments.backend.facade.replay import targetable_experiments
from products.replay_vision.backend.billing import observation_credits_for_model
from products.replay_vision.backend.gemini_client import (
    REASONING_TEXT_MODEL,
    StructuredOutputError,
    gemini_text_models,
    json_output_config,
    parse_json_output,
)
from products.replay_vision.backend.models.replay_scanner import ScannerModel, apply_experiment_targeting
from products.replay_vision.backend.queries.scanner_volume_estimate import has_recent_matching_recording
from products.replay_vision.backend.queries.visited_paths import VisitedPath, fetch_visited_paths
from products.replay_vision.backend.scope.flag import scope_api_enabled

from . import draft_result, drafted_config, goal_matching, llm_prompt, recording_filters, sampling_budget, team_context

logger = structlog.get_logger(__name__)


# Interactive request path, but drafting a whole scanner well needs more model than the tag helper.
_DRAFT_MODEL = REASONING_TEXT_MODEL

_MODEL_CALL_TIMEOUT_MS = 90_000

# A slower failure already cost most of a draft's wait, so a retry would double it.
_MAX_RETRYABLE_FAILURE_S = 10

# Reasoning is most of the draft's wait, so the budget caps it.
_DRAFT_THINKING_BUDGET = 2_048

# Runs estimates a draft may not wait for, so they never hold a request's own threads.
_BACKGROUND_WORKERS = 8

_BACKGROUND_EXECUTOR = ThreadPoolExecutor(max_workers=_BACKGROUND_WORKERS, thread_name_prefix="vision-draft-background")

# Work starts only on a free worker, so a draft never waits behind other drafts' discarded estimates.
_BACKGROUND_SLOTS = threading.BoundedSemaphore(_BACKGROUND_WORKERS)

_T = TypeVar("_T")

# Thinking tokens are drawn from this same budget, and a vague goal makes the model deliberate far
# longer than it writes: the answer itself stays under ~1k tokens, so a cut-off draft is the
# reasoning running out of room.
# A budget the model cannot exhaust before `_MODEL_CALL_TIMEOUT_MS` just trades a quick failure for
# a slow one, so raise the timeout with it if drafts start timing out instead.
_MAX_OUTPUT_TOKENS = 16_384

# Filters combine with AND on the recordings query, so a couple of well-chosen ones is the ceiling;
# more just zeroes out the match set.
_MAX_FILTER_EVENTS = 2

# A draft can also OR its events (see `filter_events_match`), and a goal about "created or
# edited" names the several events that each mean the same thing, which two of them cannot cover.
# An AND filter still rarely wants more than one, so the extra room is for the OR case only.
_MAX_ANY_FILTER_EVENTS = 3

# Filter pages become ONE multi-value visited_page property, which ORs its values, so several are
# safe. More than this and the filter stops describing one flow.
_MAX_FILTER_PAGES = 5

# Actions AND with the other filters like events do, so the same small ceiling applies.
_MAX_FILTER_ACTIONS = 2

# A cohort filter is a person-level property, and separate properties AND, so one is usually the point.
_MAX_FILTER_COHORTS = 1


def _finalize(
    parsed: llm_prompt._LlmDraft,
    *,
    allowed_pages: Sequence[str],
    allowed_events: Sequence[str],
    team_id: int,
    excluded_events: Collection[str] = (),
    allowed_surveys: Sequence[goal_matching._MatchedSurvey] = (),
    allowed_actions: Sequence[goal_matching._MatchedAction] = (),
    allowed_cohorts: Sequence[goal_matching._MatchedCohort] = (),
    allowed_experiments: Sequence[goal_matching._MatchedExperiment] = (),
    pinned_experiment: goal_matching._MatchedExperiment | None = None,
    pinned_variants: Sequence[str] | None = None,
    scope_enabled: bool = False,
) -> draft_result.ScannerDraft:
    """Normalize the model output; costing is applied by the caller.

    `pinned_variants` are the variants of `pinned_experiment` the user picked, or empty for every
    variant. When it is set, the model's variant is ignored.

    `scope_enabled` makes a drafted experiment a `scope` on an answer-format scanner, rather than
    the experiment type. It mirrors what the create API accepts, so the wizard never opens on a
    shape the save would refuse.
    """
    name = parsed.name.strip()[: draft_result._MAX_NAME_LENGTH]
    if not name or not parsed.prompt.strip():
        raise draft_result.DraftError("missing_name_or_prompt")

    proposed_pages = recording_filters._proposed_filter_values(parsed.filter_pages, allowed_pages)
    # Dead events count as offered here: they left the briefing, but revival below can still put one
    # back, and a name that itself ends in a numeric parenthetical must survive to be recognised.
    proposed_events = recording_filters._proposed_filter_values(
        parsed.filter_events, [*allowed_events, *excluded_events]
    )
    # Verbatim membership in the lists the model was shown: a page or event the product never emits
    # would silently match zero sessions, so a hallucinated one must not survive. Events also accept
    # a definition-lookup match, because the briefing's events list is a sample and the goal can
    # name a real event the sample missed.
    pages = goal_matching._grounded(proposed_pages, allowed_pages, _MAX_FILTER_PAGES)
    # The model's own operand, not the possibly-downgraded one below: the wider cap is what an
    # "any" draft asked for, while three ANDed events describe a flow almost no session has.
    event_cap = _MAX_ANY_FILTER_EVENTS if parsed.filter_events_match == "any" else _MAX_FILTER_EVENTS
    events = goal_matching._grounded_events(
        proposed_events, allowed_events, event_cap, team_id, excluded=excluded_events
    )

    # Grounding by construction: a name maps back to the matched action's own id, so an invented
    # name has no id to resolve to and drops out.
    actions_by_name = {a.name: a for a in allowed_actions}
    kept_actions = [
        actions_by_name[name]
        for name in dict.fromkeys(n.strip() for n in parsed.filter_actions)
        if name in actions_by_name
    ][:_MAX_FILTER_ACTIONS]
    cohorts_by_name = {c.name: c for c in allowed_cohorts}
    kept_cohorts = [
        cohorts_by_name[name]
        for name in dict.fromkeys(n.strip() for n in parsed.filter_cohorts)
        if name in cohorts_by_name
    ][:_MAX_FILTER_COHORTS]
    # The user picked this experiment, so a draft that named another one, or none, still watches it.
    experiment_name, experiments = (
        (pinned_experiment.name, [pinned_experiment])
        if pinned_experiment is not None
        else (parsed.filter_experiment, allowed_experiments)
    )
    if pinned_experiment is not None and pinned_variants is not None:
        targeting: dict[str, Any] | None = {
            "experiment_id": pinned_experiment.experiment_id,
            "variants": list(pinned_variants) or None,
        }
    elif pinned_experiment is not None:
        # The id comes from the pick, the variant from the model. Grounding would re-read the pick
        # by name, and a name is stored verbatim while the lookup strips it, so a padded one does
        # not match itself and the person's own experiment drops out of the draft.
        variant = parsed.filter_experiment_variant.strip()
        targeting = {
            "experiment_id": pinned_experiment.experiment_id,
            "variant": variant if variant in pinned_experiment.variants else None,
        }
    else:
        targeting = recording_filters._grounded_targeting(
            experiment_name, parsed.filter_experiment_variant, allowed=experiments
        )
    scanner_type, scanner_config = drafted_config._typed_config(parsed, targeting, scope_enabled=scope_enabled)
    watched = next((e for e in experiments if e.experiment_id == (targeting or {}).get("experiment_id")), None)
    scope = (
        drafted_config._drafted_scope(
            targeting,
            every_variant=watched.variants if watched else (),
            # Only the pinned path carries a person's choice. The model's own variant does not.
            someone_picked=bool(pinned_experiment is not None and pinned_variants),
        )
        if scope_enabled
        else None
    )
    if scope_enabled and scope is None:
        # A chosen experiment is the person's own filter, and `chosen_scope` already took its
        # exposure out of the query for the scope to carry. Widening here would hand back a draft
        # watching everyone the remaining filters match, so the draft is refused instead.
        if pinned_experiment is not None:
            chosen = list(pinned_variants or pinned_experiment.variants)
            raise draft_result.UnrepresentableChosenScopeError(
                pinned_experiment.name,
                drafted_config._scope_the_api_would_refuse(chosen) or "it cannot be stored as a scope",
            )
        # The guards below read `targeting` as "an experiment still holds this scan down". A
        # refused scope leaves nothing holding it, so they must not see one.
        targeting = None
    # Dropping a dead event narrows only while another filter still holds the scan down. Alone it
    # inverts, leaving a query that matches every session rather than none, so the event goes back.
    revived_dead_events = (
        bool(proposed_events)
        and not events
        and not (pages or kept_actions or kept_cohorts or targeting)
        and bool(excluded_events)
    )
    if revived_dead_events:
        events = goal_matching._grounded_events(
            proposed_events, [*allowed_events, *excluded_events], event_cap, team_id
        )
        logger.info(
            "replay_vision.scanner_draft.dead_events_revived",
            team_id=team_id,
            kept_events=len(events),
        )
    # Grounded after the events are final: a property filter rides on its event's entry, so it has
    # to name an event the query still carries.
    event_properties = recording_filters._grounded_event_properties(
        parsed.filter_event_properties, kept_events=events, allowed_surveys=allowed_surveys
    )
    # "any" is an operand on the whole recordings query, so it would OR the pages, actions and
    # cohort with the events as well, scanning a union the goal never asked for. It only survives
    # when the events are the entire filter.
    events_match: Literal["all", "any"] = parsed.filter_events_match
    downgraded_match = events_match == "any" and bool(pages or kept_actions or kept_cohorts or event_properties)
    if downgraded_match:
        # One event, not an AND of all of them: "any" means the events are alternatives, and
        # requiring one session to do every one of them matches almost nobody. A property filter's
        # event takes the slot, or the filter is left riding on an event the query no longer carries.
        kept_event = event_properties[0].event if event_properties else next(iter(events), None)
        events = [kept_event] if kept_event is not None else []
        event_properties = [p for p in event_properties if p.event == kept_event]
        events_match = "all"
        logger.info(
            "replay_vision.scanner_draft.events_match_downgraded",
            team_id=team_id,
            kept_events=len(events),
            kept_pages=len(pages),
            kept_actions=len(kept_actions),
            kept_cohorts=len(kept_cohorts),
        )
    narrowing = recording_filters._draft_query(
        pages, events, event_properties, kept_actions, kept_cohorts, events_match=events_match
    )
    query: dict[str, Any] = narrowing if narrowing is not None else {"kind": "RecordingsQuery"}
    # Always exclude internal and test users: a scanner defaults to real-user sessions unless the
    # creator says otherwise (the recordings step can toggle it back on). No-op for a team that has
    # not configured internal-user filters. The narrowing query is None when no page or event
    # survives, so the base still carries this default.
    query["filter_test_accounts"] = True

    dropped_pages = set(proposed_pages) - set(pages)
    # Compare case-insensitively: a kept event may carry the team's canonical casing rather than
    # the model's, and that is a kept filter, not a dropped one.
    kept_events_lower = {e.lower() for e in events}
    dropped_events = {e for e in proposed_events if e.lower() not in kept_events_lower}
    # A page can ground yet drop to None in `_page_filter_value` (a too-short prefix) with nothing
    # formally dropped, so the query still widens to everything. Fire the warning whenever the model
    # wanted a filter but none survived, not only when a value was dropped.
    dropped_experiment = bool(parsed.filter_experiment.strip()) and targeting is None
    widened_unexpectedly = (
        narrowing is None
        and targeting is None
        and bool(proposed_pages or proposed_events or parsed.filter_actions or parsed.filter_cohorts)
    )
    if dropped_pages or dropped_events or dropped_experiment or widened_unexpectedly:
        # Every dropped value silently broadens the scan (worst case to every non-internal session,
        # the most expensive outcome) while the rationale may still describe a narrow one.
        logger.warning(
            "replay_vision.scanner_draft.filter_values_dropped",
            team_id=team_id,
            scanner_type=parsed.scanner_type,
            dropped_screens=len(dropped_pages),
            dropped_events=len(dropped_events),
            kept_screens=len(pages),
            kept_events=len(events),
            dropped_experiment=dropped_experiment,
            # `narrowing is None`, not `not pages`: a page can ground yet drop to None in
            # `_page_filter_value` (a too-short prefix), leaving the query unnarrowed. Targeting
            # narrows on its own, outside the query, so it counts here too.
            scans_every_session=narrowing is None and targeting is None,
        )

    return draft_result.ScannerDraft(
        name=name,
        description=parsed.description.strip()[: draft_result._MAX_DESCRIPTION_LENGTH],
        scanner_type=scanner_type,
        scanner_config=scanner_config,
        rationale=parsed.rationale.strip()[: draft_result._MAX_RATIONALE_LENGTH],
        query=query,
        model=parsed.model,
        scope=scope,
    )


def _generate(
    *,
    user_content: str,
    team_id: int,
    distinct_id: str,
    scope_enabled: bool,
    thinking_budget: int | None = None,
) -> llm_prompt._LlmDraft:
    # Runs inline on the interactive request path, so a hung provider call must time out.
    try:
        models = gemini_text_models(timeout_ms=_MODEL_CALL_TIMEOUT_MS)
    except Exception as e:
        # A missing gateway config raises at construction. Wrap it so the API returns
        # the friendly 503 instead of a 500.
        raise draft_result.DraftError("model_client_unavailable") from e
    config = json_output_config(
        llm_prompt._LlmDraft,
        system_instruction=llm_prompt._SYSTEM_PROMPT_SCOPED if scope_enabled else llm_prompt._SYSTEM_PROMPT_LEGACY,
        max_output_tokens=_MAX_OUTPUT_TOKENS,
        thinking_config=ThinkingConfig(thinking_budget=thinking_budget) if thinking_budget is not None else None,
    )

    def call_model() -> GenerateContentResponse:
        return models.generate_content(
            model=_DRAFT_MODEL,
            contents=user_content,
            config=config,
            posthog_distinct_id=distinct_id,
            posthog_trace_id=str(uuid.uuid4()),
            posthog_properties={
                "ai_product": "replay_vision",
                # pinned: LLM analytics filters read this value, so it keeps its old name
                "feature": "draft_scanner_from_goal_v2",
                "team_id": team_id,
                "thinking_budget": thinking_budget,
            },
        )

    started = time.monotonic()
    try:
        response = call_model()
    except Exception as e:
        if time.monotonic() - started > _MAX_RETRYABLE_FAILURE_S:
            logger.exception("replay_vision.scanner_draft.generate_failed", team_id=team_id, retried=False)
            raise draft_result.DraftError("model_call_failed") from e
        # One immediate second attempt: the user is sitting on this request, and a transient
        # provider blip shouldn't cost them the draft.
        try:
            response = call_model()
        except Exception as e:
            logger.exception("replay_vision.scanner_draft.generate_failed", team_id=team_id)
            raise draft_result.DraftError("model_call_failed") from e

    try:
        return parse_json_output(response, llm_prompt._LlmDraft)
    except StructuredOutputError as e:
        if e.reason == "output_truncated":
            logger.warning("replay_vision.scanner_draft.output_truncated", team_id=team_id)
        raise draft_result.DraftError(e.reason) from e


def _closing(item: Callable[[], _T]) -> Callable[[], _T]:
    def run() -> _T:
        try:
            return item()
        finally:
            # A worker thread's connections are its own, and nothing else would close them.
            connections.close_all()

    return run


def _run_concurrently(work: Sequence[Callable[[], None]], *, thread_name_prefix: str) -> None:
    """Run independent reads at once, so the draft waits for the slowest rather than for their sum."""
    # Django does not make the test transaction visible to another thread, so tests run them in turn.
    if len(work) <= 1 or settings.TEST:
        for item in work:
            item()
        return
    run_in_parallel_threads(
        [_closing(item) for item in work], max_workers=len(work), thread_name_prefix=thread_name_prefix
    )


def _start_in_background(work: Callable[[], _T]) -> Callable[[], _T]:
    """Start `work` now and return a getter that waits for its result. A caller that never asks never waits.

    With no free worker, the getter runs `work` itself on first call instead.
    """
    if settings.TEST or not _BACKGROUND_SLOTS.acquire(blocking=False):
        return functools.cache(work)

    def run() -> _T:
        try:
            # A private copy, so the worker cannot change the caller's query tags in place.
            query_tags.set(get_query_tags().model_copy())
            return _closing(work)()
        finally:
            _BACKGROUND_SLOTS.release()

    context = copy_context()
    future: Future[_T] = _BACKGROUND_EXECUTOR.submit(lambda: context.run(run))
    return lambda: future.result()


def draft_scanner_from_goal(
    *,
    team: Team,
    user: User,
    goal: str,
    monthly_credit_budget: int,
    user_access_control: UserAccessControl,
    include_business_context: bool = True,
    allowed_scopes: list[str] | None = None,
    experiment_id: int | None = None,
    experiment_variants: Sequence[str] | None = None,
    free_only: bool = False,
    chosen_query: dict[str, Any] | None = None,
) -> draft_result.ScannerDraft:
    """Ground the goal in the team's real pages, draft the whole scanner in one
    model call, then solve the sampling rate from the stated monthly credit budget.

    `chosen_query` is a recording filter the user already chose, already cleaned by
    `clean_scanner_query`. The draft starts from it and never widens it: see `_settle_chosen_scope`.
    The user's experiment scope is fixed with it, so the model cannot add or change an experiment.

    `experiment_variants` are the variants of `experiment_id` the user picked. This raises
    UnknownExperimentVariantError for one the experiment does not define.

    `free_only` drafts a scanner that runs only on the organization's free credits. The caller then
    passes those free credits as `monthly_credit_budget`, and the draft carries no credit limit.

    `experiment_id` is an experiment the user picked for the scanner to watch. The draft is then an
    experiment scanner on it, whatever the goal names. The caller checks the user and the token may
    read it; this raises UnwatchableExperimentError when a scan cannot watch it.

    Raises DraftError on model failure. A costing failure does not fail the draft: the sampling
    fields come back None and the wizard keeps its defaults.
    """
    pinned_experiment: goal_matching._MatchedExperiment | None = None
    if experiment_id is not None:
        try:
            targetable = targetable_experiments(team, experiment_ids=[experiment_id])
        except Exception as e:
            # Unlike a goal-matched experiment, the picked one is the whole draft, so a failed read is
            # an outage to retry rather than a refused pick.
            raise draft_result.DraftError("experiment_read_failed") from e
        pinned_experiment = next(
            (
                goal_matching._MatchedExperiment(name=t.name, experiment_id=t.id, variants=t.variants)
                for t in targetable
                if t.name.strip()
            ),
            None,
        )
        if pinned_experiment is None:
            raise draft_result.UnwatchableExperimentError()
        for variant in experiment_variants or ():
            if variant not in pinned_experiment.variants:
                raise draft_result.UnknownExperimentVariantError(variant)
    # With a chosen filter the user fixed the experiment scope too, so every variant is theirs unless
    # they picked some. Without one, the model may still narrow the picked experiment to a variant.
    pinned_variants = tuple(experiment_variants or ()) if chosen_query is not None or experiment_variants else None
    company = (
        " / ".join(part for part in [team.organization.name, team.project.name if team.project else ""] if part)
        if include_business_context
        else ""
    )

    # Measured here, not in `_events_for_goal`: that lookup is a name search, and only a session
    # count tells the model which of the matching names is worth filtering on. Event volume is an
    # analytics read behind query:read, so a scoped token without it gets the names unmeasured —
    # counts the briefing would show could otherwise reach the model's prompt and rationale.
    def measure(names: Sequence[str]) -> list[goal_matching._CandidateEvent]:
        if goal_matching.scopes_allow_read(allowed_scopes, "query"):
            return goal_matching._measured_events(team, names)
        return [goal_matching._CandidateEvent(name=name) for name in names]

    pages: Sequence[VisitedPath] = ()
    goal_events: list[goal_matching._CandidateEvent] = []
    matches = goal_matching._GoalEntityMatches(surveys=[], actions=[], cohorts=[], experiments=[])
    survey_events: list[goal_matching._CandidateEvent] = []

    def read_pages() -> None:
        nonlocal pages
        try:
            pages = fetch_visited_paths(team=team)
        except Exception:
            # A draft grounded only in events still beats no draft; the filter just cannot name pages.
            logger.warning("replay_vision.scanner_draft.visited_paths_failed", team_id=team.id, exc_info=True)

    def read_goal_events() -> None:
        nonlocal goal_events
        goal_events = measure(goal_matching._events_for_goal(team, goal))

    def read_entities() -> None:
        nonlocal matches, survey_events
        matched = goal_matching._goal_entity_matches(team, goal, user_access_control, allowed_scopes)
        # Measured here rather than inside the match, so the access-control helper stays free of a
        # ClickHouse query its other callers do not need.
        matches = replace(matched, actions=goal_matching._live_actions(team, matched.actions))
        if not matches.surveys:
            return
        # A goal can name a survey without using the word "survey" ("who answered XYZ Feedback"), so
        # the survey events may not have matched on their own. A property filter is useless without
        # the event it rides on, so offer those events whenever a survey matched.
        #
        # Canonicalized first: the constants are lowercase, but a team's own spelling can differ, and
        # the goal search returns that spelling. Both would otherwise reach the briefing as separate
        # candidates for the one event.
        canonical = goal_matching._event_names_by_lower(team.id, goal_matching._SURVEY_EVENTS)
        # A list, not a set, so the briefing keeps a stable order: string hashing is randomized
        # per process, and an order that moves between runs makes drafts irreproducible.
        injected = [canonical.get(name, name) for name in goal_matching._SURVEY_EVENTS]
        # The survey events are injected to carry a `$survey_id` filter, not because volume picked
        # them. A survey quiet for the window measures zero on all of them, and the filter can only
        # ride on an event the query carries, so dropping them would widen a one-survey scan to every
        # session. Offered without a count instead, the way an unmeasured event reads.
        survey_events = [replace(c, sessions=None) if c.sessions == 0 else c for c in measure(injected)]

    _run_concurrently([read_pages, read_goal_events, read_entities], thread_name_prefix="vision-draft-grounding")
    # A survey event wins a name both lists hold, so it keeps its exemption from the dead-event drop.
    survey_names = {c.name for c in survey_events}
    measured = [*survey_events, *(c for c in goal_events if c.name not in survey_names)]
    # A measured-zero event fired in no session in the window, so a filter on it (events AND with the
    # rest) would take the whole scan to zero. Drop it from the briefing like a dead action, and carry
    # its name so grounding's definition-lookup fallback cannot re-admit it. sessions=None is an
    # unmeasured event, not a dead one, so it stays available.
    dead_events = {c.name for c in measured if c.sessions == 0}
    candidates = [c for c in measured if c.sessions != 0]
    scope_enabled = scope_api_enabled(team, user)
    user_content = llm_prompt._build_user_content(
        goal,
        candidates,
        pages,
        scanners=team_context._existing_scanners(team, user_access_control),
        surveys=matches.surveys,
        actions=matches.actions,
        cohorts=matches.cohorts,
        experiments=[] if chosen_query is not None else [e for e in matches.experiments if e != pinned_experiment],
        pinned_experiment=pinned_experiment,
        pinned_variants=pinned_variants,
        chosen_query=chosen_query,
        business_context=team_context._business_context(team, user) if include_business_context else "",
        company=company,
        scope_enabled=scope_enabled,
    )
    parsed = _generate(
        user_content=user_content,
        team_id=team.id,
        distinct_id=str(user.uuid),
        scope_enabled=scope_enabled,
        thinking_budget=_DRAFT_THINKING_BUDGET,
    )
    draft = _finalize(
        parsed,
        allowed_pages=[p.pathname for p in pages],
        allowed_events=[c.name for c in candidates],
        excluded_events=dead_events,
        team_id=team.id,
        allowed_surveys=matches.surveys,
        allowed_actions=matches.actions,
        allowed_cohorts=matches.cohorts,
        allowed_experiments=() if chosen_query is not None else matches.experiments,
        pinned_experiment=pinned_experiment,
        pinned_variants=pinned_variants,
        scope_enabled=scope_enabled,
    )
    # The cap is the stated budget, so a mis-estimate stops the scanner at the credits the user
    # agreed to rather than overspending. Kept even when costing fails, so the guardrail survives.
    draft = replace(
        draft,
        name=team_context._free_scanner_name(team.id, draft.name),
        credit_limit=None if free_only else monthly_credit_budget,
        free_only=free_only,
    )

    def solve(query: dict[str, Any] | None) -> sampling_budget._BudgetSolution:
        return sampling_budget._solve_budget(
            team=team,
            user=user,
            query=query,
            # Targeting survives the page fallback: the goal named the experiment, so a population
            # that ignores it answers a different question, and unlike an event filter it cannot be
            # the dead part — the exposure read is resolved from the experiment itself.
            experiment_targeting=drafted_config._drafted_targeting(draft),
            monthly_credit_budget=monthly_credit_budget,
            credits_per_observation=observation_credits_for_model(draft.model or ScannerModel.GEMINI_3_FLASH_PREVIEW),
        )

    if chosen_query is not None:

        def has_match(query: dict[str, Any]) -> bool:
            # Targeted the way the estimate is, so both ask about the same population.
            return has_recent_matching_recording(
                team=team,
                user=user,
                query=apply_experiment_targeting(
                    RecordingsQuery.model_validate(query),
                    drafted_config._drafted_targeting(draft),
                ),
            )

        return sampling_budget._settle_chosen_scope(
            draft, chosen=chosen_query, solve=solve, has_match=has_match, team_id=team.id
        )

    # Started next to the draft's own estimate, so a filter that matches nothing costs no second wait.
    fallback = recording_filters._pages_only(draft.query)
    if fallback == draft.query:
        fallback = None

    def solve_fallback() -> sampling_budget._BudgetSolution | None:
        try:
            return solve(fallback)
        except Exception:
            logger.warning("replay_vision.scanner_draft.fallback_solve_failed", team_id=team.id, exc_info=True)
            return None

    relaxed = _start_in_background(solve_fallback) if fallback is not None else None
    solution = sampling_budget._solve_or_none(solve, draft.query, team_id=team.id)
    if solution is None:
        return sampling_budget._costed(draft, None)
    if solution.estimated_monthly_observations == 0 and fallback is not None and relaxed is not None:
        if (relaxed_solution := relaxed()) is not None:
            draft, solution = sampling_budget._fall_back_to_pages(
                team=team, draft=draft, solution=solution, fallback=fallback, relaxed=relaxed_solution
            )
    return sampling_budget._costed(draft, solution)
