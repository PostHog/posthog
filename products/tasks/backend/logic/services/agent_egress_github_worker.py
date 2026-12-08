import time
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction

import structlog
from pydantic import ValidationError

from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationReference
from posthog.models.github_integration_base import github_app_jwt_credentials
from posthog.models.team import DEPRECATED_ATTRS
from posthog.redis import get_client

from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadAccess,
    GitHubApiReadCredential,
    GitHubApiReadGrant,
    GitHubGrantUnavailable,
    github_api_read_access,
    github_integration_access,
)
from products.tasks.backend.models import AgentEgressRegistration, TaskRun

if TYPE_CHECKING:
    from posthog.models.integration import GitHubIntegration

    from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
        TaskProcessingContext,
    )

logger = structlog.get_logger(__name__)

_MINT_BACKOFF_LUA = """
local deadline = math.max(tonumber(redis.call('GET', KEYS[1]) or '0'), tonumber(ARGV[1]))
redis.call('SET', KEYS[1], deadline, 'PXAT', math.ceil(deadline * 1000))
"""


class AgentEgressGitHubPublisher:
    def __init__(self) -> None:
        self.grants = AgentEgressGitHubGrants(region=settings.AGENT_EGRESS_REGION)

    def _clear(self, registration: AgentEgressRegistration) -> None:
        with transaction.atomic():
            TaskRun.objects.select_for_update().get(id=registration.task_run_id, team_id=registration.team_id)
            version = (
                AgentEgressRegistration.objects.for_team(registration.team_id)
                .filter(pk=registration.pk)
                .values_list("github_api_read_grant_version", flat=True)
                .first()
            )
            if version is not None:
                self.grants.clear(
                    team_id=registration.team_id,
                    run_id=registration.task_run_id,
                    execution_id=registration.execution_id,
                    version=version,
                )

    def _clear_withdrawn(self, registration: AgentEgressRegistration) -> None:
        with transaction.atomic():
            run = (
                TaskRun.objects.select_for_update(of=("self",))
                .select_related("task__team")
                .defer(*(f"task__team__{field}" for field in DEPRECATED_ATTRS))
                .get(id=registration.task_run_id, team_id=registration.team_id)
            )
            registration = AgentEgressRegistration.objects.for_team(registration.team_id).get(pk=registration.pk)
            payload = registration.github_api_read_grant
            if payload is None:
                return
            try:
                grant = GitHubApiReadGrant.model_validate(payload)
            except ValidationError:
                self._clear(registration)
                return
            access = github_api_read_access(run)
            if (
                not access.repositories
                or any(not grant.initial_access.allows(scope) for scope in access.repositories)
                or not github_integration_access(run, registration.actor_id, grant.integration_ref)
                or not self.grants._connection_matches(run.team_id, grant)
                or any(
                    not access.allows(credential) or not self.grants._connection_matches(run.team_id, credential)
                    for credential in grant.credentials
                )
            ):
                self._clear(registration)

    def _mint(
        self, integration: "GitHubIntegration", access: GitHubApiReadAccess
    ) -> tuple[GitHubApiReadCredential, ...]:
        from products.tasks.backend.temporal.process_task.utils import mint_github_api_read_credential

        app_id = github_app_jwt_credentials().client_id
        if not app_id:
            raise GitHubGrantUnavailable("GitHub App is not configured")
        budget_key = f"github_agent_mint:app:{app_id}"
        cooldown_key = f"{budget_key}:retry_after"
        try:
            redis = get_client()
            admitted = float(redis.get(cooldown_key) or 0) <= time.time() and get_outbound_rate_limiter().consume_sync(
                budget_key, n=len(access.repositories), priority=Priority.BATCH, source="agent_egress_github_mint"
            )
        except Exception:
            raise GitHubGrantUnavailable("GitHub API mint budget unavailable") from None
        if not admitted:
            raise GitHubGrantUnavailable("GitHub API mint budget exhausted")
        credentials = []
        for scope in access.repositories:
            try:
                if float(redis.get(cooldown_key) or 0) > time.time():
                    raise GitHubGrantUnavailable("GitHub API mint budget exhausted")
                minted = mint_github_api_read_credential(integration, scope.repository, scope.repository_id)
                if minted is None:
                    continue
                credentials.append(
                    GitHubApiReadCredential(
                        repository=scope.repository,
                        repository_id=scope.repository_id,
                        operations=scope.operations,
                        integration_ref=str(IntegrationReference.from_legacy_id(integration.integration.id)),
                        installation_id=int(integration.github_installation_id or ""),
                        token=minted.token,
                        expires_at=minted.expires_at,
                    )
                )
            except GitHubRateLimitError as error:
                delay = max(1, error.retry_after or 60)
                redis.eval(_MINT_BACKOFF_LUA, 1, cooldown_key, time.time() + delay)
                raise GitHubGrantUnavailable("GitHub API mint rate limited") from None
            except Exception:
                raise GitHubGrantUnavailable("GitHub API credential mint unavailable") from None
        return tuple(credentials)

    def _publish(self, registration: AgentEgressRegistration, run: TaskRun) -> bool:
        from products.tasks.backend.temporal.process_task.utils import resolve_readonly_github_integration

        access = github_api_read_access(run)
        integration = (
            resolve_readonly_github_integration(run.team_id, include_unavailable=True) if access.repositories else None
        )
        if integration is None or integration.installation_unavailable():
            self._clear(registration)
            return False
        integration_ref = str(IntegrationReference.from_legacy_id(integration.integration.id))
        installation_id = int(integration.github_installation_id or "")
        if not github_integration_access(run, registration.actor_id, integration_ref):
            self._clear(registration)
            return False
        initial_access = access
        if registration.github_api_read_grant is not None:
            previous = GitHubApiReadGrant.model_validate(registration.github_api_read_grant)
            initial_access = previous.initial_access
            if (
                previous.integration_ref != integration_ref
                or previous.installation_id != installation_id
                or any(not previous.initial_access.allows(scope) for scope in access.repositories)
            ):
                self._clear(registration)
                return False
        else:
            registration = self.grants.publish(
                team_id=run.team_id,
                run_id=run.id,
                execution_id=registration.execution_id,
                credentials=(),
                integration_ref=integration_ref,
                installation_id=installation_id,
                version=uuid4(),
                previous_version=None,
                expected_access=access,
            )
        credentials = self._mint(integration, access)
        with transaction.atomic():
            current = (
                TaskRun.objects.select_for_update(of=("self",))
                .select_related("task__team")
                .defer(*(f"task__team__{field}" for field in DEPRECATED_ATTRS))
                .get(id=run.id, team_id=run.team_id)
            )
            current_integration = resolve_readonly_github_integration(run.team_id, include_unavailable=True)
            current_access = github_api_read_access(current)
            if (
                not current_access.repositories
                or any(not initial_access.allows(scope) for scope in current_access.repositories)
                or not github_integration_access(current, registration.actor_id, integration_ref)
                or current_integration is None
                or current_integration.installation_unavailable()
                or current_integration.integration.id != integration.integration.id
                or current_integration.github_installation_id != integration.github_installation_id
            ):
                self._clear(registration)
                return False
            if current_access != access:
                credentials = ()
            self.grants.publish(
                team_id=run.team_id,
                run_id=run.id,
                execution_id=registration.execution_id,
                credentials=credentials,
                integration_ref=integration_ref,
                installation_id=installation_id,
                version=uuid4(),
                previous_version=registration.github_api_read_grant_version,
                expected_access=current_access,
            )
        if current_access != access:
            raise GitHubGrantUnavailable("GitHub API scope changed during mint")
        return True

    def publish(
        self, *, team_id: int, run_id: UUID, execution_id: UUID, sandbox_id: str, initialize: bool = False
    ) -> bool:
        registration = self.grants.registry.lookup(team_id=team_id, run_id=run_id, execution_id=execution_id)
        if registration is None or registration.sandbox_id != sandbox_id:
            return False
        if registration.github_api_read_grant_version is not None and registration.github_api_read_grant is None:
            return False
        if initialize and registration.github_api_read_grant is not None:
            previous = GitHubApiReadGrant.model_validate(registration.github_api_read_grant)
            if any(
                not previous.initial_access.allows(scope)
                for scope in github_api_read_access(registration.task_run).repositories
            ):
                self._clear(registration)
                return False
            if previous.credentials and all(
                self.grants.lookup(
                    team_id=team_id,
                    run_id=run_id,
                    execution_id=execution_id,
                    repository=credential.repository,
                    operation=credential.operations[0],
                )
                is not None
                for credential in previous.credentials
            ):
                return True
        if not initialize and registration.github_api_read_grant_version is None:
            return False
        run = registration.task_run
        if registration.github_api_read_grant_version is None and not github_api_read_access(run).repositories:
            return False
        try:
            keys = settings.ENCRYPTION_SALT_KEYS
            if not keys or keys[0] == settings.DEFAULT_ENCRYPTION_SALT_KEY:
                raise GitHubGrantUnavailable("GitHub API publication requires a provisioned encryption key")
            return self._publish(registration, run)
        except GitHubGrantUnavailable:
            self._clear_withdrawn(registration)
            raise


def refresh_agent_egress_github_grant(ctx: "TaskProcessingContext", *, sandbox_id: str) -> None:
    execution = (ctx.state or {}).get("agent_egress_probe")
    if not isinstance(execution, dict) or not execution.get("execution_id"):
        return
    publish_agent_egress_github_grant(
        team_id=ctx.team_id,
        run_id=ctx.run_id,
        execution_id=execution["execution_id"],
        sandbox_id=sandbox_id,
    )


def publish_agent_egress_github_grant(
    *, team_id: int, run_id: str, execution_id: str, sandbox_id: str, initialize: bool = False
) -> bool:
    try:
        published = AgentEgressGitHubPublisher().publish(
            team_id=team_id,
            run_id=UUID(run_id),
            execution_id=UUID(execution_id),
            sandbox_id=sandbox_id,
            initialize=initialize,
        )
        if initialize and not published:
            run = TaskRun.objects.select_related("task").filter(id=run_id, team_id=team_id).first()
            if run is None or github_api_read_access(run).repositories:
                raise GitHubGrantUnavailable("GitHub API credential publication unavailable")
        return published
    except Exception as error:
        if initialize:
            raise GitHubGrantUnavailable("GitHub API credential publication unavailable") from None
        logger.warning(
            "agent_egress_github_refresh_failed",
            team_id=team_id,
            run_id=run_id,
            error_type=type(error).__name__,
        )
        return False
