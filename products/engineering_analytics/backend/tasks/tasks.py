import structlog
from celery import shared_task
from owners_yaml import TeamTestCensus

from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted
from posthog.models.integration.github import GitHubIntegration
from posthog.models.scoping import with_team_scope
from posthog.models.team import Team
from posthog.scoping_audit import skip_team_scope_audit

from products.engineering_analytics.backend.logic.census import collect_repo_census, emit_census_events
from products.engineering_analytics.backend.logic.enrollment import enrolled_sources
from products.engineering_analytics.backend.logic.sources import list_github_sources
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

logger = structlog.get_logger(__name__)


@shared_task(ignore_result=True)
# The fan-out reads every enrolled team on purpose. The model uses a plain manager, so there is
# no unscoped() to declare that with.
@skip_team_scope_audit
def emit_test_ownership_census() -> None:
    team_ids = enrolled_sources(ExternalDataSourceType.GITHUB).values_list("team_id", flat=True).distinct()
    for team_id in team_ids:
        emit_team_test_census.delay(team_id=team_id)


def _collect_census_for_repo(team_id: int, repository: str) -> list[TeamTestCensus] | None:
    """``None`` when no installation of the team can read ``repository``."""
    integration = GitHubIntegration.first_for_team_repository(
        team_id, repository, source="owners_census", priority=Priority.BATCH
    )
    if integration is None:
        return None
    token = integration.installation_access_token
    installation_id = integration.github_installation_id
    if not token or not installation_id:
        return None
    return collect_repo_census(repository, token, installation_id=installation_id)


@shared_task(ignore_result=True)
@with_team_scope()
def emit_team_test_census(team_id: int) -> None:
    team = Team.objects.get(id=team_id)
    seen_repos: set[str] = set()
    for source in list_github_sources(team=team, user_access_control=None):
        # The roster query cannot resolve an unsynced source's repository, so its events would be
        # unreadable. Two sources on one repository would fetch the tarball twice.
        if not source.repo or not source.synced or source.repo in seen_repos:
            continue
        seen_repos.add(source.repo)
        try:
            rows = _collect_census_for_repo(team.id, source.repo)
        except EgressBudgetExhausted:
            # The census is a daily snapshot, so the next run counts this repository again. Retrying
            # now would spend the installation budget that interactive callers need.
            logger.info("owners_census_deferred_budget_exhausted", team_id=team_id, repository=source.repo)
            continue
        if rows is None:
            logger.info("owners_census_skipped_no_integration", team_id=team_id, repository=source.repo)
            continue
        emit_census_events(team, source.repo, rows)
