"""Suspension state for DAG nodes — the materialization circuit breaker.

A suspended node is skipped by every scheduled DAG run, so it can never produce the successful
materialization that would clear it. Every path here exists to give a node a way back.
"""

import hashlib
import datetime as dt
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet

import structlog

from products.data_modeling.backend.facade.contracts import MaterializationEngine
from products.data_modeling.backend.models.data_modeling_job import DataModelingJobEngine
from products.data_modeling.backend.models.node import Node

if TYPE_CHECKING:
    from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery

logger = structlog.get_logger(__name__)

SUSPENDED_KEY = "suspended"
RESET_KEY = "suspension_reset"
SUSPENSION_FIELDS = frozenset({"at", "reason", "job_id"})


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _system(node: Node) -> dict:
    return (node.properties or {}).get("system") or {}


def query_fingerprint(query: dict | None) -> str | None:
    """Recorded when a node suspends, so re-syncing an unchanged query (backfills, resync commands,
    managed-viewset sync) doesn't read as an edit and silently resume everything."""
    sql = (query or {}).get("query")
    if not isinstance(sql, str):
        return None
    return hashlib.sha256(sql.strip().encode()).hexdigest()[:16]


def suspension_state(node: Node) -> dict[str, dict]:
    return dict(_system(node).get(SUSPENDED_KEY) or {})


def is_node_suspended(node: Node, engine: str) -> bool:
    return bool(suspension_state(node).get(str(engine)))


def suspension_reset_at(node: Node, engine: str) -> str | None:
    """Failures before this point no longer count toward suspension."""
    return ((_system(node).get(RESET_KEY) or {}).get(str(engine)) or {}).get("at")


def mark_node_suspended(node: Node, *, engine: str, reason: str, job_id: str, fingerprint: str | None = None) -> None:
    properties: dict = node.properties or {}
    system = properties.setdefault("system", {})
    suspended = system.setdefault(SUSPENDED_KEY, {})
    suspended[str(engine)] = {
        "at": _now(),
        "reason": reason,
        "job_id": job_id,
        "query_fingerprint": fingerprint,
    }
    # A fresh suspension supersedes the watermark that preceded it.
    (system.get(RESET_KEY) or {}).pop(str(engine), None)
    node.properties = properties


def clear_node_suspension(node: Node, *, engine: str | None = None, by: str = "materialization") -> bool:
    """Clears one engine, or all of them when engine is None.

    Stamps a watermark because the failures that caused the suspension are still the most recent
    jobs — without it the node re-suspends on its very next failure.
    """
    suspended = suspension_state(node)
    engines = [str(engine)] if engine is not None else list(suspended)
    cleared = [e for e in engines if suspended.get(e)]
    if not cleared:
        return False

    properties: dict = node.properties or {}
    system = properties.setdefault("system", {})
    resets = system.setdefault(RESET_KEY, {})
    at = _now()
    for e in cleared:
        del system[SUSPENDED_KEY][e]
        resets[e] = {"at": at, "by": by}
    node.properties = properties
    return True


def _persist_change(node: Node, change: Callable[[Node], bool]) -> bool:
    """Apply a change to the node's suspension state as a locked read-modify-write.

    `properties` is one JSON blob, so writing it from a caller's in-memory instance would drop
    anything a materialization committed to the same row since that instance was read. Every other
    writer of this field takes the row lock too (see the data-modeling Temporal activities).
    """
    with transaction.atomic():
        locked = Node.objects.select_for_update().filter(pk=node.pk, team_id=node.team_id).first()
        if locked is None or not change(locked):
            return False
        locked.save(update_fields=["properties"])
    node.properties = locked.properties
    return True


def suspended_nodes(nodes: QuerySet[Node]) -> QuerySet[Node]:
    return nodes.filter(properties__system__suspended__isnull=False).exclude(properties__system__suspended={})


def unsuspend_nodes(
    nodes: Iterable[Node],
    *,
    by: str,
    engine: str | None = None,
    only_if: Callable[[Node], bool] | None = None,
) -> int:
    """Returns how many of the nodes were actually suspended, not how many were passed in.

    `only_if` runs against the locked row, so a caller that decided to unsuspend from an earlier read
    can re-test that decision against state nothing else can change while the check runs.
    """

    def change(locked: Node) -> bool:
        if only_if is not None and not only_if(locked):
            return False
        return clear_node_suspension(locked, engine=engine, by=by)

    return sum(_persist_change(node, change) for node in nodes)


def merged_suspension_state(nodes: Iterable[Node]) -> dict[str, dict]:
    """Merged per-engine suspension state across every node backing one query.

    When duplicate DAGs give the query several nodes, the earliest suspension per engine wins —
    that is when the model actually stopped updating.
    """
    merged: dict[str, dict] = {}
    for node in nodes:
        for engine, entry in suspension_state(node).items():
            # The saved-query list serializes these fields, so one malformed marker would fail the page.
            if not (isinstance(entry, dict) and all(isinstance(entry.get(key), str) for key in SUSPENSION_FIELDS)):
                logger.warning("Skipped a malformed suspension marker", node_id=str(node.pk), engine=engine)
                continue
            existing = merged.get(engine)
            if existing is None or entry["at"] < existing["at"]:
                merged[engine] = entry
    return merged


def suspension_state_for_saved_query(saved_query: "DataWarehouseSavedQuery") -> dict[str, dict]:
    return merged_suspension_state(Node.objects.filter(team_id=saved_query.team_id, saved_query_id=saved_query.id))


def suspended_saved_query_ids_by_team(engine: str) -> dict[int, list[str]]:
    """Every saved query with a node suspended on this engine, grouped by team.

    Cross-team on purpose: the daily digest classifies the whole fleet in one pass rather than one
    query per team. Duplicate DAGs give a query several nodes, so the ids are deduplicated.
    """
    by_team: dict[int, set[str]] = {}
    nodes = (
        Node.objects.filter(
            saved_query_id__isnull=False,
            properties__system__suspended__has_key=str(engine),
        )
        .exclude(saved_query__deleted=True)
        .values_list("team_id", "saved_query_id")
    )

    for team_id, saved_query_id in nodes.iterator():
        by_team.setdefault(team_id, set()).add(str(saved_query_id))
    return {team_id: sorted(ids) for team_id, ids in by_team.items()}


_SUSPENSION_ENGINES = {
    MaterializationEngine.CLICKHOUSE: DataModelingJobEngine.CLICKHOUSE,
    MaterializationEngine.TRINO: DataModelingJobEngine.MANAGED_WAREHOUSE,
}


def is_saved_query_suspended(
    team_id: int, saved_query_id: UUID, *, engine: MaterializationEngine | None = None
) -> bool:
    """Without an engine, whether any engine's marker is set."""
    state = merged_suspension_state(Node.objects.filter(team_id=team_id, saved_query_id=saved_query_id))
    if engine is None:
        return bool(state)
    return _SUSPENSION_ENGINES[engine].value in state


def unsuspend_saved_query(
    saved_query: "DataWarehouseSavedQuery", *, by: str = "api", engine: MaterializationEngine | None = None
) -> int:
    """Clears the marker on every node the query backs, which is more than one when it landed in
    duplicate DAGs. Schedules nothing: the next tier fire runs the node because no marker stops it.
    Without an engine, every engine's marker is cleared."""
    return unsuspend_nodes(
        suspended_nodes(Node.objects.filter(team_id=saved_query.team_id, saved_query_id=saved_query.id)),
        by=by,
        engine=_SUSPENSION_ENGINES[engine].value if engine is not None else None,
    )


def clear_suspension_if_query_changed(node: Node, query: dict | None) -> bool:
    fingerprint = query_fingerprint(query)
    return _persist_change(node, lambda locked: _clear_stale_fingerprints(locked, fingerprint))


def _clear_stale_fingerprints(node: Node, fingerprint: str | None) -> bool:
    """A marker with no fingerprint predates fingerprinting; free it rather than strand it."""
    stale = [
        engine for engine, entry in suspension_state(node).items() if entry.get("query_fingerprint") != fingerprint
    ]
    cleared = False
    for engine in stale:
        cleared = clear_node_suspension(node, engine=engine, by="query_edit") or cleared
    return cleared
