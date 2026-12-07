"""
Facade for ai_gateway.

The ONLY module other products are allowed to import.
Accept frozen dataclasses, call logic/, return frozen
dataclasses. Never return ORM instances or import DRF.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from posthog.models.user import User

from .. import logic
from . import contracts
from .enums import DevTokenClient, TeamAccessAction


def eligibility_refusal(user: User) -> contracts.DevTokenRefused | None:
    return logic.eligibility_refusal(user)


def mint_dev_token(
    user: User, client: DevTokenClient, request: contracts.DevTokenRequest | None = None
) -> contracts.MintedDevToken:
    return logic.mint(user, client, request)


def dev_token_usage(user: User) -> contracts.DevTokenUsage:
    return logic.usage(user)


def dev_team_usage(user: User) -> contracts.DevTeamUsage:
    return logic.team_usage(user)


def dev_token_status(token: str) -> contracts.DevToken:
    return logic.token_status(token)


def revoke_dev_tokens(user: User, token_id: str | None) -> int:
    return logic.revoke(user, token_id)


def revoke_dev_tokens_for_ineligible_owner(user_id: int) -> int:
    """Raises `contracts.DevTokenRefused` when the gateway fails."""
    return logic.revoke_for_ineligible_owner(user_id)


def revoke_dev_token_hashes(token_hashes: list[str]) -> None:
    """Raises `contracts.DevTokenRefused` when the gateway fails."""
    logic.revoke_hashes(token_hashes)


def sweep_ineligible_dev_token_owners() -> int:
    return logic.sweep_ineligible_owners()


def authorize_cli(user: User, code_challenge: str, request: contracts.DevTokenRequest | None = None) -> str:
    return logic.authorize_cli(user, code_challenge, request)


def exchange_cli_code(code: str, code_verifier: str) -> contracts.MintedDevToken:
    return logic.exchange_cli_code(code, code_verifier)


def change_team_access(team_id: int, action: TeamAccessAction) -> contracts.TeamAccessChange:
    return logic.change_team_access(team_id, action)


def add_team_credit(
    team_id: int, amount_usd: Decimal, reason: str, form_nonce: str, actor: User, was_impersonated: bool
) -> contracts.TeamCreditAdded:
    """Raises `contracts.TeamCreditRefused` when the amount is out of bounds or the gateway fails."""
    return logic.add_team_credit(team_id, amount_usd, reason, form_nonce, actor, was_impersonated)


def recent_team_credits(team_id: int, limit: int) -> list[contracts.TeamCreditTopUp]:
    return logic.recent_team_credits(team_id, limit)


def team_wallet(team_id: int) -> contracts.TeamWallet:
    """Reads the balance and recent ledger from the gateway. Raises `contracts.TeamWalletUnavailable`."""
    return logic.team_wallet(team_id)


def control_plane_enabled(user: User) -> bool:
    """Whether this staff member sees the AI gateway control plane views in the admin console."""
    return logic.control_plane_enabled(user)


def organization_access(org_id: str) -> contracts.OrganizationAccess:
    return logic.organization_access(org_id)


def organization_wallet(org_id: str, start: date, end: date) -> contracts.OrganizationWallet:
    """Reads the balance and the spend on the UTC days [start, end). Raises `contracts.OrganizationWalletUnavailable`."""
    return logic.organization_wallet(org_id, start, end)


def organization_ledger(org_id: str, limit: int, cursor: str | None) -> contracts.OrganizationLedgerPage:
    """One page of the organization's ledger entries, newest first. Raises `contracts.OrganizationWalletUnavailable`."""
    return logic.organization_ledger(org_id, limit, cursor)


def change_log_tools() -> list[contracts.ChangeLogTool]:
    return logic.change_log_tools()


def change_log(query: contracts.ChangeLogQuery) -> contracts.ChangeLogPage:
    """One page of the manual staff changes the gateway recorded, newest first. Raises `contracts.ChangeLogUnavailable`."""
    return logic.change_log(query)


def product_usage(start: date, end: date) -> list[contracts.ProductUsage]:
    """Each product's pricing rule, and its price and cost on the UTC days [start, end), highest price first.

    Raises `contracts.ProductUsageUnavailable`.
    """
    return logic.product_usage(start, end)
