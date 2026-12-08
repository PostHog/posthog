"""Check the joins that an agent found in a project's code against the synced data, and propose the ones that hold.

The check samples key values from one side of a join and looks them up on the other side. A join that matches
becomes a relationship proposal, which a person accepts or rejects. Each join is checked once, a few minutes after
an agent sends it, as the person whose credentials the agent used. A join whose tables have not synced by then stays
pending, and no page shows it.
"""

import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from uuid import UUID

from django.db import connection, transaction
from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import LazyJoin, Table
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.clickhouse.workload import Workload
from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.event_usage import groups
from posthog.exceptions import (
    ClickHouseClusterMemoryLimitExceeded,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.ph_client import ph_scoped_capture

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.warehouse_sources.backend.facade.api import all_queryable_table_keys
from products.warehouse_sources.backend.facade.catalog_hints import SyncedSourceTable, synced_source_tables

from ..facade.enums import (
    JoinCandidateDropReason,
    JoinCandidateOrigin,
    JoinCandidateStatus,
    JoinCandidateTargetKind,
    RelationshipStatus,
)
from ..metrics import DatabaseBuildTrigger
from ..models import JoinCandidate, RelationshipProposal
from .analytics import RELATIONSHIP_PROPOSED_EVENT, relationship_event_properties
from .exceptions import CatalogConflict
from .relationships import PERSONS_TABLE, create_proposal, relationship_fingerprint

logger = structlog.get_logger(__name__)

# A person reviews each proposal, so one source cannot fill the review list.
MAX_OPEN_PROPOSALS_PER_SOURCE = 20

# The probe reads at most this many rows to find keys, so a large table costs the same as a small one.
SCANNED_ROWS = 100_000
SAMPLED_KEYS = 1_000
# The lookup query carries the sampled keys as an IN list, and ClickHouse refuses a query text
# longer than its max_query_size setting (256 KiB by default).
SAMPLED_KEY_BYTES = 64_000
# A longer value is text, not a key. Without this limit, a text column fills the memory of the query and of the worker.
MAX_KEY_BYTES = 255
MIN_SAMPLED_KEYS = 20
MIN_MATCH_RATE = 0.8
# Identified people can come from another environment, or from after the last sync of the user table.
MIN_IDENTIFY_MATCH_RATE = 0.5
IDENTIFY_DAYS = 30

# One lookup can read the key column of a whole table. The limits keep a batch from holding a worker for long.
QUERY_SETTINGS = HogQLGlobalSettings(
    max_execution_time=30, max_bytes_to_read=10 * 1024**3, max_memory_usage=2 * 1024**3
)
MAX_SECONDS_PER_RUN = 600

PERSONS_KEY = "pdi.distinct_id"

# The order in which candidates are checked, the most useful first. An origin that is not listed goes last.
_ORIGIN_RANK = {
    JoinCandidateOrigin.IDENTIFY: 0,
    JoinCandidateOrigin.VENDOR_ID: 1,
    JoinCandidateOrigin.ORM: 2,
}

_TABLE_SAMPLE_QUERY = """
SELECT
    count() AS scanned_rows,
    countIf(isNull(probe_key) OR probe_key = '') AS empty_rows,
    arraySlice(groupUniqArrayIf(probe_key, probe_key != '' AND length(probe_key) <= {max_key_bytes}), 1, {sampled_keys})
        AS sampled
FROM (SELECT toString({key}) AS probe_key FROM {table} LIMIT {scanned_rows})
"""

_IDENTIFY_SAMPLE_QUERY = """
SELECT
    count() AS scanned_rows,
    countIf(probe_key = '') AS empty_rows,
    arraySlice(groupUniqArrayIf(probe_key, probe_key != '' AND length(probe_key) <= {max_key_bytes}), 1, {sampled_keys})
        AS sampled
FROM (
    SELECT distinct_id AS probe_key
    FROM events
    WHERE event = '$identify' AND timestamp >= now() - toIntervalDay({days}) AND timestamp <= now()
    LIMIT {scanned_rows}
)
"""

_LOOKUP_QUERY = """
SELECT count() AS matched_keys, max(matches) AS max_rows_per_key
FROM (
    SELECT toString({key}) AS probe_key, count() AS matches
    FROM {table}
    WHERE toString({key}) IN {sampled}
    GROUP BY probe_key
)
"""


@frozen
class ResolvedJoin:
    """A candidate in the names that a HogQL query writes."""

    origin: JoinCandidateOrigin
    target_kind: JoinCandidateTargetKind
    table: str
    column: str
    target_table: str
    target_column: str

    @property
    def key(self) -> str:
        return ast.Field(chain=[self.column]).to_hogql()

    @property
    def target_key(self) -> str:
        return ast.Field(chain=[*self.target_column.split(".")]).to_hogql()

    @property
    def sampled_table(self) -> str | None:
        """The table whose keys the probe samples, or None when it samples identified people."""
        return None if self.target_kind == JoinCandidateTargetKind.PERSONS else self.table

    @property
    def lookup_table(self) -> str:
        return self.table if self.target_kind == JoinCandidateTargetKind.PERSONS else self.target_table

    @property
    def lookup_column(self) -> str:
        return self.column if self.target_kind == JoinCandidateTargetKind.PERSONS else self.target_column


@frozen
class ProbeMeasures:
    scanned_rows: int
    empty_rows: int
    sampled_keys: int
    matched_keys: int
    max_rows_per_key: int

    @property
    def empty_rate(self) -> float:
        return self.empty_rows / self.scanned_rows if self.scanned_rows else 0.0

    @property
    def match_rate(self) -> float:
        return self.matched_keys / self.sampled_keys if self.sampled_keys else 0.0


@frozen
class ProbeSummary:
    proposed: int = 0
    waiting: int = 0
    dropped: int = 0


class ProbeIncomplete(Exception):
    """Some candidates are still pending for a reason that can pass, so the task runs again."""


class ReviewListFull(Exception):
    """The source has no room for another open proposal, so its other candidates stay pending."""


class _CandidateSettled(Exception):
    """Another run settled the candidate during this check, so this check stores nothing."""


def judge(measures: ProbeMeasures, target_kind: JoinCandidateTargetKind) -> JoinCandidateDropReason | None:
    """Why the probe rules the join out, or None when it can go to review."""
    if measures.sampled_keys < MIN_SAMPLED_KEYS:
        return JoinCandidateDropReason.TOO_FEW_KEYS
    if measures.max_rows_per_key > 1:
        return JoinCandidateDropReason.KEY_NOT_UNIQUE
    required = MIN_IDENTIFY_MATCH_RATE if target_kind == JoinCandidateTargetKind.PERSONS else MIN_MATCH_RATE
    if measures.match_rate < required:
        return JoinCandidateDropReason.LOW_MATCH_RATE
    return None


def field_name_for(join: ResolvedJoin, taken: Collection[str]) -> str | None:
    """The field that the join adds to its first table, or None when every choice is taken.

    ``customer_id`` gives ``customer``. A column without the ``_id`` suffix gives the target table's own name.
    """
    if join.target_kind == JoinCandidateTargetKind.PERSONS:
        choices = ["person", "posthog_person"]
    else:
        choices = [join.target_table.rsplit(".", 1)[-1]]
        if join.column.endswith("_id") and len(join.column) > len("_id"):
            choices.insert(0, join.column.removesuffix("_id"))
    return next((name for name in choices if name not in taken), None)


def _tables_synced(candidate: JoinCandidate, names: Mapping[UUID, Collection[str]]) -> bool:
    if candidate.table_name not in names.get(candidate.source_id, ()):
        return False
    return candidate.target_source_id is None or candidate.target_table_name in names.get(
        candidate.target_source_id, ()
    )


def probe_candidates(team_id: int, source_id: UUID, candidate_ids: Collection[UUID], *, user_id: int) -> ProbeSummary:
    """Check the given pending candidates of one source as the user, and propose the joins that hold.

    Raises ``ProbeIncomplete`` after it checked every other candidate, when some failed on a temporary error.
    """
    team = Team.objects.select_related("organization").filter(id=team_id).first()
    user = User.objects.filter(id=user_id, is_active=True).first()
    if team is None or user is None:
        return ProbeSummary()
    stored = JoinCandidate.objects.for_team(team_id).filter(source_id=source_id)
    candidates = list(stored.filter(id__in=candidate_ids, status=JoinCandidateStatus.PENDING))
    # The sender can lose access in the minutes before the check, so each run checks again: the project, queries, and
    # the catalog edit access that sending needs. A query check alone can pass for an organization member whose
    # project access was taken away.
    subject = Subject(user_id=user.id)
    if not all(
        authorization.check(
            [
                CheckRequest(resource=Resource.project(team.project_id), action=Action.VIEW, subject=subject),
                CheckRequest(
                    resource=Resource(type=ResourceType.QUERY, project_id=team.id), action=Action.VIEW, subject=subject
                ),
                CheckRequest(
                    resource=Resource(type=ResourceType.DATA_CATALOG, project_id=team.id),
                    action=Action.EDIT,
                    subject=subject,
                ),
            ]
        )
    ):
        return ProbeSummary(waiting=len(candidates))
    tables = synced_source_tables(team_id, _table_names(candidates))
    resolved = [
        (candidate, _resolve(candidate, tables)) for candidate in candidates if _tables_synced(candidate, tables)
    ]
    # A column that the synced table does not have is a mistake in the send, so its place in the limit is freed.
    unknown_columns = [candidate.id for candidate, join in resolved if join is None]
    if unknown_columns:
        stored.filter(id__in=unknown_columns, status=JoinCandidateStatus.PENDING).delete()
    ready = sorted(
        ((candidate, join) for candidate, join in resolved if join is not None),
        key=lambda pair: (_ORIGIN_RANK.get(pair[1].origin, len(_ORIGIN_RANK)), pair[0].created_at),
    )
    if not ready:
        return ProbeSummary(waiting=len(candidates) - len(unknown_columns), dropped=len(unknown_columns))

    prober = _SourceProber(team, user, source_id)
    outcomes: Counter[str] = Counter()
    temporary_error: Exception | None = None
    deadline = time.monotonic() + MAX_SECONDS_PER_RUN
    try:
        for candidate, join in ready:
            if time.monotonic() > deadline:
                temporary_error = TimeoutError(f"the run took more than {MAX_SECONDS_PER_RUN} seconds")
                break
            try:
                outcomes[prober.settle(candidate, join)] += 1
            except ReviewListFull:
                break
            except ClickHouseClusterMemoryLimitExceeded as error:
                # The cluster is short of memory, so the other candidates wait for the retry too.
                temporary_error = error
                break
            except Exception as error:
                capture_exception(error)
                temporary_error = error
    finally:
        prober.report_proposals()
    if temporary_error is not None:
        raise ProbeIncomplete(
            f"{len(candidates) - len(unknown_columns) - outcomes.total()} join candidates left"
        ) from temporary_error
    return ProbeSummary(
        proposed=outcomes[JoinCandidateStatus.PROPOSED],
        waiting=len(candidates) - len(unknown_columns) - outcomes.total(),
        dropped=outcomes[JoinCandidateStatus.DROPPED] + len(unknown_columns),
    )


def _table_names(candidates: Iterable[JoinCandidate]) -> dict[UUID, set[str]]:
    names: defaultdict[UUID, set[str]] = defaultdict(set)
    for candidate in candidates:
        names[candidate.source_id].add(candidate.table_name)
        if candidate.target_source_id is not None:
            names[candidate.target_source_id].add(candidate.target_table_name)
    return names


def _resolve(candidate: JoinCandidate, tables: Mapping[UUID, Mapping[str, SyncedSourceTable]]) -> ResolvedJoin | None:
    """The candidate in queryable names, or None when one of its columns did not sync."""
    table = tables[candidate.source_id].get(candidate.table_name)
    column = table.column(candidate.column_name) if table else None
    if table is None or column is None:
        return None
    target_table, target_column = PERSONS_TABLE, PERSONS_KEY
    if candidate.target_source_id is not None:
        target = tables[candidate.target_source_id].get(candidate.target_table_name)
        synced_column = target.column(candidate.target_column_name) if target else None
        if target is None or synced_column is None:
            return None
        target_table, target_column = target.queryable_key, synced_column
    return ResolvedJoin(
        origin=JoinCandidateOrigin(candidate.origin),
        target_kind=JoinCandidateTargetKind(candidate.target_kind),
        table=table.queryable_key,
        column=column,
        target_table=target_table,
        target_column=target_column,
    )


class _SourceProber:
    """Checks candidates of one source with one HogQL database, which takes seconds to build."""

    def __init__(self, team: Team, user: User, source_id: UUID) -> None:
        self._team = team
        self._user = user
        self._source_id = source_id
        self._database = Database.create_for(team=team, user=user, trigger=DatabaseBuildTrigger.JOIN_CANDIDATE_PROBE)
        self._table_names = _queryable_names(team.id)
        self._proposals = {
            fingerprint: proposal.id
            for proposal in RelationshipProposal.objects.for_team(team.id)
            if (fingerprint := self._fingerprint(proposal)) is not None
        }
        self._created: list[RelationshipProposal] = []

    def settle(self, candidate: JoinCandidate, join: ResolvedJoin) -> JoinCandidateStatus:
        """Check one candidate, store the result, and return the candidate's new status.

        Raises ``ReviewListFull`` when the source has no room for another proposal. Any other error that leaves this
        method is temporary, and the candidate stays pending.
        """
        measures: ProbeMeasures | None = None
        try:
            table = self._database.get_table(join.table)
            target = self._database.get_table(join.target_table)
            fingerprint = relationship_fingerprint(join.table, join.key, join.target_table, join.target_key)
            if (proposal_id := self._proposals.get(fingerprint)) is not None:
                return self._store_proposed(candidate, proposal_id)
            if _already_joined(table, target, join):
                return self._store_failed(candidate, join, JoinCandidateDropReason.ALREADY_JOINED, measures)
            self._require_room()
            measures = self._measure(join)
        except ClickHouseClusterMemoryLimitExceeded:
            # The cluster had no memory left, which can pass. The candidate stays pending for the retry.
            raise
        except (
            ExposedHogQLError,
            ExposedCHQueryError,
            ClickHouseQueryTimeOut,
            ClickHouseQueryMemoryLimitExceeded,
        ) as error:
            # The join or the query is wrong, or it needs more than QUERY_SETTINGS allows. Another try gives the same
            # error, so the candidate is dropped and the task does not retry it.
            return self._store_failed(
                candidate, join, JoinCandidateDropReason.PROBE_FAILED, measures, error=str(error)[:500]
            )
        if (reason := judge(measures, join.target_kind)) is not None:
            return self._store_failed(candidate, join, reason, measures)

        try:
            # The link to the candidate marks the proposal as measured, and the access filter reads that mark. So both
            # commit together, and no read sees the match counts without the filter.
            with transaction.atomic():
                proposal = self._propose(join, table, measures)
                # A proposal without the link would skip that filter, so it rolls back when the link stores nothing.
                if proposal is not None and not self._store(
                    candidate, status=JoinCandidateStatus.PROPOSED, proposal_id=proposal.id
                ):
                    raise _CandidateSettled()
        except CatalogConflict as conflict:
            # Someone proposed the same join during the check.
            return self._store_proposed(candidate, conflict.extra.get("proposal_id"))
        except _CandidateSettled:
            return JoinCandidateStatus(JoinCandidate.objects.for_team(self._team.id).get(id=candidate.id).status)
        if proposal is None:
            return self._store_failed(candidate, join, JoinCandidateDropReason.FIELD_NAME_TAKEN, measures)
        self._proposals[fingerprint] = proposal.id
        self._created.append(proposal)
        return JoinCandidateStatus.PROPOSED

    def _propose(self, join: ResolvedJoin, table: Table, measures: ProbeMeasures) -> RelationshipProposal | None:
        """Store the proposal, or return None when every name for its field is taken."""
        with transaction.atomic():
            # Two sends of one project can run at the same time. Both would see the same free names and the same room.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"data-catalog-join-probe:{resolve_effective_team_id(self._team.id)}"],
                )
            self._require_room()
            field_name = field_name_for(join, table.fields.keys() | self._open_field_names(join.table))
            if field_name is None:
                return None
            return create_proposal(
                team=self._team,
                user=None,
                source_table_name=join.table,
                source_table_key=join.key,
                joining_table_name=join.target_table,
                joining_table_key=join.target_key,
                field_name=field_name,
                reasoning=reasoning_for(join, measures),
                evidence=_evidence(join, measures),
            )

    def _require_room(self) -> None:
        open_proposals = JoinCandidate.objects.for_team(self._team.id).filter(
            source_id=self._source_id,
            status=JoinCandidateStatus.PROPOSED,
            proposal__status=RelationshipStatus.PROPOSED,
        )
        if open_proposals.count() >= MAX_OPEN_PROPOSALS_PER_SOURCE:
            raise ReviewListFull()

    def _open_field_names(self, table_name: str) -> set[str]:
        """The fields that open proposals will add to the table. The database holds only the accepted ones."""
        proposals = RelationshipProposal.objects.for_team(self._team.id).filter(status=RelationshipStatus.PROPOSED)
        return {
            field_name
            for source_table, field_name in proposals.values_list("source_table_name", "field_name")
            if self._table_names.get(source_table, source_table) == table_name
        }

    def report_proposals(self) -> None:
        # The capture client sends to PostHog Cloud, so a self-hosted instance sends no table names out.
        if not self._created or not is_cloud():
            return
        with ph_scoped_capture() as capture:
            for proposal in self._created:
                capture(
                    distinct_id=str(self._team.uuid),
                    event=RELATIONSHIP_PROPOSED_EVENT,
                    properties={**relationship_event_properties(proposal), "is_system": True},
                    groups=groups(self._team.organization, self._team),
                )

    def _measure(self, join: ResolvedJoin) -> ProbeMeasures:
        if join.sampled_table is None:
            sample = self._query(_IDENTIFY_SAMPLE_QUERY, days=ast.Constant(value=IDENTIFY_DAYS), **_sample_limits())
        else:
            sample = self._query(
                _TABLE_SAMPLE_QUERY,
                key=ast.Field(chain=[join.column]),
                table=ast.Field(chain=[*join.sampled_table.split(".")]),
                **_sample_limits(),
            )
        scanned_rows, empty_rows, sampled = sample
        keys = _within_byte_budget(sampled)
        matched_keys = max_rows_per_key = 0
        if len(keys) >= MIN_SAMPLED_KEYS:
            matched_keys, max_rows_per_key = self._query(
                _LOOKUP_QUERY,
                key=ast.Field(chain=[join.lookup_column]),
                table=ast.Field(chain=[*join.lookup_table.split(".")]),
                sampled=ast.Tuple(exprs=[ast.Constant(value=key) for key in keys]),
            )
        return ProbeMeasures(
            scanned_rows=scanned_rows,
            empty_rows=empty_rows,
            sampled_keys=len(keys),
            matched_keys=matched_keys,
            max_rows_per_key=max_rows_per_key,
        )

    def _query(self, query: str, **placeholders: ast.Expr) -> list[Any]:
        # Metric discovery skips queries that carry the data_catalog product tag, so a probe never counts as usage.
        tag_queries(product=Product.DATA_CATALOG, feature=Feature.ENRICHMENT)
        response = execute_hogql_query(
            query=parse_select(query, placeholders=placeholders),
            team=self._team,
            query_type="data_catalog_join_candidate_probe",
            workload=Workload.OFFLINE,  # a background task runs it, and no person waits for the result
            settings=QUERY_SETTINGS,
            context=HogQLContext(database=self._database, user=self._user),
        )
        return list(response.results[0])

    def _fingerprint(self, row: RelationshipProposal) -> str | None:
        try:
            return relationship_fingerprint(
                self._table_names.get(row.source_table_name, row.source_table_name),
                row.source_table_key,
                self._table_names.get(row.joining_table_name, row.joining_table_name),
                row.joining_table_key,
            )
        except ValidationError:
            # A stored key that no longer parses cannot match a column name.
            return None

    def _store_proposed(self, candidate: JoinCandidate, proposal_id: UUID | str | None) -> JoinCandidateStatus:
        self._store(candidate, status=JoinCandidateStatus.PROPOSED, proposal_id=proposal_id)
        return JoinCandidateStatus.PROPOSED

    def _store_failed(
        self,
        candidate: JoinCandidate,
        join: ResolvedJoin,
        reason: JoinCandidateDropReason,
        measures: ProbeMeasures | None,
        error: str | None = None,
    ) -> JoinCandidateStatus:
        self._store(candidate, status=JoinCandidateStatus.DROPPED, drop_reason=reason)
        logger.info(
            "data_catalog.join_candidate.not_proposed",
            team_id=self._team.id,
            candidate_id=str(candidate.id),
            origin=join.origin.value,
            reason=reason.value,
            sampled_keys=measures.sampled_keys if measures else None,
            match_rate=measures.match_rate if measures else None,
            max_rows_per_key=measures.max_rows_per_key if measures else None,
            error=error,
        )
        return JoinCandidateStatus.DROPPED

    def _store(self, candidate: JoinCandidate, **values: object) -> int:
        """Store the result on a candidate that is still pending, and return how many rows changed."""
        return (
            JoinCandidate.objects.for_team(self._team.id)
            .filter(id=candidate.id, status=JoinCandidateStatus.PENDING)
            .update(updated_at=timezone.now(), **values)
        )


def _already_joined(table: Table, target: Table, join: ResolvedJoin) -> bool:
    """Whether a query can already use this join, from either side.

    The tables hold the joins that people saved, and the ones HogQL adds for the foreign keys of a Postgres source.
    """
    key, target_key = [join.column], join.target_column.split(".")
    return _has_join(table, key, target, target_key) or _has_join(target, target_key, table, key)


def _has_join(table: Table, key: list[str], target: Table, target_key: list[str]) -> bool:
    return any(
        isinstance(field, LazyJoin)
        and field.from_field == key
        and field.to_field == target_key
        and _same_table(field.join_table, target)
        for field in table.fields.values()
    )


def _same_table(join_table: Table | str, target: Table) -> bool:
    name = join_table if isinstance(join_table, str) else join_table.to_printed_hogql()
    return join_table is target or name == target.to_printed_hogql()


def _sample_limits() -> dict[str, ast.Expr]:
    return {
        "sampled_keys": ast.Constant(value=SAMPLED_KEYS),
        "scanned_rows": ast.Constant(value=SCANNED_ROWS),
        "max_key_bytes": ast.Constant(value=MAX_KEY_BYTES),
    }


def _within_byte_budget(keys: Iterable[str]) -> list[str]:
    kept: list[str] = []
    size = 0
    for key in keys:
        size += len(key.encode())
        if size > SAMPLED_KEY_BYTES:
            break
        kept.append(key)
    return kept


def _queryable_names(team_id: int) -> dict[str, str]:
    """Each name a table answers to, mapped to its dotted key, so a join stored under either name matches."""
    names: dict[str, str] = {}
    for table in all_queryable_table_keys(team_id).values():
        names[table.row_name] = table.queryable_key
        names[table.queryable_key] = table.queryable_key
    return names


def reasoning_for(join: ResolvedJoin, measures: ProbeMeasures) -> str:
    matched, sampled = f"{measures.matched_keys:,}", f"{measures.sampled_keys:,}"
    if join.target_kind == JoinCandidateTargetKind.PERSONS:
        return (
            f"The project's code identifies people in PostHog with {join.table}.{join.column}. {matched} of {sampled} "
            f"IDs that were identified in the last {IDENTIFY_DAYS} days match a row in {join.table}, and each match is "
            "one row."
        )
    link = "stores an ID from" if join.origin == JoinCandidateOrigin.VENDOR_ID else "links to"
    return (
        f"In the project's code, {join.table}.{join.column} {link} {join.target_table}.{join.target_column}. "
        f"{matched} of {sampled} sampled values match a row in {join.target_table}, and each match is one row."
    )


def _evidence(join: ResolvedJoin, measures: ProbeMeasures) -> dict[str, str | int | float]:
    return {
        "origin": join.origin.value,
        "sampled_keys": measures.sampled_keys,
        "matched_keys": measures.matched_keys,
        "match_rate": round(measures.match_rate, 4),
        "empty_rate": round(measures.empty_rate, 4),
    }
