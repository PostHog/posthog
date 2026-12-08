from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from unittest.mock import patch

import httpx

from posthog.llm.gateway_internal_client import (
    ADMIN_ACTOR,
    IDEMPOTENCY_KEY_HEADER,
    INTERNAL_ACTOR_HEADER,
    USAGE_REPORT_TIMEOUT_SECONDS,
    AdminAction,
    AIGatewayInternalError,
    AIGatewayNotConfigured,
    OrgLedgerRow,
    OrgProductSpend,
    PricingPolicy,
    add_credit,
    get_org_ledger,
    get_org_spend,
    get_pricing_policies,
    get_usage_report,
    get_usage_report_rows,
    get_wallet,
    list_admin_actions,
)

ORG_ID = "0190b3a1-1111-7000-8000-000000000001"


def _response(status: int, payload: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=payload or {}, request=httpx.Request("GET", "http://gw"))


def _configured(mock_settings) -> None:
    mock_settings.AI_GATEWAY_INTERNAL_URL = "http://gw"
    mock_settings.AI_GATEWAY_INTERNAL_TOKEN = "tok"


class TestGetWallet:
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_parses_known_team_with_ledger_and_recent(self, mock_settings):
        _configured(mock_settings)
        payload = {
            "team_id": 42,
            "known": True,
            "wallet": {"has_ledger": True, "balance": "9.500000"},
            "recent": [
                {
                    "when": "2026-06-01T00:00:00Z",
                    "kind": "topup",
                    "source": "funding",
                    "destination": "prepaid",
                    "amount": "10.000000",
                    "reference": "admin-topup:42:abc",
                }
            ],
        }
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)) as mock_get:
            wallet = get_wallet(42)

        url = mock_get.call_args.args[0]
        assert url == "http://gw/internal/admin/api/teams/42"
        assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"
        assert wallet.team_id == 42
        assert wallet.known is True
        assert wallet.has_ledger is True
        assert wallet.balance == "9.500000"
        assert len(wallet.recent) == 1
        assert wallet.recent[0].kind == "topup"
        assert wallet.recent[0].amount == "10.000000"

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_no_ledger_backend(self, mock_settings):
        _configured(mock_settings)
        payload = {"team_id": 42, "known": False, "wallet": {"has_ledger": False}}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)):
            wallet = get_wallet(42)
        assert wallet.has_ledger is False
        assert wallet.balance is None
        assert wallet.recent == []

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_unknown_team(self, mock_settings):
        _configured(mock_settings)
        payload = {"team_id": 42, "known": False, "wallet": {"has_ledger": True}}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)):
            wallet = get_wallet(42)
        assert wallet.has_ledger is True
        assert wallet.known is False
        assert wallet.balance is None

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_http_error(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(500)):
            with pytest.raises(AIGatewayInternalError, match="wallet read failed"):
                get_wallet(42)

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_non_json_success_body(self, mock_settings):
        _configured(mock_settings)
        non_json = httpx.Response(200, text="<html>not json</html>", request=httpx.Request("GET", "http://gw"))
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=non_json):
            with pytest.raises(AIGatewayInternalError, match="wallet read failed"):
                get_wallet(42)


class TestAddCredit:
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_posts_body_and_idempotency_header(self, mock_settings):
        _configured(mock_settings)
        payload = {
            "team_id": 42,
            "entry_id": "entry-1",
            "amount_usd": "25.000000",
            "balance_usd": "35.000000",
            "duplicate": False,
        }
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=_response(200, payload)) as mock_post:
            result = add_credit(42, ORG_ID, "25.00", "topping up", "key-123")

        url = mock_post.call_args.args[0]
        assert url == f"http://gw/internal/accounts/{ORG_ID}/credits"
        assert mock_post.call_args.kwargs["json"] == {"amount_usd": "25.00", "reason": "topping up"}
        assert mock_post.call_args.kwargs["headers"][IDEMPOTENCY_KEY_HEADER] == "key-123"
        assert mock_post.call_args.kwargs["headers"][INTERNAL_ACTOR_HEADER] == ADMIN_ACTOR
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"
        assert result.entry_id == "entry-1"
        assert result.balance_usd == "35.000000"
        assert result.duplicate is False

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_duplicate_replay(self, mock_settings):
        _configured(mock_settings)
        payload = {"team_id": 42, "entry_id": "entry-1", "amount_usd": "25", "balance_usd": "35", "duplicate": True}
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=_response(200, payload)):
            result = add_credit(42, ORG_ID, "25", "again", "key-123")
        assert result.duplicate is True

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_with_error_detail_on_4xx(self, mock_settings):
        _configured(mock_settings)
        body = {"error": "amount_usd: must be positive"}
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=_response(400, body)):
            with pytest.raises(AIGatewayInternalError, match="amount_usd: must be positive"):
                add_credit(42, ORG_ID, "-1", "bad", "key-123")

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_non_json_success_body(self, mock_settings):
        _configured(mock_settings)
        non_json = httpx.Response(200, text="<html>not json</html>", request=httpx.Request("POST", "http://gw"))
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=non_json):
            with pytest.raises(AIGatewayInternalError, match="not valid JSON"):
                add_credit(42, ORG_ID, "10", "x", "key-123")

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_success_body_missing_required_fields(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=_response(200, {"team_id": 42})):
            with pytest.raises(AIGatewayInternalError, match="missing required fields"):
                add_credit(42, ORG_ID, "10", "x", "key-123")

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_accepts_zero_balance(self, mock_settings):
        _configured(mock_settings)
        body = {"team_id": 42, "entry_id": "e1", "amount_usd": "10", "balance_usd": "0", "duplicate": False}
        with patch("posthog.llm.gateway_internal_client.httpx.post", return_value=_response(200, body)):
            result = add_credit(42, ORG_ID, "10", "x", "key-123")
        assert result.balance_usd == "0"


class TestGetUsageReport:
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_parses_a_page_and_uses_the_report_timeout(self, mock_settings):
        _configured(mock_settings)
        payload = {"rows": [{"keys": {"obo": "1"}}], "truncated": False}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)) as mock_get:
            page = get_usage_report({"group_by": "obo"})

        assert page.rows == [{"keys": {"obo": "1"}}]
        assert page.truncated is False
        assert page.next_cursor is None
        assert mock_get.call_args.kwargs["timeout"] == USAGE_REPORT_TIMEOUT_SECONDS

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_follows_the_cursor_to_the_last_page(self, mock_settings):
        _configured(mock_settings)
        first = _response(200, {"rows": [{"keys": {"obo": "1"}}], "truncated": True, "next_cursor": "c1"})
        second = _response(200, {"rows": [{"keys": {"obo": "2"}}], "truncated": False})
        with patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=[first, second]) as mock_get:
            rows = get_usage_report_rows({"group_by": "obo", "team_id": "2"})

        assert [row["keys"]["obo"] for row in rows] == ["1", "2"]
        first_params = mock_get.call_args_list[0].kwargs["params"]
        second_params = mock_get.call_args_list[1].kwargs["params"]
        assert first_params["order_by"] == "key"
        assert "cursor" not in first_params
        assert second_params["order_by"] == "key"
        assert second_params["cursor"] == "c1"
        assert second_params["team_id"] == "2"

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_when_truncated_without_a_cursor(self, mock_settings):
        _configured(mock_settings)
        payload = {"rows": [], "truncated": True}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)):
            with pytest.raises(AIGatewayInternalError, match="truncated but returned no cursor"):
                get_usage_report_rows({"group_by": "obo"})

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_repeated_cursor(self, mock_settings):
        _configured(mock_settings)
        page = _response(200, {"rows": [], "truncated": True, "next_cursor": "c1"})
        with patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=[page, page]):
            with pytest.raises(AIGatewayInternalError, match="repeated cursor"):
                get_usage_report_rows({"group_by": "obo"})

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_when_the_gateway_rejects_the_page_params(self, mock_settings):
        _configured(mock_settings)
        body = {"error": 'unknown query parameter "order_by"'}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(400, body)):
            with pytest.raises(AIGatewayInternalError, match="unknown query parameter"):
                get_usage_report_rows({"group_by": "obo"})

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_without_a_truncated_flag(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, {"rows": []})):
            with pytest.raises(AIGatewayInternalError, match="no truncated flag"):
                get_usage_report({"group_by": "obo"})


class TestGetOrgSpend:
    PAYLOAD = {
        "balance_usd": "-3.500000",
        "spend_usd": "12.000000",
        "free_usd": "1.000000",
        "products": [{"product": "posthog_code", "spend_usd": "12.000000", "free_usd": "1.000000"}],
        "days": [],
        "truncated": True,
    }

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_reads_the_utc_days_and_parses_the_products(self, mock_settings):
        _configured(mock_settings)
        with patch(
            "posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, self.PAYLOAD)
        ) as mock_get:
            spend = get_org_spend(ORG_ID, date(2026, 3, 1), date(2026, 4, 1))

        assert mock_get.call_args.args[0] == f"http://gw/internal/accounts/{ORG_ID}/spend"
        assert mock_get.call_args.kwargs["params"] == {"start": "2026-03-01", "end": "2026-04-01"}
        assert mock_get.call_args.kwargs["headers"][INTERNAL_ACTOR_HEADER] == ADMIN_ACTOR
        assert (spend.balance_usd, spend.spend_usd, spend.free_usd) == ("-3.500000", "12.000000", "1.000000")
        assert spend.products == [OrgProductSpend(product="posthog_code", spend_usd="12.000000", free_usd="1.000000")]
        assert spend.truncated is True

    @pytest.mark.parametrize(
        "response,match",
        [
            (_response(400, {"error": "end must be after start"}), "end must be after start"),
            (_response(500), "organization spend read failed"),
            (_response(200, {**PAYLOAD, "balance_usd": None}), "no balance_usd"),
            (_response(200, {**PAYLOAD, "products": None}), "no products"),
            (httpx.Response(200, text="<html>", request=httpx.Request("GET", "http://gw")), "read failed"),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_refusal_or_a_response_it_cannot_read(self, mock_settings, response, match):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=response):
            with pytest.raises(AIGatewayInternalError, match=match):
                get_org_spend(ORG_ID, date(2026, 3, 1), date(2026, 4, 1))


class TestGetOrgLedger:
    DEBIT = {
        "when": "2026-11-02T10:00:00.123456Z",
        "kind": "debit",
        "team_id": 42,
        "amount_usd": "0.25",
        "list_cost_usd": "0.3",
        "charge_kind": "tokens",
        "pool_type": "prepaid",
        "reference": "42:req-1",
    }
    TOP_UP = {
        "when": "2026-11-01T09:00:00Z",
        "kind": "topup",
        "team_id": None,
        "amount_usd": "50",
        "list_cost_usd": None,
        "charge_kind": "tokens",
        "pool_type": "prepaid",
        "reference": None,
    }

    @pytest.mark.parametrize(
        "cursor,payload,expected_params,expected_cursor",
        [
            (None, {"rows": [DEBIT, TOP_UP], "next_cursor": "c1"}, {"limit": "2"}, "c1"),
            ("c1", {"rows": [DEBIT, TOP_UP]}, {"limit": "2", "cursor": "c1"}, None),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_reads_one_page_and_its_cursor(self, mock_settings, cursor, payload, expected_params, expected_cursor):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)) as mock_get:
            page = get_org_ledger(ORG_ID, 2, cursor)

        assert mock_get.call_args.args[0] == f"http://gw/internal/accounts/{ORG_ID}/ledger"
        # The gateway refuses any query parameter but these two.
        assert mock_get.call_args.kwargs["params"] == expected_params
        assert page.rows == [
            OrgLedgerRow(
                when="2026-11-02T10:00:00.123456Z",
                kind="debit",
                team_id=42,
                amount_usd="0.25",
                list_cost_usd="0.3",
                charge_kind="tokens",
                pool_type="prepaid",
                reference="42:req-1",
            ),
            OrgLedgerRow(
                when="2026-11-01T09:00:00Z",
                kind="topup",
                team_id=None,
                amount_usd="50",
                list_cost_usd=None,
                charge_kind="tokens",
                pool_type="prepaid",
                reference=None,
            ),
        ]
        assert page.next_cursor == expected_cursor

    @pytest.mark.parametrize(
        "response,match",
        [
            (_response(400, {"error": "limit must be between 1 and 200, got 500"}), "limit must be between 1 and 200"),
            (_response(404), "organization ledger read failed"),
            (_response(200, {"next_cursor": "c1"}), "no rows"),
            (_response(200, {"rows": [{**DEBIT, "amount_usd": None}]}), "no amount_usd"),
            (_response(200, {"rows": [{**DEBIT, "team_id": "42"}]}), "team_id that is not an integer, got str"),
            (_response(200, {"rows": [], "next_cursor": 7}), "next_cursor that is not a string, got int"),
            (_response(200, {"rows": [[DEBIT]]}), "row that is not an object, got list"),
            (
                _response(200, {"rows": [{**DEBIT, "reference": {"k": "v"}}]}),
                "reference that is not a string, got dict",
            ),
            (_response(200, {"rows": [{**DEBIT, "charge_kind": ["x"]}]}), "charge_kind that is not a string, got list"),
            (
                _response(200, {"rows": [{**DEBIT, "pool_type": {"k": "v"}}]}),
                "pool_type that is not a string, got dict",
            ),
            (
                _response(200, {"rows": [{**DEBIT, "list_cost_usd": 0.3}]}),
                "list_cost_usd that is not a string, got float",
            ),
            (httpx.Response(200, text="<html>", request=httpx.Request("GET", "http://gw")), "read failed"),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_refusal_or_a_response_it_cannot_read(self, mock_settings, response, match):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=response):
            with pytest.raises(AIGatewayInternalError, match=match):
                get_org_ledger(ORG_ID, 50, None)

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_timeout(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=httpx.ReadTimeout("timed out")):
            with pytest.raises(AIGatewayInternalError, match="organization ledger read failed: timed out"):
                get_org_ledger(ORG_ID, 50, None)


class TestListAdminActions:
    APPLIED = {
        "seq": 7,
        "when": "2026-03-02T10:00:00Z",
        "actor": "staff@example.com",
        "action": "routing_policy.set",
        "target": "global",
        "status": "applied",
        "reason": "Shift traffic",
        "before": {"version": 1},
        "after": {"version": 2},
    }
    BARE = {
        "seq": 6,
        "when": "2026-03-01T09:00:00Z",
        "actor": "anonymous",
        "action": "catalog.refresh",
        "status": "failed",
    }

    @pytest.mark.parametrize(
        "filters,expected_params",
        [
            ({}, {"limit": "50"}),
            ({"action_prefix": "team.cap."}, {"limit": "50", "action_prefix": "team.cap."}),
            ({"actor": "staff@example.com"}, {"limit": "50", "actor": "staff@example.com"}),
            ({"target": "posthog_code"}, {"limit": "50", "target": "posthog_code"}),
            (
                {
                    "start": datetime(2026, 3, 1, tzinfo=UTC),
                    "end": datetime(2026, 3, 31, 2, 30, tzinfo=timezone(timedelta(hours=2))),
                },
                {"limit": "50", "from": "2026-03-01T00:00:00Z", "to": "2026-03-31T00:30:00Z"},
            ),
            ({"cursor": "c1"}, {"limit": "50", "cursor": "c1"}),
            (
                {"action_prefix": "", "actor": "", "target": "", "start": None, "end": None, "cursor": ""},
                {"limit": "50"},
            ),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_sends_only_the_filters_that_have_a_value(self, mock_settings, filters, expected_params):
        _configured(mock_settings)
        with patch(
            "posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, {"rows": []})
        ) as mock_get:
            list_admin_actions(limit=50, **filters)

        assert mock_get.call_args.args[0] == "http://gw/internal/admin/api/actions"
        assert mock_get.call_args.kwargs["params"] == expected_params

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_reads_rows_without_their_before_and_after(self, mock_settings):
        _configured(mock_settings)
        payload = {"rows": [self.APPLIED, self.BARE], "next_cursor": "c1"}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)):
            page = list_admin_actions(limit=2)

        assert page.rows == [
            AdminAction(
                seq=7,
                when="2026-03-02T10:00:00Z",
                actor="staff@example.com",
                action="routing_policy.set",
                target="global",
                status="applied",
                reason="Shift traffic",
            ),
            AdminAction(
                seq=6,
                when="2026-03-01T09:00:00Z",
                actor="anonymous",
                action="catalog.refresh",
                target="",
                status="failed",
                reason="",
            ),
        ]
        assert page.next_cursor == "c1"

    @pytest.mark.parametrize(
        "response,match",
        [
            (_response(502, {"error": "failed to list actions"}), "failed to list actions"),
            (_response(400, {"error": 'cursor is malformed, got "x"'}), 'cursor is malformed, got "x"'),
            (_response(200, {"next_cursor": "c1"}), "no rows"),
            (_response(200, {"rows": ["x"]}), "row that is not an object, got str"),
            (_response(200, {"rows": [{**APPLIED, "seq": "7"}]}), "seq that is not an integer, got str"),
            (_response(200, {"rows": [{**APPLIED, "actor": None}]}), "no actor for seq 7"),
            (_response(200, {"rows": [{**APPLIED, "reason": 3}]}), "reason that is not a string for seq 7, got int"),
            (_response(200, {"rows": [], "next_cursor": 7}), "next_cursor that is not a string, got int"),
            (httpx.Response(200, text="<html>", request=httpx.Request("GET", "http://gw")), "read failed"),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_refusal_or_a_response_it_cannot_read(self, mock_settings, response, match):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=response):
            with pytest.raises(AIGatewayInternalError, match=match):
                list_admin_actions(limit=50)

    @pytest.mark.parametrize(
        "response,expected",
        [
            (_response(500, {"rows": [APPLIED]}), "admin actions read failed: HTTP 500"),
            (_response(500, {"error": {"rows": [APPLIED]}}), "admin actions read failed: HTTP 500"),
            (
                _response(200, {"rows": [[APPLIED]]}),
                "admin actions response had a row that is not an object, got list",
            ),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_an_error_never_carries_the_response_body(self, mock_settings, response, expected):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=response):
            with pytest.raises(AIGatewayInternalError) as raised:
                list_admin_actions(limit=50)
        assert str(raised.value) == expected

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_timeout(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=httpx.ReadTimeout("timed out")):
            with pytest.raises(AIGatewayInternalError, match="admin actions read failed: timed out"):
                list_admin_actions(limit=50)


class TestGetPricingPolicies:
    POLICY = {
        "product": "alpha_product",
        "kind": "percentage",
        "rate_bps": 250,
        "effective_at": "2026-03-01T00:00:00Z",
        "version": 2,
        "updated_by": "staff@example.com",
        "updated_at": "2026-03-01T00:00:00Z",
    }

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_reads_the_policies_with_the_internal_token(self, mock_settings):
        _configured(mock_settings)
        payload = {"has_backend": True, "policies": [self.POLICY, {"product": "beta_product", "kind": "flat"}]}
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=_response(200, payload)) as mock_get:
            policies = get_pricing_policies()

        assert mock_get.call_args.args[0] == "http://gw/internal/admin/api/pricing-policies"
        assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer tok"
        assert mock_get.call_args.kwargs["trust_env"] is False
        assert policies == [
            PricingPolicy(product="alpha_product", kind="percentage", rate_bps=250),
            PricingPolicy(product="beta_product", kind="flat", rate_bps=None),
        ]

    @pytest.mark.parametrize(
        "response,match",
        [
            (_response(403, {"error": "forbidden"}), "pricing policies read failed: forbidden"),
            (_response(500), "pricing policies read failed"),
            (_response(200, {"has_backend": False}), "no policies"),
            (_response(200, {"policies": ["alpha_product"]}), "not an object"),
            (_response(200, {"policies": [{**POLICY, "product": None}]}), "no product"),
            (_response(200, {"policies": [{**POLICY, "kind": None}]}), "no kind for alpha_product"),
            (_response(200, {"policies": [{**POLICY, "rate_bps": "250"}]}), "invalid rate_bps for alpha_product"),
            (_response(200, {"policies": [{**POLICY, "rate_bps": True}]}), "invalid rate_bps for alpha_product"),
            (httpx.Response(200, text="<html>", request=httpx.Request("GET", "http://gw")), "read failed"),
        ],
    )
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_refusal_or_a_response_it_cannot_read(self, mock_settings, response, match):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", return_value=response):
            with pytest.raises(AIGatewayInternalError, match=match):
                get_pricing_policies()

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_on_a_transport_error(self, mock_settings):
        _configured(mock_settings)
        with patch("posthog.llm.gateway_internal_client.httpx.get", side_effect=httpx.ConnectError("refused")):
            with pytest.raises(AIGatewayInternalError, match="pricing policies read failed: refused"):
                get_pricing_policies()

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_raises_when_unconfigured(self, mock_settings):
        mock_settings.AI_GATEWAY_INTERNAL_URL = ""
        mock_settings.AI_GATEWAY_INTERNAL_TOKEN = "tok"
        with patch("posthog.llm.gateway_internal_client.httpx.get") as mock_get:
            with pytest.raises(AIGatewayNotConfigured):
                get_pricing_policies()
        mock_get.assert_not_called()


class TestNotConfigured:
    @pytest.mark.parametrize("url,token", [("", "tok"), ("http://gw", ""), ("", "")])
    @patch("posthog.llm.gateway_internal_client.settings")
    def test_get_org_ledger_raises_when_unconfigured(self, mock_settings, url, token):
        mock_settings.AI_GATEWAY_INTERNAL_URL = url
        mock_settings.AI_GATEWAY_INTERNAL_TOKEN = token
        with pytest.raises(AIGatewayNotConfigured):
            get_org_ledger(ORG_ID, 50, None)

    @patch("posthog.llm.gateway_internal_client.settings")
    def test_add_credit_raises_when_unconfigured(self, mock_settings):
        mock_settings.AI_GATEWAY_INTERNAL_URL = ""
        mock_settings.AI_GATEWAY_INTERNAL_TOKEN = ""
        with pytest.raises(AIGatewayNotConfigured):
            add_credit(42, ORG_ID, "10", "x", "key")
