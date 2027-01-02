"""Repository selection for Signals reports.

The shared selector returns a target from the project's eligible repositories. When the initial
lookup cannot choose one, the report workflow uses GitHub readiness to decide whether to pause
or continue research. Eligible implementation runs can select a target from the finished report.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models.integration_repository_cache import IntegrationRepositoryCacheEntry
from posthog.sync import database_sync_to_async

from products.signals.backend.agent_runtime import STEP_REPO_SELECTION, resolve_agent_runtime
from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.models import SignalReport, SignalReportArtefact
from products.signals.backend.recurrence import recurrence_rejects_repository
from products.signals.backend.repo_corrections import wrong_repo_corrections_block
from products.signals.backend.report_generation.source_repository import source_repository_from_signals
from products.signals.backend.report_monitoring_provenance import (
    MonitoringRepositorySources,
    monitoring_repository_allowed,
    monitoring_repository_sources,
)
from products.signals.backend.source_issues import source_issues_by_report
from products.signals.backend.task_profiles import REPO_SELECTION, REPO_SELECTION_WITHOUT_REPORT
from products.tasks.backend.facade.agents import SandboxRunFailed
from products.tasks.backend.facade.profiles import SourceKind, TaskSource
from products.tasks.backend.facade.repo_selection import (
    REPO_SELECTION_DUMMY_REPOSITORY,
    RepoSelectionRejectedError,
    RepoSelectionResult,
    RepoSelectionUnavailableError,
    filter_repository_candidates_for_sources,
    list_team_connected_repositories,
    resolve_team_github_integration,
    select_repository,
)
from products.tasks.backend.facade.repo_selection_types import RepositoryDiscoveryScope

if TYPE_CHECKING:
    # Deferred (see _select below): importing temporal.types runs the signals temporal package
    # __init__ (agentic -> back into report_generation), a circular import. SignalData is
    # annotation-only here (module uses `from __future__ import annotations`).
    from products.signals.backend.temporal.types import SignalData
    from products.tasks.backend.facade.agents import OutputFn

logger = logging.getLogger(__name__)

__all__ = [
    "REPO_SELECTION_DUMMY_REPOSITORY",
    "RepoSelectionRejectedError",
    "RepoSelectionResult",
    "capture_saved_repository_unreachable",
    "persisted_repo_selection",
    "repo_selection_set_by_person",
    "resolve_team_github_integration",
    "saved_repository_connected",
    "select_repository_for_report",
    "select_repository_for_team",
]


def with_server_selection_fields(content: RepoSelectionResult) -> RepoSelectionResult:
    """Drop any GitHub blocker from a client write: only the research pipeline sets it."""
    return content.model_copy(update={"blocked_reason": None, "discovery_scope": None})


def persisted_repo_selection(report_id: str) -> RepoSelectionResult | None:
    """The report's latest ``repo_selection`` artefact, or ``None`` if it has none yet.

    A result with ``repository=None`` is a deliberate no-repo decision (nothing to fix in code),
    not "unresolved" — callers must not treat the two the same.
    """
    artefact = (
        SignalReportArtefact.objects.filter(report_id=report_id, type=SignalReportArtefact.ArtefactType.REPO_SELECTION)
        .order_by("-created_at")
        .first()
    )
    if artefact is None:
        return None
    return RepoSelectionResult.model_validate_json(artefact.content)


def repo_selection_set_by_person(team_id: int, report_id: str) -> bool:
    """Whether a person wrote the report's latest ``repo_selection``, so no agent stage may replace it."""
    return (
        SignalReportArtefact.latest_person_content(team_id=team_id, report_id=report_id, model=RepoSelectionResult)
        is not None
    )


def saved_repository_connected(team_id: int, repository: str) -> bool:
    """Whether the team's GitHub installation still reaches a repository a report saved earlier.

    A team that removes an installation and connects another keeps the old repository on every
    saved report, and a scout can save one the installation never reached. Both fail at clone.
    The cached list is read as is, so an installation whose cache was never synced reads as
    unknown, not as unreachable.
    """
    connected = list_team_connected_repositories(team_id)
    return not connected or repository.lower() in connected


def capture_saved_repository_unreachable(
    *, team_id: int, repository: str, path: str, report_id: str | None = None
) -> None:
    """Record that a saved or scout-supplied repository is unreachable by the team's GitHub connection."""
    try:
        import posthoganalytics  # noqa: PLC0415

        from posthog.event_usage import groups  # noqa: PLC0415
        from posthog.models import Team  # noqa: PLC0415

        team = Team.objects.only("id", "uuid", "organization_id").get(id=team_id)
        properties: dict[str, object] = {
            "team_id": team_id,
            "repository": repository,
            "path": path,
        }
        if report_id is not None:
            properties["report_id"] = report_id
        posthoganalytics.capture(
            distinct_id=str(team.uuid),
            event="signal_report_saved_repository_unreachable",
            properties=properties,
            groups=groups(team=team),
        )
    except Exception as e:
        logger.warning(
            "signal_report_saved_repository_unreachable capture failed for report %s: %s",
            report_id,
            e,
        )


def repository_discovery_scope(
    team_id: int, report_id: str, signals: list[SignalData], checkout: str | None = None
) -> RepositoryDiscoveryScope:
    sources = {repo for signal in signals if (repo := source_repository_from_signals([signal]))}
    if checkout:
        sources.add(checkout.lower())
    sources.update(
        issue.repository
        for issue in source_issues_by_report(team_id=team_id, report_ids=[report_id]).get(report_id, [])
    )
    monitoring = monitoring_repository_sources(team_id, signals)
    if monitoring:
        sources.update(monitoring.repositories)
    previous = persisted_repo_selection(report_id)
    provisional = checkout.lower() if checkout else None
    if previous and previous.repository == checkout and previous.discovery_scope:
        provisional = previous.discovery_scope.provisional_repository
        if provisional:
            sources.add(provisional)
    return RepositoryDiscoveryScope(
        source_repositories=sorted(sources),
        provisional_repository=provisional,
        require_private_destination=bool(monitoring and monitoring.require_private_destination)
        or bool(previous and previous.discovery_scope and previous.discovery_scope.require_private_destination),
    )


@frozen
class DiscoveryTargets:
    scope: RepositoryDiscoveryScope
    candidates: list[str]


def discovery_targets(team_id: int, scope: RepositoryDiscoveryScope) -> DiscoveryTargets:
    connected = list_team_connected_repositories(team_id)
    if not scope.require_private_destination:
        sources = set(connected).union(scope.source_repositories)
        public = filter_repository_candidates_for_sources(
            team_id, sorted(sources), (), team_only=True, public_only=True
        )
        # MCP can read cached READMEs and file trees from every integration in the environment, including personal ones.
        if (
            sources.difference(public)
            or IntegrationRepositoryCacheEntry.objects.filter(team_id=team_id).exclude(full_name__in=public).exists()
        ):
            scope = scope.model_copy(update={"require_private_destination": True})
    eligible = filter_repository_candidates_for_sources(
        team_id,
        connected,
        scope.source_repositories,
        scope.require_private_destination,
        team_only=True,
    )
    # GitHub caps a scoped installation token at 500 names. Keep the report's own sources in the grant first.
    sources = set(scope.source_repositories)
    return DiscoveryTargets(scope=scope, candidates=sorted(eligible, key=lambda repo: repo not in sources)[:500])


def discovery_candidates(team_id: int, scope: RepositoryDiscoveryScope) -> list[str]:
    return discovery_targets(team_id, scope).candidates


def implementation_context_repository(team_id: int, report_id: str, repository: str) -> str | None:
    selection = SignalReportArtefact.latest_content(team_id=team_id, report_id=report_id, model=RepoSelectionResult)
    if selection is None or selection.repository != repository or selection.discovery_scope is None:
        return None
    scope = selection.discovery_scope
    provisional = scope.provisional_repository
    if not provisional or provisional == repository:
        return None
    candidates = discovery_candidates(team_id, scope)
    if (
        repository in candidates
        and provisional in candidates
        and monitoring_repository_allowed(team_id, report_id, repository)
    ):
        return provisional
    return None


async def select_repository_for_team(
    team_id: int,
    user_id: int,
    request_section: str,
    *,
    step_name: str = "repo_selection",
    signal_report_id: str | None = None,
    spend_signal_id: str | None = None,
    sandbox_environment_id: str | None = None,
    verbose: bool = False,
    output_fn: OutputFn = None,
    on_research_session: Callable[[str, str], None] | None = None,
    source_repository: str | None = None,
    source_repositories: Collection[str] = (),
    require_private_destination: bool = False,
    candidates: list[str] | None = None,
) -> RepoSelectionResult:
    """Select the most relevant repository for a free-form request against the team's repos.

    ``request_section`` is the caller-rendered string describing the request (e.g. rendered
    signals or a custom agent's initial prompt). Rejection, unavailability, invalid output,
    and failed sandbox runs return ``RepoSelectionResult(repository=None, ...)`` with the reason.

    ``source_repository`` is a repository the request names itself (see
    :mod:`~products.signals.backend.report_generation.source_repository`). The shared selector
    makes it the agent's default when the team can reach it; the agent can still select another.
    """
    agent_runtime = await database_sync_to_async(resolve_agent_runtime, thread_sensitive=False)(
        team_id, STEP_REPO_SELECTION
    )
    # Resolved at the single repo-selection chokepoint so every signals selection (report pipeline,
    # custom agents, scout emit) sees the project's past wrong-repo corrections, rather than per
    # caller. Best-effort inside (None on failure or no corrections).
    past_corrections = await database_sync_to_async(wrong_repo_corrections_block, thread_sensitive=False)(team_id)
    github = None
    if candidates is not None:
        github = await database_sync_to_async(resolve_team_github_integration, thread_sensitive=False)(
            team_id, team_only=True
        )
        if github is None:
            return RepoSelectionResult(repository=None, reason="The project no longer has a GitHub installation.")
    try:
        return await select_repository(
            team_id=team_id,
            user_id=user_id,
            github=github,
            candidate_repos=candidates,
            scope_reads_to_candidates=candidates is not None,
            context=request_section,
            profile=REPO_SELECTION if signal_report_id else REPO_SELECTION_WITHOUT_REPORT,
            source=TaskSource(kind=SourceKind.SIGNAL_REPORT, id=signal_report_id) if signal_report_id else None,
            # Report generation runs in the background, so its repository cache refresh yields first.
            priority=Priority.BATCH,
            step_name=step_name,
            spend_signal_id=spend_signal_id,
            sandbox_environment_id=sandbox_environment_id,
            verbose=verbose,
            output_fn=output_fn,
            on_research_session=on_research_session,
            model=agent_runtime.model,
            runtime_adapter=agent_runtime.runtime_adapter,
            reasoning_effort=agent_runtime.reasoning_effort,
            service_tier=agent_runtime.service_tier,
            past_corrections=past_corrections,
            source_repository=source_repository,
            source_repositories=source_repositories,
            require_private_destination=require_private_destination,
        )
    except RepoSelectionRejectedError as exc:
        # Preserve legacy behavior: surface validation reject as null with reason so callers'
        # existing `repository is None` branch handles it.
        logger.warning(
            "repo selection: agent returned unknown repository %s, treating as no match",
            exc.returned_repository,
        )
        return RepoSelectionResult(
            repository=None,
            reason=(
                f"Agent selected '{exc.returned_repository}' which is not in the candidate list. "
                f"Original reason: '{exc.reason}'"
            ),
        )
    except RepoSelectionUnavailableError as exc:
        # No picker fallback — collapse operational failure into a null result.
        logger.warning("repo selection unavailable: %s", exc.reason)
        return RepoSelectionResult(repository=None, reason=exc.reason)
    except (ValueError, SandboxRunFailed) as exc:
        if candidates is not None and isinstance(exc, SandboxRunFailed) and exc.transient:
            raise
        logger.exception("repo selection agent failed", extra={"team_id": team_id, "report_id": signal_report_id})
        return RepoSelectionResult(
            repository=None,
            reason="Repository selection failed. Choose a repository to continue.",
            autostart_eligible=False,
        )


async def select_repository_for_report(
    team_id: int,
    user_id: int,
    signals: list[SignalData],
    *,
    signal_report_id: str | None = None,
    spend_signal_id: str | None = None,
    sandbox_environment_id: str | None = None,
    verbose: bool = False,
    output_fn: OutputFn = None,
    monitoring_sources: MonitoringRepositorySources | None = None,
    on_research_session: Callable[[str, str], None] | None = None,
) -> RepoSelectionResult:
    """Select the most relevant repository for a set of signals.

    Signals that name their own repository make it the default, so a report built from a GitHub
    issue targets the repository the issue was filed against unless the agent finds the code
    elsewhere.
    """
    from products.signals.backend.temporal.types import render_signals_to_text  # noqa: PLC0415

    if monitoring_sources is None:
        monitoring_sources = await database_sync_to_async(monitoring_repository_sources, thread_sensitive=False)(
            team_id, signals
        )
    request_section = render_signals_to_text(signals)
    return await select_repository_for_team(
        team_id,
        user_id,
        request_section,
        step_name="repo_selection",
        signal_report_id=signal_report_id,
        spend_signal_id=spend_signal_id,
        sandbox_environment_id=sandbox_environment_id,
        verbose=verbose,
        output_fn=output_fn,
        on_research_session=on_research_session,
        source_repository=source_repository_from_signals(signals),
        source_repositories=monitoring_sources.repositories if monitoring_sources else (),
        require_private_destination=monitoring_sources.require_private_destination if monitoring_sources else False,
    )


def _store_implementation_selection(snapshot: SignalReport, expected_id: UUID, selection: RepoSelectionResult) -> bool:
    team_id, report_id = snapshot.team_id, str(snapshot.id)
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().get(team_id=team_id, id=report_id)
        latest_id = (
            SignalReportArtefact.objects.filter(team_id=team_id, report_id=report_id, type="repo_selection")
            .order_by("-created_at", "-id")
            .values_list("id", flat=True)
            .first()
        )
        if (
            latest_id != expected_id
            or report.status != SignalReport.Status.READY
            or report.run_count != snapshot.run_count
            or report.content_revision_count != snapshot.content_revision_count
            or report.title != snapshot.title
            or report.summary != snapshot.summary
        ):
            return False
        attribution = (
            ArtefactAttribution.from_task(selection.task_id) if selection.task_id else ArtefactAttribution.system()
        )
        SignalReportArtefact.append_status(
            team_id=team_id, report_id=report_id, content=selection, attribution=attribution, reevaluate_autostart=False
        )
        return True


async def choose_implementation_repository(report: SignalReport, user_id: int, scope: RepositoryDiscoveryScope) -> bool:
    current = (
        await SignalReportArtefact.objects.filter(team_id=report.team_id, report_id=report.id, type="repo_selection")
        .order_by("-created_at", "-id")
        .afirst()
    )
    if current is None:
        return False
    expected = RepoSelectionResult.model_validate_json(current.content)
    if current.created_by_id is not None or expected.discovery_scope != scope:
        return False
    targets = await database_sync_to_async(discovery_targets, thread_sensitive=False)(report.team_id, scope)
    candidates = targets.candidates
    if not candidates:
        return False
    chosen = await select_repository_for_team(
        report.team_id,
        user_id,
        f"Choose the implementation repository for this researched finding.\n"
        f"Provisional target: {expected.repository or 'none'}. Keep it if the evidence supports it. "
        f"Choose another eligible repository if it owns the change, and explain the evidence.\n\n"
        f"{report.title}\n\n{report.summary}",
        signal_report_id=str(report.id),
        spend_signal_id=str(report.triggering_signal_id) if report.triggering_signal_id else None,
        candidates=candidates,
        source_repositories=targets.scope.source_repositories,
        require_private_destination=targets.scope.require_private_destination,
    )
    current_targets = await database_sync_to_async(discovery_targets, thread_sensitive=False)(
        report.team_id, targets.scope
    )
    if (
        chosen.repository is None
        or chosen.repository not in candidates
        or chosen.repository not in current_targets.candidates
    ):
        return False
    if await database_sync_to_async(recurrence_rejects_repository, thread_sensitive=False)(
        team_id=report.team_id, report_id=str(report.id), repository=chosen.repository
    ):
        return False
    if not await database_sync_to_async(monitoring_repository_allowed, thread_sensitive=False)(
        report.team_id, str(report.id), chosen.repository
    ):
        return False
    chosen.discovery_scope = current_targets.scope
    chosen.autostart_eligible = expected.autostart_eligible
    return await database_sync_to_async(_store_implementation_selection, thread_sensitive=False)(
        report, current.id, chosen
    )
