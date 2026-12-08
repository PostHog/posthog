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
    ChangeLogQuery,
    ChangeLogUnavailable,
    OrganizationLedgerEntry,
    OrganizationWalletUnavailable,
    ProductPricingRule,
    ProductUsageUnavailable,
    TeamCreditRefused,
    TeamWallet,
    TeamWalletUnavailable,
)
from products.ai_gateway.backend.facade.enums import TeamAccessAction

AI_GATEWAY = Owner(name="AI gateway", crest="ai-gateway")
RECENT_TOP_UPS = 3
WALLET_TOOL_KEY = "ai-gateway-wallet"
ORGANIZATION_WALLET_TOOL_KEY = "ai-gateway-organization-wallet"
LEDGER_ENTRIES_PER_PAGE = 50
LEDGER_CURSOR_PARAM = "cursor"
PRODUCTS_TOOL_KEY = "ai-gateway-products"
LAST_30_DAYS = "last-30-days"
THIS_MONTH = "this-month"
LAST_MONTH = "last-month"
CHANGE_LOG_TOOL_KEY = "ai-gateway-change-log"
ALL_TIME = "all-time"
LAST_90_DAYS = "last-90-days"
# Period to its label and how many UTC days back it reaches, today included. None is every day.
CHANGE_LOG_PERIODS: dict[str, tuple[str, int | None]] = {
    ALL_TIME: ("All time", None),
    LAST_30_DAYS: ("Last 30 days", 30),
    LAST_90_DAYS: ("Last 90 days", 90),
}
CHANGES_PER_PAGE = 50
CHANGE_LOG_FILTER_FIELDS = ("tool", "who", "target", "period")
CHANGE_LOG_CURSOR_PARAM = "cursor"
_CHANGE_STATUS_TONES = {"applied": Tone.SUCCESS, "failed": Tone.DESTRUCTIVE, "pending": Tone.WARNING}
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
        # The balance is a blocking gateway call, so the page links to the wallet and shows the local top-up log.
        facts.append(
            Fact(
                label="Wallet",
                value="Balance and ledger entries",
                href=AIGatewayWalletTool.url_for(obj),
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


def _change_log_url_for(**filters: str) -> str:
    query = QueryDict(mutable=True)
    query.update(filters)
    return f"{reverse('admin_console_tool', kwargs={'tool_key': CHANGE_LOG_TOOL_KEY})}?{query.urlencode()}"


def _wallet_balance(wallet: TeamWallet) -> str:
    if not wallet.has_ledger:
        return "This region's gateway has no ledger, so there is no wallet to show."
    if not wallet.known:
        return "The project has no gateway account yet. The balance is $0.00 until the first credit or spend."
    return f"Balance: ${wallet.balance_usd}"


@console.register_tool
class AIGatewayWalletTool(ConsoleTool):
    """A project's wallet. Staff with the control plane flag are sent to the wallet of its organization."""

    key = WALLET_TOOL_KEY
    title = "AI gateway wallet"
    owner = AI_GATEWAY
    group = "Billing"
    description = "The gateway balance and recent ledger entries of one project."
    subject = "team"

    def app_page(self, request: HttpRequest) -> HttpResponse | None:
        team = self.subject_of(request)
        # The organization wallet is closed without the flag, so those staff keep the project's own page.
        if team is None or not api.control_plane_enabled(cast(User, request.user)):
            return None
        assert isinstance(team, Team)
        return HttpResponseRedirect(_organization_wallet_url(team.organization_id))

    def page(self, request: HttpRequest) -> Page:
        team = self.subject_of(request)
        if team is None:
            return Page(
                blocks=(Notice(text="Open a project's wallet from the AI gateway panel on the project's page."),)
            )
        team_id = team.pk
        team_url = reverse("admin_console_team", kwargs={"pk": team_id})
        try:
            wallet = api.team_wallet(team_id)
        except TeamWalletUnavailable as unavailable:
            return Page(blocks=(Notice(text=unavailable.detail, link_text="Back to the project", href=team_url),))
        blocks: list[Notice | Table] = [
            Notice(text=f"Project {team_id}. {_wallet_balance(wallet)}", link_text="Back to the project", href=team_url)
        ]
        if wallet.has_ledger:
            blocks.append(
                Table(
                    columns=("When", "Kind", "Amount", "Reference"),
                    rows=tuple(
                        Row(
                            cells=(
                                Cell(text=entry.when),
                                Cell(text=entry.kind),
                                Cell(text=entry.amount),
                                Cell(text=entry.reference, mono=True),
                            )
                        )
                        for entry in wallet.recent
                    ),
                    empty_text="No ledger entries yet.",
                )
            )
        return Page(blocks=tuple(blocks))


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


def _period_filter(request: HttpRequest) -> tuple[Filters, str | None]:
    """The period filter and its period, which is None when the request names one the filter does not offer."""
    form = WalletPeriodForm(request.GET if "period" in request.GET else None)
    filters = Filters(
        form=form,
        groups=(FieldGroup(title="Period", field_names=("period",)),),
        submit_label="Show period",
        compact=True,
    )
    if not form.is_bound:
        return filters, LAST_30_DAYS
    if not form.is_valid():
        return filters, None
    return filters, form.cleaned_data["period"] or LAST_30_DAYS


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
            # Only a debit is paid from a pool.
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
        filters, period = _period_filter(request)
        if period is None:
            return Page(blocks=(filters,))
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
        blocks.append(
            Links(
                items=(
                    Link(
                        label="Credit changes to this organization",
                        href=_change_log_url_for(tool="wallet-credits", target=str(organization.pk)),
                    ),
                )
            )
        )
        return Page(blocks=tuple(blocks))

    def _ledger_blocks(self, request: HttpRequest, organization_id: str, period: str) -> list[Block]:
        """The gateway's cursor gives no total and no way back, so the links open the next older page and the newest."""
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


class ChangeLogFilterForm(forms.Form):
    tool = forms.ChoiceField(
        label="Tool",
        required=False,
        choices=[("", "All tools"), *((tool.key, tool.label) for tool in api.change_log_tools())],
    )
    who = forms.CharField(label="Who", required=False, max_length=200)
    target = forms.CharField(label="Target", required=False, max_length=200)
    period = forms.ChoiceField(
        label="Period",
        required=False,
        choices=[(period, label) for period, (label, _days) in CHANGE_LOG_PERIODS.items()],
        initial=ALL_TIME,
    )


@console.register_tool
class AIGatewayChangeLogTool(ConsoleTool):
    key = CHANGE_LOG_TOOL_KEY
    title = "AI gateway change log"
    owner = AI_GATEWAY
    group = "AI"
    description = "Every manual staff change to the gateway."

    def page(self, request: HttpRequest) -> Page:
        if not api.control_plane_enabled(cast(User, request.user)):
            return Page(
                blocks=(
                    Notice(
                        text="The change log is not turned on for your account. Ask the AI gateway team for access."
                    ),
                )
            )
        form = ChangeLogFilterForm(
            request.GET if any(name in request.GET for name in CHANGE_LOG_FILTER_FIELDS) else None
        )
        filters = Filters(
            form=form,
            groups=(FieldGroup(title="Filters", field_names=CHANGE_LOG_FILTER_FIELDS),),
            submit_label="Show",
            compact=True,
        )
        chosen: dict[str, str] = {}
        if form.is_bound:
            if not form.is_valid():
                return Page(blocks=(filters,))
            chosen = form.cleaned_data
        days = CHANGE_LOG_PERIODS[chosen.get("period") or ALL_TIME][1]
        today = datetime.now(UTC).date()
        cursor = request.GET.get(CHANGE_LOG_CURSOR_PARAM, "").strip() or None
        columns = ("When", "Who", "Change", "Target", "Status", "Reason")
        links = [Link(label="Newest changes", href=_change_log_url(request, None))] if cursor else []
        try:
            log = api.change_log(
                ChangeLogQuery(
                    limit=CHANGES_PER_PAGE,
                    tool=chosen.get("tool") or None,
                    actor=chosen.get("who", ""),
                    target=chosen.get("target", ""),
                    # Today counts, so a period that reaches it ends tomorrow.
                    start=None if days is None else today - timedelta(days=days - 1),
                    end=None if days is None else today + timedelta(days=1),
                    cursor=cursor,
                )
            )
        except ChangeLogUnavailable as unavailable:
            table = Table(title="Changes", columns=columns, rows=(), empty_text=unavailable.detail)
        else:
            table = Table(
                title="Changes",
                columns=columns,
                rows=tuple(
                    Row(
                        cells=(
                            Cell(text=f"{entry.at:%b %-d, %Y %H:%M} UTC"),
                            Cell(text=entry.actor),
                            Cell(text=entry.change),
                            Cell(text=entry.target, mono=True),
                            Cell(text=entry.status, tone=_CHANGE_STATUS_TONES.get(entry.status)),
                            Cell(text=entry.reason),
                        )
                    )
                    for entry in log.entries
                ),
                empty_text="No older changes." if cursor else "No changes match.",
            )
            if log.next_cursor:
                links.append(Link(label="Older changes", href=_change_log_url(request, log.next_cursor)))
        blocks: list[Block] = [
            filters,
            Notice(
                text="Newest first. Who is the name the caller sent with the change. The gateway does not check it. "
                "Who and Target match the whole value."
            ),
            table,
        ]
        if links:
            blocks.append(Links(items=tuple(links)))
        return Page(blocks=tuple(blocks))


def _change_log_url(request: HttpRequest, cursor: str | None) -> str:
    """The gateway's cursor gives no total and no way back, so the pager links to older changes and to the newest."""
    query = request.GET.copy()
    query.pop(CHANGE_LOG_CURSOR_PARAM, None)
    if cursor:
        query[CHANGE_LOG_CURSOR_PARAM] = cursor
    return f"{request.path}?{query.urlencode()}" if query else request.path


def _pricing_rule(rule: ProductPricingRule | None) -> str:
    if rule is None:
        return "None"
    if rule.kind == "percentage" and rule.rate_bps is not None:
        # normalize() writes a whole rate such as 10 as 1E+1, so "f" is needed to print it as 10.
        return f"Cost + {(Decimal(rule.rate_bps) / 100).normalize():f}%"
    return rule.kind


@console.register_tool
class AIGatewayProductsTool(ConsoleTool):
    key = PRODUCTS_TOOL_KEY
    title = "AI gateway products"
    owner = AI_GATEWAY
    group = "AI"
    description = "The pricing rule, price and cost of each AI product."

    def page(self, request: HttpRequest) -> Page:
        if not api.control_plane_enabled(cast(User, request.user)):
            return Page(
                blocks=(
                    Notice(
                        text="The products report is not turned on for your account. "
                        "Ask the AI gateway team for access."
                    ),
                )
            )
        filters, period = _period_filter(request)
        if period is None:
            return Page(blocks=(filters,))
        days = _period_days(period, datetime.now(UTC).date())
        try:
            products = api.product_usage(days.start, days.end)
        except ProductUsageUnavailable as unavailable:
            return Page(blocks=(filters, Notice(text=unavailable.detail)))
        last_day = days.end - timedelta(days=1)
        return Page(
            blocks=(
                filters,
                Notice(
                    text=f"{WALLET_PERIODS[period]}: {days.start.strftime('%b %-d, %Y')} to "
                    f"{last_day.strftime('%b %-d, %Y')}, in UTC days. Price is what customers were charged. "
                    "Cost is the usage at list price. Usage that a free allocation covered has a price of $0.00 "
                    "and still has a cost."
                ),
                Stats(
                    items=(
                        Stat(label="Price", value=_usd(sum((p.price_usd for p in products), Decimal(0)))),
                        Stat(label="Cost", value=_usd(sum((p.cost_usd for p in products), Decimal(0)))),
                    )
                ),
                Table(
                    columns=("Product", "Pricing rule", "Price", "Cost"),
                    rows=tuple(
                        Row(
                            cells=(
                                Cell(text=product.product or "unattributed"),
                                Cell(text=_pricing_rule(product.pricing_rule)),
                                Cell(text=_usd(product.price_usd)),
                                Cell(text=_usd(product.cost_usd)),
                            )
                        )
                        for product in products
                    ),
                    numeric_columns=(2, 3),
                    empty_text="No usage in this period, and no product has a pricing rule.",
                ),
                Links(items=(Link(label="Pricing rule changes", href=_change_log_url_for(tool="products")),)),
            )
        )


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
