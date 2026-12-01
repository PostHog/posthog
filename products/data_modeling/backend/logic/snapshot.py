"""Settings and per-run bookkeeping for `snapshot` models, which keep every version of a row.

A run takes the model's lock, gets the next run sequence number and its start time, and keeps both
across Temporal retries of the same job, so a retried write is a re-read of the same versions.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import transaction

import structlog

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.ph_client import feature_enabled_or_false

from products.data_modeling.backend.facade.contracts import SnapshotRunConflictError

LOGGER = structlog.get_logger(__name__)

SNAPSHOT_MATERIALIZATION_FLAG = "data-modeling-snapshot-materialization"
SNAPSHOT_STRATEGIES = ("check",)
RESERVED_COLUMN_PREFIX = "_ph_"
# Longer than one attempt of the materialization activity plus the wait before its retry, so a run
# keeps the lock between attempts. A run renews it as it goes, so only a run whose worker died loses it.
SNAPSHOT_LOCK_TTL = timedelta(minutes=30)


@frozen
class SnapshotConfig:
    strategy: str
    unique_key: tuple[str, ...]


@frozen
class SnapshotRun:
    """The run sequence number is the history's order column, and the start time is when the versions
    it opens begin and the versions it closes end. Both rise together, as `history_upsert` requires."""

    job_id: str
    sequence: int
    started_at: datetime
    history_table_uri: str | None


def parse_snapshot_config(raw: Any) -> SnapshotConfig | None:
    if not isinstance(raw, dict):
        return None
    strategy = raw.get("strategy")
    unique_key = raw.get("unique_key")
    if strategy not in SNAPSHOT_STRATEGIES:
        return None
    if not isinstance(unique_key, list) or not unique_key or not all(isinstance(c, str) and c for c in unique_key):
        return None
    return SnapshotConfig(strategy=strategy, unique_key=tuple(unique_key))


def snapshot_materialization_enabled(team_id: int) -> bool:
    try:
        team = Team.objects.only("organization_id").get(id=team_id)
        return feature_enabled_or_false(
            SNAPSHOT_MATERIALIZATION_FLAG,
            str(team_id),
            groups={"organization": str(team.organization_id), "project": str(team_id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team_id)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    except Exception:
        LOGGER.warning("Failed to evaluate the snapshot materialization flag; treating it as off", team_id=team_id)
        return False


def needs_history_reset(old: SnapshotConfig | None, new: SnapshotConfig | None) -> bool:
    """Whether a definition change would leave the recorded history meaning something else. Added
    columns and query edits keep it; a new key, strategy or materialization does not."""
    if old is None:
        return False
    if new is None:
        return True
    return old.strategy != new.strategy or sorted(old.unique_key) != sorted(new.unique_key)


def has_recorded_history(saved_query) -> bool:
    return bool((saved_query.snapshot_state or {}).get("history_table_uri"))


def begin_snapshot_run(saved_query_id: UUID | str, job_id: str, *, now: datetime | None = None) -> SnapshotRun:
    """Take the model's lock for ``job_id`` and return the run it continues or starts.

    A retry of the job that holds the lock gets the same sequence and start time back. Any other job
    fails while the lock is fresh, so a scheduled and a manual run never close keys at two times."""
    from products.data_modeling.backend.models import DataWarehouseSavedQuery

    now = now or datetime.now(UTC)
    with transaction.atomic():
        locked = DataWarehouseSavedQuery.objects.select_for_update(no_key=True).get(pk=saved_query_id)
        state = dict(locked.snapshot_state or {})
        holder = state.get("lock_job_id")
        if holder is not None and holder != job_id:
            taken_at = datetime.fromisoformat(state["lock_taken_at"])
            if now - taken_at < SNAPSHOT_LOCK_TTL:
                raise SnapshotRunConflictError(
                    "Another run of this model is writing its history. This run stopped so the two don't "
                    "record changes at different times. The next scheduled run picks up from there."
                )
        if state.get("run_job_id") != job_id:
            state["run_job_id"] = job_id
            state["run_sequence"] = int(state.get("run_sequence", 0)) + 1
            state["run_started_at"] = now.isoformat()
        state["lock_job_id"] = job_id
        state["lock_taken_at"] = now.isoformat()
        locked.snapshot_state = state
        locked.save(update_fields=["snapshot_state"])
    return SnapshotRun(
        job_id=job_id,
        sequence=state["run_sequence"],
        started_at=datetime.fromisoformat(state["run_started_at"]),
        history_table_uri=state.get("history_table_uri"),
    )


def record_history_table(saved_query_id: UUID | str, job_id: str, history_table_uri: str) -> bool:
    """Record the history table a first build created, before it writes to it, so a later run continues
    it instead of starting over. A run that lost the lock, such as to a confirmed history reset,
    records nothing and returns False."""
    return _update_held_state(saved_query_id, job_id, history_table_uri=history_table_uri)


def renew_snapshot_lock(saved_query_id: UUID | str, job_id: str, *, now: datetime | None = None) -> None:
    """Extend ``job_id``'s hold on the model. Raises when another job holds it, so a run that outlived
    its lock, such as an attempt that timed out but kept writing, stops at its next step."""
    taken_at = (now or datetime.now(UTC)).isoformat()
    if not _update_held_state(saved_query_id, job_id, lock_taken_at=taken_at):
        raise SnapshotRunConflictError(
            "Another run of this model took over its history while this run was writing. This run stopped."
        )


def finish_snapshot_run(saved_query_id: UUID | str, job_id: str) -> None:
    _update_held_state(saved_query_id, job_id, lock_job_id=None, lock_taken_at=None)


def _update_held_state(saved_query_id: UUID | str, job_id: str, **changes: Any) -> bool:
    from products.data_modeling.backend.models import DataWarehouseSavedQuery

    with transaction.atomic():
        locked = DataWarehouseSavedQuery.objects.select_for_update(no_key=True).get(pk=saved_query_id)
        state = dict(locked.snapshot_state or {})
        if state.get("lock_job_id") != job_id:
            return False
        for key, value in changes.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        locked.snapshot_state = state
        locked.save(update_fields=["snapshot_state"])
    return True


def history_reset_reasons(
    saved_query: Any, new_raw_config: Any, *, output_columns: dict[str, dict[str, Any]] | None = None
) -> list[str]:
    """Why saving ``new_raw_config`` and ``output_columns`` would delete the model's recorded history.

    Empty when the model has no recorded history, or when the change keeps it: a query edit or an added
    column fills into the open versions. ``output_columns`` holds the new query's columns when known."""
    if not has_recorded_history(saved_query):
        return []
    old = parse_snapshot_config(saved_query.snapshot_config)
    new = parse_snapshot_config(new_raw_config)
    reasons = []
    if old is not None and new is None:
        reasons.append("the model stops keeping history")
    elif needs_history_reset(old, new):
        reasons.append("the unique key or strategy changes")
    if new is not None and output_columns is not None and isinstance(saved_query.columns, dict):
        for name, meta in saved_query.columns.items():
            stored_type = meta.get("clickhouse") if isinstance(meta, dict) else None
            if name not in output_columns:
                reasons.append(f"{name} is removed")
            elif stored_type and output_columns[name].get("clickhouse") != stored_type:
                reasons.append(f"{name} changes type")
    return reasons


def reset_history_state(state: Any) -> dict[str, Any]:
    """Forget the recorded history table and any run's lock, so the next run starts a new history in a
    new location. The run sequence carries on, so the new history's version ids never repeat old ones."""
    kept = dict(state or {})
    for key in ("history_table_uri", "lock_job_id", "lock_taken_at", "run_job_id"):
        kept.pop(key, None)
    return kept
