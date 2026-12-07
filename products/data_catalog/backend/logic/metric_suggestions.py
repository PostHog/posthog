"""The proposed metrics flow: fold the team's SQL into measures, draft the new ones, and store the suggestions.

The flow reads only the team's regional query log, for both human SQL and agent SQL, so it runs in
every region. It shares no step with the usage scan.
"""

import asyncio
import dataclasses
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, Func, OuterRef, Q, TextField
from django.db.models.fields.json import KeyTransform
from django.utils import timezone

import structlog
import posthoganalytics
from pydantic import TypeAdapter
from temporalio.common import RetryPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.hogql.database.schema.information_schema import references_denied_table

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import build_async_anthropic_client, team_distinct_id
from posthog.models import Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.redis import get_client
from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import sync_connect

from products.product_analytics.backend.facade.api import (
    insights_including_soft_deleted_for_team,
    viewable_insight_definitions,
)

from ..facade.contracts import ListedSuggestion, ProposedMetric, UncoveredGroup
from ..facade.enums import PROPOSED_METRICS_UI_FLAG_KEY
from ..models import MetricSuggestion
from .agent_query_log import fetch_agent_runs, scout_client_names
from .credential_redaction import holds_credential, redact_credentials
from .definition_check import CheckOutcome, DefinitionCheck, check_definitions
from .metric_fingerprint import CatalogIndex
from .proposed_metrics_gate import project_is_eligible, team_consents, team_may_compute
from .query_format import readable_sql
from .usage_proposed_metrics import environment_team_ids, proposal_rank
from .usage_snapshots import ShownCharts, UsageReader, UsageWindow, shown_charts, sql_reads_denied_table, tables_named
from .usage_uncovered import (
    DRAFT_MODEL,
    MeasureFolder,
    ProposalDraft,
    apply_drafts,
    draft_and_merge,
    draft_candidates,
    fold_human_shapes,
    proposed_metrics_for,
)

logger = structlog.get_logger(__name__)

# The limit of one attempt of the team step. Sized to the page cap of human query shapes, which the step parses one
# by one, plus the drafts. The project's run reservation lasts this long, so it outlives the attempt that holds it.
TEAM_RUN_TIMEOUT = timedelta(hours=2)
# Each run folds the project's query log and can spend model calls.
MANUAL_RUN_COOLDOWN = timedelta(hours=1)
# A row holds text from the project's queries, so it lives this long after the last run that listed its measure.
SUGGESTION_LIFETIME = timedelta(days=30)
# One delete takes at most a batch, and one cleanup at most this many batches. A row left over waits for the next run.
_EXPIRY_BATCH = 1000
_EXPIRY_MAX_BATCHES = 100

_CREDENTIAL_RULE = (
    'Also call a measure noise ("keep": false) when it depends on the value of a password, a key or a token.'
)

_PROPOSAL_ADAPTER = TypeAdapter(ProposedMetric)

# Takes the reservation, renews it for its own holder, or takes it over from an earlier attempt of the same step. A
# retry after a heartbeat timeout can start while the earlier attempt still runs, so each attempt holds its own value,
# and the earlier attempt can then neither renew nor release the reservation of the retry.
_RESERVE_RUN_SCRIPT = """
local current = redis.call("get", KEYS[1])
if not current or current == ARGV[1] then
    redis.call("set", KEYS[1], ARGV[1], "EX", ARGV[2])
    return 1
end
local step, attempt = string.match(current, "^(.*)#(%d+)$")
if step == ARGV[3] and tonumber(attempt) < tonumber(ARGV[4]) then
    redis.call("set", KEYS[1], ARGV[1], "EX", ARGV[2])
    return 1
end
return 0
"""
# Only the holder releases, so a run that outlived its reservation cannot free the reservation of a later run.
_RELEASE_RUN_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class ProjectNotEligible(Exception):
    """The project's organization is not on the compute list, or has not approved AI data processing."""


class ProposedMetricsRunInFlight(Exception):
    """A run for this project has not finished yet."""


class ProposedMetricsCooldown(Exception):
    """A manual run for this project started less than ``MANUAL_RUN_COOLDOWN`` ago."""


@frozen
class RunHolder:
    """One attempt of one team step. A retry of the step keeps ``step`` and gets a higher ``attempt``."""

    step: str
    attempt: int

    @property
    def value(self) -> str:
        return f"{self.step}#{self.attempt}"


@frozen
class MeasureSample:
    """What a read checks of one measure of a proposal: the tables and insights of its example queries, and the
    drafted definition."""

    sample_tables: tuple[str, ...] | None
    sample_insights: tuple[str, ...] | None
    draft_definition: str


@frozen
class StoredSample:
    """One measure's example query, and the saved insights that ran it when no other surface did."""

    sql: str
    insight_ids: frozenset[int] | None


class DraftsUnavailable(Exception):
    """No draft call of the run gave a usable result, and no candidate measure has a stored draft.

    A draft call that failed and a definition check that was inconclusive give no result. The run stops before it
    writes, so the team keeps its stored list. A write would replace that list with an empty one, which reads the
    same as a team with nothing to propose.
    """


@frozen
class SuggestionRun:
    """What one team's run did. Counts only, because the rows stay in Postgres."""

    skipped: bool
    drafted: int = 0
    proposals: int = 0
    draft_failures: int = 0
    definition_failures: int = 0
    definitions_unchecked: int = 0
    definitions_slow: int = 0


def stored_drafts(team_id: int, digests: Iterable[str]) -> dict[str, ProposalDraft | None]:
    """The stored draft of each measure, or None for a measure the drafter called noise.

    A draft from another model is not reused, so a change of the draft model redrafts every measure once. An expired
    draft is not reused either, so a run that sees the measure again drafts it from the current sample.
    """
    rows = MetricSuggestion.objects.for_team(team_id).filter(
        fingerprint_digest__in=list(digests),
        draft_model=DRAFT_MODEL,
        renewed_at__gte=timezone.now() - SUGGESTION_LIFETIME,
    )
    return {
        row.fingerprint_digest: None
        if row.noise
        else ProposalDraft(
            name=row.name, description=row.description, definition=row.definition, merge_key=row.merge_key
        )
        for row in rows
    }


def store_suggestions(
    team_id: int,
    drafted: Mapping[str, ProposalDraft | None],
    proposals: list[ProposedMetric],
    samples: Mapping[str, StoredSample],
    *,
    renewed: Iterable[str],
    reused: Collection[str] = (),
) -> None:
    """Store the new drafts and replace the team's list with ``proposals`` in one transaction.

    A reader sees the whole old list or the whole new list. A row from an earlier run keeps its draft for reuse.
    ``samples`` holds an example query of each measure. Each measure of a proposal stores the tables and the insights
    of its query, not the query, because a read of the list checks them against the reader's access. Every stored draft
    with a sample in this run adds the tables of that sample, also when it makes no proposal, so a later run that
    reuses it keeps them.
    ``renewed`` holds the run's draft candidates, noise rows included, and their rows get a new renewal time.
    ``reused`` holds the measures whose drafts came from stored rows. Such a row only changes, and a row that the expiry
    deleted during the run stays deleted, because the tables of the queries that informed its draft went with it.
    """
    renewed_at = timezone.now()
    canonical_team_id = resolve_effective_team_id(team_id)
    digests = {digest for proposal in proposals for digest in proposal.fingerprint_digests}
    # A missing sample reads as a query that did not parse, so the read fails closed.
    tables = {
        digest: _tables_of(samples[digest].sql) if digest in samples else None
        for digest in digests | set(drafted) | set(samples)
    }
    insights = _sample_insights(canonical_team_id, {digest: samples[digest] for digest in tables if digest in samples})
    rows = MetricSuggestion.objects.for_team(canonical_team_id, canonical=True)
    new_rows = [
        MetricSuggestion(
            team_id=canonical_team_id,
            fingerprint_digest=digest,
            noise=draft is None,
            name=draft.name if draft else "",
            description=draft.description if draft else "",
            definition=draft.definition if draft else "",
            merge_key=draft.merge_key if draft else "",
            draft_model=DRAFT_MODEL,
            sample_tables=tables[digest],
        )
        for digest, draft in drafted.items()
        if digest not in reused
    ]
    refused = [digest for digest in reused if digest in drafted and drafted[digest] is None]
    with transaction.atomic():
        # Two overlapping runs for one team would each clear the list and write their own rows, which leaves the
        # union of both lists. This lock holds the second run until the first commits, so the later list wins.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"data-catalog-metric-suggestions:{canonical_team_id}"],
            )
        rows.bulk_create(
            new_rows,
            update_conflicts=True,
            unique_fields=["team", "fingerprint_digest"],
            update_fields=["noise", "name", "description", "definition", "merge_key", "draft_model"],
        )
        rows.filter(fingerprint_digest__in=refused).update(
            noise=True, name="", description="", definition="", merge_key=""
        )
        rows.filter(proposal__isnull=False).update(proposal=None)
        # The first measure of a proposal ranks highest of its measures, so its row holds the proposal.
        leads = {proposal.fingerprint_digests[0]: proposal for proposal in proposals}
        changed = list(rows.filter(fingerprint_digest__in=list(tables)))
        for row in changed:
            digest = row.fingerprint_digest
            if lead := leads.get(digest):
                row.proposal = _PROPOSAL_ADAPTER.dump_python(lead, mode="json")
            # A reused draft came from an earlier example query, so the row keeps the tables of every query it saw. When
            # one of those queries did not parse, the tables that informed the draft stay unknown.
            known = tables[digest]
            row.sample_tables = (
                None if known is None or row.sample_tables is None else sorted(set(known) | set(row.sample_tables))
            )
            row.sample_insights = insights.get(digest)
        rows.bulk_update(changed, ["proposal", "sample_tables", "sample_insights"])
        rows.filter(fingerprint_digest__in=list(renewed)).update(renewed_at=renewed_at)


def _tables_of(sql: str) -> list[str] | None:
    # The cached reader keeps each query text as its key, so a write that holds raw SQL skips the cache.
    named = tables_named.__wrapped__(sql)
    return None if named is None else sorted(named)


def _sample_insights(team_id: int, samples: Mapping[str, StoredSample]) -> dict[str, list[str] | None]:
    """The short ids of the insights that ran each sample, or None for a sample that another surface ran too.

    An insight id with no short id, such as a deleted insight, drops out, so a reader can open none of them.
    """
    insight_ids = {insight_id for sample in samples.values() for insight_id in sample.insight_ids or ()}
    short_ids = {
        insight.id: insight.short_id
        for insight in insights_including_soft_deleted_for_team(team_id=team_id, insight_ids=insight_ids)
    }
    return {
        digest: None
        if sample.insight_ids is None
        else sorted(short_ids[insight_id] for insight_id in sample.insight_ids if insight_id in short_ids)
        for digest, sample in samples.items()
    }


def suggested_metrics(team_id: int) -> list[ListedSuggestion]:
    """The team's suggestions from the latest run, in list order, before any filter for the reader's access."""
    return _listed(team_id)[0]


def _listed(team_id: int) -> tuple[list[ListedSuggestion], dict[str, MeasureSample]]:
    """The listed suggestions, and what a read checks of their measures.

    One statement reads both, so they come from the same run. Two reads could take the proposals of one run and the
    access data of the next one.
    """
    rows = MetricSuggestion.objects.for_team(team_id)
    # The expiry runs once a day, so a read leaves out an expired row that the expiry has not deleted yet.
    leads = rows.filter(proposal__isnull=False, renewed_at__gte=timezone.now() - SUGGESTION_LIFETIME)
    listed_digests = leads.annotate(
        listed_digest=Func(
            KeyTransform("fingerprint_digests", "proposal"),
            function="jsonb_array_elements_text",
            output_field=TextField(),
        )
    ).values("listed_digest")
    suggestions: list[ListedSuggestion] = []
    measures: dict[str, MeasureSample] = {}
    for row_id, digest, payload, tables, insights, definition, is_lead in (
        rows.annotate(is_lead=Exists(leads.filter(pk=OuterRef("pk"))))
        .filter(Q(is_lead=True) | Q(fingerprint_digest__in=listed_digests))
        .values_list(
            "id", "fingerprint_digest", "proposal", "sample_tables", "sample_insights", "definition", "is_lead"
        )
    ):
        if is_lead:
            suggestions.append(ListedSuggestion(id=row_id, proposal=_PROPOSAL_ADAPTER.validate_python(payload)))
        measures[digest] = MeasureSample(
            sample_tables=None if tables is None else tuple(tables),
            sample_insights=None if insights is None else tuple(insights),
            draft_definition=definition,
        )
    return sorted(suggestions, key=lambda suggestion: proposal_rank(suggestion.proposal)), measures


def proposed_metrics_enabled(user: User, team: Team) -> bool:
    """The UI gate: whether this person sees the list. The compute gate decides which projects get a run."""
    return bool(
        posthoganalytics.feature_enabled(
            PROPOSED_METRICS_UI_FLAG_KEY,
            str(user.distinct_id),
            groups={"organization": str(team.organization_id), "project": str(team.uuid)},
            send_feature_flag_events=False,
        )
    )


def _measure_readable(measure: MeasureSample, denied_tables: frozenset[str], viewable_insights: frozenset[str]) -> bool:
    # A query that only private insights ran is their logic, so the reader must be able to open one of them.
    if measure.sample_insights is not None and not viewable_insights.intersection(measure.sample_insights):
        return False
    if not denied_tables:
        return True
    if measure.sample_tables is None or references_denied_table(list(measure.sample_tables), set(denied_tables)):
        return False
    return not measure.draft_definition or not sql_reads_denied_table(measure.draft_definition, denied_tables)


def _proposal_readable(
    proposal: ProposedMetric,
    measures: Mapping[str, MeasureSample],
    denied_tables: frozenset[str],
    viewable_insights: frozenset[str],
) -> bool:
    """A drafted definition need not name the tables its measures read, so a hidden measure hides its proposal.

    The check fails closed: a proposal shows only when it lists measures, each measure is stored, and the reader may
    see each of them.
    """
    digests = proposal.fingerprint_digests
    return (
        bool(digests)
        and all(
            digest in measures and _measure_readable(measures[digest], denied_tables, viewable_insights)
            for digest in digests
        )
        and (not proposal.definition or not sql_reads_denied_table(proposal.definition, denied_tables))
    )


def _viewable_insights(measures: Iterable[MeasureSample], reader: UsageReader) -> frozenset[str]:
    short_ids = {short_id for measure in measures for short_id in measure.sample_insights or ()}
    if not short_ids or not reader.insights_in_scope or reader.team is None or reader.user is None:
        return frozenset()
    return frozenset(viewable_insight_definitions(team=reader.team, user=reader.user, short_ids=short_ids))


def metric_suggestions_for_reader(team_id: int, reader: Callable[[], UsageReader]) -> list[ListedSuggestion]:
    """The team's suggestions without the proposals and the charts that the reader may not see.

    ``reader`` builds the reader's access, which needs the team's HogQL database, so a team with no suggestions skips it.
    """
    suggestions, measures = _listed(team_id)
    if not suggestions:
        return []
    access = reader()
    viewable_insights = _viewable_insights(measures.values(), access)
    kept = [
        suggestion
        for suggestion in suggestions
        if _proposal_readable(suggestion.proposal, measures, access.denied_tables, viewable_insights)
    ]
    charts = shown_charts(
        [ShownCharts(charts=item.proposal.charts, other_charts=item.proposal.other_charts) for item in kept], access
    )
    return [
        dataclasses.replace(
            item,
            proposal=dataclasses.replace(item.proposal, charts=shown.charts, other_charts=shown.other_charts),
        )
        for item, shown in zip(kept, charts, strict=True)
    ]


def delete_expired_suggestions(renewed_before: datetime) -> int:
    """Delete each row of every team that no run renewed since ``renewed_before``. Returns the number of rows deleted.

    A team that left the compute list or withdrew consent gets no more runs, so this delete is the end of its rows.
    """
    # The cleanup crosses teams on purpose, because a team with no more runs has no step of its own to delete its rows.
    expired = MetricSuggestion.objects.unscoped().filter(renewed_at__lt=renewed_before)
    deleted = 0
    for _batch in range(_EXPIRY_MAX_BATCHES):
        ids = list(expired.values_list("id", flat=True)[:_EXPIRY_BATCH])
        if not ids:
            break
        # The filter runs again in the delete, so a row that a run renewed after the read stays.
        deleted += expired.filter(id__in=ids).delete()[0]
    return deleted


def _fold_query_log_agents(
    folder: MeasureFolder, team: Team, window: UsageWindow, team_ids: tuple[int, ...]
) -> list[UncoveredGroup]:
    for run in fetch_agent_runs(
        team=team,
        window_start=window.start,
        window_end=window.end,
        excluded_client_names=scout_client_names(),
        team_ids=team_ids,
    ):
        folder.add_agent(run.query, runs=run.runs)
    return folder.groups(CatalogIndex.for_team(team))


def _redacted(group: UncoveredGroup) -> UncoveredGroup | None:
    """The group without known credentials, or None when the redaction also removes a table from the query.

    A read of the list checks the stored query against the reader's table access, so the stored query must name every
    table that the original query names.
    """
    sample_sql = redact_credentials(group.sample_sql)
    # The cached reader keeps each query text as its key, and the original text can hold the credential.
    if sample_sql != group.sample_sql and tables_named.__wrapped__(sample_sql) != tables_named.__wrapped__(
        group.sample_sql
    ):
        return None
    return dataclasses.replace(group, sample_sql=sample_sql, measure=redact_credentials(group.measure))


def _without_credentials(drafts: Mapping[str, ProposalDraft | None]) -> dict[str, ProposalDraft | None]:
    """A draft that holds a credential or the marker of one becomes noise, because no metric can use it."""
    return {
        digest: None
        if draft
        and any(holds_credential(text) for text in (draft.name, draft.description, draft.definition, draft.merge_key))
        else draft
        for digest, draft in drafts.items()
    }


def checked_drafts(
    drafts: Mapping[str, ProposalDraft | None], checks: Mapping[str, DefinitionCheck]
) -> dict[str, ProposalDraft | None]:
    """The new drafts to store after their definition checks.

    A draft that passed, or ran out of time or memory, is stored as it is. A draft whose definition failed, or that has
    no definition because its SQL did not parse, is stored as noise. A later run then reuses that verdict and spends no
    model call on the measure until the draft model changes. A draft whose check was inconclusive is left out, so a
    later run drafts its measure again. A draft with no check, such as a noise verdict, stays as it is.
    """
    kept: dict[str, ProposalDraft | None] = {}
    for digest, draft in drafts.items():
        check = checks.get(digest)
        if draft is not None and not draft.definition:
            kept[digest] = None
        elif check is None or check.outcome in (CheckOutcome.PASSED, CheckOutcome.SLOW):
            kept[digest] = draft
        elif check.outcome == CheckOutcome.FAILED:
            kept[digest] = None
    return kept


def _log_checks(team_id: int, checks: Iterable[DefinitionCheck], *, unparsed: int) -> None:
    if unparsed:
        logger.info("data_catalog_proposed_metrics_definitions_unparsed", team_id=team_id, count=unparsed)
    for check in checks:
        if check.outcome == CheckOutcome.FAILED:
            logger.info("data_catalog_proposed_metrics_definition_failed", team_id=team_id, error_type=check.error_type)
        elif check.outcome == CheckOutcome.INCONCLUSIVE:
            logger.warning(
                "data_catalog_proposed_metrics_definition_unchecked", team_id=team_id, error_type=check.error_type
            )


def _readable(drafts: Mapping[str, ProposalDraft | None]) -> dict[str, ProposalDraft | None]:
    """The new metric form shows the definition, so a draft is stored with one clause per line."""
    return {
        digest: dataclasses.replace(draft, definition=readable_sql(draft.definition))
        if draft and draft.definition
        else draft
        for digest, draft in drafts.items()
    }


async def _suggest_metrics_for_team(
    *, team_id: int, window: UsageWindow, heartbeat: Callable[[], None], still_holds: Callable[[], bool]
) -> SuggestionRun:
    """Fold the window's human and agent SQL into measures, draft the top uncovered measures that have no
    stored draft, find where people use each proposal, and store the team's list."""
    # The setting can change after the list was read, so the check comes before any query or model call.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped", team_id=team_id)
        return SuggestionRun(skipped=True)
    team = await database_sync_to_async(Team.objects.get, thread_sensitive=False)(id=team_id)
    team_ids = await database_sync_to_async(environment_team_ids, thread_sensitive=False)(team)
    folder = await fold_human_shapes(team=team, window=window, heartbeat=heartbeat, team_ids=team_ids)
    groups = await database_sync_to_async(_fold_query_log_agents, thread_sensitive=False)(
        folder, team, window, team_ids
    )
    heartbeat()

    candidates = [redacted for group in draft_candidates(groups) if (redacted := _redacted(group))]
    stored = await database_sync_to_async(stored_drafts, thread_sensitive=False)(
        team_id, [group.fingerprint_digest for group in candidates]
    )
    # The fold can take long. A team whose organization withdrew consent in that time gets no model call and no write.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped_before_drafts", team_id=team_id)
        return SuggestionRun(skipped=True)

    async def may_continue() -> bool:
        # The full gate reads the compute list over the network, so each model call checks only the consent. The
        # checks before the drafts and before the write read the list too.
        return await database_sync_to_async(team_consents, thread_sensitive=False)(team_id)

    async with build_async_anthropic_client(
        ai_product="data_catalog_proposed_metrics_drafts",
        trace_id=f"data-catalog-proposed-metrics-{team_id}-{window.end.isoformat()}",
        properties={"team_id": str(team_id)},
        distinct_id=team_distinct_id(team_id),
        # The prompts hold the team's SQL, so the generation that the gateway captures leaves them out.
        privacy_mode=True,
    ) as client:
        drafted = await draft_and_merge(
            client,
            candidates=candidates,
            stored=stored,
            heartbeat=heartbeat,
            may_continue=may_continue,
            extra_rule=_CREDENTIAL_RULE,
            rejects_reply=holds_credential,
        )
    # A round stops when consent goes away. It can also hold no draft, so this check runs first, and the team is
    # skipped instead of raising DraftsUnavailable.
    if drafted.stopped:
        logger.info("data_catalog_proposed_metrics_team_skipped_during_drafts", team_id=team_id)
        return SuggestionRun(skipped=True)

    # The stored drafts pass the check too, so a format added after a row was drafted applies to that row.
    checked = _without_credentials(drafted.drafts)
    new_drafts = await asyncio.to_thread(
        _readable, {digest: draft for digest, draft in checked.items() if digest not in stored}
    )
    heartbeat()
    # The checks read the team's warehouse without its access controls. Consent can go away during the last model call.
    if not await may_continue():
        logger.info("data_catalog_proposed_metrics_team_skipped_before_checks", team_id=team_id)
        return SuggestionRun(skipped=True)
    # The check runs on the stored text. A stored draft passed its check when a run stored it.
    definitions = {digest: draft.definition for digest, draft in new_drafts.items() if draft and draft.definition}
    checks = await check_definitions(team=team, definitions=definitions, heartbeat=heartbeat, may_continue=may_continue)
    if len(checks) < len(definitions):
        logger.info("data_catalog_proposed_metrics_team_skipped_during_checks", team_id=team_id)
        return SuggestionRun(skipped=True)
    unparsed = sum(draft is not None and not draft.definition for draft in new_drafts.values())
    _log_checks(team_id, checks.values(), unparsed=unparsed)
    kept = checked_drafts(new_drafts, checks)
    unchecked = len(new_drafts) - len(kept)
    drafts = {**{digest: draft for digest, draft in checked.items() if digest in stored}, **kept}
    # A noise verdict is a draft result too, so only a run with no result at all keeps the stored list.
    if (drafted.failed or unchecked) and not drafts:
        raise DraftsUnavailable(
            f"{drafted.failed} draft calls failed and {unchecked} definition checks were inconclusive, "
            "and no measure has a stored draft."
        )
    proposals = await database_sync_to_async(proposed_metrics_for, thread_sensitive=False)(
        team=team,
        window=window,
        uncovered=apply_drafts(candidates, drafts, drafted.merges),
        folder=folder,
        team_ids=team_ids,
    )
    heartbeat()
    # Consent can go away after the last model call. The run then stores none of the model's output.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped_before_write", team_id=team_id)
        return SuggestionRun(skipped=True)
    # A retry can take the project over while this attempt still runs, and then the retry's list must stay.
    if not await asyncio.to_thread(still_holds):
        logger.info("data_catalog_proposed_metrics_team_lost_reservation", team_id=team_id)
        return SuggestionRun(skipped=True)
    samples = {
        group.fingerprint_digest: StoredSample(
            sql=group.sample_sql, insight_ids=folder.sample_insights(group.fingerprint_digest)
        )
        for group in candidates
    }
    await database_sync_to_async(store_suggestions, thread_sensitive=False)(
        team_id,
        # A stored draft that the credential check now refuses becomes noise.
        drafts,
        proposals,
        samples,
        renewed=[group.fingerprint_digest for group in candidates],
        reused=stored.keys(),
    )
    failed_checks = sum(check.outcome == CheckOutcome.FAILED for check in checks.values())
    return SuggestionRun(
        skipped=False,
        drafted=len(new_drafts),
        proposals=len(proposals),
        draft_failures=drafted.failed,
        definition_failures=failed_checks + unparsed,
        definitions_unchecked=unchecked,
        definitions_slow=sum(check.outcome == CheckOutcome.SLOW for check in checks.values()),
    )


def _manual_run_cooldown_key(canonical_team_id: int) -> str:
    return f"data-catalog-proposed-metrics-manual-run:{canonical_team_id}"


def _run_reservation_key(canonical_team_id: int) -> str:
    return f"data-catalog-proposed-metrics-run:{canonical_team_id}"


def _reserve_run(canonical_team_id: int, holder: RunHolder) -> bool:
    return bool(
        get_client().eval(
            _RESERVE_RUN_SCRIPT,
            1,
            _run_reservation_key(canonical_team_id),
            holder.value,
            int(TEAM_RUN_TIMEOUT.total_seconds()),
            holder.step,
            holder.attempt,
        )
    )


def _release_cooldown(canonical_team_id: int) -> None:
    try:
        get_client().delete(_manual_run_cooldown_key(canonical_team_id))
    except Exception:
        # The cooldown expires on its own, so a failed release only delays the next refresh.
        logger.warning(
            "data_catalog_proposed_metrics_cooldown_release_failed", team_id=canonical_team_id, exc_info=True
        )


def _holds_run(canonical_team_id: int, holder: RunHolder) -> bool:
    current = get_client().get(_run_reservation_key(canonical_team_id))
    return current is not None and (current.decode() if isinstance(current, bytes) else current) == holder.value


def _release_run(canonical_team_id: int, holder: RunHolder) -> None:
    try:
        get_client().eval(_RELEASE_RUN_SCRIPT, 1, _run_reservation_key(canonical_team_id), holder.value)
    except Exception:
        # The reservation expires on its own, so a failed release only delays the next run of the project.
        logger.warning("data_catalog_proposed_metrics_release_failed", team_id=canonical_team_id, exc_info=True)


async def suggest_metrics_for_team(
    *, team_id: int, window: UsageWindow, heartbeat: Callable[[], None], holder: RunHolder, manual: bool
) -> SuggestionRun:
    """Run the team's step while it holds the project's run reservation. Skip the team when another run holds it.

    The weekly run and a manual run both pass here, and two runs for one project would repeat the same model calls.
    ``holder`` names the attempt. A later attempt of the same step takes the reservation over from an earlier one, and
    the earlier attempt then writes nothing.
    """
    canonical_team_id = await database_sync_to_async(resolve_effective_team_id, thread_sensitive=False)(team_id)
    if not await asyncio.to_thread(_reserve_run, canonical_team_id, holder):
        logger.info("data_catalog_proposed_metrics_team_reserved", team_id=team_id)
        if manual:
            await asyncio.to_thread(_release_cooldown, canonical_team_id)
        return SuggestionRun(skipped=True)
    try:
        return await _suggest_metrics_for_team(
            team_id=team_id,
            window=window,
            heartbeat=heartbeat,
            still_holds=lambda: _holds_run(canonical_team_id, holder),
        )
    finally:
        await asyncio.to_thread(_release_run, canonical_team_id, holder)


def start_proposed_metrics_run(team_id: int, user_id: int) -> None:
    """Start one run for the project of ``team_id``, outside the weekly schedule.

    Raises ProjectNotEligible before it starts anything. The run checks the gate again, so a manual start cannot
    reach a project that the weekly run would skip.
    """
    # The temporal package imports this module through its activities, so a module-level import is a cycle.
    from ..temporal.proposed_metrics.types import ProposedMetricsInput  # noqa: PLC0415
    from ..temporal.proposed_metrics.workflows import (  # noqa: PLC0415
        PROPOSED_METRICS_EXECUTION_TIMEOUT,
        PROPOSED_METRICS_WORKFLOW_NAME,
    )

    canonical_team_id = resolve_effective_team_id(team_id)
    cooldown_key = _manual_run_cooldown_key(canonical_team_id)
    # The eligibility check reads the compute list over the network, so a start that the cooldown refuses stops first.
    if get_client().exists(cooldown_key):
        raise ProposedMetricsCooldown()
    # The weekly run has its own workflow id, so the workflow id check misses it. A start while it holds the project
    # would run nothing and still use the cooldown.
    if get_client().exists(_run_reservation_key(canonical_team_id)):
        raise ProposedMetricsRunInFlight()
    if not project_is_eligible(canonical_team_id):
        raise ProjectNotEligible()
    # One id per project, so a second start while a manual run is in flight fails instead of drafting twice.
    workflow_id = f"{PROPOSED_METRICS_WORKFLOW_NAME}-team-{canonical_team_id}"
    if not get_client().set(cooldown_key, user_id, nx=True, ex=int(MANUAL_RUN_COOLDOWN.total_seconds())):
        raise ProposedMetricsCooldown()
    try:
        asyncio.run(
            sync_connect().start_workflow(
                PROPOSED_METRICS_WORKFLOW_NAME,
                ProposedMetricsInput(team_ids=[canonical_team_id]),
                id=workflow_id,
                task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
                retry_policy=RetryPolicy(maximum_attempts=1),
                execution_timeout=PROPOSED_METRICS_EXECUTION_TIMEOUT,
            )
        )
    except Exception as error:
        # A start that failed spent no compute, so it does not hold back the next start.
        _release_cooldown(canonical_team_id)
        if isinstance(error, WorkflowAlreadyStartedError):
            raise ProposedMetricsRunInFlight() from error
        raise
    logger.info(
        "data_catalog_proposed_metrics_manual_run_started",
        team_id=canonical_team_id,
        user_id=user_id,
        workflow_id=workflow_id,
    )
