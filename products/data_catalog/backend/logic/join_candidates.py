"""Store the joins that an agent finds in a project's source code, before the tables they name exist.

The setup agent connects an app database as a warehouse source and reads its ORM models in the same run,
which is before the first sync. So a candidate names its tables the way the source lists them, and a background
task checks each candidate against the synced data a few minutes later and proposes the ones that match.
"""

import json
import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import timedelta
from uuid import UUID

from django.db import connection, transaction

from posthog.dataclasses import frozen
from posthog.models import User
from posthog.models.scoping.manager import resolve_effective_team_id

from products.authorization.backend.facade.contracts import Subject
from products.warehouse_sources.backend.facade.catalog_hints import (
    SourceTable,
    TooManyTables,
    listed_source_tables,
    source_team_id,
)

from ..facade.enums import JoinCandidateOrigin, JoinCandidateStatus, JoinCandidateTargetKind
from ..models import JoinCandidate
from ..tasks.tasks import probe_join_candidates_task

MAX_CANDIDATES_PER_CALL = 200
MAX_CANDIDATES_PER_SOURCE = 1000

# The setup agent sends joins right after it connects the source, and nearly every table syncs within minutes.
PROBE_DELAY = timedelta(minutes=5)


@frozen
class JoinCandidateSpec:
    """A join as the agent sends it. Table names are the names the source lists."""

    table_name: str
    column_name: str
    target_kind: JoinCandidateTargetKind
    origin: JoinCandidateOrigin
    target_source_id: UUID | None = None
    target_table_name: str = ""
    target_column_name: str = ""


@frozen
class _StoredJoin:
    """A join with each table under the name its source stores it, which is what identifies a candidate."""

    table_name: str
    column_name: str
    target_kind: JoinCandidateTargetKind
    target_source_id: UUID | None
    target_table_name: str
    target_column_name: str

    @property
    def fingerprint(self) -> str:
        parts = [
            self.table_name,
            self.column_name,
            self.target_kind.value,
            str(self.target_source_id or ""),
            self.target_table_name,
            self.target_column_name,
        ]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class SourceNotFound(Exception):
    pass


class JoinCandidatesRefused(Exception):
    def __init__(self, reasons: dict[int, str]) -> None:
        super().__init__(reasons)
        self.reasons = reasons


class TooManyJoinCandidates(Exception):
    pass


def refusals(
    candidates: Sequence[JoinCandidateSpec], source_id: UUID, tables: Mapping[UUID, Mapping[str, SourceTable]]
) -> dict[int, str]:
    """Why each refused candidate is refused, keyed by its position in the batch.

    ``tables`` maps each live source of the project to its tables, keyed by every name a table answers to.
    A candidate for a table with unknown columns passes the column check.
    """
    return {
        index: result
        for index, result in enumerate(_resolve_batch(candidates, source_id, tables))
        if isinstance(result, str)
    }


def _resolve_batch(
    candidates: Sequence[JoinCandidateSpec], source_id: UUID, tables: Mapping[UUID, Mapping[str, SourceTable]]
) -> list[_StoredJoin | str]:
    results: list[_StoredJoin | str] = []
    seen: set[_StoredJoin] = set()
    for candidate in candidates:
        result = _resolve(candidate, source_id, tables)
        if isinstance(result, _StoredJoin):
            if result in seen:
                result = "An earlier candidate in this batch states the same join."
            else:
                seen.add(result)
        results.append(result)
    return results


def _resolve(
    candidate: JoinCandidateSpec, source_id: UUID, tables: Mapping[UUID, Mapping[str, SourceTable]]
) -> _StoredJoin | str:
    table = tables.get(source_id, {}).get(candidate.table_name)
    if table is None:
        return f"Table '{candidate.table_name}' is not in this source. Use a table name from the source's table list."
    if column_refusal := _column_refusal(candidate.column_name, table, candidate.table_name):
        return column_refusal

    if candidate.target_kind == JoinCandidateTargetKind.PERSONS:
        return _resolve_persons_join(candidate, table)
    return _resolve_table_join(candidate, source_id, table, tables)


def _resolve_persons_join(candidate: JoinCandidateSpec, table: SourceTable) -> _StoredJoin | str:
    if candidate.origin != JoinCandidateOrigin.IDENTIFY:
        return "A join to persons comes from a PostHog identify call. Set origin to 'identify'."
    if candidate.target_source_id or candidate.target_table_name or candidate.target_column_name:
        return (
            "A join to persons joins on distinct_id. Leave target_source_id, target_table_name and "
            "target_column_name empty."
        )
    return _StoredJoin(
        table_name=table.name,
        column_name=candidate.column_name,
        target_kind=candidate.target_kind,
        target_source_id=None,
        target_table_name="",
        target_column_name="",
    )


def _resolve_table_join(
    candidate: JoinCandidateSpec,
    source_id: UUID,
    table: SourceTable,
    tables: Mapping[UUID, Mapping[str, SourceTable]],
) -> _StoredJoin | str:
    if candidate.origin == JoinCandidateOrigin.IDENTIFY:
        return "The origin 'identify' is for a join to persons. Set target_kind to 'persons'."
    if candidate.target_source_id is None:
        return "A join to a table needs target_source_id."
    target_tables = tables.get(candidate.target_source_id)
    if target_tables is None:
        return f"Source '{candidate.target_source_id}' is not a source of this project."
    target_table = target_tables.get(candidate.target_table_name)
    if target_table is None:
        return (
            f"Table '{candidate.target_table_name}' is not in the target source. Use a table name from that source's "
            "table list."
        )
    if column_refusal := _column_refusal(candidate.target_column_name, target_table, candidate.target_table_name):
        return column_refusal
    if (candidate.target_source_id, target_table.name, candidate.target_column_name) == (
        source_id,
        table.name,
        candidate.column_name,
    ):
        return "A column cannot join to itself."
    return _StoredJoin(
        table_name=table.name,
        column_name=candidate.column_name,
        target_kind=candidate.target_kind,
        target_source_id=candidate.target_source_id,
        target_table_name=target_table.name,
        target_column_name=candidate.target_column_name,
    )


def _column_refusal(column_name: str, table: SourceTable, listed_name: str) -> str | None:
    if not column_name.strip():
        return f"A join needs the column of table '{listed_name}' that holds the key."
    # The probe matches names exactly, so a stored space would never match the synced column.
    if column_name != column_name.strip():
        return f"Column '{column_name}' of table '{listed_name}' starts or ends with a space."
    if table.columns is not None and column_name not in table.columns:
        return f"Column '{column_name}' is not in table '{listed_name}'."
    return None


def viewable_source_team_id(*, team_id: int, source_id: UUID, subject: Subject | None) -> int | None:
    """The team that holds the source, when the subject may view it.

    A project route also serves the sources of its child environments. Their tables keep the environment's team, and a
    probe queries one environment, so the candidates are checked and probed in the source's own team.
    """
    team_of_source = source_team_id(team_id, source_id)
    if team_of_source is None or source_id not in listed_source_tables(
        team_of_source, {source_id: ()}, subject=subject
    ):
        return None
    return team_of_source


def save_join_candidates(
    *,
    team_id: int,
    source_id: UUID,
    candidates: Sequence[JoinCandidateSpec],
    user: User | None,
    subject: Subject | None,
) -> int:
    """Store the candidates for the source and return how many of them were new.

    Raises ``SourceNotFound`` when the team has no live source with ``source_id`` that the subject may view,
    ``JoinCandidatesRefused`` and stores nothing when any candidate is refused, and ``TooManyJoinCandidates``
    when the source would hold more than ``MAX_CANDIDATES_PER_SOURCE`` candidates.
    """
    names: dict[UUID, set[str]] = defaultdict(set)
    names[source_id].update(candidate.table_name for candidate in candidates)
    for candidate in candidates:
        if candidate.target_kind == JoinCandidateTargetKind.TABLE and candidate.target_source_id is not None:
            names[candidate.target_source_id].add(candidate.target_table_name)
    try:
        tables = listed_source_tables(team_id, names, subject=subject)
    except TooManyTables as error:
        raise TooManyJoinCandidates(str(error)) from error
    if source_id not in tables:
        raise SourceNotFound()
    resolved = _resolve_batch(candidates, source_id, tables)
    reasons = {index: result for index, result in enumerate(resolved) if isinstance(result, str)}
    if reasons:
        raise JoinCandidatesRefused(reasons)

    # Reads resolve a child environment to its project, and bulk_create skips the save() that would.
    project_team_id = resolve_effective_team_id(team_id)
    rows = {
        join.fingerprint: JoinCandidate(
            team_id=project_team_id,
            created_by=user,
            source_id=source_id,
            table_name=join.table_name,
            column_name=join.column_name,
            target_kind=join.target_kind,
            target_source_id=join.target_source_id,
            target_table_name=join.target_table_name,
            target_column_name=join.target_column_name,
            origin=candidate.origin,
            fingerprint=join.fingerprint,
        )
        for candidate, join in zip(candidates, resolved)
        if isinstance(join, _StoredJoin)
    }
    stored = JoinCandidate.objects.for_team(team_id).filter(source_id=source_id)
    with transaction.atomic():
        # Two batches for one source could otherwise both pass the cap on the same count.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"data-catalog-join-candidates:{source_id}"]
            )
        existing = set(stored.filter(fingerprint__in=list(rows)).values_list("fingerprint", flat=True))
        new = len(rows.keys() - existing)
        if stored.count() + new > MAX_CANDIDATES_PER_SOURCE:
            raise TooManyJoinCandidates(
                f"A source holds at most {MAX_CANDIDATES_PER_SOURCE} join candidates. Send the joins between "
                "the tables that people query most."
            )
        # The first sender stays the row's creator. A re-sent candidate keeps its status, so a proposed one keeps
        # its proposal, except that a dropped one is pending again, which checks it once more.
        JoinCandidate.objects.for_team(team_id).bulk_create(
            list(rows.values()),
            update_conflicts=True,
            unique_fields=["team", "source_id", "fingerprint"],
            update_fields=["origin", "updated_at"],
        )
        stored.filter(fingerprint__in=list(rows), status=JoinCandidateStatus.DROPPED).update(
            status=JoinCandidateStatus.PENDING, drop_reason=""
        )
        pending = [
            str(candidate_id)
            for candidate_id in stored.filter(
                fingerprint__in=list(rows), status=JoinCandidateStatus.PENDING
            ).values_list("id", flat=True)
        ]
        if pending and user is not None:
            user_id = user.id
            # The task reads the source's own environment, which can be a child of the project.
            # Not robust: when the broker is down, the call fails and the agent sends the batch again.
            transaction.on_commit(
                lambda: probe_join_candidates_task.apply_async(
                    args=[team_id, str(source_id), pending, user_id], countdown=PROBE_DELAY.total_seconds()
                )
            )
    return new
