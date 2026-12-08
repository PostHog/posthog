import re
from datetime import UTC, date, datetime
from html import unescape
from typing import Any

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.llm.gateway_internal_client import (
    AdminAction,
    AdminActionsPage,
    AIGatewayInternalError,
    AIGatewayNotConfigured,
    LedgerEntry,
    OrgLedgerPage,
    OrgLedgerRow,
    OrgProductSpend,
    OrgSpend,
    PricingPolicy,
    Wallet,
)
from posthog.models.team import Team

from products.ai_gateway.backend.facade.contracts import TeamCreditAdded, TeamCreditRefused


def _ledger_row(kind: str, reference: str | None, team_id: int | None = None, **fields: str) -> OrgLedgerRow:
    return OrgLedgerRow(
        when=fields.get("when", "2026-11-01T09:00:00Z"),
        kind=kind,
        team_id=team_id,
        amount_usd=fields.get("amount_usd", "1"),
        list_cost_usd=fields.get("list_cost_usd"),
        charge_kind="tokens",
        pool_type="prepaid",
        reference=reference,
    )


NO_SPEND = OrgSpend(balance_usd="12", spend_usd="0", free_usd="0", products=[], truncated=False)


class TestAIGatewayConsole(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)
        control_plane = patch("products.ai_gateway.backend.logic.feature_enabled_or_false", return_value=True)
        self.control_plane_flag = control_plane.start()
        self.addCleanup(control_plane.stop)
        ledger = patch(
            "posthog.llm.gateway_internal_client.get_org_ledger",
            return_value=OrgLedgerPage(rows=[], next_cursor=None),
        )
        self.get_org_ledger = ledger.start()
        self.addCleanup(ledger.stop)

    def test_the_team_page_links_to_the_wallet_tool(self) -> None:
        content = self.client.get(f"/admin/console/projects/{self.team.pk}/").content.decode()

        assert f"/admin/console/projects/{self.team.pk}/tools/ai-gateway-wallet/" in content

    @patch("products.ai_gateway.backend.facade.api.add_team_credit")
    def test_a_double_submitted_credit_form_reuses_its_idempotency_key(self, add_credit: MagicMock) -> None:
        add_credit.return_value = TeamCreditAdded(
            entry_id="entry-1", amount_usd="25", balance_usd="25", duplicate=False
        )
        form = self.client.get(f"/admin/console/projects/{self.team.pk}/ai-gateway/add-credit/").content.decode()
        nonce = re.search(r'name="form_nonce" value="([^"]+)"', form)
        assert nonce is not None

        for _ in range(2):
            self.client.post(
                f"/admin/console/projects/{self.team.pk}/ai-gateway/add-credit/",
                {"amount_usd": "25", "reason": "Outage goodwill", "form_nonce": nonce.group(1)},
            )

        nonces = {call.kwargs["form_nonce"] for call in add_credit.call_args_list}
        assert add_credit.call_count == 2
        assert nonces == {nonce.group(1)}

    @parameterized.expand(
        [
            ("old_django_admin_page", "/admin/posthog/team/{team}/ai-gateway-wallet/"),
            ("team_wallet_tool", "/admin/console/projects/{team}/tools/ai-gateway-wallet/"),
        ]
    )
    def test_a_team_wallet_link_opens_the_wallet_of_the_teams_organization(self, _name: str, path: str) -> None:
        with patch("posthog.llm.gateway_internal_client.get_org_spend", return_value=NO_SPEND):
            response = self.client.get(path.format(team=self.team.pk), follow=True)

        assert response.redirect_chain[-1] == (self._organization_wallet_url(), 302)
        assert "Recent ledger entries" in response.content.decode()

    @parameterized.expand(
        [
            (
                "balance_and_ledger",
                Wallet(
                    team_id=0,
                    known=True,
                    has_ledger=True,
                    balance="9.500000",
                    recent=[LedgerEntry("2026-06-01", "topup", "funding", "prepaid", "10.000000", "ref-1")],
                ),
                ["Balance: $9.500000", "ref-1"],
            ),
            (
                "no_gateway_account",
                Wallet(team_id=0, known=False, has_ledger=True, balance=None, recent=[]),
                ["no gateway account yet", "No ledger entries yet."],
            ),
            ("not_configured", AIGatewayNotConfigured(), ["not configured in this region"]),
            ("gateway_fails", AIGatewayInternalError("boom"), ["The wallet is unavailable: boom"]),
        ]
    )
    def test_staff_without_the_control_plane_flag_keep_the_team_wallet(
        self, _name: str, wallet: Wallet | Exception, expected: list[str]
    ) -> None:
        self.control_plane_flag.return_value = False
        with patch("posthog.llm.gateway_internal_client.get_wallet", side_effect=[wallet]) as get_wallet:
            response = self.client.get(f"/admin/posthog/team/{self.team.pk}/ai-gateway-wallet/", follow=True)

        assert response.redirect_chain == [(f"/admin/console/projects/{self.team.pk}/tools/ai-gateway-wallet/", 302)]
        get_wallet.assert_called_once_with(self.team.pk)
        self.get_org_ledger.assert_not_called()
        content = response.content.decode()
        for text in expected:
            assert text in content

    def test_the_team_wallet_tool_without_a_team_says_where_the_wallet_is(self) -> None:
        response = self.client.get("/admin/console/tools/ai-gateway-wallet/")

        assert response.status_code == 200
        assert "from the AI gateway panel on the project" in response.content.decode()

    def test_the_organization_page_counts_enrolled_teams_and_links_to_the_wallet(self) -> None:
        self.team.llm_gateway_enabled_at = datetime(2026, 1, 1, tzinfo=UTC)
        self.team.save()
        Team.objects.create(organization=self.organization, name="Never enrolled")
        revoked = Team.objects.create(organization=self.organization, name="Revoked")
        Team.objects.filter(pk=revoked.pk).update(
            llm_gateway_enabled_at=datetime(2026, 1, 1, tzinfo=UTC),
            llm_gateway_revoked_at=datetime(2026, 2, 1, tzinfo=UTC),
        )

        content = self.client.get(f"/admin/console/organizations/{self.organization.pk}/").content.decode()

        assert "1 of 3 teams enrolled" in content
        assert self._organization_wallet_url() in content

    def test_the_organization_wallet_without_an_organization_links_to_the_search(self) -> None:
        with patch("posthog.llm.gateway_internal_client.get_org_spend") as get_org_spend:
            content = self.client.get("/admin/console/tools/ai-gateway-organization-wallet/").content.decode()

        assert "Open an organization&#x27;s wallet" in content
        assert 'href="/admin/console/"' in content
        assert "Find an organization" in content
        get_org_spend.assert_not_called()

    def test_the_organization_wallet_refuses_a_period_it_does_not_offer(self) -> None:
        with patch("posthog.llm.gateway_internal_client.get_org_spend") as get_org_spend:
            content = self.client.get(self._organization_wallet_url(), {"period": "all-time"}).content.decode()

        assert "Select a valid choice" in content
        get_org_spend.assert_not_called()

    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_the_organization_wallet_reads_an_empty_period_as_the_last_30_days(self) -> None:
        spend = OrgSpend(balance_usd="0", spend_usd="0", free_usd="0", products=[], truncated=False)
        with patch("posthog.llm.gateway_internal_client.get_org_spend", return_value=spend) as get_org_spend:
            self.client.get(self._organization_wallet_url(), {"period": ""})

        get_org_spend.assert_called_once_with(str(self.organization.pk), date(2026, 2, 14), date(2026, 3, 16))

    def test_the_organization_wallet_is_closed_to_staff_without_the_control_plane_flag(self) -> None:
        self.control_plane_flag.return_value = False
        with patch("posthog.llm.gateway_internal_client.get_org_spend") as get_org_spend:
            response = self.client.get(self._organization_wallet_url())
            content = response.content.decode()

        assert response.status_code == 200
        assert "not turned on for your account" in content
        assert "Recent ledger entries" not in content
        assert self.control_plane_flag.call_args.args[:2] == ("ai-gateway-control-plane", str(self.user.distinct_id))
        get_org_spend.assert_not_called()
        self.get_org_ledger.assert_not_called()

    def _organization_wallet_url(self) -> str:
        return f"/admin/console/organizations/{self.organization.pk}/tools/ai-gateway-organization-wallet/"

    @parameterized.expand(
        [
            ("no_period", {}, date(2026, 2, 14), date(2026, 3, 16), "Feb 14, 2026 to Mar 15, 2026"),
            (
                "this_month",
                {"period": "this-month"},
                date(2026, 3, 1),
                date(2026, 3, 16),
                "Mar 1, 2026 to Mar 15, 2026",
            ),
            ("last_month", {"period": "last-month"}, date(2026, 2, 1), date(2026, 3, 1), "Feb 1, 2026 to Feb 28, 2026"),
        ]
    )
    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_the_organization_wallet_shows_balance_and_spend_by_product(
        self, _name: str, query: dict[str, str], start: date, end: date, days: str
    ) -> None:
        spend = OrgSpend(
            balance_usd="-1234.500000",
            spend_usd="80.250000",
            free_usd="5.000000",
            products=[
                OrgProductSpend(product="posthog_code", spend_usd="80.000000", free_usd="5.000000"),
                OrgProductSpend(product="signals", spend_usd="0.004000", free_usd="0.000000"),
            ],
            truncated=True,
        )
        with patch("posthog.llm.gateway_internal_client.get_org_spend", return_value=spend) as get_org_spend:
            content = self.client.get(self._organization_wallet_url(), query).content.decode()

        get_org_spend.assert_called_once_with(str(self.organization.pk), start, end)
        for text in [
            days,
            "-$1,234.50",
            "$80.25",
            # posthog_code: charged, free allocation, and list cost as their sum.
            "$80.00",
            "$5.00",
            "$85.00",
            # signals: charged under one cent.
            "&lt;$0.01",
            "2 products with the most spend",
            f"/admin/console/tools/ai-gateway-change-log/?tool=wallet-credits&amp;target={self.organization.pk}",
        ]:
            assert text in content, text

    @parameterized.expand(
        [
            ("not_configured", AIGatewayNotConfigured(), "not configured in this region"),
            ("spend_read_fails", AIGatewayInternalError("boom"), "The wallet is unavailable: boom"),
            (
                "amount_is_not_a_number",
                OrgSpend(balance_usd="lots", spend_usd="0", free_usd="0", products=[], truncated=False),
                "balance_usd is not a decimal",
            ),
        ]
    )
    def test_the_organization_wallet_says_why_it_is_unavailable(
        self, _name: str, spend: OrgSpend | Exception, expected: str
    ) -> None:
        with patch("posthog.llm.gateway_internal_client.get_org_spend", side_effect=[spend]):
            response = self.client.get(self._organization_wallet_url())

        assert response.status_code == 200
        content = response.content.decode()
        assert expected in content
        assert "Back to the organization" in content

    def test_the_organization_wallet_lists_ledger_entries_and_pages_to_older_ones(self) -> None:
        pages = {
            None: OrgLedgerPage(
                rows=[
                    _ledger_row(
                        "debit",
                        "42:req-1",
                        team_id=self.team.pk,
                        when="2026-11-02T10:00:00.123456Z",
                        amount_usd="0.004828",
                        list_cost_usd="0.3",
                    ),
                    _ledger_row("topup", None, amount_usd="1250"),
                ],
                next_cursor="c 1",
            ),
            "c 1": OrgLedgerPage(rows=[_ledger_row("refund", "refund:older")], next_cursor=None),
        }
        self.get_org_ledger.side_effect = lambda _org_id, _limit, cursor: pages[cursor]

        with patch("posthog.llm.gateway_internal_client.get_org_spend", return_value=NO_SPEND):
            first = self.client.get(self._organization_wallet_url(), {"period": "this-month"}).content.decode()
            older_url = re.search(r'href="([^"]*cursor=[^"]*)"', first)
            assert older_url is not None
            second = self.client.get(older_url.group(1).replace("&amp;", "&")).content.decode()

        for text in [
            "2026-11-02 10:00:00 UTC",
            "Debit, tokens",
            f'href="/admin/console/projects/{self.team.pk}/"',
            "Balance",
            "$0.004828",
            "$0.30",
            "42:req-1",
            "Top-up",
            "Organization",
            "$1,250.00",
            "Older entries",
        ]:
            assert text in first, text
        assert "refund:older" not in first
        assert self.get_org_ledger.call_args.args == (str(self.organization.pk), 50, "c 1")
        assert "refund:older" in second
        assert "42:req-1" not in second and "$1,250.00" not in second
        assert "Older entries" not in second
        assert f"{self._organization_wallet_url()}?period=this-month" in second
        assert "Newest entries" in second

    @parameterized.expand(
        [
            (
                "not_deployed_or_failing",
                AIGatewayInternalError("organization ledger read failed: HTTP 404"),
                "HTTP 404",
            ),
            (
                "amount_is_not_a_number",
                OrgLedgerPage(rows=[_ledger_row("debit", "r", amount_usd="lots")], next_cursor=None),
                "amount_usd is not a decimal, got &#x27;lots&#x27;",
            ),
            (
                "when_is_not_a_time",
                OrgLedgerPage(rows=[_ledger_row("debit", "r", when="yesterday")], next_cursor=None),
                "when is not RFC3339, got &#x27;yesterday&#x27;",
            ),
            (
                "when_is_out_of_range",
                OrgLedgerPage(rows=[_ledger_row("debit", "r", when="0001-01-01T00:00:00+01:00")], next_cursor=None),
                "when is out of range, got &#x27;0001-01-01T00:00:00+01:00&#x27;",
            ),
        ]
    )
    def test_the_organization_wallet_shows_the_balance_when_the_ledger_is_unavailable(
        self, _name: str, ledger: OrgLedgerPage | Exception, expected: str
    ) -> None:
        self.get_org_ledger.side_effect = [ledger]
        with patch("posthog.llm.gateway_internal_client.get_org_spend", return_value=NO_SPEND):
            response = self.client.get(self._organization_wallet_url())

        assert response.status_code == 200
        content = response.content.decode()
        assert "$12.00" in content
        assert "Ledger entries are unavailable" in content
        assert expected in content
        assert "Recent ledger entries" not in content

    PRODUCTS_URL = "/admin/console/tools/ai-gateway-products/"

    @staticmethod
    def _table_rows(content: str) -> list[list[str]]:
        body = content.split("<tbody", 1)[1].split("</tbody>", 1)[0]
        return [
            [unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in re.findall(r"<td.*?</td>", row, re.S)]
            for row in re.findall(r"<tr.*?</tr>", body, re.S)
        ]

    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_the_products_tool_shows_rule_price_and_cost_by_product(self) -> None:
        policies = [
            PricingPolicy(product="alpha_product", kind="percentage", rate_bps=0),
            PricingPolicy(product="beta_product", kind="percentage", rate_bps=250),
        ]
        usage = [
            {"keys": {"product": "alpha_product"}, "requests": 12, "charged_usd": "42.18", "list_usd": "50"},
            {"keys": {"product": None}, "requests": 3, "charged_usd": "0", "list_usd": "3.5"},
            {"keys": {"product": "gamma_product"}, "requests": 40, "charged_usd": "1100.004", "list_usd": "0.004"},
        ]
        with (
            patch("posthog.llm.gateway_internal_client.get_pricing_policies", return_value=policies),
            patch("posthog.llm.gateway_internal_client.get_usage_report_rows", return_value=usage) as get_rows,
        ):
            content = self.client.get(self.PRODUCTS_URL, {"period": "last-month"}).content.decode()

        get_rows.assert_called_once_with(
            {"group_by": "product", "from": "2026-02-01T00:00:00Z", "to": "2026-03-01T00:00:00Z"}
        )
        assert self._table_rows(content) == [
            ["gamma_product", "None", "$1,100.00", "<$0.01"],
            ["alpha_product", "Cost + 0%", "$42.18", "$50.00"],
            ["beta_product", "Cost + 2.5%", "$0.00", "$0.00"],
            ["unattributed", "None", "$0.00", "$3.50"],
        ]
        assert "Feb 1, 2026 to Feb 28, 2026" in content
        # The totals over every row: price, then cost.
        assert "$1,142.18" in content
        assert "$53.50" in content
        assert "/admin/console/tools/ai-gateway-change-log/?tool=products" in content

    def test_the_products_tool_is_closed_to_staff_without_the_control_plane_flag(self) -> None:
        self.control_plane_flag.return_value = False
        with (
            patch("posthog.llm.gateway_internal_client.get_pricing_policies") as get_policies,
            patch("posthog.llm.gateway_internal_client.get_usage_report_rows") as get_rows,
        ):
            content = self.client.get(self.PRODUCTS_URL).content.decode()

        assert "not turned on for your account" in content
        assert self.control_plane_flag.call_args.args[:2] == ("ai-gateway-control-plane", str(self.user.distinct_id))
        get_policies.assert_not_called()
        get_rows.assert_not_called()

    @parameterized.expand(
        [
            ("not_configured", AIGatewayNotConfigured(), [], "not configured in this region"),
            (
                "policies_read_fails",
                AIGatewayInternalError("policies down"),
                [],
                "The products report is unavailable: policies down",
            ),
            (
                "usage_read_fails",
                [],
                AIGatewayInternalError("usage down"),
                "The products report is unavailable: usage down",
            ),
            (
                "amount_is_not_a_number",
                [],
                [{"keys": {"product": "alpha_product"}, "charged_usd": "lots", "list_usd": "0"}],
                "charged_usd is not a decimal",
            ),
            (
                "amount_is_not_finite",
                [],
                [{"keys": {"product": "alpha_product"}, "charged_usd": "0", "list_usd": "NaN"}],
                "list_usd is not a decimal",
            ),
            (
                "row_has_no_product_key",
                [],
                [{"keys": {}, "charged_usd": "1", "list_usd": "1"}],
                "usage report row had no product key",
            ),
        ]
    )
    def test_the_products_tool_says_why_it_is_unavailable(
        self,
        _name: str,
        policies: list[PricingPolicy] | Exception,
        usage: list[dict[str, Any]] | Exception,
        expected: str,
    ) -> None:
        with (
            patch("posthog.llm.gateway_internal_client.get_pricing_policies", side_effect=[policies]),
            patch("posthog.llm.gateway_internal_client.get_usage_report_rows", side_effect=[usage]),
        ):
            response = self.client.get(self.PRODUCTS_URL)

        assert response.status_code == 200
        content = response.content.decode()
        assert expected in content
        assert "<tbody" not in content

    @patch(
        "products.ai_gateway.backend.facade.api.add_team_credit",
        side_effect=TeamCreditRefused("Failed to add credit: gateway down"),
    )
    def test_a_failed_operation_shows_the_form_again_with_what_staff_typed(self, _add_credit: MagicMock) -> None:
        response = self.client.post(
            f"/admin/console/projects/{self.team.pk}/ai-gateway/add-credit/",
            {"amount_usd": "25", "reason": "Outage goodwill"},
        )

        assert response.status_code == 400
        content = response.content.decode()
        assert "gateway down" in content
        assert "Outage goodwill" in content


CHANGE_LOG_URL = "/admin/console/tools/ai-gateway-change-log/"
LIST_ADMIN_ACTIONS = "posthog.llm.gateway_internal_client.list_admin_actions"
NO_ACTIONS = AdminActionsPage(rows=[], next_cursor=None)
NO_FILTERS = {"action_prefix": "", "actor": "", "target": "", "start": None, "end": None, "limit": 50, "cursor": None}


def _admin_action(seq: int, **fields: str) -> AdminAction:
    values = {
        "when": "2026-03-02T10:05:00Z",
        "actor": "staff@example.com",
        "action": "routing_policy.set",
        "target": "global",
        "status": "applied",
        "reason": "Shift traffic",
        **fields,
    }
    return AdminAction(seq=seq, **values)


class TestAIGatewayChangeLog(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)
        control_plane = patch("products.ai_gateway.backend.logic.feature_enabled_or_false", return_value=True)
        self.control_plane_flag = control_plane.start()
        self.addCleanup(control_plane.stop)

    @parameterized.expand(
        [
            ("no_filters", {}, {}),
            ("every_filter_empty", {"tool": "", "who": "", "target": "", "period": ""}, {}),
            ("tool", {"tool": "provider-rates"}, {"action_prefix": "catalog."}),
            ("rate_limits_tool", {"tool": "rate-limits"}, {"action_prefix": "team.rate_limit"}),
            ("who", {"who": " staff@example.com "}, {"actor": "staff@example.com"}),
            ("target", {"target": "posthog_code"}, {"target": "posthog_code"}),
            ("all_time", {"period": "all-time"}, {}),
            (
                "last_30_days",
                {"period": "last-30-days"},
                {"start": datetime(2026, 2, 14, tzinfo=UTC), "end": datetime(2026, 3, 16, tzinfo=UTC)},
            ),
            (
                "last_90_days",
                {"period": "last-90-days"},
                {"start": datetime(2025, 12, 16, tzinfo=UTC), "end": datetime(2026, 3, 16, tzinfo=UTC)},
            ),
            ("cursor", {"who": "staff@example.com", "cursor": "c1"}, {"actor": "staff@example.com", "cursor": "c1"}),
        ]
    )
    @time_machine.travel("2026-03-15T12:00:00Z", tick=False)
    def test_the_change_log_sends_each_filter_to_the_gateway(
        self, _name: str, query: dict[str, str], expected: dict[str, object]
    ) -> None:
        with patch(LIST_ADMIN_ACTIONS, return_value=NO_ACTIONS) as list_admin_actions:
            content = self.client.get(CHANGE_LOG_URL, query).content.decode()

        list_admin_actions.assert_called_once_with(**{**NO_FILTERS, **expected})
        assert ("No older changes." if "cursor" in query else "No changes match.") in content

    @parameterized.expand([("tool", {"tool": "not-a-tool"}), ("period", {"period": "this-month"})])
    def test_the_change_log_refuses_a_filter_value_it_does_not_offer(self, _name: str, query: dict[str, str]) -> None:
        with patch(LIST_ADMIN_ACTIONS) as list_admin_actions:
            content = self.client.get(CHANGE_LOG_URL, query).content.decode()

        assert "Select a valid choice" in content
        list_admin_actions.assert_not_called()

    def test_the_change_log_shows_applied_and_failed_changes(self) -> None:
        page = AdminActionsPage(
            rows=[
                _admin_action(3),
                _admin_action(
                    2,
                    when="2026-03-01T23:59:00+01:00",
                    action="product_pricing_policy.set",
                    target="posthog_code",
                    status="failed",
                    reason="Contract rate",
                ),
                # The change log has no name for this action, so its gateway name shows.
                _admin_action(1, actor="anonymous", action="team.new_thing.set", target="", reason=""),
            ],
            next_cursor=None,
        )
        with patch(LIST_ADMIN_ACTIONS, return_value=page):
            content = unescape(self.client.get(CHANGE_LOG_URL).content.decode())

        for text in [
            "Mar 2, 2026 10:05 UTC",
            "staff@example.com",
            "Routing policy set",
            "global",
            "Shift traffic",
            "Mar 1, 2026 22:59 UTC",
            "Pricing rule set",
            "posthog_code",
            "Contract rate",
            "team.new_thing.set",
            "The gateway does not check it.",
        ]:
            assert text in content, text
        assert re.search(r"quill-badge--variant-destructive[^>]*>\s*failed\s*<", content)
        assert re.search(r"quill-badge--variant-success[^>]*>\s*applied\s*<", content)
        assert "Older changes" not in content
        assert "Newest changes" not in content

    def test_the_change_log_pages_to_older_changes_and_an_empty_last_page(self) -> None:
        pages = {
            None: AdminActionsPage(rows=[_admin_action(2, reason="newer")], next_cursor="c 1"),
            # The gateway sets a cursor on every full page, so the page after the last change is empty.
            "c 1": AdminActionsPage(rows=[_admin_action(1, reason="older")], next_cursor="c2"),
            "c2": NO_ACTIONS,
        }
        with patch(LIST_ADMIN_ACTIONS, side_effect=lambda **filters: pages[filters["cursor"]]) as list_admin_actions:
            first = unescape(self.client.get(CHANGE_LOG_URL, {"who": "staff@example.com"}).content.decode())
            older_url = re.search(r'href="([^"]*cursor=[^"]*)"', first)
            assert older_url is not None
            second = unescape(self.client.get(older_url.group(1)).content.decode())
            last_url = re.search(r'href="([^"]*cursor=c2[^"]*)"', second)
            assert last_url is not None
            last = unescape(self.client.get(last_url.group(1)).content.decode())

        assert [call.kwargs["cursor"] for call in list_admin_actions.call_args_list] == [None, "c 1", "c2"]
        assert {call.kwargs["actor"] for call in list_admin_actions.call_args_list} == {"staff@example.com"}
        assert "newer" in first and "Newest changes" not in first
        assert "older" in second and "newer" not in second
        assert f'href="{CHANGE_LOG_URL}?who=staff%40example.com"' in second
        assert "No older changes." in last
        assert "Newest changes" in last and "Older changes" not in last

    @parameterized.expand(
        [
            ("not_configured", AIGatewayNotConfigured(), "not configured in this region"),
            (
                "gateway_502",
                AIGatewayInternalError("admin actions read failed: failed to list actions"),
                "The change log is unavailable: admin actions read failed: failed to list actions",
            ),
            (
                "timeout",
                AIGatewayInternalError("admin actions read failed: timed out"),
                "The change log is unavailable: admin actions read failed: timed out",
            ),
            (
                "when_is_not_a_time",
                AdminActionsPage(rows=[_admin_action(1, when="yesterday")], next_cursor=None),
                "when is not RFC3339, got 'yesterday'",
            ),
            (
                "when_is_out_of_range",
                AdminActionsPage(rows=[_admin_action(1, when="0001-01-01T00:00:00+01:00")], next_cursor=None),
                "when is out of range, got '0001-01-01T00:00:00+01:00'",
            ),
        ]
    )
    def test_the_change_log_says_why_it_is_unavailable(
        self, _name: str, result: AdminActionsPage | Exception, expected: str
    ) -> None:
        with patch(LIST_ADMIN_ACTIONS, side_effect=[result]):
            response = self.client.get(CHANGE_LOG_URL, {"who": "staff@example.com"})

        assert response.status_code == 200
        content = unescape(response.content.decode())
        assert expected in content
        assert 'value="staff@example.com"' in content

    def test_the_change_log_is_closed_to_staff_without_the_control_plane_flag(self) -> None:
        self.control_plane_flag.return_value = False
        with patch(LIST_ADMIN_ACTIONS) as list_admin_actions:
            content = self.client.get(CHANGE_LOG_URL).content.decode()

        assert "not turned on for your account" in content
        assert self.control_plane_flag.call_args.args[:2] == ("ai-gateway-control-plane", str(self.user.distinct_id))
        list_admin_actions.assert_not_called()
