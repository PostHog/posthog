"""Check the joins that an agent found in a project's code against the synced data, and propose the ones that hold.

A join candidate arrives before its tables exist. Once they sync, a probe samples key values from one side and
looks them up on the other side. A candidate that matches becomes a relationship proposal, which a person accepts
or rejects. A candidate that does not match is checked again on later days, because the rows that it needs can
arrive after the first sync: a new project has few identified people, and a vendor's table can lag behind.
"""

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from django.db.models import Count, Q, QuerySet
from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.database.models import LazyJoin, Table
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import ExposedCHQueryError
from posthog.exceptions_capture import capture_exception
from posthog.models import Team

from products.warehouse_sources.backend.facade.api import all_queryable_table_keys
from products.warehouse_sources.backend.facade.catalog_hints import (
    SyncedSourceTable,
    synced_source_tables,
    synced_table_names,
)

from ..facade.enums import (
    JoinCandidateDropReason,
    JoinCandidateOrigin,
    JoinCandidateStatus,
    JoinCandidateTargetKind,
    RelationshipStatus,
)
from ..metrics import DatabaseBuildTrigger
from ..models import JoinCandidate, RelationshipProposal
from .exceptions import CatalogConflict
from .relationships import create_proposal, relationship_fingerprint

logger = structlog.get_logger(__name__)

MAX_SOURCES_PER_SWEEP = 200
MAX_PROBES_PER_SOURCE = 25
# A person reviews each proposal, so a source adds more only as its open ones are decided.
MAX_OPEN_PROPOSALS_PER_SOURCE = 20

RETRY_AFTER = timedelta(days=1)
MAX_PROBES_PER_CANDIDATE = 14

# The probe reads at most this many rows to find keys, so a large table costs the same as a small one.
SCANNED_ROWS = 100_000
SAMPLED_KEYS = 1_000
# The lookup query carries the sampled keys as an IN list, and ClickHouse refuses a query text
# longer than its max_query_size setting (256 KiB by default).
SAMPLED_KEY_BYTES = 64_000
MIN_SAMPLED_KEYS = 20
MIN_MATCH_RATE = 0.8
# Identified people can come from another environment, or from after the last sync of the user table.
MIN_IDENTIFY_MATCH_RATE = 0.5
IDENTIFY_DAYS = 30

PERSONS_TABLE = "persons"
PERSONS_KEY = "pdi.distinct_id"

# The order in which candidates are checked, the most useful first.
_ORIGIN_RANK = {
    JoinCandidateOrigin.IDENTIFY: 0,
    JoinCandidateOrigin.VENDOR_ID: 1,
    JoinCandidateOrigin.ORM: 2,
}

# These depend on rows that can still arrive. Every other reason stays true on a later day.
_RETRIED = {
    JoinCandidateDropReason.TOO_FEW_KEYS,
    JoinCandidateDropReason.LOW_MATCH_RATE,
    JoinCandidateDropReason.PROBE_FAILED,
}

_TABLE_SAMPLE_QUERY = """
SELECT
    count() AS scanned_rows,
    countIf(isNull(probe_key) OR probe_key = '') AS empty_rows,
    arraySlice(groupUniqArrayIf(probe_key, probe_key != ''), 1, {sampled_keys}) AS sampled
FROM (SELECT toString({key}) AS probe_key FROM {table} LIMIT {scanned_rows})
"""

_IDENTIFY_SAMPLE_QUERY = """
SELECT
    count() AS scanned_rows,
    countIf(probe_key = '') AS empty_rows,
    arraySlice(groupUniqArrayIf(probe_key, probe_key != ''), 1, {sampled_keys}) AS sampled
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
class ProbeSource:
    team_id: int
    source_id: UUID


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
        return ast.Field(chain=list(self.target_column.split("."))).to_hogql()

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


def is_final(reason: JoinCandidateDropReason, probe_count: int) -> bool:
    """Whether a candidate that failed its ``probe_count``-th check is dropped instead of checked again."""
    return reason not in _RETRIED or probe_count >= MAX_PROBES_PER_CANDIDATE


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


def sources_to_probe(now: datetime | None = None) -> list[ProbeSource]:
    """The sources with a candidate to check now, the longest waiting first. Drops candidates of deleted sources."""
    due = list(_due(JoinCandidate.objects.unscoped(), now or timezone.now()).order_by("created_at"))
    names = synced_table_names({source_id for candidate in due for source_id in _source_ids(candidate)})
    gone = [candidate.id for candidate in due if not _source_ids(candidate) <= names.keys()]
    # nosemgrep: idor-lookup-without-team -- the sweep picks its work across teams, and the ids come from its own query
    JoinCandidate.objects.unscoped().filter(id__in=gone, status=JoinCandidateStatus.PENDING).update(
        status=JoinCandidateStatus.DROPPED, drop_reason=JoinCandidateDropReason.SOURCE_DELETED
    )

    ready = [candidate for candidate in due if _tables_synced(candidate, names)]
    full = {
        row["source_id"]
        for row in _with_open_proposal(JoinCandidate.objects.unscoped())
        .filter(source_id__in={candidate.source_id for candidate in ready})
        .values("source_id")
        .annotate(open=Count("id"))
        if row["open"] >= MAX_OPEN_PROPOSALS_PER_SOURCE
    }
    sources = dict.fromkeys(
        ProbeSource(team_id=candidate.team_id, source_id=candidate.source_id)
        for candidate in ready
        if candidate.source_id not in full
    )
    return list(sources)[:MAX_SOURCES_PER_SWEEP]


def _due(candidates: QuerySet[JoinCandidate], now: datetime) -> QuerySet[JoinCandidate]:
    return candidates.filter(status=JoinCandidateStatus.PENDING).filter(
        Q(last_probed_at__isnull=True) | Q(last_probed_at__lte=now - RETRY_AFTER)
    )


def _with_open_proposal(candidates: QuerySet[JoinCandidate]) -> QuerySet[JoinCandidate]:
    return candidates.filter(status=JoinCandidateStatus.PROPOSED, proposal__status=RelationshipStatus.PROPOSED)


def _source_ids(candidate: JoinCandidate) -> set[UUID]:
    return {candidate.source_id} | ({candidate.target_source_id} if candidate.target_source_id else set())


def _tables_synced(candidate: JoinCandidate, names: Mapping[UUID, Collection[str]]) -> bool:
    if candidate.table_name not in names.get(candidate.source_id, ()):
        return False
    return candidate.target_source_id is None or candidate.target_table_name in names.get(
        candidate.target_source_id, ()
    )


def probe_source(team_id: int, source_id: UUID) -> ProbeSummary:
    """Check the source's due candidates against the synced data and propose the joins that hold."""
    team = Team.objects.filter(id=team_id).first()
    if team is None:
        return ProbeSummary()
    stored = JoinCandidate.objects.for_team(team_id).filter(source_id=source_id)
    room = MAX_OPEN_PROPOSALS_PER_SOURCE - _with_open_proposal(stored).count()
    if room <= 0:
        return ProbeSummary()
    now = timezone.now()
    due = list(_due(stored, now))
    tables = synced_source_tables(team_id, _table_names(due))
    resolved = [(candidate, _resolve(candidate, tables)) for candidate in due if _tables_synced(candidate, tables)]
    # A column that the sync left out can sync later. The wait keeps its source from a place in every sweep.
    stored.filter(id__in=[candidate.id for candidate, join in resolved if join is None]).update(last_probed_at=now)
    ready = sorted(
        ((candidate, join) for candidate, join in resolved if join is not None),
        key=lambda pair: (_ORIGIN_RANK[pair[1].origin], pair[0].created_at),
    )
    if not ready:
        return ProbeSummary()

    prober = _SourceProber(team)
    outcomes: Counter[str] = Counter()
    for candidate, join in ready[:MAX_PROBES_PER_SOURCE]:
        if outcomes[JoinCandidateStatus.PROPOSED] >= room:
            break
        outcomes[prober.settle(candidate, join)] += 1
    return ProbeSummary(
        proposed=outcomes[JoinCandidateStatus.PROPOSED],
        waiting=outcomes[JoinCandidateStatus.PENDING],
        dropped=outcomes[JoinCandidateStatus.DROPPED],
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

    def __init__(self, team: Team) -> None:
        self._team = team
        self._database = Database.create_for(team=team, trigger=DatabaseBuildTrigger.JOIN_CANDIDATE_PROBE)
        self._table_names = _queryable_names(team.id)
        self._proposals = {
            fingerprint: proposal.id
            for proposal in RelationshipProposal.objects.for_team(team.id)
            if (fingerprint := self._fingerprint(proposal)) is not None
        }
        # An open proposal does not add its field to the database yet, but accepting it will.
        self._assigned: defaultdict[str, set[str]] = defaultdict(set)
        for proposal in RelationshipProposal.objects.for_team(team.id).filter(status=RelationshipStatus.PROPOSED):
            name = self._table_names.get(proposal.source_table_name, proposal.source_table_name)
            self._assigned[name].add(proposal.field_name)

    def settle(self, candidate: JoinCandidate, join: ResolvedJoin) -> JoinCandidateStatus:
        """Check one candidate, store the result, and return the candidate's new status."""
        measures: ProbeMeasures | None = None
        try:
            table = self._database.get_table(join.table)
            target = self._database.get_table(join.target_table)
            fingerprint = relationship_fingerprint(join.table, join.key, join.target_table, join.target_key)
            if (proposal_id := self._proposals.get(fingerprint)) is not None:
                return self._store_proposed(candidate, proposal_id)
            if _already_joined(table, target, join):
                return self._store_failed(candidate, join, JoinCandidateDropReason.ALREADY_JOINED, measures)
            measures = self._measure(join)
            if (reason := judge(measures, join.target_kind)) is not None:
                return self._store_failed(candidate, join, reason, measures)
        except (ExposedHogQLError, ExposedCHQueryError) as error:
            return self._store_failed(
                candidate, join, JoinCandidateDropReason.PROBE_FAILED, measures, error=str(error)[:500]
            )
        except Exception as error:
            capture_exception(error)
            return self._store_failed(candidate, join, JoinCandidateDropReason.PROBE_FAILED, measures)

        field_name = field_name_for(join, table.fields.keys() | self._assigned[join.table])
        if field_name is None:
            return self._store_failed(candidate, join, JoinCandidateDropReason.FIELD_NAME_TAKEN, measures)
        try:
            proposal = create_proposal(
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
        except CatalogConflict as conflict:
            # Someone proposed the same join during the check.
            return self._store_proposed(candidate, conflict.extra.get("proposal_id"))
        self._proposals[fingerprint] = proposal.id
        self._assigned[join.table].add(field_name)
        return self._store_proposed(candidate, proposal.id)

    def _measure(self, join: ResolvedJoin) -> ProbeMeasures:
        if join.sampled_table is None:
            sample = self._query(_IDENTIFY_SAMPLE_QUERY, days=ast.Constant(value=IDENTIFY_DAYS), **_sample_limits())
        else:
            sample = self._query(
                _TABLE_SAMPLE_QUERY,
                key=ast.Field(chain=[join.column]),
                table=ast.Field(chain=list(join.sampled_table.split("."))),
                **_sample_limits(),
            )
        scanned_rows, empty_rows, sampled = sample
        keys = _within_byte_budget(sampled)
        matched_keys = max_rows_per_key = 0
        if len(keys) >= MIN_SAMPLED_KEYS:
            matched_keys, max_rows_per_key = self._query(
                _LOOKUP_QUERY,
                key=ast.Field(chain=[join.lookup_column]),
                table=ast.Field(chain=list(join.lookup_table.split("."))),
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
            workload=Workload.OFFLINE,  # an hourly job runs it, and no person waits for the result
            context=HogQLContext(database=self._database),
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
        final = is_final(reason, candidate.probe_count + 1)
        status = JoinCandidateStatus.DROPPED if final else JoinCandidateStatus.PENDING
        self._store(candidate, status=status, drop_reason=reason if final else "")
        logger.info(
            "data_catalog.join_candidate.not_proposed",
            team_id=self._team.id,
            candidate_id=str(candidate.id),
            origin=join.origin.value,
            reason=reason.value,
            final=final,
            probe_count=candidate.probe_count + 1,
            sampled_keys=measures.sampled_keys if measures else None,
            match_rate=measures.match_rate if measures else None,
            max_rows_per_key=measures.max_rows_per_key if measures else None,
            error=error,
        )
        return status

    def _store(self, candidate: JoinCandidate, **values: object) -> None:
        now = timezone.now()
        JoinCandidate.objects.for_team(self._team.id).filter(
            id=candidate.id, status=JoinCandidateStatus.PENDING
        ).update(probe_count=candidate.probe_count + 1, last_probed_at=now, updated_at=now, **values)


def _already_joined(table: Table, target: Table, join: ResolvedJoin) -> bool:
    """Whether a query can already use this join, from either side.

    The tables hold the joins that people saved, and the ones HogQL adds for the foreign keys of a Postgres source.
    """
    key, target_key = [join.column], list(join.target_column.split("."))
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
    return {"sampled_keys": ast.Constant(value=SAMPLED_KEYS), "scanned_rows": ast.Constant(value=SCANNED_ROWS)}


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
