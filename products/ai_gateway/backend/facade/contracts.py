"""
Contract types for ai_gateway.

Frozen dataclasses that define what this product exposes.
No Django imports. Used by facade as inputs/outputs.
"""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic.dataclasses import dataclass

from .enums import DevTokenClient, DevTokenStatus, TeamAccessAction


@dataclass(frozen=True)
class DevToken:
    id: UUID
    client: DevTokenClient
    cap_usd: Decimal
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    spent_usd: Decimal | None
    status: DevTokenStatus
    # None when the token is not live or the gateway did not answer.
    remaining_usd: Decimal | None = None


@dataclass(frozen=True)
class DevTokenRequest:
    """The cap and lifetime a staff member picked. None takes the instance default."""

    cap_usd: Decimal | None = None
    ttl_seconds: int | None = None


@dataclass(frozen=True)
class MintedDevToken:
    id: UUID
    token: str
    cap_usd: Decimal
    expires_at: datetime
    gateway_url: str
    product: str


@dataclass(frozen=True)
class DevTokenUsage:
    daily_cap_usd: Decimal
    used_usd: Decimal
    token_cap_usd: Decimal
    token_cap_min_usd: Decimal
    default_cap_usd: Decimal
    ttl_seconds: int
    ttl_min_seconds: int
    ttl_max_seconds: int
    tokens: list[DevToken]


@dataclass(frozen=True)
class DevUserUsage:
    user_id: int | None
    email: str | None
    distinct_id: str
    tokens_minted_24h: int
    tokens_minted_30d: int
    live_tokens: int
    revoked_30d: int
    reserved_usd_24h: Decimal
    spend_usd_24h: Decimal
    spend_usd_7d: Decimal
    spend_usd_30d: Decimal
    last_minted_at: datetime | None


@dataclass(frozen=True)
class DevTokenActivity:
    at: datetime
    activity: str
    actor_email: str | None
    owner_email: str | None
    client: DevTokenClient | None
    cap_usd: Decimal | None


@dataclass(frozen=True)
class DevTeamUsage:
    paying_team_id: int
    users: list[DevUserUsage]
    activity: list[DevTokenActivity]


class DevTokenRefused(Exception):
    """A mint, exchange or revoke the caller cannot have. `code` is stable for clients."""

    def __init__(self, code: str, detail: str, http_status: int) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status


@dataclass(frozen=True)
class TeamAccessChange:
    team_id: int
    action: TeamAccessAction
    changed: bool
    # The field's value before the call. When `changed` is False, this says since when the team was already there.
    previous_at: datetime | None


@dataclass(frozen=True)
class TeamCreditAdded:
    entry_id: str
    amount_usd: str
    balance_usd: str
    # The gateway already had a credit with this idempotency key, so no new money moved.
    duplicate: bool


@dataclass(frozen=True)
class TeamCreditTopUp:
    created_at: datetime
    amount_usd: str
    reason: str
    actor_email: str | None


class TeamCreditRefused(Exception):
    """A top-up that was not made: the amount is out of bounds, or the gateway refused or failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class TeamWalletEntry:
    when: str
    kind: str
    amount: str
    reference: str


@dataclass(frozen=True)
class TeamWallet:
    # False when the team has no gateway account yet. The balance is then zero until the first credit or spend.
    known: bool
    # False when this region's gateway has no ledger backend, so there is no wallet to read.
    has_ledger: bool
    balance_usd: str | None
    recent: list[TeamWalletEntry]


class TeamWalletUnavailable(Exception):
    """The wallet could not be read: the gateway's internal API is not set up in this region, or the call failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class OrganizationAccess:
    teams: int
    # Teams that are enrolled and not revoked.
    enrolled: int


@dataclass(frozen=True)
class OrganizationProductSpend:
    product: str
    charged_usd: Decimal
    # List cost the organization was not charged, because a free allocation covered it.
    free_usd: Decimal


@dataclass(frozen=True)
class OrganizationWallet:
    # The balance now, whatever the period. Below zero after overage.
    balance_usd: Decimal
    charged_usd: Decimal
    free_usd: Decimal
    products: list[OrganizationProductSpend]
    # True when the organization has more products than the gateway lists. The totals still cover all of them.
    truncated: bool


@dataclass(frozen=True)
class OrganizationLedgerEntry:
    when: datetime
    kind: str
    # None on an organization credit.
    team_id: int | None
    # Never negative. `kind` gives the direction.
    amount_usd: Decimal
    # None on every kind but a debit.
    list_cost_usd: Decimal | None
    charge_kind: str
    pool_type: str
    reference: str | None


@dataclass(frozen=True)
class OrganizationLedgerPage:
    # Newest first.
    entries: list[OrganizationLedgerEntry]
    # None on the last page.
    next_cursor: str | None


class OrganizationWalletUnavailable(Exception):
    """The wallet or its ledger could not be read: the gateway's internal API is not set up here, or a call failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class ChangeLogTool:
    """One choice of the change log's tool filter."""

    key: str
    label: str


@dataclass(frozen=True)
class ChangeLogQuery:
    limit: int
    # A `ChangeLogTool.key`, or None for every tool.
    tool: str | None = None
    # Each matches the whole value. Empty does not filter.
    actor: str = ""
    target: str = ""
    # The UTC days [start, end). None leaves that side open.
    start: date | None = None
    end: date | None = None
    cursor: str | None = None


@dataclass(frozen=True)
class ChangeLogEntry:
    at: datetime
    # The name the caller sent with the change. The gateway does not verify it.
    actor: str
    change: str
    # A model, a product, a team ID, an organization ID or a host. Empty when the gateway stored none.
    target: str
    # "pending", "applied" or "failed".
    status: str
    reason: str


@dataclass(frozen=True)
class ChangeLogPage:
    entries: list[ChangeLogEntry]
    # Set after every full page, so the page it leads to can be empty.
    next_cursor: str | None


class ChangeLogUnavailable(Exception):
    """The change log could not be read: the gateway's internal API is not set up in this region, or the call failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class ProductPricingRule:
    kind: str
    # Basis points on cost when `kind` is "percentage". None for a kind with no rate.
    rate_bps: int | None


@dataclass(frozen=True)
class ProductUsage:
    # None for usage the gateway recorded with no product.
    product: str | None
    pricing_rule: ProductPricingRule | None
    # What customers were charged.
    price_usd: Decimal
    # The usage at list price.
    cost_usd: Decimal


class ProductUsageUnavailable(Exception):
    """The report could not be read: the gateway's internal API is not set up in this region, or a call failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail
