"""Turning the model's proposed filters into a recordings query the team's data can satisfy."""

import re
from collections.abc import Sequence
from typing import Any, Literal

from . import goal_matching, llm_prompt

# Filters combine with AND on the recordings query, so a couple of well-chosen ones is the ceiling;
# more just zeroes out the match set.
_MAX_FILTER_EVENTS = 2

# A draft can also OR its events (see `filter_events_match`), and a goal about "created or
# edited" names the several events that each mean the same thing, which two of them cannot cover.
# An AND filter still rarely wants more than one, so the extra room is for the OR case only.
_MAX_ANY_FILTER_EVENTS = 3

# Screens match via icontains, so a short pathname like "/" or "/en" matches nearly every URL:
# it renders as a narrowing filter while narrowing nothing. Require this many non-slash
# characters before a screen can ground a filter.
_MIN_SCREEN_FILTER_CHARS = 3

# Filter pages become ONE multi-value visited_page property, which ORs its values, so several are
# safe. More than this and the filter stops describing one flow.
_MAX_FILTER_PAGES = 5

# Replaces a collapsed ":id" run when building the page regex. Matches one path segment, so the
# literal segments on both sides of the id stay anchored to the real URL structure.
_ID_WILDCARD = "[^/]+"

# Actions AND with the other filters like events do, so the same small ceiling applies.
_MAX_FILTER_ACTIONS = 2

# A cohort filter is a person-level property, and separate properties AND, so one is usually the point.
_MAX_FILTER_COHORTS = 1

# Property filters the model may attach to its chosen events. Two is enough to name a thing and
# qualify it; more usually means the filter is describing several flows at once.
_MAX_FILTER_EVENT_PROPERTIES = 2


def _page_filter_regex(pathname: str) -> str | None:
    """A ClickHouse regex matching real URLs for a collapsed grounding path, or None when the path
    cannot narrow.

    The grounding list collapses identifier segments to ":id", but real URLs hold real IDs. Replacing
    each ":id" with a single-segment wildcard keeps the WHOLE path specific: the collapsed page
    "/project/:id/replay-vision/scanners" becomes a regex matching "/project/<id>/replay-vision/
    scanners" and nothing broader. Matching a single static substring instead would lose the segments
    around the id and could collapse to a bare prefix that matches every page.
    """
    # The literal segments, ignoring the ":id" runs, are the only real content to match on. A path
    # with too little (e.g. "/", "/:id", or "/ab") would match nearly every URL, so draft no filter
    # rather than one that narrows nothing. Any other shape is kept: the scanner watches the
    # customer's product, so we don't assume their URL structure.
    static_chars = len(pathname.replace(":id", "").replace("/", ""))
    if static_chars < _MIN_SCREEN_FILTER_CHARS:
        return None
    # Escape the literal parts so a path character like "." or "-" cannot act as a regex
    # metacharacter, then rejoin with the id wildcard.
    return _ID_WILDCARD.join(re.escape(part) for part in pathname.split(":id"))


def _strip_briefing_count(value: str) -> str:
    """Remove the trailing " (123)" session count the briefing appends, leaving the bare page or
    event name."""
    return re.sub(r"\s*\(\d+\)\s*$", "", value).strip()


def _proposed_filter_values(raw: Sequence[str], allowed: Sequence[str]) -> list[str]:
    """The model's proposed filter values, with the briefing's session count removed.

    The briefing renders each page and event as "/billing (10)", and a literal-minded model copies
    the count along with the name. Stripping unconditionally corrupts a name that itself ends in a
    numeric parenthetical, so a value the briefing actually offered is left alone.
    """
    allowed_set = set(allowed)
    kept = (value.strip() if value.strip() in allowed_set else _strip_briefing_count(value) for value in raw)
    return [v for v in kept if v]


def _draft_query(
    pathnames: Sequence[str],
    events: Sequence[str],
    event_properties: Sequence[llm_prompt._LlmEventPropertyFilter] = (),
    actions: Sequence[goal_matching._MatchedAction] = (),
    cohorts: Sequence[goal_matching._MatchedCohort] = (),
    *,
    events_match: Literal["all", "any"] = "all",
) -> dict[str, Any] | None:
    """The scanner's recording filter from the grounded pages, events, and event properties.

    Pages become ONE multi-value `visited_page` property (its values OR). Each value is a regex that
    matches the collapsed page against real URLs, with ":id" runs wildcarded. Events go in the
    `events` list, where each event ANDs, with the other events and with the page property, unless
    `events_match` is "any": then the query carries the OR operand, so a session holding any one of
    the events is scanned. That operand covers the whole filter rather than the events alone, so the
    caller only asks for it when the events ARE the filter. A property filter rides on its event's
    entry, so "survey sent where $survey_id is X" stays one condition rather than matching every
    survey. The estimate the caller runs, and the review page's
    Save-at-zero gate, catch an over-constrained AND before it ever becomes a scanner.
    """
    query: dict[str, Any] = {"kind": "RecordingsQuery"}
    properties: list[dict[str, Any]] = []
    values = list(dict.fromkeys(v for p in pathnames if (v := _page_filter_regex(p)) is not None))
    if values:
        properties.append({"type": "recording", "key": "visited_page", "value": values, "operator": "regex"})
    # A cohort is a person-level property; separate properties AND, so this narrows to sessions from
    # people in the cohort on top of any page filter.
    properties.extend(
        {"type": "cohort", "key": "id", "value": cohort.cohort_id, "operator": "in"} for cohort in cohorts
    )
    if properties:
        query["properties"] = properties
    if events:
        by_event: dict[str, list[dict[str, Any]]] = {}
        for prop in event_properties:
            by_event.setdefault(prop.event, []).append(
                {"key": prop.property, "value": [prop.value], "operator": "exact", "type": "event"}
            )
        # The shape the replay filter UI produces for an event condition.
        query["events"] = [
            {
                "id": event,
                "name": event,
                "type": "events",
                "order": 0,
                **({"properties": p} if (p := by_event.get(event)) else {}),
            }
            for event in events
        ]
    if actions:
        # The shape the replay filter UI produces for an action condition.
        query["actions"] = [
            {"id": action.action_id, "name": action.name, "type": "actions", "order": 0} for action in actions
        ]
    if not any(key in query for key in ("properties", "events", "actions")):
        return None
    if events_match == "any" and len(query.get("events") or []) > 1:
        # One event is the same set either way, and leaving the operand off keeps that query
        # identical to every other single-event draft. Test-account filtering is AND'd by the query
        # runner whatever the operand, so the union still excludes internal traffic.
        query["operand"] = "OR"
    return query


def _grounded_event_properties(
    proposed: Sequence[llm_prompt._LlmEventPropertyFilter],
    *,
    kept_events: Sequence[str],
    allowed_surveys: Sequence[goal_matching._MatchedSurvey],
) -> list[llm_prompt._LlmEventPropertyFilter]:
    """Property filters whose event survived grounding and whose value the briefing actually showed.

    A property filter narrows a scan, so an invented value is worse than a dropped one: it would
    match nothing and the scanner would never run. Only values read back from the team's own data
    are allowed through.
    """
    allowed_values = {s.survey_id for s in allowed_surveys}
    # Keyed case-insensitively because grounding can rewrite a kept event to the team's canonical
    # casing; the property filter must ride on that exact spelling to land on its event's entry.
    kept = {e.lower(): e for e in kept_events}
    out: list[llm_prompt._LlmEventPropertyFilter] = []
    for prop in proposed:
        event, name, value = prop.event.strip(), prop.property.strip(), prop.value.strip()
        canonical_event = kept.get(event.lower())
        if canonical_event is None or name != goal_matching._SURVEY_ID_PROPERTY or value not in allowed_values:
            continue
        out.append(llm_prompt._LlmEventPropertyFilter(event=canonical_event, property=name, value=value))
        if len(out) >= _MAX_FILTER_EVENT_PROPERTIES:
            break
    return out


def _grounded_targeting(
    experiment_name: str, variant: str, *, allowed: Sequence[goal_matching._MatchedExperiment]
) -> dict[str, Any] | None:
    """The `experiment_targeting` blob for the drafted experiment filter, or None for no targeting.

    Grounded by construction: a name maps back to a matched experiment's own id, so an invented one
    has no id to resolve to and drops out. An invented variant falls back to every variant, because
    the exposure filter refuses a variant the experiment doesn't define — that would take the whole
    scan down, where all variants still answers a wider version of the goal.
    """
    # A name is stored verbatim, so an untrimmed key would never match a padded name itself.
    matched = {e.name.strip(): e for e in allowed}.get(experiment_name.strip())
    if matched is None:
        return None
    variant_key = variant.strip()
    return {
        "experiment_id": matched.experiment_id,
        "variant": variant_key if variant_key in matched.variants else None,
    }


def _pages_only(query: dict[str, Any] | None) -> dict[str, Any] | None:
    """The draft's page and cohort filters, without its events and actions. None when the draft has
    no page filter to fall back to.

    Cohorts stay because a cohort says who the goal is about, not what the product still emits.
    Dropping one would scan those pages for everybody, spending credits on sessions the goal never
    asked about. When the cohort is itself what matched nothing, the caller's re-estimate comes back
    zero again and the original draft is kept.

    Keeps `filter_test_accounts`, because dropping it would widen the scan to internal traffic while
    trying to make the filter match.
    """
    if not query:
        return None
    properties = query.get("properties") or []
    pages = [p for p in properties if p.get("key") == "visited_page"]
    if not pages:
        return None
    cohorts = [p for p in properties if p.get("type") == "cohort"]
    return {
        "kind": "RecordingsQuery",
        "properties": [*pages, *cohorts],
        "filter_test_accounts": query.get("filter_test_accounts", True),
    }
