import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast

from django import forms
from django.contrib import messages
from django.db.models import Model
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, QueryDict
from django.urls import reverse

from posthog.admin.console.panels import Fact, Operation, Owner, Panel, ReasonForm, Tone
from posthog.admin.console.records import RECORD_TYPES
from posthog.admin.console.registry import console
from posthog.admin.console.tools import (
    Block,
    Cell,
    ConsoleTool,
    FieldGroup,
    Filters,
    Link,
    Links,
    Notice,
    Page,
    Row,
    Stat,
    Stats,
    Table,
)
from posthog.dataclasses import frozen
from posthog.helpers.impersonation import is_impersonated
from posthog.models.team.team import Team
from posthog.models.user import User

from products.ai_gateway.backend.facade import api
from products.ai_gateway.backend.facade.contracts import (
    OrganizationLedgerEntry,
    OrganizationWalletUnavailable,
    TeamCreditRefused,
)
from products.ai_gateway.backend.facade.enums import TeamAccessAction

AI_GATEWAY = Owner(name="AI gateway", crest="ai-gateway")
RECENT_TOP_UPS = 3
WALLET_TOOL_KEY = "ai-gateway-wallet"
ORGANIZATION_WALLET_TOOL_KEY = "ai-gateway-organization-wallet"
LEDGER_ENTRIES_PER_PAGE = 50
LEDGER_CURSOR_PARAM = "cursor"
LAST_30_DAYS = "last-30-days"
THIS_MONTH = "this-month"
LAST_MONTH = "last-month"
WALLET_PERIODS = {
    LAST_30_DAYS: "Last 30 days",
    THIS_MONTH: "This calendar month",
    LAST_MONTH: "Last calendar month",
}

_ACCESS_MESSAGES = {
    TeamAccessAction.ENABLE: (
        "Enabled AI gateway access for project '{name}'.",
        "Project '{name}' was already enabled.",
    ),
    TeamAccessAction.REVOKE: (
        "Revoked AI gateway access for project '{name}'.",
        "Project '{name}' was already revoked.",
    ),
    TeamAccessAction.UNREVOKE: (
        "Cleared the AI gateway revoke for project '{name}'.",
        "Project '{name}' was not revoked.",
    ),
}


class AddCreditForm(forms.Form):
    amount_usd = forms.DecimalField(label="Amount (USD)", min_value=Decimal("0.01"), decimal_places=2)
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), help_text="Shown in the top-up history.")


class TeamAccessHandler:
    def __init__(self, action: TeamAccessAction) -> None:
        self.action = action

    def __call__(self, request: HttpRequest, obj: Model, form: forms.Form | None) -> HttpResponse | None:
        assert isinstance(obj, Team)
        change = api.change_team_access(obj.pk, self.action)
        changed_message, unchanged_message = _ACCESS_MESSAGES[self.action]
        if change.changed:
            messages.success(request, changed_message.format(name=obj.name))
        else:
            messages.info(request, unchanged_message.format(name=obj.name))
        return None


def add_credit(request: HttpRequest, obj: Model, form: forms.Form | None) -> HttpResponse | None:
    assert isinstance(obj, Team) and form is not None
    try:
        result = api.add_team_credit(
            obj.pk,
            form.cleaned_data["amount_usd"],
            form.cleaned_data["reason"],
            form_nonce=request.POST.get("form_nonce") or str(uuid.uuid4()),
            actor=cast(User, request.user),
            was_impersonated=is_impersonated(request),
        )
    except TeamCreditRefused as refused:
        messages.error(request, refused.detail)
        return HttpResponse(status=400)
    if result.duplicate:
        messages.info(
            request,
            f"Idempotent replay, no new credit. Organization balance for project '{obj.name}': ${result.balance_usd}.",
        )
    else:
        messages.success(
            request,
            f"Added ${result.amount_usd} to the organization of project '{obj.name}'. "
            f"Organization balance, shared by its projects: ${result.balance_usd}.",
        )
    return None


@console.register_panel
class AIGatewayPanel(Panel):
    record = "team"
    key = "ai-gateway"
    title = "AI gateway"
    owner = AI_GATEWAY
    operation_keys = frozenset({"add-credit", "enable", "revoke", "clear-revoke"})

    def facts(self, obj: Model) -> list[Fact]:
        assert isinstance(obj, Team)
        if obj.llm_gateway_revoked_at:
            access = Fact(label="Access", value="Revoked", tone=Tone.DESTRUCTIVE)
        elif obj.llm_gateway_enabled_at:
            access = Fact(label="Access", value="Enrolled", tone=Tone.SUCCESS)
        else:
            access = Fact(label="Access", value="Not enrolled", tone=Tone.DEFAULT)
        facts = [access]
        if obj.llm_gateway_enabled_at:
            facts.append(Fact(label="Enrolled since", value=obj.llm_gateway_enabled_at.strftime("%b %-d, %Y")))
        # The balance is a blocking call to the gateway, so the team page links to the organization's wallet, which
        # all its projects share, and shows the local top-up log instead.
        facts.append(
            Fact(
                label="Wallet",
                value="Organization balance and ledger entries",
                href=_organization_wallet_url(obj.organization_id),
            )
        )
        for top_up in api.recent_team_credits(obj.pk, RECENT_TOP_UPS):
            facts.append(
                Fact(
                    label=f"Top-up {top_up.created_at.strftime('%b %-d')}",
                    value=f"${top_up.amount_usd} by {top_up.actor_email or 'unknown'}: {top_up.reason}",
                )
            )
        return facts

    def operations(self, obj: Model) -> list[Operation]:
        assert isinstance(obj, Team)
        operations = [
            Operation(
                key="add-credit",
                label="Add credit",
                handler=add_credit,
                description="Adds USD credit to the organization's gateway balance, which all its projects share.",
                form_class=AddCreditForm,
            )
        ]
        if obj.llm_gateway_enabled_at is None:
            operations.append(
                Operation(
                    key="enable",
                    label="Enable access",
                    handler=TeamAccessHandler(TeamAccessAction.ENABLE),
                    description="Lets the project send requests through the AI gateway.",
                )
            )
        if obj.llm_gateway_revoked_at is None:
            operations.append(
                Operation(
                    key="revoke",
                    label="Revoke access",
                    handler=TeamAccessHandler(TeamAccessAction.REVOKE),
                    danger=True,
                    description="Blocks the project's gateway requests until the revoke is cleared.",
                    form_class=ReasonForm,
                    undo_hint="To undo, use Clear revoke in the AI gateway panel.",
                )
            )
        else:
            operations.append(
                Operation(
                    key="clear-revoke",
                    label="Clear revoke",
                    handler=TeamAccessHandler(TeamAccessAction.UNREVOKE),
                    description="Lets the project's gateway requests through again.",
                )
            )
        return operations


def _organization_wallet_url(organization_id: object) -> str:
    return reverse(
        RECORD_TYPES["organization"].tool_url_name,
        kwargs={"pk": organization_id, "tool_key": ORGANIZATION_WALLET_TOOL_KEY},
    )


@console.register_tool
class AIGatewayWalletTool(ConsoleTool):
    """Links to a project's wallet keep working. The wallet is now the wallet of the project's organization."""

    key = WALLET_TOOL_KEY
    title = "AI gateway wallet"
    owner = AI_GATEWAY
    group = "Billing"
    description = "Opens the AI gateway wallet of a project's organization."
    subject = "team"

    def app_page(self, request: HttpRequest) -> HttpResponse | None:
        team = self.subject_of(request)
        if team is None:
            return None
        assert isinstance(team, Team)
        return HttpResponseRedirect(_organization_wallet_url(team.organization_id))

    def page(self, request: HttpRequest) -> Page:
        return Page(
            blocks=(
                Notice(
                    text="A project's AI gateway wallet is the wallet of its organization. "
                    "Open it from the AI gateway panel on the organization's page.",
                    link_text="Find an organization",
                    href="/admin/console/",
                ),
            )
        )


@console.register_panel
class AIGatewayOrganizationPanel(Panel):
    record = "organization"
    key = "ai-gateway"
    title = "AI gateway"
    owner = AI_GATEWAY

    def facts(self, obj: Model) -> list[Fact]:
        access = api.organization_access(str(obj.pk))
        teams = "team" if access.teams == 1 else "teams"
        return [
            Fact(label="Access", value=f"{access.enrolled} of {access.teams} {teams} enrolled"),
            # The balance is a blocking call to the gateway, so the organization page links to it.
            Fact(
                label="Wallet",
                value="Balance, spend by product, and ledger entries",
                href=_organization_wallet_url(obj.pk),
            ),
        ]


class WalletPeriodForm(forms.Form):
    period = forms.ChoiceField(
        label="Period", choices=list(WALLET_PERIODS.items()), required=False, initial=LAST_30_DAYS
    )


@frozen
class WalletDays:
    """The UTC days [start, end) of a wallet period."""

    start: date
    end: date


def _period_days(period: str, today: date) -> WalletDays:
    """Today counts, so a period that reaches it ends tomorrow."""
    this_month = today.replace(day=1)
    tomorrow = today + timedelta(days=1)
    if period == THIS_MONTH:
        return WalletDays(start=this_month, end=tomorrow)
    if period == LAST_MONTH:
        return WalletDays(start=(this_month - timedelta(days=1)).replace(day=1), end=this_month)
    return WalletDays(start=today - timedelta(days=29), end=tomorrow)


def _usd(amount: Decimal) -> str:
    sign = "-" if amount < 0 else ""
    if 0 < abs(amount) < Decimal("0.01"):
        return f"{sign}<$0.01"
    return f"{sign}${abs(amount):,.2f}"


_LEDGER_KINDS = {
    "debit": "Debit",
    "topup": "Top-up",
    "adjustment": "Adjustment",
    "refund": "Refund",
    "reversal": "Reversal",
}
_LEDGER_POOLS = {"prepaid": "Balance"}
_NONE = Cell(text="None", muted=True)


def _ledger_usd(amount: Decimal) -> str:
    """One request costs a fraction of a cent, so an amount that is not whole cents shows the ledger's six places."""
    places = 2 if amount == amount.quantize(Decimal("0.01")) else 6
    return f"${amount:,.{places}f}"


def _ledger_row(entry: OrganizationLedgerEntry) -> Row:
    kind = _LEDGER_KINDS.get(entry.kind, entry.kind)
    is_debit = entry.kind == "debit"
    return Row(
        cells=(
            Cell(text=entry.when.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")),
            Cell(text=f"{kind}, {entry.charge_kind}" if is_debit and entry.charge_kind else kind),
            Cell(text="Organization", muted=True)
            if entry.team_id is None
            else Cell(text=str(entry.team_id), href=reverse("admin_console_team", kwargs={"pk": entry.team_id})),
            # Only a debit is paid from a pool. Every other kind moves the balance itself.
            Cell(text=_LEDGER_POOLS.get(entry.pool_type, entry.pool_type)) if is_debit and entry.pool_type else _NONE,
            Cell(text=_ledger_usd(entry.amount_usd)),
            _NONE if entry.list_cost_usd is None else Cell(text=_ledger_usd(entry.list_cost_usd)),
            _NONE if entry.reference is None else Cell(text=entry.reference, mono=True),
        )
    )


@console.register_tool
class AIGatewayOrganizationWalletTool(ConsoleTool):
    key = ORGANIZATION_WALLET_TOOL_KEY
    title = "AI gateway organization wallet"
    owner = AI_GATEWAY
    group = "Billing"
    description = "One organization's AI balance, spend, and ledger entries."
    subject = "organization"

    def page(self, request: HttpRequest) -> Page:
        if not api.control_plane_enabled(cast(User, request.user)):
            return Page(
                blocks=(
                    Notice(
                        text="The organization wallet is not turned on for your account. "
                        "Ask the AI gateway team for access."
                    ),
                )
            )
        organization = self.subject_of(request)
        if organization is None:
            return Page(
                blocks=(
                    Notice(
                        text="Open an organization's wallet from the AI gateway panel on its page.",
                        link_text="Find an organization",
                        href="/admin/console/",
                    ),
                )
            )
        form = WalletPeriodForm(request.GET if "period" in request.GET else None)
        filters = Filters(
            form=form,
            groups=(FieldGroup(title="Period", field_names=("period",)),),
            submit_label="Show period",
            compact=True,
        )
        period = LAST_30_DAYS
        if form.is_bound:
            if not form.is_valid():
                return Page(blocks=(filters,))
            period = form.cleaned_data["period"] or LAST_30_DAYS
        days = _period_days(period, datetime.now(UTC).date())
        organization_url = RECORD_TYPES["organization"].url(organization)
        try:
            wallet = api.organization_wallet(str(organization.pk), days.start, days.end)
        except OrganizationWalletUnavailable as unavailable:
            return Page(
                blocks=(
                    filters,
                    Notice(text=unavailable.detail, link_text="Back to the organization", href=organization_url),
                )
            )
        last_day = days.end - timedelta(days=1)
        blocks: list[Block] = [
            filters,
            Notice(
                text=f"{WALLET_PERIODS[period]}: {days.start.strftime('%b %-d, %Y')} to "
                f"{last_day.strftime('%b %-d, %Y')}, in UTC days. The balance is the balance now.",
                link_text="Back to the organization",
                href=organization_url,
            ),
            Stats(
                items=(
                    Stat(label="Balance", value=_usd(wallet.balance_usd)),
                    Stat(label="Charged", value=_usd(wallet.charged_usd)),
                    Stat(label="Free allocation used", value=_usd(wallet.free_usd)),
                )
            ),
            Table(
                title="Spend by product",
                columns=("Product", "Charged", "Free allocation", "List cost"),
                rows=tuple(
                    Row(
                        cells=(
                            Cell(text=product.product),
                            Cell(text=_usd(product.charged_usd)),
                            Cell(text=_usd(product.free_usd)),
                            # Free allocation is the list cost that was not charged, and the gateway charges no
                            # markup, so the two add up to list cost.
                            Cell(text=_usd(product.charged_usd + product.free_usd)),
                        )
                    )
                    for product in wallet.products
                ),
                numeric_columns=(1, 2, 3),
                empty_text="No spend in this period.",
            ),
        ]
        if wallet.truncated:
            blocks.append(
                Notice(
                    text=f"The table shows the {len(wallet.products)} products with the most spend. "
                    "Charged and Free allocation used cover every product."
                )
            )
        blocks.extend(self._ledger_blocks(request, str(organization.pk), period))
        return Page(blocks=tuple(blocks))

    def _ledger_blocks(self, request: HttpRequest, organization_id: str, period: str) -> list[Block]:
        """The ledger pages by the gateway's cursor, which gives no total and no way back, so the links under the
        table open the next older page and the newest one."""
        cursor = request.GET.get(LEDGER_CURSOR_PARAM, "").strip() or None

        def page_url(older_than: str | None) -> str:
            query = QueryDict(mutable=True)
            query["period"] = period
            if older_than:
                query[LEDGER_CURSOR_PARAM] = older_than
            return f"{self.path(request)}?{query.urlencode()}"

        links = [Link(label="Newest entries", href=page_url(None))] if cursor else []
        try:
            ledger = api.organization_ledger(organization_id, LEDGER_ENTRIES_PER_PAGE, cursor)
        except OrganizationWalletUnavailable as unavailable:
            blocks: list[Block] = [Notice(text=unavailable.detail)]
        else:
            blocks = [
                Table(
                    title="Recent ledger entries",
                    columns=("When", "Kind", "Team", "Paid from", "Amount", "List cost", "Reference"),
                    rows=tuple(_ledger_row(entry) for entry in ledger.entries),
                    numeric_columns=(4, 5),
                    empty_text="No older ledger entries." if cursor else "No ledger entries yet.",
                )
            ]
            if ledger.next_cursor:
                links.append(Link(label="Older entries", href=page_url(ledger.next_cursor)))
        if links:
            blocks.append(Links(items=tuple(links)))
        return blocks


# Old Django admin URLs of team actions that moved. Staff keep bookmarks to them, query parameters included.
for old, target in {
    "add-ai-gateway-credit": "ai-gateway/add-credit/",
    "enable-ai-gateway": "#panel-ai-gateway",
    "revoke-ai-gateway": "#panel-ai-gateway",
    "clear-ai-gateway-revoke": "#panel-ai-gateway",
}.items():
    console.register_moved_action(old_path=f"admin/posthog/team/<int:pk>/{old}/", record="team", target=target)
console.register_moved_page(
    old_path="admin/posthog/team/<int:pk>/ai-gateway-wallet/",
    title="The AI gateway wallet",
    url="/admin/console/projects/{pk}/tools/ai-gateway-wallet/",
)
