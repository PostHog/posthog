from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from django.conf import settings
from django.core import signing
from django.utils import timezone

import structlog
import posthoganalytics

from posthog.models import Team, User
from posthog.models.scoping.manager import TeamScopeError
from posthog.models.utils import hash_key_value

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action

from .models import MCPServiceAccount, MCPServiceAccountServerAccess

logger = structlog.get_logger(__name__)

BuiltInAgentKey = Literal["support", "scout", "workflow"]

GATEWAY_AGENT_TOKEN_PREFIX = "mcp_gw_"
GATEWAY_AGENT_TOKEN_SALT = "mcp_store.gateway_agent"
GATEWAY_AGENT_TOKEN_MAX_AGE_SECONDS = 6 * 60 * 60


@dataclass(frozen=True)
class BuiltInAgentSpec:
    key: BuiltInAgentKey
    name: str
    description: str
    handle: str


BUILT_IN_AGENTS: tuple[BuiltInAgentSpec, ...] = (
    BuiltInAgentSpec(
        key="support",
        name="Support agent",
        description="Drafts grounded replies and investigates customer support tickets.",
        handle="posthog-support",
    ),
    BuiltInAgentSpec(
        key="scout",
        name="Scout agent",
        description="Proactively investigates your product and reports useful findings.",
        handle="posthog-scout",
    ),
    BuiltInAgentSpec(
        key="workflow",
        name="Workflow agent",
        description="Runs the AI tasks that workflows start.",
        handle="posthog-workflow",
    ),
)

_SPEC_BY_KEY = {spec.key: spec for spec in BUILT_IN_AGENTS}
_SPEC_BY_HANDLE = {spec.handle: spec for spec in BUILT_IN_AGENTS}

_TASK_ORIGIN_TO_AGENT: dict[str, BuiltInAgentKey] = {
    "support_reply": "support",
    "signals_scout": "scout",
    # The headless suggestion scan runs as the Scout agent with an empty server allowlist, so it
    # mounts nothing from the Store rather than the team's shared connectors.
    "scout_suggestions": "scout",
    "workflow": "workflow",
}
# Signal report tasks may be created through the public Tasks API, so they
# remain member-scoped instead of inheriting Scout's MCP grants.


def built_in_agent_handles() -> tuple[str, ...]:
    return tuple(spec.handle for spec in BUILT_IN_AGENTS)


def built_in_agent_key_for_task_origin(origin_product: str) -> BuiltInAgentKey | None:
    return _TASK_ORIGIN_TO_AGENT.get(origin_product)


MCP_GATEWAY_FEATURE_FLAG = "mcp-gateway"


def is_builtin_agent_enforcement_enabled(team_id: int) -> bool:
    """Per-team rollout gate for built-in agent MCP enforcement.

    Until `mcp-gateway` is enabled for the team's organization, built-in agent
    tasks keep the legacy member resolution (team-shared installations and a
    member-capable sandbox token). The Store facade and the sandbox token
    minter both key off this check — they must agree, or a legacy-resolved
    task gets a token the member proxy rejects. Fails closed to legacy so a
    flag-evaluation hiccup behaves like a not-yet-rolled-out team.

    DEBUG bypasses the flag: the analytics SDK is disabled in local dev, where
    gateway work needs enforcement on to be exercisable at all.
    """
    if settings.DEBUG:
        return True
    try:
        team = Team.objects.only("uuid", "organization_id").get(id=team_id)
        return bool(
            posthoganalytics.feature_enabled(
                MCP_GATEWAY_FEATURE_FLAG,
                str(team.uuid),
                groups={"organization": str(team.organization_id)},
                group_properties={"organization": {"id": str(team.organization_id)}},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception:
        logger.exception("mcp_gateway_enforcement_flag_check_failed", team_id=team_id)
        return False


def get_built_in_agent_spec(account: MCPServiceAccount) -> BuiltInAgentSpec | None:
    return _SPEC_BY_HANDLE.get(account.handle)


def sync_built_in_agents(team: Team) -> list[MCPServiceAccount]:
    accounts: list[MCPServiceAccount] = []
    changed: list[MCPServiceAccount] = []
    created_accounts: list[MCPServiceAccount] = []

    for spec in BUILT_IN_AGENTS:
        token_hash = hash_key_value(f"built-in-mcp-agent:{team.id}:{spec.key}")
        account, created = MCPServiceAccount.objects.for_team(team.id).get_or_create(
            team_id=team.id,
            token_hash=token_hash,
            defaults={
                "name": spec.name,
                "description": spec.description,
                "handle": spec.handle,
                "status": "active",
            },
        )
        if created:
            created_accounts.append(account)
        else:
            account_changed = False
            if account.handle != spec.handle:
                account.handle = spec.handle
                account_changed = True
            if account.name != spec.name:
                account.name = spec.name
                account_changed = True
            if account.description != spec.description:
                account.description = spec.description
                account_changed = True
            if account_changed:
                account.updated_at = timezone.now()
                changed.append(account)
        accounts.append(account)

    if changed:
        MCPServiceAccount.objects.for_team(team.id).bulk_update(
            changed,
            ["name", "description", "handle", "updated_at"],
        )

    existing_accounts = [account for account in accounts if account not in created_accounts]
    for account in created_accounts:
        _seed_grants_from_existing_agents(team.id, account, existing_accounts)

    return accounts


def _seed_grants_from_existing_agents(
    team_id: int, account: MCPServiceAccount, existing_accounts: list[MCPServiceAccount]
) -> None:
    """Give a built-in agent that is new to this team the grants its siblings already hold.

    Installing a connection grants every built-in agent at once, so an agent added to the
    catalog later would otherwise start with nothing on teams that connected servers before
    it existed, and every member would have to share their connections again. Copying the
    sibling grants puts the new agent where it would be had it existed at install time. One
    grant per (server, member): a team share on any sibling wins over a personal one, because
    that member already chose to lend the connection to every agent run in the project.
    """
    if not existing_accounts:
        return
    sibling_grants = (
        MCPServiceAccountServerAccess.objects.for_team(team_id)
        .filter(service_account__in=existing_accounts, user__isnull=False)
        .order_by("created_at", "id")
    )
    seeds: dict[tuple[uuid.UUID, int], MCPServiceAccountServerAccess] = {}
    for grant in sibling_grants:
        if grant.user_id is None:
            continue
        key = (grant.gateway_server_id, grant.user_id)
        current = seeds.get(key)
        if current is None or (current.scope != "team" and grant.scope == "team"):
            seeds[key] = grant
    if not seeds:
        return
    MCPServiceAccountServerAccess.objects.for_team(team_id).bulk_create(
        [
            MCPServiceAccountServerAccess(
                team_id=team_id,
                service_account=account,
                gateway_server_id=grant.gateway_server_id,
                user_id=grant.user_id,
                scope=grant.scope,
                installation_id=grant.installation_id,
                granted_by_id=grant.granted_by_id,
            )
            for grant in seeds.values()
        ],
        ignore_conflicts=True,
    )


def find_built_in_agent(team_id: int, agent_key: BuiltInAgentKey) -> MCPServiceAccount | None:
    return MCPServiceAccount.objects.for_team(team_id).filter(handle=_SPEC_BY_KEY[agent_key].handle).first()


def get_built_in_agent(team_id: int, agent_key: str) -> MCPServiceAccount | None:
    spec = next((candidate for candidate in BUILT_IN_AGENTS if candidate.key == agent_key), None)
    if spec is None:
        return None
    try:
        team = Team.objects.select_related("organization").get(id=team_id)
    except Team.DoesNotExist:
        return None
    return next(account for account in sync_built_in_agents(team) if account.handle == spec.handle)


@dataclass(frozen=True, kw_only=True)
class GatewayAgentPrincipal:
    """Who a gateway agent token authenticates as: the agent, plus the person
    whose MCP grants the run may use.

    `credential_owner_id` is None for a run nobody owns (an autonomous support
    reply, any scout run). Such a principal reaches team-scoped grants
    only, never a member's personal grant.
    """

    account: MCPServiceAccount
    credential_owner_id: int | None
    may_run_write_tools: bool


def credential_owner_eligible(credential_owner_id: int, team_id: int) -> bool:
    """Fresh check that the person whose MCP grants an agent run borrows is
    still an active user with effective access to the team (org membership
    plus any project access control).

    Grant rows and the owner's User row both outlive offboarding, so
    eligibility is re-read wherever grants are resolved instead of being
    trusted from when the grant was created. No row locks are taken, unlike
    the loop-run token mint in products/tasks: gateway agent tokens are
    stateless and re-validated on every proxied call, so a revocation takes
    effect on the next request rather than racing a persisted credential.
    """
    return credential_owner_id in eligible_credential_owners([credential_owner_id], team_id)


def eligible_credential_owners(owner_ids: Iterable[int], team_id: int) -> set[int]:
    """The subset of `owner_ids` that pass `credential_owner_eligible`."""
    active_owner_ids = list(User.objects.filter(id__in=owner_ids, is_active=True).values_list("id", flat=True))
    if not active_owner_ids:
        return set()
    project = Resource.project(team_id)
    with authorization.authorization_session():
        allowed = authorization.check(
            [
                CheckRequest(resource=project, action=Action.VIEW, subject=Subject(user_id=owner_id))
                for owner_id in active_owner_ids
            ]
        )
    return {owner_id for owner_id, owner_allowed in zip(active_owner_ids, allowed) if owner_allowed}


def create_gateway_agent_token(
    account: MCPServiceAccount, *, credential_owner_id: int | None, may_run_write_tools: bool
) -> str:
    payload: dict[str, str | int | bool] = {
        "service_account_id": str(account.id),
        "team_id": account.team_id,
    }
    # Omitted rather than set to null so the claim's presence alone means "this
    # run has an owner", which is what the resolver keys off.
    if credential_owner_id is not None:
        payload["user_id"] = credential_owner_id
    # Present only for runs whose scopes allow writes, so a token without it runs read-only tools alone.
    if may_run_write_tools:
        payload["write_tools"] = True
    return GATEWAY_AGENT_TOKEN_PREFIX + signing.dumps(payload, salt=GATEWAY_AGENT_TOKEN_SALT)


def resolve_gateway_agent_token(token: str) -> GatewayAgentPrincipal | None:
    if not token.startswith(GATEWAY_AGENT_TOKEN_PREFIX):
        return None
    signed_value = token.removeprefix(GATEWAY_AGENT_TOKEN_PREFIX)
    try:
        payload = signing.loads(
            signed_value,
            salt=GATEWAY_AGENT_TOKEN_SALT,
            max_age=GATEWAY_AGENT_TOKEN_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    account_id = payload.get("service_account_id")
    team_id = payload.get("team_id")
    credential_owner_id = payload.get("user_id")
    if not account_id or not isinstance(team_id, int):
        return None
    # A token with no owner claim runs in the team lane: it reaches team-scoped
    # grants and nothing else. A claim that is present but not an int is
    # malformed rather than absent, so it fails closed instead of being widened
    # into the team lane.
    if credential_owner_id is not None and not isinstance(credential_owner_id, int):
        return None
    try:
        # TeamScopeError: the token can outlive its team — treat a deleted team
        # like any other invalid token instead of erroring at the auth layer.
        account = MCPServiceAccount.objects.for_team(team_id).get(
            id=account_id,
            handle__in=built_in_agent_handles(),
        )
    except (MCPServiceAccount.DoesNotExist, TeamScopeError, ValueError):
        return None
    # A token outlives offboarding (its max age is hours), so the owner's
    # eligibility is re-checked on every resolution, not just at mint time.
    # A personless token names nobody, so there is no owner to re-check.
    if credential_owner_id is not None and not credential_owner_eligible(credential_owner_id, team_id):
        return None
    return GatewayAgentPrincipal(
        account=account,
        credential_owner_id=credential_owner_id,
        may_run_write_tools=payload.get("write_tools") is True,
    )
