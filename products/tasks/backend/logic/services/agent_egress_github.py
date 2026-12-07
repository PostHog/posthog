from datetime import timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationReference
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.team import DEPRECATED_ATTRS, Team
from posthog.models.user import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.security.backend.facade.api import AccessPolicyUnavailable, access_refused_strict
from products.security.backend.facade.contracts import SubjectInput
from products.security.backend.facade.enums import Surface
from products.tasks.backend.logic.services.agent_egress import AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_git import MAX_GIT_READ_REPOSITORIES, GitReadCredential
from products.tasks.backend.logic.services.run_actor import user_has_current_team_access
from products.tasks.backend.models import AgentEgressRegistration, Channel, Task, TaskRun


class GitHubReadOperation(StrEnum):
    PULL_REQUEST_SEARCH = "pull_request_search"
    PULL_REQUEST_LIST = "pull_request_list"
    PULL_REQUEST_GET = "pull_request_get"
    PULL_REQUEST_FILES = "pull_request_files"
    PULL_REQUEST_REVIEWS = "pull_request_reviews"


class GitHubApiReadCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always")

    repository: str
    repository_id: int = Field(strict=True, gt=0, lt=2**63)
    token: SecretStr = Field(repr=False, min_length=1, max_length=8192)
    expires_at: AwareDatetime
    integration_ref: str = Field(max_length=36)
    installation_id: int = Field(strict=True, gt=0, lt=2**63)
    operations: tuple[GitHubReadOperation, ...] = Field(min_length=1, max_length=len(GitHubReadOperation))

    @field_validator("repository")
    @classmethod
    def validate_repository(cls, value: str) -> str:
        return GitReadCredential.validate_repository(value)

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: SecretStr) -> SecretStr:
        return GitReadCredential.validate_token(value)

    @field_validator("integration_ref")
    @classmethod
    def validate_integration_ref(cls, value: str) -> str:
        IntegrationReference.parse(value)
        return value

    @field_validator("operations")
    @classmethod
    def unique_operations(cls, value: tuple[GitHubReadOperation, ...]) -> tuple[GitHubReadOperation, ...]:
        if len(set(value)) != len(value):
            raise ValueError("GitHub read operations must be unique")
        return tuple(sorted(value))


class GitHubApiReadScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    repository: str
    repository_id: int = Field(strict=True, gt=0, lt=2**63)
    operations: tuple[GitHubReadOperation, ...] = Field(min_length=1, max_length=len(GitHubReadOperation))

    @field_validator("repository")
    @classmethod
    def validate_repository(cls, value: str) -> str:
        return GitReadCredential.validate_repository(value.lower())

    @field_validator("operations")
    @classmethod
    def validate_operations(cls, value: tuple[GitHubReadOperation, ...]) -> tuple[GitHubReadOperation, ...]:
        return GitHubApiReadCredential.unique_operations(value)


class GitHubApiReadAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    repositories: tuple[GitHubApiReadScope, ...] = Field(max_length=MAX_GIT_READ_REPOSITORIES)

    @field_validator("repositories")
    @classmethod
    def unique_repositories(cls, value: tuple[GitHubApiReadScope, ...]) -> tuple[GitHubApiReadScope, ...]:
        if len({scope.repository for scope in value}) != len(value) or len(
            {scope.repository_id for scope in value}
        ) != len(value):
            raise ValueError("GitHub access repositories must be unique")
        return tuple(sorted(value, key=lambda scope: scope.repository))

    def allows(self, credential: GitHubApiReadCredential | GitHubApiReadScope) -> bool:
        return any(
            scope.repository == credential.repository
            and scope.repository_id == credential.repository_id
            and set(credential.operations) <= set(scope.operations)
            for scope in self.repositories
        )


class GitHubApiReadGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    integration_ref: str = Field(max_length=36)
    installation_id: int = Field(strict=True, gt=0, lt=2**63)
    initial_access: GitHubApiReadAccess = Field(repr=False)
    credentials: tuple[GitHubApiReadCredential, ...] = Field(max_length=MAX_GIT_READ_REPOSITORIES, repr=False)

    @field_validator("credentials")
    @classmethod
    def unique_repositories(cls, value: tuple[GitHubApiReadCredential, ...]) -> tuple[GitHubApiReadCredential, ...]:
        if len({credential.repository for credential in value}) != len(value) or len(
            {credential.repository_id for credential in value}
        ) != len(value):
            raise ValueError("GitHub grant repositories must be unique")
        return tuple(sorted(value, key=lambda credential: credential.repository))

    def payload(self) -> dict[str, object]:
        return {
            "integration_ref": self.integration_ref,
            "installation_id": self.installation_id,
            "initial_access": self.initial_access.model_dump(mode="json"),
            "credentials": [
                {**credential.model_dump(mode="json"), "token": credential.token.get_secret_value()}
                for credential in self.credentials
            ],
        }


def github_api_read_access(run: TaskRun) -> GitHubApiReadAccess:
    state = run.state or {}
    if (
        state.get("github_read_access") is not True
        or state.get("agent_egress_git_reads") is not True
        or run.task.repository_integration_id is not None
        or run.task.github_access_limit == "none"
        or (
            state.get("loop_id") is not None
            and (
                run.task.created_by is None
                or not user_has_current_team_access(run.task.created_by, run.task.team, raise_on_error=True)
            )
        )
    ):
        return GitHubApiReadAccess(repositories=())
    try:
        return GitHubApiReadAccess.model_validate(run.github_api_read_access)
    except ValidationError:
        return GitHubApiReadAccess(repositories=())


class GitHubGrantConflict(ValueError):
    pass


class GitHubGrantInvalidCredential(ValueError):
    pass


class GitHubGrantUnavailable(RuntimeError):
    pass


def github_integration_access(run: TaskRun, actor_id: int, integration_ref: str) -> bool:
    reference = IntegrationReference.parse(integration_ref)
    actor = User.objects.filter(id=actor_id).first()
    if actor is None or reference.legacy_id is None:
        return False
    if (
        run.task.channel_id is not None
        and not Task.objects.filter(id=run.task_id, team_id=run.team_id)
        .filter(Channel.visible_to_q(actor_id, relation="channel"))
        .exists()
    ):
        return False
    try:
        integration = IntegrationManager.github.oauth.get(run.team_id, reference.legacy_id)
    except IntegrationNotFound:
        return False
    return authorization.check(
        resource=Resource(
            type=ResourceType.INTEGRATION,
            id=str(integration.id),
            project_id=integration.team_id,
            created_by_id=integration.created_by_id,
        ),
        action=Action.VIEW,
        subject=Subject(user_id=actor_id),
    )


def _account_allows_read(registration: AgentEgressRegistration) -> bool:
    actor = User.objects.filter(id=registration.actor_id).only("email", "uuid", "is_active", "type").first()
    if actor is None:
        return False
    if OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(
        actor, registration.task_run.task.team.organization
    ):
        return False
    try:
        return not access_refused_strict(
            SubjectInput(
                email=actor.email,
                user_uuid=str(actor.uuid),
                organization_ids=(str(registration.task_run.task.team.organization_id),),
            ),
            Surface.ACCOUNT,
            call_site="agent_egress_github",
        )
    except AccessPolicyUnavailable:
        raise GitHubGrantUnavailable("Account policy is unavailable") from None


class AgentEgressGitHubGrants:
    def __init__(self, *, region: str) -> None:
        self.registry = AgentEgressRegistry(region=region)

    def _connection_matches(self, team_id: int, credential: GitHubApiReadCredential | GitHubApiReadGrant) -> bool:
        if not Team.objects.filter(
            id=team_id, organization__is_active=True, organization__is_pending_deletion=False
        ).exists():
            return False
        reference = IntegrationReference.parse(credential.integration_ref)
        if reference.legacy_id is None:
            return False
        try:
            integration = IntegrationManager.github.oauth.get(team_id, reference.legacy_id)
        except IntegrationNotFound:
            return False
        return integration.integration_id == str(credential.installation_id) and not integration.config.get(
            "installation_unavailable_since"
        )

    def publish(
        self,
        *,
        team_id: int,
        run_id: UUID,
        execution_id: UUID,
        credentials: tuple[GitHubApiReadCredential, ...],
        integration_ref: str,
        installation_id: int,
        version: UUID,
        previous_version: UUID | None,
        expected_access: GitHubApiReadAccess | None = None,
    ) -> AgentEgressRegistration:
        with transaction.atomic():
            run = (
                TaskRun.objects.select_for_update(of=("self",))
                .select_related("task__team")
                .defer(*(f"task__team__{field}" for field in DEPRECATED_ATTRS))
                .get(id=run_id, team_id=team_id)
            )
            registration = self.registry.lookup(team_id=team_id, run_id=run_id, execution_id=execution_id)
            if registration is None:
                raise ValueError("Execution registration is not active")
            if registration.github_api_read_grant_version is not None and registration.github_api_read_grant is None:
                raise GitHubGrantConflict("GitHub API read grant was withdrawn")
            access = github_api_read_access(run)
            if expected_access is not None and access != expected_access:
                raise GitHubGrantInvalidCredential("GitHub API read access has changed")
            try:
                previous = (
                    GitHubApiReadGrant.model_validate(registration.github_api_read_grant)
                    if registration.github_api_read_grant is not None
                    else None
                )
                initial_access = previous.initial_access if previous is not None else access
                grant = GitHubApiReadGrant(
                    credentials=credentials,
                    integration_ref=integration_ref,
                    installation_id=installation_id,
                    initial_access=initial_access,
                )
            except ValidationError:
                raise GitHubGrantInvalidCredential("Invalid GitHub API read grant") from None
            if previous is not None and (
                previous.integration_ref != integration_ref or previous.installation_id != installation_id
            ):
                raise GitHubGrantInvalidCredential("GitHub API read connection has changed")
            if any(not initial_access.allows(scope) for scope in access.repositories) or any(
                not access.allows(credential) for credential in grant.credentials
            ):
                raise GitHubGrantInvalidCredential("GitHub API read access has changed")
            now = timezone.now()
            if any(not now < credential.expires_at <= now + timedelta(hours=1) for credential in grant.credentials):
                raise GitHubGrantInvalidCredential("GitHub credential must expire within one hour")
            if not self._connection_matches(team_id, grant) or any(
                credential.integration_ref != grant.integration_ref
                or credential.installation_id != grant.installation_id
                for credential in grant.credentials
            ):
                raise GitHubGrantInvalidCredential("GitHub connection is no longer available")
            payload = grant.payload()
            if registration.github_api_read_grant_version == version:
                if registration.github_api_read_grant != payload:
                    raise GitHubGrantConflict("GitHub grant version cannot be reused")
                return registration
            if registration.github_api_read_grant_version != previous_version:
                raise GitHubGrantConflict("GitHub grant version has changed")
            registration.github_api_read_grant = payload
            registration.github_api_read_grant_version = version
            registration.save(update_fields=["github_api_read_grant", "github_api_read_grant_version"])
            return registration

    def lookup(
        self,
        *,
        team_id: int,
        run_id: UUID,
        execution_id: UUID,
        repository: str,
        operation: GitHubReadOperation,
    ) -> tuple[AgentEgressRegistration, GitHubApiReadCredential] | None:
        registration = self.registry.lookup(
            team_id=team_id, run_id=run_id, execution_id=execution_id, include_github_api_grant=True
        )
        if registration is None:
            return None
        if not _account_allows_read(registration):
            return None
        version, payload = registration.github_api_read_grant_version, registration.github_api_read_grant
        if version is None or payload is None:
            return None
        try:
            grant = GitHubApiReadGrant.model_validate(payload)
        except ValidationError:
            raise GitHubGrantUnavailable("GitHub API read grant is unreadable") from None
        credential = next(
            (entry for entry in grant.credentials if entry.repository == repository and operation in entry.operations),
            None,
        )
        if (
            credential is None
            or not grant.initial_access.allows(credential)
            or not self._connection_matches(team_id, credential)
            or not github_integration_access(registration.task_run, registration.actor_id, credential.integration_ref)
        ):
            return None
        if not github_api_read_access(registration.task_run).allows(credential):
            return None
        if min(credential.expires_at, registration.lease_expires_at) <= timezone.now():
            return None
        registration.github_api_read_grant_version = version
        return registration, credential

    def clear(self, *, team_id: int, run_id: UUID, execution_id: UUID, version: UUID | None) -> bool:
        with transaction.atomic():
            TaskRun.objects.select_for_update().get(id=run_id, team_id=team_id)
            return bool(
                AgentEgressRegistration.objects.for_team(team_id)
                .filter(
                    task_run_id=run_id,
                    execution_id=execution_id,
                    region=self.registry.region,
                    github_api_read_grant_version=version,
                )
                .update(github_api_read_grant=None, github_api_read_grant_version=uuid4())
            )


def github_api_read_grant_ready(run: TaskRun, *, execution_id: UUID, region: str) -> bool:
    access = github_api_read_access(run)
    if not access.repositories:
        return False
    grants = AgentEgressGitHubGrants(region=region)
    return all(
        grants.lookup(
            team_id=run.team_id,
            run_id=run.id,
            execution_id=execution_id,
            repository=scope.repository,
            operation=operation,
        )
        is not None
        for scope in access.repositories
        for operation in scope.operations
    )
