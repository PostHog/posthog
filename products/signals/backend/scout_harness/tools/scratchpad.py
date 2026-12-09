"""Durable memory tools: read/write `SignalScratchpad` entries for the team.

The scout calls `remember`/`forget` via this module. Scratchpad is the narrow
per-team memory surface — MCP-readable across agents — that other scouts and
PostHog AI can read to see what the scout fleet has learned about a team.

Simplified in PR 2 review: `tags`, `scope`, and `authority` were dropped (none were
earning their keep on the stack). Retrieval is ILIKE on `content` and `key` only.
Entries are durable by default; `expires_at` is the opt-in TTL for the ones that
are only true for a while, mirroring `notes.py`.
"""

from __future__ import annotations

import re
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any, TypeVar
from uuid import UUID

from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Q, QuerySet, TextField, Value
from django.db.models.functions import Length, Substr
from django.utils import timezone

from posthog.dataclasses import frozen

from products.signals.backend.constants import SCRATCHPAD_REVISIONS_PER_KEY
from products.signals.backend.models import SignalScoutRun, SignalScratchpad, SignalScratchpadRevision
from products.signals.backend.scout_harness.note_targets import PIPELINE_AUDIENCE_PREFIX
from products.signals.backend.scout_harness.prompt import FOLLOWUP_KEY_PREFIX, MEMORY_UPKEEP_SCOUT
from products.signals.backend.scout_harness.tools.runs import _build_task_url

logger = logging.getLogger(__name__)

# Key prefix a scout writes when its quick close-out finds the product it watches is not in use.
NOT_IN_USE_KEY_PREFIX = "not-in-use:"
# `SignalScoutRun.metadata` key counting the run's `not-in-use:` writes. It is the source of the
# `derived.has_not_in_use_closeout` flag.
NOT_IN_USE_WRITES_KEY = "not_in_use_writes"
IMPROVE_KEY_PREFIX = "improve:"
SPEND_SUGGESTION_KEY_SUFFIX = ":spend"
# `SignalScoutRun.metadata` key counting the run's writes to its own `improve:<skill>:spend` entry.
SPEND_SUGGESTION_WRITES_KEY = "spend_suggestion_writes"

# Defensive cap on search results.
DEFAULT_SCRATCHPAD_SEARCH_LIMIT = 20
MAX_SCRATCHPAD_SEARCH_LIMIT = 1000

# Keys/content are agent-chosen prose. Match the model's column lengths so callers
# get a clean error before hitting the DB.
MAX_SCRATCHPAD_KEY_LENGTH = 300

# `content` is an unbounded TextField read verbatim into future-run prompts — cap it so a
# runaway write can't bloat the scratchpad or a later prompt. Generous for prose.
MAX_SCRATCHPAD_CONTENT_LENGTH = 50_000

# The columns `_to_entry` reads, joined run and task run included. Both joined rows also carry
# unbounded text and JSON columns, and a search must not fetch them.
_ENTRY_FIELDS = (
    "team_id",
    "key",
    "content",
    "created_at",
    "updated_at",
    "expires_at",
    "created_by_identity",
    "created_by_run__skill_name",
    "created_by_run__task_run__task_id",
)

_REVISION_FIELDS = (
    "team_id",
    "content",
    "expires_at",
    "change",
    "changed_at",
    "changed_by_identity",
    "changed_by_run__skill_name",
    "changed_by_run__task_run__task_id",
)


class InvalidScratchpadError(ValueError):
    """The agent tried to write a memory with invalid shape (empty key, oversized, etc)."""


class ScratchpadConflictError(Exception):
    """A `remember` precondition failed: the entry changed since the caller read it, or no longer exists.

    `current_updated_at` is the stored entry's `updated_at`, or None when no entry has the key, so the
    caller can read the entry again and decide.
    """

    def __init__(self, *, key: str, current_updated_at: str | None) -> None:
        self.key = key
        self.current_updated_at = current_updated_at
        if current_updated_at is None:
            message = f"no entry has the key '{key}', so nothing was written"
        else:
            message = f"the entry '{key}' changed since you read it, so nothing was written"
        super().__init__(message)


class ScratchpadForgetRefusedError(Exception):
    """The calling run's scout may not delete entries, so it must retire them by expiry instead."""

    def __init__(self, *, skill_name: str) -> None:
        self.skill_name = skill_name
        super().__init__(
            f"`{skill_name}` runs cannot forget scratchpad entries, so nothing was deleted. To retire an entry, "
            "rewrite it with `remember`, keep its content, and set `expires_at` a few minutes ahead. "
            "A retired entry stays readable with `include_expired=true` and keeps its creator."
        )


def assert_skill_may_forget(skill_name: str | None) -> None:
    """Refuse a `forget` from the memory upkeep scout.

    The upkeep scout rewrites every other scout's memory. A `forget` deletes the entry, and the janitor later
    deletes its revisions, so one wrong call loses memory another scout relies on with no way back. A
    retirement by expiry keeps the entry readable and attributed to the scout that wrote it.
    """
    if skill_name == MEMORY_UPKEEP_SCOUT:
        raise ScratchpadForgetRefusedError(skill_name=skill_name)


@dataclass(frozen=True)
class ScratchpadRevision:
    """The state an entry held before one write replaced (`overwrite`) or deleted (`forget`) it."""

    content: str
    expires_at: str | None
    change: str
    changed_at: str
    changed_by_run_id: str | None = None
    changed_by_skill: str | None = None
    changed_by_run_url: str | None = None


@dataclass(frozen=True)
class ScratchpadRevivedExpiry:
    """The expiry a `remember` overruled because it wrote onto an entry whose `expires_at` had passed."""

    expires_at: str
    # The writer and time of the change that set `expires_at`. Null when no revision proves who set it.
    set_by_skill: str | None = None
    set_at: str | None = None


@dataclass(frozen=True)
class ScratchpadEntry:
    key: str
    content: str
    # Set on a search that returns bodies. `content_next_offset` is where the rest of the body starts, for the
    # next search's `content_offset`, or null when `content` reaches the end. Both count characters.
    content_total_length: int | None = None
    content_next_offset: int | None = None
    created_at: str | None = None
    updated_at: str | None = None
    expires_at: str | None = None
    created_by_run_id: str | None = None
    # Who created the entry: the scout run's skill name, resolved from `created_by_run`, or the
    # stored `pipeline:*` identity when a report-pipeline stage wrote it and there is no run.
    created_by_skill: str | None = None
    created_by_run_url: str | None = None
    revisions: list[ScratchpadRevision] | None = None
    # The change hints below are set only by an exact-key read with `include_change_hints`, and by `remember`.
    # `expired` marks an entry whose expiry hid it: the content is blank and the row still exists.
    expired: bool = False
    last_changed_by_skill: str | None = None
    last_changed_at: str | None = None
    revived_expiry: ScratchpadRevivedExpiry | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def search_scratchpad(
    *,
    team_id: int,
    text: str | None = None,
    key: str | None = None,
    key_prefix: str | None = None,
    skill_name: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = DEFAULT_SCRATCHPAD_SEARCH_LIMIT,
    keys_only: bool = False,
    content_max_chars: int | None = None,
    content_offset: int = 0,
    include_expired: bool = False,
    include_revisions: bool = False,
    include_change_hints: bool = False,
) -> list[ScratchpadEntry]:
    """Return memories the agent should consider when planning a run, newest first.

    `text` matches ILIKE against `content` and `key`. The previous `tags` filter
    + GIN index were dropped in PR 2 review.

    Expired entries (`expires_at` in the past) are excluded by default, so a memory a
    scout wrote as time-boxed stops loading into run prompts on its own rather than
    waiting for a `forget` that rarely comes. `include_expired=True` brings them back
    for a human auditing what the fleet remembered and when it lapsed. This filters the
    read only — while an entry is inside its post-expiry grace, `forget` and the
    `remember` upsert still see the key. Once the expiry is well past (see
    `prune_expired_scratchpad_entries`), the daily janitor hard-deletes the row.

    `key` is an exact match on the unique `(team, key)` pair — at most one row, and the
    only way to fetch a known entry reliably. `text` can't stand in for it: an ILIKE
    across content *and* key means a key mentioned inside enough other bodies pushes the
    row you wanted past the limit.

    `key_prefix` keeps the entries whose key starts with it, case-sensitively, so one family of
    keys (`followup:<skill>:`, `report:`) can be read without the bodies that merely quote the
    prefix. `%` and `_` match literally, and `signal_scratchpad_key_like_idx` serves the `LIKE`.

    `include_revisions` with `key` attaches the entry's earlier versions, newest first. A key
    that `forget` deleted still has its revisions until the janitor removes them, so the read
    returns a blank entry (no `created_at`) carrying them. It is ignored without `key`, so a
    default search never reads the revision table.

    `include_change_hints` with `key` tells the caller what other writers did to the entry. A found entry
    gets `last_changed_by_skill` / `last_changed_at` from its newest revision. When the entry exists but
    only its expiry hides it, the read returns it with `expired` set and a blank body instead of nothing,
    because an empty list reads as a memory that never existed and the caller would rebuild it. On that
    marker the two fields name the change that set the expiry, and stay null when no revision proves it
    (see `_expiry_setter`). It is ignored without `key`, so a wide search costs no extra query.

    `skill_name` keeps the entries one writer created, the same writer `created_by_skill` names.
    A per-scout view needs this in SQL, because the newest rows across the fleet can fill the
    limit before one scout's entries appear. See `_creator_filter` for how it stays indexed.

    `date_from` / `date_to` are a half-open window on `updated_at` (the entry's
    sort key) — `updated_at >= date_from` and `updated_at < date_to`. Pass `date_to`
    (the `updated_at` of the oldest entry seen) to walk backwards past the result
    cap on subsequent calls (cursor-style iteration), mirroring `search_recent_runs`.

    Result-scoping projections keep an orientation/dedupe scan from pulling every
    entry's full body — `content` is an unbounded TextField, so a wide scan can
    return up to `MAX_SCRATCHPAD_CONTENT_LENGTH × limit` characters of prose the
    caller doesn't need yet:
    - `keys_only=True` blanks `content` entirely — return just keys + metadata to
      pick the entries worth a full read, then re-query the chosen ones.
    - `content_max_chars=N` truncates each `content` to the first `N` characters
      (a preview). Ignored when `keys_only=True`, which already drops the body.
    - `content_offset=N` starts each `content` at character `N`, so a body longer than one
      read can be paged with `content_next_offset`. Revisions are not paged.

    Both projections are applied in SQL, not after the fact: a preview that Postgres
    trims still costs the full row to fetch and hand to Django, which defeats the point
    on exactly the wide scans these exist for.
    """
    clamped_limit = _clamp_search_limit(limit)
    # Join the creating run (and its task_run) so per-row skill/url resolution in `_to_entry`
    # stays a single query rather than an N+1 across the result window.
    qs = (
        SignalScratchpad.objects.filter(team_id=team_id)
        .select_related("created_by_run", "created_by_run__task_run")
        .only(*_ENTRY_FIELDS)
    )
    if key:
        qs = qs.filter(key=key)
    if key_prefix:
        qs = qs.filter(key__startswith=key_prefix)
    if text:
        qs = qs.filter(Q(content__icontains=text) | Q(key__icontains=text))
    if skill_name:
        qs = qs.filter(_creator_filter(team_id=team_id, skill_name=skill_name))
    if date_from is not None:
        qs = qs.filter(updated_at__gte=date_from)
    if date_to is not None:
        qs = qs.filter(updated_at__lt=date_to)
    now = timezone.now()
    matching = qs
    if not include_expired:
        qs = qs.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
    qs = _project_content_in_sql(
        qs, keys_only=keys_only, content_max_chars=content_max_chars, content_offset=content_offset, paged=True
    )
    rows = list(qs.order_by("-updated_at", "-id")[:clamped_limit])
    entries = [
        _to_entry(row, keys_only=keys_only, content_max_chars=content_max_chars, content_offset=content_offset)
        for row in rows
    ]
    if key and include_change_hints:
        if rows:
            entries = [_with_last_change(entries[0], _newest_overwrite(rows[0]))]
        elif not include_expired:
            # Every other filter still applies, so the marker appears only when the expiry alone hid the row.
            expired = matching.filter(expires_at__lte=now)
            expired_row = _project_content_in_sql(expired, keys_only=True, content_max_chars=None).first()
            if expired_row is not None:
                entries = [_expired_marker(expired_row)]
    if not (include_revisions and key):
        return entries
    revisions = _revisions_for_key(team_id=team_id, key=key, keys_only=keys_only, content_max_chars=content_max_chars)
    if entries:
        return [replace(entries[0], revisions=revisions)]
    # Filtered rows (an expired entry, a window miss) still exist, so only a deleted key gets the blank.
    if revisions and not SignalScratchpad.objects.filter(team_id=team_id, key=key).exists():
        return [ScratchpadEntry(key=key, content="", revisions=revisions)]
    return []


def has_live_entry_created_by(*, team_id: int, skill_name: str) -> bool:
    """Whether `skill_name` created an unexpired entry on the team, in one existence query.

    Not an agent tool. The run prompt reads it to decide whether a section about another scout's
    entries applies, so it matches the creator the same indexed way `search_scratchpad` does.
    """
    return (
        SignalScratchpad.objects.filter(team_id=team_id)
        .filter(_creator_filter(team_id=team_id, skill_name=skill_name))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .exists()
    )


@frozen
class ScratchpadCounts:
    live: int
    without_expiry: int
    not_updated_since_cutoff: int


def count_live_entries_created_by(*, team_id: int, skill_name: str, updated_before: datetime) -> ScratchpadCounts:
    """How many unexpired entries `skill_name` created on the team, in one aggregate query.

    Not an agent tool. The run prompt shows a scout these counts so it can judge the state of its
    own memory. It matches the creator the same indexed way `has_live_entry_created_by` does.
    """
    counts = (
        SignalScratchpad.objects.filter(team_id=team_id)
        .filter(_creator_filter(team_id=team_id, skill_name=skill_name))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .aggregate(
            live=Count("id"),
            without_expiry=Count("id", filter=Q(expires_at__isnull=True)),
            not_updated_since_cutoff=Count("id", filter=Q(updated_at__lt=updated_before)),
        )
    )
    return ScratchpadCounts(
        live=counts["live"],
        without_expiry=counts["without_expiry"],
        not_updated_since_cutoff=counts["not_updated_since_cutoff"],
    )


def search_scratchpad_naming(
    *,
    team_id: int,
    key_prefix: str,
    terms: Sequence[str],
    limit: int = DEFAULT_SCRATCHPAD_SEARCH_LIMIT,
) -> list[ScratchpadEntry]:
    """Entries under `key_prefix` whose key or content names one of `terms` as a whole token.

    Not an agent tool, and deliberately not `search_scratchpad(text=...)`. That search is a
    substring ILIKE, which is what an agent exploring its own prose wants and the wrong thing for
    resolving an identifier: a login like `ai` matches `email`, and one scan per term turns a caller
    holding a list into a query fan-out. Terms are matched on a non-alphanumeric boundary, all of
    them in one query, and the body is projected away because a caller here wants the holders.
    """
    wanted = [term for term in dict.fromkeys(terms) if term]
    if not wanted:
        return []
    boundary = "[^A-Za-z0-9_-]"
    pattern = f"(^|{boundary})({'|'.join(re.escape(term) for term in wanted)})({boundary}|$)"
    qs = (
        SignalScratchpad.objects.filter(team_id=team_id, key__startswith=key_prefix)
        .select_related("created_by_run", "created_by_run__task_run")
        .only(*_ENTRY_FIELDS)
    )
    qs = _project_content_in_sql(qs, keys_only=True, content_max_chars=None)
    # The UPPER(...) trigram indexes cannot serve `iregex`, so narrow with `icontains` first. Any
    # whole-token match is also a substring match, so the regex then only drops partial matches.
    contains_any = Q()
    for term in wanted:
        contains_any |= Q(content__icontains=term) | Q(key__icontains=term)
    qs = qs.filter(contains_any)
    qs = qs.filter(Q(content__iregex=pattern) | Q(key__iregex=pattern))
    qs = qs.filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    qs = qs.order_by("-updated_at", "-id")[: _clamp_search_limit(limit)]
    return [_to_entry(row, keys_only=True) for row in qs]


def remember(
    *,
    team_id: int,
    key: str,
    content: str,
    run_id: str | None = None,
    identity: str | None = None,
    expires_at: datetime | None = None,
    if_updated_at: datetime | None = None,
    changed_by_run_id: str | None = None,
) -> ScratchpadEntry:
    """Write or update a memory entry. Idempotent on `(team, key)`.

    A write carries the entry's whole state, `expires_at` included: passing one sets
    the expiry, omitting one clears it. Sticky expiry would be the worse default —
    a scout rewriting an entry that has since become permanent has no way to know an
    earlier run put a clock on it, and the entry would keep vanishing.

    `identity` names a report-pipeline writer (`pipeline:report-research`,
    `pipeline:implementation`), which has no `SignalScoutRun` row to point `run_id` at.
    It is stored on create only, so provenance names the entry's author rather than
    whoever last rewrote it — the same rule `created_by_run` follows.

    `if_updated_at` makes the write conditional on the entry being the one the caller read. When
    the stored `updated_at` differs, or no entry has the key, nothing is written and
    `ScratchpadConflictError` is raised. Without it the last writer wins.

    A write that changes an existing entry's `content` or `expires_at` first stores the previous
    state as a `SignalScratchpadRevision`, attributed to `changed_by_run_id` (the run the caller's
    token is bound to, not the body's `run_id`) or `identity`. Restoring is a plain write of the
    earlier content.

    A write onto an entry whose `expires_at` has passed still succeeds and revives it. The returned entry
    then carries `revived_expiry`, so the writer knows it overruled an expiry another writer may have set
    on purpose.

    The previous `human_confirmed` authority guard was dropped — the human-in-the-
    loop write path was reserved-for-future and never landed. Re-add if it ships.
    """
    _validate_entry(key=key, content=content, expires_at=expires_at)

    try:
        row, revived_expiry = _upsert_entry(
            team_id=team_id,
            key=key,
            content=content,
            run_id=run_id,
            identity=identity,
            expires_at=expires_at,
            if_updated_at=if_updated_at,
            changed_by_run_id=changed_by_run_id,
        )
    except IntegrityError:
        # Lost the create race: our SELECT saw no row, but a concurrent request
        # committed an insert for the same `(team, key)` before ours, tripping the
        # unique constraint. The row now exists, so a single retry resolves to the
        # update branch and preserves the idempotent-upsert contract. A conditional write never
        # creates a row, so it never reaches this branch.
        row, revived_expiry = _upsert_entry(
            team_id=team_id,
            key=key,
            content=content,
            run_id=run_id,
            identity=identity,
            expires_at=expires_at,
            if_updated_at=if_updated_at,
            changed_by_run_id=changed_by_run_id,
        )
    return replace(_to_entry(row), revived_expiry=revived_expiry)


def is_spend_suggestion_key(key: str) -> bool:
    return key.startswith(IMPROVE_KEY_PREFIX) and key.endswith(SPEND_SUGGESTION_KEY_SUFFIX)


def record_not_in_use_write(*, run_id: str, team_id: int) -> None:
    """Count a `not-in-use:` scratchpad write against the run that made it.

    The caller resolves `run_id` from the sandbox token, never from the request body. The keys
    are not skill-namespaced and sibling scouts on one team run at the same time, so a read of
    the run window at finalize could credit one scout's close-out to another scout's run.
    """
    _count_run_write(run_id=run_id, team_id=team_id, counter_key=NOT_IN_USE_WRITES_KEY)


def record_spend_suggestion_write(*, run_id: str, team_id: int, key: str) -> None:
    """Count a write to the run's own `improve:<skill>:spend` entry against the run that made it.

    Resolved from the sandbox token like `record_not_in_use_write`. Only the key for the run's own
    skill counts, because the suggestion is about the scout the key names.
    """
    _count_run_write(
        run_id=run_id,
        team_id=team_id,
        counter_key=SPEND_SUGGESTION_WRITES_KEY,
        counts=lambda run: key == f"{IMPROVE_KEY_PREFIX}{run.skill_name}{SPEND_SUGGESTION_KEY_SUFFIX}",
    )


def run_wrote_spend_suggestion(*, run_id: UUID | str, team_id: int) -> bool:
    count = (
        SignalScoutRun.objects.for_team(team_id)
        .filter(pk=run_id)
        .values_list(f"metadata__{SPEND_SUGGESTION_WRITES_KEY}", flat=True)
        .first()
    )
    return isinstance(count, int) and count > 0


def _count_run_write(
    *,
    run_id: str,
    team_id: int,
    counter_key: str,
    counts: Callable[[SignalScoutRun], bool] | None = None,
) -> None:
    """Bump a write counter on the run's `metadata`.

    Best-effort: the memory write has already committed, so a failure here is logged and the
    write stays.
    """
    try:
        with transaction.atomic():
            run = SignalScoutRun.objects.for_team(team_id).select_for_update().filter(pk=run_id).first()
            if run is None or (counts is not None and not counts(run)):
                return
            metadata = dict(run.metadata or {})
            existing = metadata.get(counter_key)
            metadata[counter_key] = (existing if isinstance(existing, int) else 0) + 1
            run.metadata = metadata
            run.save(update_fields=["metadata"])
    except Exception:
        logger.exception("signals_scout.scratchpad: failed to record %s for run %s", counter_key, run_id)


def _upsert_entry(
    *,
    team_id: int,
    key: str,
    content: str,
    run_id: str | None,
    identity: str | None,
    expires_at: datetime | None,
    if_updated_at: datetime | None,
    changed_by_run_id: str | None,
) -> tuple[SignalScratchpad, ScratchpadRevivedExpiry | None]:
    with transaction.atomic():
        _lock_scratchpad_key(team_id=team_id, key=key)
        existing = SignalScratchpad.objects.select_for_update().filter(team_id=team_id, key=key).first()
        # The row lock makes the comparison and the write atomic: no other writer can change the
        # entry between this check and the save below.
        if if_updated_at is not None and (existing is None or existing.updated_at != if_updated_at):
            raise ScratchpadConflictError(
                key=key,
                current_updated_at=existing.updated_at.isoformat() if existing is not None else None,
            )
        if existing is None:
            created = SignalScratchpad.objects.create(
                team_id=team_id,
                key=key,
                content=content,
                created_by_run_id=run_id,
                created_by_identity=identity,
                expires_at=expires_at,
            )
            return created, None
        now = timezone.now()
        revived_expiry = None
        if existing.expires_at is not None and existing.expires_at <= now and (expires_at is None or expires_at > now):
            # Read before this write stores its own revision, which would become the newest.
            revived_expiry = _revived_expiry(existing, existing.expires_at)
        if existing.content != content or existing.expires_at != expires_at:
            _store_revision(
                existing,
                change=SignalScratchpadRevision.Change.OVERWRITE,
                changed_by_run_id=changed_by_run_id,
                changed_by_identity=identity,
            )
        existing.content = content
        existing.expires_at = expires_at
        # Don't overwrite `created_by_run` / `created_by_identity` so we keep the original
        # creator's lineage.
        existing.save(update_fields=["content", "expires_at", "updated_at"])
        return existing, revived_expiry


def forget(
    *, team_id: int, key: str, changed_by_run_id: str | None = None, changed_by_identity: str | None = None
) -> bool:
    """Delete an entry by key. Returns whether anything was removed (False = no-op).

    The deleted state is stored as a revision first, so it stays readable by key until the
    janitor removes it.

    Raises `ScratchpadForgetRefusedError` when `changed_by_run_id` names a run of the memory upkeep
    scout, whether or not the key exists.
    """
    if changed_by_run_id is not None:
        assert_skill_may_forget(
            SignalScoutRun.objects.for_team(team_id)
            .filter(pk=changed_by_run_id)
            .values_list("skill_name", flat=True)
            .first()
        )
    with transaction.atomic():
        _lock_scratchpad_key(team_id=team_id, key=key)
        existing = SignalScratchpad.objects.select_for_update().filter(team_id=team_id, key=key).first()
        if existing is None:
            return False
        _store_revision(
            existing,
            change=SignalScratchpadRevision.Change.FORGET,
            changed_by_run_id=changed_by_run_id,
            changed_by_identity=changed_by_identity,
        )
        existing.delete()
    return True


def discard(*, team_id: int, key: str) -> bool:
    """Remove a memory and its entire history without saving a final revision."""
    with transaction.atomic():
        _lock_scratchpad_key(team_id=team_id, key=key)
        deleted_entry, _ = SignalScratchpad.objects.filter(team_id=team_id, key=key).delete()
        deleted_revisions, _ = SignalScratchpadRevision.objects.filter(team_id=team_id, key=key).delete()
        return bool(deleted_entry or deleted_revisions)


def _lock_scratchpad_key(*, team_id: int, key: str) -> None:
    # A discarded key can have revisions but no live row to lock.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"signals-scratchpad:{team_id}:{key}"])


def _store_revision(
    entry: SignalScratchpad,
    *,
    change: SignalScratchpadRevision.Change,
    changed_by_run_id: str | None,
    changed_by_identity: str | None,
) -> None:
    SignalScratchpadRevision.objects.create(
        team_id=entry.team_id,
        key=entry.key,
        content=entry.content,
        expires_at=entry.expires_at,
        change=change,
        changed_by_run_id=changed_by_run_id,
        changed_by_identity=changed_by_identity,
    )


def _newest_overwrite(row: SignalScratchpad) -> SignalScratchpadRevision | None:
    """The revision of the newest change to this entry since it was created.

    A `forget` revision, or any revision older than `created_at`, belongs to an earlier entry under the
    same key, so neither one describes a change to this entry.
    """
    return (
        SignalScratchpadRevision.objects.filter(
            team_id=row.team_id,
            key=row.key,
            change=SignalScratchpadRevision.Change.OVERWRITE,
            changed_at__gte=row.created_at,
        )
        .select_related("changed_by_run")
        .only("team_id", "expires_at", "changed_at", "changed_by_identity", "changed_by_run__skill_name")
        .order_by("-changed_at", "-id")
        .first()
    )


def _expiry_setter(row: SignalScratchpad) -> SignalScratchpadRevision | None:
    """The revision of the change that set the entry's current `expires_at`, when a revision proves it.

    A revision stores the state before a change. So the newest change set the current expiry only when its
    revision holds a different `expires_at`. An expiry set when the entry was created has no revision, and
    an older change is not attributed, so both return None rather than name the wrong writer.
    """
    revision = _newest_overwrite(row)
    if revision is None or revision.expires_at == row.expires_at:
        return None
    return revision


def _changed_by_skill(revision: SignalScratchpadRevision) -> str | None:
    run = revision.changed_by_run if getattr(revision, "changed_by_run_id", None) else None
    return run.skill_name if run is not None else revision.changed_by_identity


def _with_last_change(entry: ScratchpadEntry, revision: SignalScratchpadRevision | None) -> ScratchpadEntry:
    if revision is None:
        return entry
    return replace(
        entry, last_changed_by_skill=_changed_by_skill(revision), last_changed_at=revision.changed_at.isoformat()
    )


def _expired_marker(row: SignalScratchpad) -> ScratchpadEntry:
    return _with_last_change(replace(_to_entry(row, keys_only=True), expired=True), _expiry_setter(row))


def _revived_expiry(row: SignalScratchpad, expired_at: datetime) -> ScratchpadRevivedExpiry:
    revision = _expiry_setter(row)
    return ScratchpadRevivedExpiry(
        expires_at=expired_at.isoformat(),
        set_by_skill=_changed_by_skill(revision) if revision is not None else None,
        set_at=revision.changed_at.isoformat() if revision is not None else None,
    )


def _revisions_for_key(
    *, team_id: int, key: str, keys_only: bool, content_max_chars: int | None
) -> list[ScratchpadRevision]:
    rows = (
        SignalScratchpadRevision.objects.filter(team_id=team_id, key=key)
        .select_related("changed_by_run", "changed_by_run__task_run")
        .only(*_REVISION_FIELDS)
    )
    rows = _project_content_in_sql(rows, keys_only=keys_only, content_max_chars=content_max_chars)
    rows = rows.order_by("-changed_at", "-id")[:SCRATCHPAD_REVISIONS_PER_KEY]
    revisions = []
    for row in rows:
        run_pk = getattr(row, "changed_by_run_id", None)
        run = row.changed_by_run if run_pk else None
        task_run = getattr(run, "task_run", None) if run is not None else None
        revisions.append(
            ScratchpadRevision(
                content=_resolve_content(row, keys_only=keys_only, content_max_chars=content_max_chars),
                expires_at=row.expires_at.isoformat() if row.expires_at else None,
                change=row.change,
                changed_at=row.changed_at.isoformat(),
                changed_by_run_id=str(run_pk) if run_pk else None,
                changed_by_skill=run.skill_name if run is not None else row.changed_by_identity,
                changed_by_run_url=_build_task_url(
                    team_id=row.team_id,
                    task_id=str(task_run.task_id) if task_run is not None else None,
                    task_run_id=str(task_run.id) if task_run is not None else None,
                ),
            )
        )
    return revisions


def _validate_entry(*, key: str, content: str, expires_at: datetime | None) -> None:
    if not key or not key.strip():
        raise InvalidScratchpadError("memory key must be non-empty")
    if len(key) > MAX_SCRATCHPAD_KEY_LENGTH:
        raise InvalidScratchpadError(f"memory key length {len(key)} exceeds max {MAX_SCRATCHPAD_KEY_LENGTH}")
    if not content or not content.strip():
        raise InvalidScratchpadError("memory content must be non-empty")
    if len(content) > MAX_SCRATCHPAD_CONTENT_LENGTH:
        raise InvalidScratchpadError(
            f"memory content length {len(content)} exceeds max {MAX_SCRATCHPAD_CONTENT_LENGTH}"
        )
    # An expiring follow-up disappears from the queue search before the scout can validate it,
    # while `derived_metadata` still reads the row off the manager and reports the run as a
    # validation pass — the queue loses work and the flag says otherwise. The run prompt tells
    # scouts not to do this, but a prompt is guidance, so the invariant is enforced here where
    # every writer passes.
    if expires_at is not None and key.startswith(FOLLOWUP_KEY_PREFIX):
        raise InvalidScratchpadError(
            f"a '{FOLLOWUP_KEY_PREFIX}' entry can't expire — its validate-after date says when to check it, "
            "not when it stops mattering. Put the date in `content` and leave `expires_at` unset."
        )


def _creator_filter(*, team_id: int, skill_name: str) -> Q:
    """Match one writer through an index rather than a scan of the team's whole history.

    A scout's entries are matched by their creating run: the `(team, skill_name)` run index finds
    the scout's runs, and the `created_by_run` foreign-key index finds their entries. Only a
    report-pipeline stage writes `created_by_identity`, and it has no run, so a `pipeline:*` name
    filters that column instead.
    """
    if skill_name.startswith(PIPELINE_AUDIENCE_PREFIX):
        return Q(created_by_run__isnull=True, created_by_identity=skill_name)
    run_ids = SignalScoutRun.objects.filter(team_id=team_id, skill_name=skill_name).values("id")
    return Q(created_by_run_id__in=run_ids)


def _clamp_search_limit(limit: int) -> int:
    if limit < 1:
        return 1
    if limit > MAX_SCRATCHPAD_SEARCH_LIMIT:
        return MAX_SCRATCHPAD_SEARCH_LIMIT
    return limit


def _to_entry(
    row: SignalScratchpad, *, keys_only: bool = False, content_max_chars: int | None = None, content_offset: int = 0
) -> ScratchpadEntry:
    # Django's FK descriptor exposes both `created_by_run` (object) and `created_by_run_id`
    # (the raw FK column). `getattr` keeps Pyright happy without a join.
    run_pk = getattr(row, "created_by_run_id", None)
    # Resolve the creating scout's identity + a deep-link to its run. `search_scratchpad` joins
    # both via select_related, so this is a no-N+1 read on the list path; the single-row write
    # path lazy-loads, which is fine. A report-pipeline stage has no run, so it falls back to the
    # `pipeline:*` identity it stamped; a human-authored entry has neither and leaves these null.
    run = row.created_by_run if run_pk else None
    task_run = getattr(run, "task_run", None) if run is not None else None
    content = _resolve_content(row, keys_only=keys_only, content_max_chars=content_max_chars)
    # Annotated only by a search that returns bodies, so a write or a keys-only read reports no page.
    total_length = getattr(row, "content_length", None)
    return ScratchpadEntry(
        key=row.key,
        content=content,
        content_total_length=total_length,
        content_next_offset=_next_content_offset(content_offset, content, total_length),
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
        expires_at=row.expires_at.isoformat() if row.expires_at else None,
        created_by_run_id=str(run_pk) if run_pk else None,
        created_by_skill=run.skill_name if run is not None else row.created_by_identity,
        created_by_run_url=_build_task_url(
            team_id=row.team_id,
            task_id=str(task_run.task_id) if task_run is not None else None,
            task_run_id=str(task_run.id) if task_run is not None else None,
        ),
    )


_ScratchpadRow = TypeVar("_ScratchpadRow", SignalScratchpad, SignalScratchpadRevision)


def _project_content_in_sql(
    qs: QuerySet[_ScratchpadRow],
    *,
    keys_only: bool,
    content_max_chars: int | None,
    content_offset: int = 0,
    paged: bool = False,
) -> QuerySet[_ScratchpadRow]:
    """Push the body projection into the query so Postgres never ships prose we drop.

    `content` is unbounded (50k chars by the write clamp), so a 1000-row scan that trims
    in Python still moves ~50 MB through the driver first. `defer` keeps the column out
    of the SELECT; the annotation carries whatever slice the caller actually asked for.
    `paged` also annotates the full body's length, which `_to_entry` turns into the next offset.
    """
    # `SUBSTRING` rejects a negative length, and a zero-char preview is a blank body anyway.
    if keys_only or (content_max_chars is not None and content_max_chars <= 0):
        return qs.defer("content").annotate(projected_content=Value("", output_field=TextField()))
    if paged:
        qs = qs.annotate(content_length=Length("content"))
    if content_max_chars is None and content_offset <= 0:
        return qs
    # Clamp to the write cap: a slice longer than the longest storable body is a no-op, and an
    # unbounded value would reach Postgres as an out-of-range `SUBSTRING()` argument and 500.
    start = min(max(content_offset, 0), MAX_SCRATCHPAD_CONTENT_LENGTH) + 1
    length = min(
        content_max_chars if content_max_chars is not None else MAX_SCRATCHPAD_CONTENT_LENGTH,
        MAX_SCRATCHPAD_CONTENT_LENGTH,
    )
    return qs.defer("content").annotate(projected_content=Substr("content", start, length))


def _next_content_offset(offset: int, content: str, total_length: int | None) -> int | None:
    if total_length is None:
        return None
    end = max(offset, 0) + len(content)
    return end if end < total_length else None


def _resolve_content(
    row: SignalScratchpad | SignalScratchpadRevision, *, keys_only: bool, content_max_chars: int | None
) -> str:
    # Present only on the search path, where the projection was pushed into SQL above.
    # The write path returns whole rows and falls through to the in-memory projection.
    projected = getattr(row, "projected_content", None)
    if projected is not None:
        return projected
    return _project_content(row.content, keys_only=keys_only, content_max_chars=content_max_chars)


def _project_content(content: str, *, keys_only: bool, content_max_chars: int | None, content_offset: int = 0) -> str:
    """Apply the search projection to a row's `content`: blank it for `keys_only`, start it at
    `content_offset`, and truncate to a preview for `content_max_chars`. A negative max clamps to 0."""
    if keys_only:
        return ""
    content = content[max(content_offset, 0) :]
    if content_max_chars is None:
        return content
    return content[: max(content_max_chars, 0)]


def _paged_content(
    content: str, *, keys_only: bool, content_max_chars: int | None, content_offset: int
) -> dict[str, Any]:
    """The `content` page fields `search_scratchpad` returns, for a reader that holds the whole body in memory."""
    page = _project_content(
        content, keys_only=keys_only, content_max_chars=content_max_chars, content_offset=content_offset
    )
    if keys_only or (content_max_chars is not None and content_max_chars <= 0):
        return {"content": page, "content_total_length": None, "content_next_offset": None}
    return {
        "content": page,
        "content_total_length": len(content),
        "content_next_offset": _next_content_offset(content_offset, page, len(content)),
    }
