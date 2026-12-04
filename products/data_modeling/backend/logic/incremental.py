"""Incremental materialization config, fingerprinting, and watermark persistence.

A materialized view normally recomputes its whole query on every run. When a saved query
declares an incremental config, the materialization instead filters the query down to rows
whose ``incremental_key`` has advanced past the last run's watermark, and upserts the result
into the existing Delta table keyed on ``unique_key``.

Correctness rests on one property: every output row a run touches is recomputed in full.
That holds because the injected filter targets the key's *defining expression* rather than a
raw source timestamp (see ``incremental_filter``), so a grouped bucket is either untouched or
rebuilt from all of its source rows. It is what lets any aggregate be incrementalized here,
including non-associative ones that other systems have to reject.
"""

import copy
import json
import hashlib
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional, cast

from django.db import transaction

from posthog.hogql.parser import parse_select
from posthog.hogql.visitor import clear_locations

from products.data_modeling.backend.facade.contracts import (
    DEFAULT_LOOKBACK_SECONDS,
    IncrementalConfig,
    IncrementalState,
    IncrementalStateOwner,
)

if TYPE_CHECKING:
    from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery

# Guards against a config that would make every run re-read most of history. Any larger window
# is better served by a full refresh, which at least produces a table with no stale rows.
MAX_LOOKBACK_SECONDS = 60 * 60 * 24 * 30

FIRST_BUILD_STATE_KEYS = ("first_build_in_progress", "backfill_until", "backfill_span", "window_span")
SINK_CATCH_UP_STATE_KEYS = ("sink_pending_since", "sink_pending_since_type")

# The incremental_state key under which the managed warehouse's Trino shadow keeps its own progress.
TRINO_INCREMENTAL_SCOPE = "trino"


def get_incremental_config(saved_query) -> Optional[IncrementalConfig]:
    return parse_incremental_config(saved_query.incremental_config)


def parse_incremental_config(raw: Any) -> Optional[IncrementalConfig]:
    """Return the config only when it is enabled and complete. Anything malformed reads as off,
    so a half-written config degrades to a full refresh rather than failing a run."""
    if not isinstance(raw, dict) or not raw.get("enabled"):
        return None

    incremental_key = raw.get("incremental_key")
    unique_key = raw.get("unique_key")
    if not isinstance(incremental_key, str) or not incremental_key:
        return None
    if not isinstance(unique_key, list) or not unique_key:
        return None
    if not all(isinstance(column, str) and column for column in unique_key):
        return None

    lookback = raw.get("lookback_seconds", DEFAULT_LOOKBACK_SECONDS)
    if not isinstance(lookback, int) or isinstance(lookback, bool) or lookback < 0:
        lookback = DEFAULT_LOOKBACK_SECONDS

    return IncrementalConfig(
        incremental_key=incremental_key,
        unique_key=tuple(unique_key),
        lookback_seconds=min(lookback, MAX_LOOKBACK_SECONDS),
    )


def _scoped(state: Any, scope: Optional[str]) -> Any:
    """The state blob for one engine. ClickHouse owns the top level; other engines keep their own
    watermark under a key, because a failed or lagging engine must not move another's progress."""
    if scope is None or not isinstance(state, dict):
        return state
    return state.get(scope)


def _model_of(saved_query: IncrementalStateOwner) -> "type[DataWarehouseSavedQuery]":
    return cast("type[DataWarehouseSavedQuery]", type(saved_query))


def _integer_or_none(raw: Any) -> Optional[int]:
    """A saved window size or bound that is not an integer reads as unset, like a malformed config."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def get_incremental_state(saved_query: IncrementalStateOwner, *, scope: Optional[str] = None) -> IncrementalState:
    raw = _scoped(saved_query.incremental_state, scope)
    if not isinstance(raw, dict):
        return IncrementalState()
    return IncrementalState(
        watermark=raw.get("watermark"),
        watermark_type=raw.get("watermark_type"),
        definition_fingerprint=raw.get("definition_fingerprint"),
        last_full_refresh_at=raw.get("last_full_refresh_at"),
        last_run_mode=raw.get("last_run_mode"),
        has_incremental_history=raw.get("has_incremental_history") is True,
        table_uri=raw.get("table_uri"),
        first_build_in_progress=raw.get("first_build_in_progress") is True,
        backfill_until=_integer_or_none(raw.get("backfill_until")),
        backfill_span=_integer_or_none(raw.get("backfill_span")),
        window_span=_integer_or_none(raw.get("window_span")),
        progress_job_id=raw.get("progress_job_id"),
        sink_pending_since=deserialize_watermark(raw.get("sink_pending_since"), raw.get("sink_pending_since_type")),
    )


def has_incremental_history(saved_query) -> bool:
    """Whether an incremental plan participated in a run.

    The config fallback covers views that used the feature before the durable marker existed.
    Current clients remove the config when they disable incremental materialization.
    """
    state = get_incremental_state(saved_query)
    return (
        state.has_incremental_history
        or state.last_run_mode is not None
        or isinstance(saved_query.incremental_config, dict)
    )


def record_incremental_history(saved_query) -> None:
    """Persist the history marker once without overwriting concurrent state changes."""
    if get_incremental_state(saved_query).has_incremental_history:
        return

    model = type(saved_query)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=saved_query.pk)
        state = dict(locked.incremental_state or {})
        if state.get("has_incremental_history") is not True:
            state["has_incremental_history"] = True
            locked.incremental_state = state
            locked.save(update_fields=["incremental_state"])
    saved_query.incremental_state = state


def definition_fingerprint(query: dict | None, config: IncrementalConfig) -> Optional[str]:
    """Hash the query's parsed shape plus its incremental config.

    Deliberately the *parsed AST* rather than the raw SQL string, so reformatting, comments, and
    whitespace do not force a rebuild of a large table. Equally deliberately not the printed
    ClickHouse SQL: that embeds resolved settings and modifiers, so an unrelated change to the
    HogQL printer would invalidate every incremental view on the platform in one deploy.
    """
    sql = (query or {}).get("query")
    if not isinstance(sql, str):
        return None

    try:
        node = clear_locations(parse_select(sql))
    except Exception:
        # An unparseable query cannot be fingerprinted, and returning None routes the run to a
        # full refresh, which surfaces the parse error where the user can see it.
        return None

    # repr() of the cleared AST: HogQL nodes are dataclasses, so their repr is deterministic and
    # covers every field. With source locations cleared it is identical for two queries that
    # differ only in whitespace or comments.
    payload = json.dumps(
        {"ast": repr(node), "config": config.canonical()},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def window_start(state: IncrementalState, config: IncrementalConfig) -> Any:
    """The lower bound for this run: the stored watermark, deserialized, then pulled back by the
    lookback. Deserializing first is load-bearing: a persisted temporal watermark is an ISO
    string, and shifting has to happen on the value it encodes, not on the string.

    Both temporal watermarks shift. A datetime shifts by the exact seconds. A date has day
    granularity (a day- or week-bucketed key such as ``toStartOfWeek`` yields one), so it shifts by
    whole days, rounding a partial-day lookback up. A date cannot represent a sub-day cutoff and the
    injected filter is inclusive, so rounding down would collapse any lookback below one day to a
    no-op that silently skips corrections in earlier buckets. Rounding up re-scans the whole bucket
    that holds the cutoff instead. A numeric or string key has no meaningful notion of "seconds
    earlier", so its lookback is ignored rather than guessed at.
    """
    watermark = deserialize_watermark(state.watermark, state.watermark_type)
    if watermark is None:
        return None
    if config.lookback_seconds:
        # datetime subclasses date, so test it first.
        if isinstance(watermark, datetime):
            return watermark - timedelta(seconds=config.lookback_seconds)
        if isinstance(watermark, date):
            # Ceiling division rounds a partial-day lookback up to a whole day (see above).
            seconds_per_day = 60 * 60 * 24
            days = (config.lookback_seconds + seconds_per_day - 1) // seconds_per_day
            return watermark - timedelta(days=days)
    return watermark


def set_incremental_state(
    saved_query: IncrementalStateOwner,
    *,
    watermark: Any,
    fingerprint: Optional[str],
    mode: str,
    scope: Optional[str] = None,
    table_uri: Optional[str] = None,
    progress_job_id: Optional[str] = None,
) -> None:
    """Row-locked read-modify-write of the state blob.

    ``progress_job_id`` is recorded only when the watermark moves past the stored one.

    Locked and re-read because the API can be writing ``incremental_config`` on the same row while
    a materialization is running; ``update_fields`` then keeps this write off every other column.
    """
    model = _model_of(saved_query)
    watermark = _clamp_temporal_watermark(watermark)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=saved_query.pk)
        state = dict(locked.incremental_state or {})
        target = _writable_scope(state, scope)
        stored = deserialize_watermark(target.get("watermark"), target.get("watermark_type"))
        moved_forward = _moves_forward(stored, watermark)
        target["last_run_mode"] = mode
        if mode == "full_refresh":
            target["last_full_refresh_at"] = _isoformat(watermark_now())
        if watermark is not None:
            target["watermark"] = _serialize_watermark(watermark)
            target["watermark_type"] = _watermark_type(watermark)
        target["definition_fingerprint"] = fingerprint
        if table_uri is not None:
            target["table_uri"] = table_uri
        if progress_job_id is not None and moved_forward:
            target["progress_job_id"] = progress_job_id
        locked.incremental_state = state
        locked.save(update_fields=["incremental_state"])
    saved_query.incremental_state = state


def _moves_forward(stored: Any, new: Any) -> bool:
    """Whether ``new`` is past the watermark already stored. A job that only re-reads rows below it,
    as a lookback does, has made no progress."""
    if new is None:
        return False
    if stored is None:
        return True
    try:
        return bool(new > stored)
    except TypeError:
        return False


def _clamp_temporal_watermark(watermark: Any) -> Any:
    """Capture accepts event timestamps up to ~23 hours in the future, so one future-dated row
    would advance the watermark past data that has not arrived yet, and later runs would skip the
    legitimate rows in between. Persisting at most "now" costs re-reading the future row's window
    once; skipping real data is silent loss."""
    if isinstance(watermark, datetime):
        try:
            return min(watermark, watermark_now())
        except TypeError:
            # Naive vs aware comparison. Keep the observed watermark rather than guess a timezone.
            return watermark
    if isinstance(watermark, date):
        return min(watermark, watermark_now().date())
    return watermark


def carry_definition_fingerprint(saved_query, previous_query: dict | None) -> None:
    """Moves each engine's fingerprint from `previous_query` to the saved query's current query.

    For a rewrite that changes the text of the query and not its result. Without it the next run sees
    a changed definition and rebuilds the table. It changes the instance only: the caller saves it.
    """
    config = get_incremental_config(saved_query)
    state = saved_query.incremental_state
    if config is None or not isinstance(state, dict):
        return
    previous = definition_fingerprint(previous_query, config)
    if previous is None:
        return
    current = definition_fingerprint(saved_query.query, config)
    carried = copy.deepcopy(state)
    for engine_state in (carried, *(value for value in carried.values() if isinstance(value, dict))):
        if engine_state.get("definition_fingerprint") == previous:
            engine_state["definition_fingerprint"] = current
    saved_query.incremental_state = carried


def clear_incremental_state(saved_query: IncrementalStateOwner, *, scope: Optional[str] = None) -> None:
    """Drop the watermark so the next run rebuilds from scratch. Used by a definition change, by
    an explicit full refresh, and by any engine failure we do not want to retry incrementally."""
    model = _model_of(saved_query)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=saved_query.pk)
        state = dict(locked.incremental_state or {})
        target = _writable_scope(state, scope)
        target.pop("watermark", None)
        target.pop("watermark_type", None)
        target.pop("definition_fingerprint", None)
        target.pop("progress_job_id", None)
        for key in (*FIRST_BUILD_STATE_KEYS, *SINK_CATCH_UP_STATE_KEYS):
            target.pop(key, None)
        locked.incremental_state = state
        locked.save(update_fields=["incremental_state"])
    saved_query.incremental_state = state


def start_first_build(
    saved_query: "DataWarehouseSavedQuery",
    *,
    backfill_until: Optional[int] = None,
    backfill_span: Optional[int] = None,
    window_span: Optional[int] = None,
) -> None:
    """Both backfill fields are always written, so a temporal build clears a range an earlier
    integer build left behind. ``window_span`` carries over a size an earlier attempt halved to."""

    def mark(state: dict[str, Any]) -> None:
        state["first_build_in_progress"] = True
        state["backfill_until"] = backfill_until
        state["backfill_span"] = backfill_span
        if window_span is not None:
            state["window_span"] = window_span

    _mutate_state(saved_query, mark)


def save_window_span(saved_query: "DataWarehouseSavedQuery", window_span: int) -> None:
    _mutate_state(saved_query, lambda state: state.__setitem__("window_span", window_span))


def clear_window_span(saved_query: "DataWarehouseSavedQuery") -> None:
    _mutate_state(saved_query, lambda state: state.pop("window_span", None))


def finish_windows(saved_query: "DataWarehouseSavedQuery") -> None:
    """The windows are all written, so nothing is left to resume. A failure after this point, such as
    publishing the table, is not a failure partway through a build."""

    def unmark(state: dict[str, Any]) -> None:
        state.pop("window_span", None)
        state.pop("progress_job_id", None)

    _mutate_state(saved_query, unmark)


def finish_first_build(saved_query: "DataWarehouseSavedQuery") -> None:
    def unmark(state: dict[str, Any]) -> None:
        for key in FIRST_BUILD_STATE_KEYS:
            state.pop(key, None)

    _mutate_state(saved_query, unmark)


def start_sink_catch_up(saved_query: "DataWarehouseSavedQuery", since: Any) -> None:
    """Keeps a start that is already saved, because that run's earlier windows are not staged yet."""

    def mark(state: dict[str, Any]) -> None:
        if state.get("sink_pending_since") is None:
            state["sink_pending_since"] = _serialize_watermark(since)
            state["sink_pending_since_type"] = _watermark_type(since)

    _mutate_state(saved_query, mark)


def finish_sink_catch_up(saved_query: "DataWarehouseSavedQuery") -> None:
    def unmark(state: dict[str, Any]) -> None:
        for key in SINK_CATCH_UP_STATE_KEYS:
            state.pop(key, None)

    _mutate_state(saved_query, unmark)


def forget_progress_by(saved_query: "DataWarehouseSavedQuery", job_id: str) -> None:
    """Stop crediting ``job_id`` with moving the build forward, if it is still the job credited."""

    def forget(state: dict[str, Any]) -> None:
        if state.get("progress_job_id") == job_id:
            state.pop("progress_job_id")

    _mutate_state(saved_query, forget)


def _mutate_state(saved_query: "DataWarehouseSavedQuery", mutate: Callable[[dict[str, Any]], None]) -> None:
    model = type(saved_query)
    with transaction.atomic():
        locked = model.objects.select_for_update().get(pk=saved_query.pk)
        state = dict(locked.incremental_state or {})
        mutate(state)
        locked.incremental_state = state
        locked.save(update_fields=["incremental_state"])
    saved_query.incremental_state = state


def _writable_scope(state: dict[str, Any], scope: Optional[str]) -> dict[str, Any]:
    if scope is None:
        return state
    nested = state.get(scope)
    state[scope] = dict(nested) if isinstance(nested, dict) else {}
    return state[scope]


def watermark_now() -> datetime:
    from django.utils import timezone

    return timezone.now()


def _serialize_watermark(value: Any) -> Any:
    # `date` covers `datetime` too, since datetime subclasses it. A Date incremental key yields a
    # plain date, which the JSON field cannot store on its own.
    if isinstance(value, date):
        return _isoformat(value)
    return value


def _watermark_type(value: Any) -> Optional[str]:
    """The tag ``deserialize_watermark`` trusts. Written by the same code that serializes the
    value, so a string key whose values merely look like dates never comes back as a date."""
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return None


def _isoformat(value: date) -> str:
    return value.isoformat()


def _parse_iso(value: Any, parse: Callable[[str], Any]) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return parse(value)
    except ValueError:
        # A corrupted watermark reads as absent, which routes the run to a full refresh.
        return None


def deserialize_watermark(value: Any, watermark_type: Optional[str] = None) -> Any:
    """Rehydrate a JSON-stored watermark, strictly by its persisted type tag.

    Sniffing the value would be wrong here: a string incremental key such as
    ``toString(toDate(timestamp))`` produces values that look like dates, and turning one into a
    date would compare a Date constant against a String column on the next run.
    """
    if value is None:
        return None
    if watermark_type == "datetime":
        return _parse_iso(value, datetime.fromisoformat)
    if watermark_type == "date":
        return _parse_iso(value, date.fromisoformat)
    if watermark_type in ("int", "float", "string"):
        return value

    # No tag means the state predates the tag (pre-release dev state only — the feature has never
    # shipped without it). Reading it as absent costs one full refresh, which re-records a tagged
    # watermark; sniffing the value's type is exactly the guessing the tag exists to prevent.
    return None
