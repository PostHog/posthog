"""The proposed metrics flow: fold the team's SQL into measures, draft the new ones, and store the suggestions.

The flow reads only the team's regional query log, for both human SQL and agent SQL, so it runs in
every region. It shares no step with the usage scan.
"""

import asyncio
import dataclasses
from collections.abc import Callable, Iterable, Mapping

from django.db import connection, transaction

import structlog
from pydantic import TypeAdapter

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import build_async_anthropic_client, team_distinct_id
from posthog.models import Team
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.sync import database_sync_to_async

from ..facade.contracts import ProposedMetric, UncoveredGroup
from ..models import MetricSuggestion
from .agent_query_log import fetch_agent_runs, scout_client_names
from .metric_fingerprint import CatalogIndex
from .proposed_metrics_gate import team_consents, team_may_compute
from .query_format import readable_sql
from .usage_proposed_metrics import environment_team_ids, proposal_rank
from .usage_snapshots import UsageWindow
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

_PROPOSAL_ADAPTER = TypeAdapter(ProposedMetric)


class DraftsUnavailable(Exception):
    """Every draft call of the run failed, and no candidate measure has a stored draft.

    The run stops before it writes, so the team keeps its stored list. A write would replace that list with an
    empty one, which reads the same as a team with nothing to propose.
    """


@frozen
class SuggestionRun:
    """What one team's run did. Counts only, because the rows stay in Postgres."""

    skipped: bool
    drafted: int = 0
    proposals: int = 0
    draft_failures: int = 0


def stored_drafts(team_id: int, digests: Iterable[str]) -> dict[str, ProposalDraft | None]:
    """The stored draft of each measure, or None for a measure the drafter called noise.

    A draft from another model is not reused, so a change of the draft model redrafts every measure once.
    """
    rows = MetricSuggestion.objects.for_team(team_id).filter(
        fingerprint_digest__in=list(digests), draft_model=DRAFT_MODEL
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
    team_id: int, drafted: Mapping[str, ProposalDraft | None], proposals: list[ProposedMetric]
) -> None:
    """Store the new drafts and replace the team's list with ``proposals`` in one transaction.

    A reader sees the whole old list or the whole new list. A row from an earlier run keeps its draft for reuse.
    """
    canonical_team_id = resolve_effective_team_id(team_id)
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
        )
        for digest, draft in drafted.items()
    ]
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
        rows.filter(proposal__isnull=False).update(proposal=None)
        # The first measure of a proposal ranks highest of its measures, so its row holds the proposal.
        leads = {proposal.fingerprint_digests[0]: proposal for proposal in proposals}
        lead_rows = list(rows.filter(fingerprint_digest__in=list(leads)))
        for row in lead_rows:
            row.proposal = _PROPOSAL_ADAPTER.dump_python(leads[row.fingerprint_digest], mode="json")
        rows.bulk_update(lead_rows, ["proposal"])


def suggested_metrics(team_id: int) -> list[ProposedMetric]:
    """The team's suggestions from the latest run, in list order, before any filter for the reader's access."""
    payloads = (
        MetricSuggestion.objects.for_team(team_id).filter(proposal__isnull=False).values_list("proposal", flat=True)
    )
    return sorted((_PROPOSAL_ADAPTER.validate_python(payload) for payload in payloads), key=proposal_rank)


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


def _readable(drafts: Mapping[str, ProposalDraft | None]) -> dict[str, ProposalDraft | None]:
    """The new metric form shows the definition, so a draft is stored with one clause per line."""
    return {
        digest: dataclasses.replace(draft, definition=readable_sql(draft.definition))
        if draft and draft.definition
        else draft
        for digest, draft in drafts.items()
    }


async def suggest_metrics_for_team(
    *, team_id: int, window: UsageWindow, heartbeat: Callable[[], None]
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

    candidates = draft_candidates(groups)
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
            client, candidates=candidates, stored=stored, heartbeat=heartbeat, may_continue=may_continue
        )
    # A round stops when consent goes away. It can also hold no draft, so this check runs first, and the team is
    # skipped instead of raising DraftsUnavailable.
    if drafted.stopped:
        logger.info("data_catalog_proposed_metrics_team_skipped_during_drafts", team_id=team_id)
        return SuggestionRun(skipped=True)
    # A noise verdict is a draft result too, so only a run with no result at all keeps the stored list.
    if drafted.failed and not drafted.drafts:
        raise DraftsUnavailable(f"All {drafted.failed} draft calls failed, and no measure has a stored draft.")

    new_drafts = await asyncio.to_thread(
        _readable, {digest: draft for digest, draft in drafted.drafts.items() if digest not in stored}
    )
    heartbeat()
    drafts = {**drafted.drafts, **new_drafts}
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
    await database_sync_to_async(store_suggestions, thread_sensitive=False)(team_id, new_drafts, proposals)
    return SuggestionRun(
        skipped=False, drafted=len(new_drafts), proposals=len(proposals), draft_failures=drafted.failed
    )
