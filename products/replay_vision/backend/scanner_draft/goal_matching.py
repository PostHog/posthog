"""Grounding a goal in the team's events, actions, cohorts, surveys and experiments."""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace

from django.db.models import Q

import structlog

from posthog.api.search import (
    ENTITY_MAP as _SEARCH_ENTITY_MAP,
    EntityConfig,
    FacadeSearch,
    search_entities,
    search_live_actions,
)
from posthog.models.team import Team
from posthog.scopes.catalog import APIScopeObject

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.event_definitions.backend.models import EventDefinition
from products.experiments.backend.facade.replay import targetable_experiments
from products.replay_vision.backend.queries.action_volume import recent_action_sessions
from products.replay_vision.backend.queries.event_volume import recent_event_sessions

logger = structlog.get_logger(__name__)


# The briefing lists this many of the team's events as general context. A large product
# has thousands of custom events, so this is a sample, not the catalogue.
_MAX_BASELINE_EVENTS = 100

# Events whose names match the goal's own words, added on top of the baseline. Ranking cannot
# surface a rare-but-relevant event: on a large product "survey sent" is the 591st busiest event,
# so no baseline length reaches it, while matching the word "survey" finds it at once.
_MAX_GOAL_MATCHED_EVENTS = 30

# Goal words shorter than this match too much of the catalogue to be a useful lookup.
_MIN_GOAL_TERM_CHARS = 4

# Only the first terms are looked up, so a long goal stays one bounded query.
_MAX_GOAL_TERMS = 8

# Double-quoted phrases in a goal, straight or curly. A quoted phrase is the user dictating an
# exact event name, so it is looked up as-is instead of going through the term heuristics.
_QUOTED_PHRASE_RE = re.compile(r'["“]([^"“”]{2,255})["”]')

# Only the first quoted phrases are looked up, mirroring the goal-term bound.
_MAX_QUOTED_PHRASES = 8

# Surveys whose names match the goal, shown with their IDs so a filter can name one exactly.
_MAX_MATCHED_SURVEYS = 10

# The events that carry a survey's identity, and the property holding it. A filter on one survey is
# an event filter plus this property, which is why the draft needs property filters at all.
_SURVEY_EVENTS = ("survey sent", "survey shown", "survey dismissed")

_SURVEY_ID_PROPERTY = "$survey_id"

# Launched experiments whose names match the goal, shown with their variants so the draft can watch
# one variant's participants instead of everyone who reached the same pages.
_MAX_MATCHED_EXPERIMENTS = 5

# Actions whose names match the goal, shown so the draft can filter on a curated behavior.
_MAX_MATCHED_ACTIONS = 10

# Cohorts whose names match the goal, shown so the draft can scope to a curated audience.
_MAX_MATCHED_COHORTS = 10

# The shared search does not exclude soft-deleted rows, and a deleted entity is worse than no
# filter. A deleted cohort's filter is dropped when the recordings query resolves it
# (`CohortPropertyGroupsSubQuery` skips a cohort it cannot load), so the scan silently widens to
# every session while the rationale still describes an audience. Surveys are excluded from this on
# purpose: an archived survey keeps its id and its past `survey sent` events, so scanning the people
# who answered it is a real goal.
_LIVE_SEARCH_ENTITY_MAP: dict[str, EntityConfig] = {
    **_SEARCH_ENTITY_MAP,
    "cohort": {**_SEARCH_ENTITY_MAP["cohort"], "filters": {"deleted": False}},
}

# Actions are searched through the actions facade, not the union map, so they are left out the same way here.
_LIVE_FACADE_SEARCHES: dict[str, FacadeSearch] = {"action": search_live_actions}

# Words common to almost any goal. Matching them returns arbitrary events rather than the ones the
# user means, and crowds out the terms that carry the intent.
_GOAL_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "also",
        "before",
        "being",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "every",
        "find",
        "from",
        "have",
        "having",
        "into",
        "just",
        "know",
        "like",
        "look",
        "made",
        "make",
        "many",
        "more",
        "most",
        "onto",
        "over",
        "page",
        "pages",
        "people",
        "person",
        "product",
        "recording",
        "recordings",
        "scanner",
        "scanners",
        "session",
        "sessions",
        "show",
        "site",
        "some",
        "someone",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "user",
        "users",
        "want",
        "wants",
        "watch",
        "watching",
        "what",
        "when",
        "where",
        "which",
        "will",
        "with",
        "would",
    }
)


@dataclass(frozen=True, kw_only=True)
class _MatchedSurvey:
    """One of the team's surveys whose name matches the goal, with the ID a filter needs."""

    name: str
    survey_id: str


@dataclass(frozen=True, kw_only=True)
class _MatchedAction:
    """One of the team's actions whose name matches the goal, with the ID a filter needs."""

    name: str
    action_id: int
    # Sessions the action fired in over the volume query's window. Shown in the briefing so the model
    # can prefer a busy action when several match the goal.
    recent_sessions: int = 0


@dataclass(frozen=True, kw_only=True)
class _CandidateEvent:
    """One custom event offered to the model, with the volume that says whether it still fires."""

    name: str
    # Sessions the event fired in over the volume query's window, or None when the measurement
    # failed. None is rendered without a count rather than as a zero, which would read as dead.
    sessions: int | None = None


@dataclass(frozen=True, kw_only=True)
class _MatchedCohort:
    """One of the team's cohorts whose name matches the goal, with the ID a filter needs."""

    name: str
    cohort_id: int


@dataclass(frozen=True, kw_only=True)
class _MatchedExperiment:
    """One of the team's launched experiments whose name matches the goal, with the variants a
    filter can name. Already checked to be one the exposure filter accepts."""

    name: str
    experiment_id: int
    variants: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class _GoalEntityMatches:
    """The named objects a goal can target, each resolved to the ID a filter needs. Empty lists
    where the goal named nothing of that kind, or the caller's scopes exclude reading it."""

    surveys: list[_MatchedSurvey]
    actions: list[_MatchedAction]
    cohorts: list[_MatchedCohort]
    experiments: list[_MatchedExperiment]


class _SearchView:
    """The duck type `search_entities` reads from its `view` argument. The real callers are
    viewsets; here only the access-control handle is needed."""

    def __init__(self, user_access_control: UserAccessControl) -> None:
        self.user_access_control = user_access_control


def _grounded(proposed: list[str], allowed: Sequence[str], cap: int) -> list[str]:
    """Keep only filter values that exist verbatim in the taxonomy the model was shown: a filter the
    product never emits would silently match zero sessions, so a hallucinated one must not survive."""
    allowed_set = set(allowed)
    return list(dict.fromkeys(v for raw in proposed if (v := raw.strip()) in allowed_set))[:cap]


def _event_names_by_lower(team_id: int, candidates: Sequence[str]) -> dict[str, str]:
    """Map of lowercased candidate to the team's canonical event name, for candidates that are
    real, still-firing, non-internal events. Empty on lookup failure, which costs the match, not
    the draft."""
    if not candidates:
        return {}
    matches = Q()
    for name in candidates:
        matches |= Q(name__iexact=name)
    try:
        found = (
            EventDefinition.objects.filter(team_id=team_id, last_seen_at__isnull=False)
            .exclude(name__startswith="$")
            .filter(matches)
            .values_list("name", flat=True)
        )
        return {name.lower(): name for name in found}
    except Exception:
        logger.warning("replay_vision.scanner_draft.event_lookup_failed", team_id=team_id, exc_info=True)
        return {}


def _grounded_events(
    proposed: list[str], allowed: Sequence[str], cap: int, team_id: int | None, excluded: Collection[str] = ()
) -> list[str]:
    """The proposed event filters worth keeping: verbatim members of the briefing list, plus
    proposals that are real events on the team by exact (case-insensitive) name.

    The briefing's events list is a sample, not the catalogue, so a goal can name a real event the
    sample missed and the model copies it faithfully. List membership alone would drop it and
    silently widen the scan. The definition lookup keeps `_grounded`'s anti-hallucination property,
    because an invented name matches no definition and still drops. Kept names come back in the
    team's canonical casing, which is what the recordings query has to match.

    `excluded` names are measured-dead events (0 sessions in the volume window). They drop before
    both paths, so the definition lookup cannot re-admit one whose only liveness signal is a
    non-null `last_seen_at` from long ago. Events AND with the rest of the filter, so one dead event
    takes the whole scan to zero."""
    allowed_set = set(allowed)
    excluded_lower = {e.lower() for e in excluded}
    cleaned = list(dict.fromkeys(v for raw in proposed if (v := raw.strip()) and v.lower() not in excluded_lower))
    unknown = [v for v in cleaned if v not in allowed_set]
    canonical = _event_names_by_lower(team_id, unknown) if unknown and team_id is not None else {}
    kept = (
        v if v in allowed_set else canonical[v.lower()] for v in cleaned if v in allowed_set or v.lower() in canonical
    )
    return list(dict.fromkeys(kept))[:cap]


def _quoted_goal_events(team: Team, goal: str) -> list[str]:
    """The team's events whose names the goal quotes verbatim, in canonical casing.

    A quoted phrase is the user dictating an exact event, not a keyword to search with: it must
    reach the briefing even when the term lookup's stopwords, length cutoffs, or result caps would
    miss it. Exact (case-insensitive) match only, because a substring match here would reintroduce
    the crowding the direct lookup exists to bypass."""
    phrases = [s for p in _QUOTED_PHRASE_RE.findall(goal) if (s := p.strip())]
    phrases = list(dict.fromkeys(phrases))[:_MAX_QUOTED_PHRASES]
    lookup = _event_names_by_lower(team.id, phrases)
    return [lookup[p.lower()] for p in phrases if p.lower() in lookup]


def _goal_terms(goal: str) -> list[str]:
    """The words in a goal worth looking up as event names, longest first.

    Longest first because a specific word ("checkout") is a better lookup than a vague one
    ("flow"), and only the first few terms are searched.
    """
    words = {w for w in re.findall(r"[a-z0-9]+", goal.lower()) if len(w) >= _MIN_GOAL_TERM_CHARS}
    ranked = sorted(words - _GOAL_STOPWORDS, key=lambda w: (-len(w), w))
    return ranked[:_MAX_GOAL_TERMS]


def _events_for_goal(team: Team, goal: str) -> list[str]:
    """Custom event names to show the model: names the goal quotes verbatim, then a baseline
    sample widened by the goal's own words.

    The baseline alone cannot cover a large product. Ranking does not rescue it either, because the
    event a goal needs is often rare: "survey sent" is the 591st busiest event on a product with
    2,332 of them, so it sits outside any baseline worth putting in a prompt, while its name matches
    the word "survey" immediately.

    Quoted names get their own direct lookup because the term heuristics can miss them: their words
    can be too short or too common to be terms, and the matched-events cap can crowd them out when
    a broad term matches much of the catalogue.

    Matching only widens what the model can see. The model still chooses, and grounding still
    drops anything it invents, so a term that matches the wrong events costs prompt space rather
    than correctness.
    """
    base_qs = EventDefinition.objects.filter(team_id=team.id, last_seen_at__isnull=False).exclude(name__startswith="$")
    baseline: list[str] = []
    try:
        baseline = list(base_qs.order_by("-last_seen_at").values_list("name", flat=True)[:_MAX_BASELINE_EVENTS])
    except Exception:
        logger.warning("replay_vision.scanner_draft.baseline_events_failed", team_id=team.id, exc_info=True)

    quoted = _quoted_goal_events(team, goal)
    terms = _goal_terms(goal)
    if not terms:
        return list(dict.fromkeys([*quoted, *baseline]))

    matched: list[str] = []
    try:
        name_matches = Q()
        for term in terms:
            name_matches |= Q(name__icontains=term)
        matched = list(
            base_qs.filter(name_matches)
            .order_by("-last_seen_at")
            .values_list("name", flat=True)[:_MAX_GOAL_MATCHED_EVENTS]
        )
    except Exception:
        # A failed lookup costs the goal-matched events, not the draft.
        logger.warning("replay_vision.scanner_draft.goal_events_failed", team_id=team.id, exc_info=True)

    # Quoted then matched first: they are the ones the goal actually points at, and the briefing is
    # read in order.
    return list(dict.fromkeys([*quoted, *matched, *baseline]))


def scopes_allow_read(allowed_scopes: list[str] | None, resource: APIScopeObject) -> bool:
    """Whether a credential's API scopes permit reading `resource`.

    `None` means session or other non-token auth, which is not scope-gated (RBAC applies instead).
    Mirrors APIScopePermission's matching: `*` grants everything, and a `:write` scope implies
    `:read`. Without this, a scoped token carrying only `replay_scanner:write` and
    `session_recording:read` could name a team's surveys and receive their IDs through the draft,
    despite lacking `survey:read`.
    """
    if allowed_scopes is None:
        return True
    return "*" in allowed_scopes or f"{resource}:read" in allowed_scopes or f"{resource}:write" in allowed_scopes


def readable_entity_kinds(*, team_id: int, subject: Subject, allowed_scopes: list[str] | None) -> set[str]:
    """The kinds of team entity the caller may read: by role for the access-controlled kinds, and by
    token scope for every kind, since a draft has no viewset to enforce `required_scopes`.

    A kind the caller holds specific access to counts, so callers that act on single objects still
    check each one.
    """

    def _readable(kind: APIScopeObject) -> bool:
        resource = Resource(type=ResourceType(kind), project_id=team_id)
        if authorization.check(resource=resource, action=Action.VIEW, subject=subject):
            return True
        granted = authorization.list_objects(resource=resource, action=Action.VIEW, subject=subject)
        return granted.complete and not granted.excluded and bool(granted.ids)

    acl_kinds: tuple[APIScopeObject, ...] = ("survey", "action", "experiment")
    kinds: set[str] = {kind for kind in acl_kinds if scopes_allow_read(allowed_scopes, kind) and _readable(kind)}
    # Cohorts are team-scoped only, not in ACCESS_CONTROL_RESOURCES, so they get no resource gate,
    # but a scoped token still must hold cohort:read to receive them.
    if scopes_allow_read(allowed_scopes, "cohort"):
        kinds.add("cohort")
    return kinds


def _goal_entity_matches(
    team: Team,
    goal: str,
    user_access_control: UserAccessControl,
    allowed_scopes: list[str] | None = None,
) -> _GoalEntityMatches:
    """Surveys, actions, cohorts, and experiments the caller can read whose names match the goal.

    A goal that names a survey ("people who answered the pricing survey") cannot be filtered from
    events alone: every survey shares the same `survey sent` event, and the one the user means is
    identified by `$survey_id`. Reading the survey by name gives that ID exactly, where sampling the
    property's values would return a list of UUIDs with nothing to choose between them. Actions and
    cohorts are the team's own curated definitions of a behavior and an audience, so a goal naming
    one is the sharpest filter available. An experiment is who a change was shown to, which nothing
    in the taxonomy can stand in for: its participants are resolved from exposure, not from anything
    a page or event filter can match, so a goal about a variant needs the experiment by id.

    Matching goes through `search_entities`, the ranked full-text search behind the app's search bar,
    one bounded call per goal term because its query grammar ANDs every word of its input.

    Access control has two gates, and RBAC differs by kind. RBAC: `search_entities` applies the
    queryset filter, but that filter passes everything through when the caller has neither resource
    access nor object grants, and this helper has no viewset permission check behind it, so each
    resource in `ACCESS_CONTROL_RESOURCES` (`survey`, `action`, `experiment`) needs the
    resource-level gate here.
    `cohort` is not an access-controlled resource, so it has no resource gate to apply (gating it
    would always deny). Scope: a scoped token must not receive any resource its scopes exclude, since
    this path has no viewset to enforce `required_scopes`, so every kind is also scope-gated.
    """
    terms = _goal_terms(goal)
    if not terms:
        return _GoalEntityMatches(surveys=[], actions=[], cohorts=[], experiments=[])

    kinds = readable_entity_kinds(
        team_id=team.id, subject=Subject(user_id=user_access_control.user.pk), allowed_scopes=allowed_scopes
    )
    # `search_entities` builds its result by unioning one queryset per kind, then orders by the rank
    # those querysets annotate. With no kind it orders an empty base queryset by a column that was
    # never added, which raises.
    if not kinds:
        return _GoalEntityMatches(surveys=[], actions=[], cohorts=[], experiments=[])

    surveys: dict[str, _MatchedSurvey] = {}
    actions: dict[str, _MatchedAction] = {}
    cohorts: dict[str, _MatchedCohort] = {}
    experiment_ids: list[int] = []
    view = _SearchView(user_access_control)
    try:
        for term in terms:
            results, _, _ = search_entities(
                entities=kinds,
                query=term,
                project_id=team.project_id,
                view=view,  # type: ignore[arg-type]
                entity_map=_LIVE_SEARCH_ENTITY_MAP,
                include_counts=False,
                facade_searches=_LIVE_FACADE_SEARCHES,
            )
            for result in results:
                extra = result.get("extra_fields") or {}
                name, result_id = str(extra.get("name") or ""), str(result.get("result_id") or "")
                if not name or not result_id:
                    continue
                kind = result.get("type")
                if kind == "survey" and len(surveys) < _MAX_MATCHED_SURVEYS:
                    surveys.setdefault(result_id, _MatchedSurvey(name=name, survey_id=result_id))
                elif kind == "action" and len(actions) < _MAX_MATCHED_ACTIONS:
                    actions.setdefault(result_id, _MatchedAction(name=name, action_id=int(result_id)))
                elif kind == "cohort" and len(cohorts) < _MAX_MATCHED_COHORTS:
                    cohorts.setdefault(result_id, _MatchedCohort(name=name, cohort_id=int(result_id)))
                elif kind == "experiment" and len(experiment_ids) < _MAX_MATCHED_EXPERIMENTS:
                    # Name and variants come from the targetability read below, not from the search
                    # hit, so only the id is collected here.
                    if (experiment_id := int(result_id)) not in experiment_ids:
                        experiment_ids.append(experiment_id)
    except Exception:
        # Losing the entity matches costs the precise filters, not the draft.
        logger.warning("replay_vision.scanner_draft.goal_entities_failed", team_id=team.id, exc_info=True)
    return _GoalEntityMatches(
        surveys=list(surveys.values()),
        actions=list(actions.values()),
        cohorts=list(cohorts.values()),
        experiments=_targetable_matches(team, experiment_ids),
    )


def _targetable_matches(team: Team, experiment_ids: Sequence[int]) -> list[_MatchedExperiment]:
    """The matched experiments whose participants a scan can actually watch.

    An experiment the exposure filter would refuse — never launched, group-aggregated, no variants —
    must not reach the briefing: the draft would carry targeting that fails when the scan resolves
    it, and the wizard's own count would fail with it. So this fails CLOSED, unlike the action
    volume read: an unmeasured experiment is offered as no experiment.
    """
    if not experiment_ids:
        return []
    try:
        targetable = targetable_experiments(team, experiment_ids=experiment_ids)
    except Exception:
        logger.warning("replay_vision.scanner_draft.experiment_targetability_failed", team_id=team.id, exc_info=True)
        return []
    return [
        _MatchedExperiment(name=e.name, experiment_id=e.id, variants=e.variants) for e in targetable if e.name.strip()
    ]


def _live_actions(team: Team, actions: list[_MatchedAction]) -> list[_MatchedAction]:
    """The matched actions that still fire, each carrying its recent session count.

    A name match cannot tell a current action from one whose definition stopped matching years ago.
    An autocapture action keyed to a button's text dies when the copy changes, while its name keeps
    matching a goal about that feature. Offering a dead action costs the whole scanner, because an
    action ANDs with every other filter and takes the session count to zero.

    Fails open, because name matches without their counts still beat no matches at all.
    """
    if not actions:
        return []
    try:
        sessions = recent_action_sessions(team=team, action_ids=[action.action_id for action in actions])
    except Exception:
        logger.warning("replay_vision.scanner_draft.action_volume_failed", team_id=team.id, exc_info=True)
        return actions
    live = [replace(a, recent_sessions=count) for a in actions if (count := sessions.get(a.action_id, 0)) > 0]
    if len(live) < len(actions):
        logger.info(
            "replay_vision.scanner_draft.dead_actions_dropped",
            team_id=team.id,
            matched=len(actions),
            dropped=len(actions) - len(live),
        )
    return live


def _measured_events(team: Team, names: Sequence[str]) -> list[_CandidateEvent]:
    """The candidate events, each carrying the sessions it fired in recently.

    Fails open, because unmeasured names still beat no grounding at all: the briefing then shows
    them with no count, which reads as unknown rather than as dead.
    """
    if not names:
        return []
    try:
        sessions = recent_event_sessions(team=team, event_names=list(names))
    except Exception:
        logger.warning("replay_vision.scanner_draft.event_volume_failed", team_id=team.id, exc_info=True)
        return [_CandidateEvent(name=name) for name in names]
    # The exact name first: event definitions are unique on the name itself, so a team can hold both
    # "Signup" and "signup" as separate live events, and folding their counts together would credit
    # one with the other's volume. The case-insensitive fallback is for a definition that outlived a
    # casing change, and only when one measured name claims that spelling.
    by_lower: dict[str, list[int]] = {}
    for measured_name, count in sessions.items():
        by_lower.setdefault(measured_name.lower(), []).append(count)
    unambiguous = {lowered: counts[0] for lowered, counts in by_lower.items() if len(counts) == 1}
    return [_CandidateEvent(name=name, sessions=sessions.get(name, unambiguous.get(name.lower(), 0))) for name in names]
