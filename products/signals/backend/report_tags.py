"""Slug tags on inbox reports, and the rules every writer follows.

- A writer sends the whole set. A list replaces the stored set, and `None` (an omitted field)
  keeps it. This is the task tags rule.
- A merge gives the survivor the union of its own tags and the sources' tags (`union_report_tags`).
- A stack plan layer starts with the plan's tags.
- A report never takes tags from its signals' `extra.tags`.
- Research writes the whole set with the title and summary on each pass (`coerce_report_tags`). An
  invalid tag from the agent is dropped with a warning, so it never fails the run.

Reference tags are the one reserved form. A reference tag says which PostHog object a report is
about, as `ref-<type>-<id>`, and is a reference tag only when it matches an entry of
`REFERENCE_TAG_TYPES` in full, so a category tag such as `account-churn` is never one. A product
builds the tag with `reference_tag` and lists the reports about an object with the `tags` filter of
the Inbox report list. Two rules apply to reference tags, and every other tag stays free-form:

- A replace keeps them. `set_report_tags` and the research write keep the reference tags a report
  already holds when the new set leaves them out, so no agent can remove one. They count toward
  `SignalReport.MAX_TAGS` and are kept first: research output is cut to fit, and a scout write that
  passes the cap fails. A report holds at most `MAX_REFERENCE_TAGS`, so free-form tags always have
  room. Research output cannot add one, because the research agent has no checked id to give, so
  `coerce_report_tags` drops it.
- They stay out of the vocabulary. `team_tag_vocabulary` and `scout_report_tags_in_use` skip them,
  because an id is not a slug that another writer should reuse.

A reference tag is a convention, not a validated link: nothing checks that the object exists or
belongs to the report's project. No API removes one, so a report caps its reference tags at
`MAX_REFERENCE_TAGS`, well under `SignalReport.MAX_TAGS`, which keeps room for free-form tags and
stops a scout from freezing the set. A staff member removes a wrong one through the Django admin.

Tags live in the `SignalReport.tags` column, not in the shared `TaggedItem` system. Every reader
filters one column with no join, `Tag` rows would show report tags in the tag picker for other
objects, and a `TaggedItem` delete writes an activity log row on each replace.
"""

import re
import uuid
from collections import Counter
from collections.abc import Sequence

import structlog

from products.signals.backend.models import SignalReport
from products.signals.backend.scout_harness.tags import slugify_tag

logger = structlog.get_logger(__name__)

# The research prompt shows this many of the team's most-used tags, so a run reuses a tag before it
# invents a near duplicate.
TEAM_TAG_VOCABULARY_SIZE = 30
# The vocabulary query reads at most this many of the team's newest reports, so its cost does not
# grow with the team's report history.
TEAM_TAG_VOCABULARY_SAMPLE = 500

_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

# The object types a reference tag can name, each with the pattern its id must match in full. A new
# type is one entry here, and `ref-<type>-<id>` must fit in `SignalReport.MAX_TAG_LENGTH`.
REFERENCE_TAG_TYPES: dict[str, str] = {
    "account": _UUID_PATTERN,
}

# Kept well under `SignalReport.MAX_TAGS`. No writer can remove a reference tag, so a report that
# filled the whole cap with them could never take a free-form tag again, and every later tag write on
# it would fail.
MAX_REFERENCE_TAGS = 5

_REFERENCE_TAG = re.compile(
    "|".join(f"ref-{re.escape(type_name)}-{id_pattern}" for type_name, id_pattern in REFERENCE_TAG_TYPES.items())
)


def is_reference_tag(tag: str) -> bool:
    return _REFERENCE_TAG.fullmatch(tag) is not None


def reference_tag(type_name: str, object_id: str | int | uuid.UUID) -> str:
    """The reference tag for one PostHog object, such as `ref-account-<uuid>`.

    Raises `ValueError` for a type that `REFERENCE_TAG_TYPES` does not list, or an id that does not
    match the type's pattern.
    """
    if type_name not in REFERENCE_TAG_TYPES:
        raise ValueError(f"unknown reference tag type {type_name!r}")
    tag = f"ref-{type_name}-{str(object_id).lower()}"
    if not is_reference_tag(tag):
        raise ValueError(f"{object_id!r} is not a valid {type_name} id for a reference tag")
    return tag


def keep_reference_tags(stored: Sequence[str], tags: Sequence[str]) -> list[str]:
    """`tags` followed by each reference tag in `stored` that `tags` leaves out. Applies no cap."""
    return [*tags, *(tag for tag in stored if is_reference_tag(tag) and tag not in tags)]


def cap_report_tags(tags: Sequence[str]) -> list[str]:
    """Distinct `tags` cut to `SignalReport.MAX_TAGS`, in their order, cutting free-form tags first.

    Keeps the first `MAX_REFERENCE_TAGS` reference tags and drops the rest.
    """
    references = [tag for tag in tags if is_reference_tag(tag)][:MAX_REFERENCE_TAGS]
    free_form = [tag for tag in tags if not is_reference_tag(tag)][: SignalReport.MAX_TAGS - len(references)]
    kept = {*references, *free_form}
    return [tag for tag in tags if tag in kept]


def normalize_report_tags(tags: list[str]) -> list[str]:
    """Deduped kebab-case slugs in first-seen order, by the same rules as scout finding tags.

    Raises `ValueError` when there are more than `SignalReport.MAX_TAGS`, or when a tag is empty or
    too long after normalization, so a writer learns that its tags did not stick.
    """
    if len(tags) > SignalReport.MAX_TAGS:
        raise ValueError(f"tags has {len(tags)} entries, max is {SignalReport.MAX_TAGS}")
    normalized: list[str] = []
    for raw in tags:
        slug = slugify_tag(raw)
        if not slug:
            raise ValueError(f"tag {raw!r} is empty after slug normalization")
        if len(slug) > SignalReport.MAX_TAG_LENGTH:
            raise ValueError(f"tag {raw!r} exceeds {SignalReport.MAX_TAG_LENGTH} chars after normalization")
        if slug not in normalized:
            normalized.append(slug)
    return normalized


def coerce_report_tags(tags: Sequence[object]) -> list[str]:
    """`normalize_report_tags` for agent output, which must never fail a research run.

    Drops each tag that does not normalize and each reference tag, and keeps the first
    `SignalReport.MAX_TAGS`, with a warning for each loss instead of a `ValueError`.
    """
    kept: list[str] = []
    # Counts by reason only, never the tag text: agent output can carry customer data or secrets.
    rejected: Counter[str] = Counter()
    for raw in tags:
        slug = slugify_tag(raw) if isinstance(raw, str) else ""
        if not isinstance(raw, str):
            rejected["not_a_string"] += 1
        elif not slug:
            rejected["empty_after_normalization"] += 1
        elif len(slug) > SignalReport.MAX_TAG_LENGTH:
            rejected["too_long"] += 1
        elif is_reference_tag(slug):
            rejected["reference_tag"] += 1
        elif slug not in kept:
            kept.append(slug)
    if len(kept) > SignalReport.MAX_TAGS:
        rejected["over_the_cap"] = len(kept) - SignalReport.MAX_TAGS
        kept = kept[: SignalReport.MAX_TAGS]
    if rejected:
        logger.warning("report tags: dropped tags", rejected=dict(rejected))
    return kept


def team_tag_vocabulary(team_id: int) -> list[str]:
    """The team's most-used report tags, most-used first, counted over its newest reports."""
    # Limit first and filter in Python. A SQL filter on `tags` or `status` before the limit can walk
    # the team's whole history on the `(team, created_at)` index when few reports match.
    rows = (
        SignalReport.objects.filter(team_id=team_id)
        .order_by("-created_at")
        .values_list("tags", "status")[:TEAM_TAG_VOCABULARY_SAMPLE]
    )
    counts = Counter(
        tag
        for tags, status in rows
        if status != SignalReport.Status.DELETED
        for tag in tags
        if not is_reference_tag(tag)
    )
    return [tag for tag, _ in counts.most_common(TEAM_TAG_VOCABULARY_SIZE)]


def set_report_tags(report: SignalReport, tags: list[str] | None) -> bool:
    """Replace the report's tags with `normalize_report_tags(tags)`, keeping its reference tags.

    Returns True when the stored set changed. Raises `ValueError` from `normalize_report_tags`, when
    the set holds more than `MAX_REFERENCE_TAGS` reference tags, or when the kept reference tags take
    the set past `SignalReport.MAX_TAGS`, and leaves the stored set as it was.
    """
    if tags is None:
        return False
    normalized = keep_reference_tags(report.tags, normalize_report_tags(tags))
    reference_count = sum(1 for tag in normalized if is_reference_tag(tag))
    if reference_count > MAX_REFERENCE_TAGS:
        raise ValueError(
            f"tags has {reference_count} reference tags with the ones the report keeps, max is {MAX_REFERENCE_TAGS}"
        )
    if len(normalized) > SignalReport.MAX_TAGS:
        raise ValueError(
            f"tags has {len(normalized)} entries with the reference tags the report keeps, max is "
            f"{SignalReport.MAX_TAGS}. Reference tags (`ref-<type>-<id>`) cannot be removed, so send fewer other tags"
        )
    if normalized == report.tags:
        return False
    report.tags = normalized
    # Only `tags`, so a retag does not bump `updated_at` and skips the status and document receivers.
    report.save(update_fields=["tags"])
    return True


def union_report_tags(*tag_sets: Sequence[str]) -> list[str]:
    """The union of already-normalized tag sets in first-seen order, capped by `cap_report_tags`."""
    merged: list[str] = []
    for tags in tag_sets:
        for tag in tags:
            if tag not in merged:
                merged.append(tag)
    return cap_report_tags(merged)


def research_report_tags(stored: Sequence[str], tags: Sequence[object]) -> list[str]:
    """The set a research pass writes: its coerced output plus the stored reference tags, capped."""
    return cap_report_tags(keep_reference_tags(stored, coerce_report_tags(tags)))
